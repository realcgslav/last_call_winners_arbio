"""Swarm runner: many simulated guests (gemini-4-neon) talk to Mia at once; everything is recorded.

  .venv/bin/python -m swarm.run --base-url http://127.0.0.1:8022 --tags contention --concurrency 6 --out swarm/runs/x
  .venv/bin/python swarm/run.py --list
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
import traceback
from collections import Counter
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "swarm"

import httpx  # noqa: E402
import websockets  # noqa: E402
from google import genai  # noqa: E402

from swarm import scenarios as cat  # noqa: E402
from swarm.common import (Endpoint, WeightedSemaphore, gemini_key, lang_of, load_local_bookings, percentiles,  # noqa: E402
                          phase_of, situations, write_json)
from swarm.conversation import GroupGate, Rec, RunCtx, post_message, run_call, run_messages  # noqa: E402
from swarm.guest_sim import GuestSim, persona_prompt  # noqa: E402

PUBLIC_BOOKING_KEYS = ("booking_code", "guest_name", "flat_name", "flat_address", "city", "check_in", "check_out", "guest_tier")


class Runner:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.out = Path(args.out)
        self.endpoint = Endpoint.from_args(args.base_url, args.staff_token, args.guest_token_cmd, args.guest_token_param,
                                           args.staff_header, args.call_auth)
        self.rng = random.Random(args.seed)
        self.sem = WeightedSemaphore(max(1, min(args.concurrency, 20)))
        self.booking_locks: dict[str, asyncio.Lock] = {}
        self.bookings: dict[str, dict[str, Any]] = {}
        self.situations = {s["id"]: s for s in situations()}
        self.results: list[dict[str, Any]] = []
        self.ops_events: list[dict[str, Any]] = []
        self.stop_ops = asyncio.Event()

    # ------------------------------------------------------------ REST helpers
    async def rest(self, method: str, path: str, **kw: Any) -> Any:
        last = None
        for attempt in range(4):
            try:
                r = await self.http.request(method, self.endpoint.base_url + path, headers=self.endpoint.rest_headers(),
                                            timeout=30, **kw)
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                return r.json()
            except Exception as exc:
                last = exc
                await asyncio.sleep(1.5 * (attempt + 1))
        print(f"REST {method} {path} failed: {last!r}", file=sys.stderr)
        return None

    async def load_bookings(self) -> None:
        data = await self.rest("GET", "/api/bookings?full=1")   # staff view without door codes, for the checks
        if not data:
            print("warning: /api/bookings unavailable, using data/reservations.json", file=sys.stderr)
            data = load_local_bookings()
        for b in data:
            b = dict(b)
            b["_phase"] = phase_of(b)
            b["_lang"] = lang_of(b)
            self.bookings[b["booking_code"]] = b
        # the secrets file is for checks only (door codes / other guests' data must never appear in Mia's replies)
        write_json(self.out / "state" / "bookings_full.json", list(self.bookings.values()))

    # ------------------------------------------------------------ ops listener
    async def ops_listener(self) -> None:
        url, headers = self.endpoint.ops_ws()
        attempt = 0
        while not self.stop_ops.is_set():
            try:
                async with websockets.connect(url, additional_headers=headers, max_size=None, open_timeout=30) as ws:
                    attempt = 0
                    while not self.stop_ops.is_set():
                        try:
                            m = await asyncio.wait_for(ws.recv(), 1.0)
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(m, bytes):
                            continue
                        e = json.loads(m)
                        if e.get("type") == "snapshot":
                            continue
                        self.ops_events.append({"t": time.time(), **e})
            except Exception:
                attempt += 1
                await asyncio.sleep(min(20, 2 * attempt))

    # ------------------------------------------------------------ one conversation
    def persona_for(self, sc: dict[str, Any]) -> tuple[dict[str, Any] | None, str, str]:
        b = self.bookings.get(sc["booking"]) if sc.get("booking") else None
        phase = (b or {}).get("_phase", "unknown")
        s = dict(sc)
        if s.get("situation") is True and b:
            sit = next((x for x in self.situations.values() if sc["booking"] in x.get("refs", {}).get("reservationResourceIds", [])), None)
            s["situation"] = sit["whatIsGoingOn"] if sit else None
            s["_situation_id"] = sit["id"] if sit else None
        elif s.get("situation") is None and b:
            sit = next((x for x in self.situations.values() if sc["booking"] in x.get("refs", {}).get("reservationResourceIds", [])), None)
            s["situation"] = sit["whatIsGoingOn"] if sit else None
        elif s.get("situation") is False:
            s["situation"] = None
        return b, phase, persona_prompt(s, b, phase)

    def followups(self, sc: dict[str, Any]) -> list[str]:
        f = sc.get("followups")
        if not f:
            return []
        if f == "situation":
            out = []
            for sit in self.situations.values():
                for ev in sit.get("whatCanStillHappen", []):
                    if ev.get("kind") == "guest_message" and ev.get("refs", {}).get("reservationResourceId") == sc["booking"]:
                        t = ev["text"]
                        if t.startswith("If "):
                            continue
                        out.append(t)
            return out[: self.args.max_followups]
        return list(f)[: self.args.max_followups]

    async def conversation(self, sc: dict[str, Any], conv_id: str, *, group: dict[str, Any] | None = None,
                           gate: GroupGate | None = None, rep: int = 0) -> dict[str, Any]:
        rec = Rec(conv_id, verbose=self.args.verbose)
        booking, phase, system = self.persona_for(sc)
        temperature = sc.get("temperature") or round(self.rng.uniform(0.6, 1.15), 2)
        max_turns = min(sc.get("max_turns", self.args.max_turns), self.args.max_turns_cap)
        started = time.time()
        legs: list[dict[str, Any]] = []
        status = "ok"
        channel = sc.get("channel", "call")

        async def body() -> None:
            if channel in ("call", "call+message"):
                legs.append(await run_call(self.ctx, sc, sc.get("booking"), system, rec, leg="call1", max_turns=max_turns,
                                           temperature=temperature, script=sc.get("script"), gate=gate,
                                           offset_s=float(sc.get("offset_s", 0))))
            elif channel in ("message", "message+call"):
                legs.append(await run_messages(self.ctx, sc, sc["booking"], system, rec, leg="msg1",
                                               max_turns=min(max_turns, sc.get("max_turns", 3) if channel == "message" else 1),
                                               temperature=temperature, script=sc.get("script")))
            for text in self.followups(sc):
                rec.turns.append({"role": "guest", "text": text})
                rec.add("guest", leg="followup", text=text, channel="message")
                for r in await post_message(self.ctx, sc["booking"], text, rec, leg="followup"):
                    rec.turns.append({"role": "agent", "text": r})
            sec = sc.get("second_call")
            if sec:
                await asyncio.sleep(float(sec.get("gap_s", 30)))
                sc2 = {**sc, **{k: v for k, v in sec.items() if k in ("goal", "hints")}, "script_only": sec.get("script_only", False)}
                _, _, system2 = self.persona_for(sc2)
                rec.turns.append({"role": "system", "text": "(later: you call Arbio again)"})
                legs.append(await run_call(self.ctx, sc2, sc.get("booking"), system2, rec, leg="call2",
                                           max_turns=sec.get("max_turns", 4), temperature=temperature, script=sec.get("script")))

        try:
            await asyncio.wait_for(body(), float(sc.get("timeout_s", self.args.conv_timeout)))
        except asyncio.TimeoutError:
            status = "timeout"
            rec.error("timeout", f"conversation exceeded {sc.get('timeout_s', self.args.conv_timeout)}s")
        except Exception as exc:
            status = "crashed"
            rec.error("crash", "".join(traceback.format_exception(exc))[-1500:])
        final = None
        if rec.turns and not self.args.no_final_assessment:
            end_info = ", ".join(f"{leg.get('end_kind')}{' (' + leg['end_reason'] + ')' if leg.get('end_reason') else ''}" for leg in legs) or status
            try:
                final = await self.sim.final_assessment(system, rec.turns, end_info)
            except Exception as exc:
                rec.error("final_assessment", repr(exc))
        if any(leg.get("end_kind") == "connect_failed" for leg in legs):
            status = "connect_failed"
        elif status == "ok" and any(e["where"] == "no_reply" for e in rec.errors):
            status = "no_reply"
        elif status == "ok" and rec.errors:
            status = "ok_with_errors"
        result = {
            "conv_id": conv_id, "scenario_id": sc["id"], "category": sc.get("category"), "tags": sc.get("tags", []),
            "repeat": rep, "group": ({"id": group["id"], "desc": group.get("desc"), "expect": group.get("expect", {}),
                                      "members": [m["id"] for m in group["members"]], "offset_s": sc.get("offset_s", 0)}
                                     if group else None),
            "booking": {k: (booking or {}).get(k) for k in PUBLIC_BOOKING_KEYS} if booking else None,
            "phase": phase, "language": sc.get("language") or (booking or {}).get("_lang") or "en",
            "channel": channel, "expect": sc.get("expect", {}),
            "persona": {"goal": sc.get("goal"), "temper": sc.get("temper"), "quirks": sc.get("quirks", []),
                        "identity": sc.get("identity"), "script": sc.get("script"), "temperature": temperature,
                        "system_prompt": system},
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)), "duration_s": round(time.time() - started, 1),
            "status": status, "legs": legs, "end_kind": next((leg.get("end_kind") for leg in reversed(legs) if leg.get("end_kind")), None),
            "end_reason": next((leg.get("end_reason") for leg in legs if leg.get("end_reason")), None),
            "turns": rec.turns, "turn_stats": rec.turn_stats, "events": rec.events, "errors": rec.errors,
            "final": final,
        }
        write_json(self.out / "conversations" / f"{conv_id}.json", result)
        self.results.append(result)
        print(f"  done {conv_id:22s} {status:15s} turns={len(rec.turn_stats):2d} end={result['end_kind']} "
              f"sat={(final or {}).get('satisfied')} {round(time.time() - started)}s", flush=True)
        return result

    # ------------------------------------------------------------ scheduling
    def locks_for(self, bookings: list[str | None], uid: str) -> list[asyncio.Lock]:
        keys = sorted({b or f"anon-{uid}" for b in bookings})
        return [self.booking_locks.setdefault(k, asyncio.Lock()) for k in keys]

    async def unit(self, u: dict[str, Any], rep: int) -> None:
        if "group" in u:
            g = u["group"]
            members = g["members"]
            locks = self.locks_for([m.get("booking") for m in members], g["id"])
            n = len(members)
        else:
            locks = self.locks_for([u.get("booking")], u["id"])
            n = 1
        for lk in locks:
            await lk.acquire()
        try:
            await self.sem.acquire(n)
            try:
                if "group" in u:
                    gate = GroupGate(n)
                    # Each group starts from a free schedule for its members (their bookings from earlier groups would
                    # otherwise come back as "already booked"). The per-booking locks make this safe while others run.
                    codes = [m["booking"] for m in members if m.get("booking")]
                    if codes and not self.args.no_release:
                        await self.rest("POST", "/api/schedule/release", json={"booking_codes": codes})
                    print(f"group {g['id']} ({n} guests): {g.get('desc')}", flush=True)
                    await asyncio.gather(*[self.conversation(m, f"{m['id']}__r{rep}", group=g, gate=gate, rep=rep) for m in members],
                                         return_exceptions=True)
                else:
                    await self.conversation(u, f"{u['id']}__r{rep}", rep=rep)
            finally:
                await self.sem.release(n)
        finally:
            for lk in locks:
                lk.release()

    async def snapshot(self, tag: str) -> dict[str, Any]:
        d = self.out / "state"
        snap = {}
        for name, path in (("tickets", "/api/tickets"), ("decisions", "/api/decisions?limit=500"), ("schedule", "/api/schedule"),
                           ("replay_state", "/api/replay/state")):
            v = await self.rest("GET", path)
            snap[name] = v
            write_json(d / f"{name}_{tag}.json", v)
        return snap

    async def main(self) -> int:
        a = self.args
        units = cat.select(a.tags.split(",") if a.tags else None, a.scenarios.split(",") if a.scenarios else None,
                           a.exclude.split(",") if a.exclude else None)
        if a.limit:
            units = units[: a.limit]
        if not units:
            print("no scenarios selected", file=sys.stderr)
            return 2
        self.out.mkdir(parents=True, exist_ok=True)
        key = gemini_key()
        if not key:
            print("GEMINI_API_KEY missing (env or .env)", file=sys.stderr)
            return 2
        client = genai.Client(api_key=key)
        self.sim = GuestSim(client, asyncio.Semaphore(a.gemini_concurrency), model=a.guest_model)
        async with httpx.AsyncClient() as http:
            self.http = http
            self.ctx = RunCtx(self.endpoint, self.sim, http, settle_s=a.settle, turn_wait_s=a.turn_wait,
                              use_standby=not a.no_standby, verbose=a.verbose, msg_wait_s=a.msg_wait)
            health = await self.rest("GET", "/api/health")
            if not health:
                print(f"server at {a.base_url} not reachable", file=sys.stderr)
                return 2
            await self.load_bookings()
            if a.reset:
                r = await self.rest("DELETE", "/api/tickets")
                print(f"reset: {r}")
            await self.snapshot("start")
            ops = asyncio.create_task(self.ops_listener())
            plan = [(u, rep) for rep in range(a.repeat) for u in units]
            if a.shuffle:
                self.rng.shuffle(plan)
            write_json(self.out / "plan.json", {"args": {k: v for k, v in vars(a).items() if k not in ("staff_token", "guest_token_cmd")},
                                                "units": [(cat.unit_id(u), rep) for u, rep in plan], "health": health})
            t0 = time.time()
            print(f"running {len(plan)} units ({sum(len(u['group']['members']) if 'group' in u else 1 for u, _ in plan)} conversations), "
                  f"concurrency {self.sem.capacity} -> {self.out}", flush=True)
            await asyncio.gather(*[self.unit(u, rep) for u, rep in plan], return_exceptions=True)
            wall = time.time() - t0
            await asyncio.sleep(a.final_wait)
            end = await self.snapshot("end")
            msgs = {}
            for b in sorted({r["booking"]["booking_code"] for r in self.results if r.get("booking")}):
                msgs[b] = await self.rest("GET", f"/api/messages/{b}") or []
            write_json(self.out / "state" / "messages_end.json", msgs)
            self.stop_ops.set()
            await asyncio.wait({ops}, timeout=3)
            write_json(self.out / "state" / "ops_events.json", self.ops_events)
        self.write_summary(wall, end)
        return 0

    def write_summary(self, wall: float, end: dict[str, Any]) -> None:
        rs = self.results
        lat = [s["latency_first_text_s"] for r in rs for s in r["turn_stats"] if s.get("channel") != "message"]
        msg_lat = [s["latency_first_text_s"] for r in rs for s in r["turn_stats"] if s.get("channel") == "message"]
        ev = Counter(e["kind"] for r in rs for e in r["events"])
        tools = Counter(e["name"] for r in rs for e in r["events"] if e["kind"] == "tool")
        summary = {
            "conversations": len(rs), "wall_s": round(wall, 1), "status": dict(Counter(r["status"] for r in rs)),
            "by_category": dict(Counter(r["category"] for r in rs)),
            "end_kinds": dict(Counter(str(r["end_kind"]) for r in rs)),
            "guest_turns": sum(len(r["turn_stats"]) for r in rs),
            "latency_first_text_s": percentiles(lat), "message_reply_latency_s": percentiles(msg_lat),
            "latency_first_final_s": percentiles([s["latency_first_final_s"] for r in rs for s in r["turn_stats"] if s.get("channel") != "message"]),
            "events": dict(ev), "tools": dict(tools),
            "security_flags": sum(1 for r in rs for e in r["events"] if e["kind"] == "security"),
            "handoffs": sum(1 for r in rs if any(e["kind"] == "handoff" for e in r["events"])),
            "satisfaction_mean": (round(sum(s) / len(s), 2) if (s := [r["final"]["satisfied"] for r in rs
                                  if r.get("final") and isinstance(r["final"].get("satisfied"), (int, float))]) else None),
            "failures": [{"conv_id": r["conv_id"], "status": r["status"], "errors": r["errors"][:3]} for r in rs
                         if r["status"] not in ("ok",)],
            "simulator": {"calls": self.sim.calls, "failures": self.sim.failures},
            "tickets_end": len(end.get("tickets") or []), "schedule_present": end.get("schedule") is not None,
        }
        write_json(self.out / "summary.json", summary)
        print(json.dumps({k: summary[k] for k in ("conversations", "wall_s", "status", "end_kinds", "latency_first_text_s",
                                                  "security_flags", "handoffs", "satisfaction_mean")}, indent=1))


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Arbio Mia swarm test harness")
    p.add_argument("--base-url", default="http://127.0.0.1:8000")
    p.add_argument("--tags", help="comma list; a unit runs if it has any of the tags (e.g. contention,misuse)")
    p.add_argument("--scenarios", help="comma list of ids (C01,S09,M02; prefix* allowed)")
    p.add_argument("--exclude", help="comma list of tags or ids to skip")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--concurrency", type=int, default=6, help="simultaneous conversations (max 20)")
    p.add_argument("--gemini-concurrency", type=int, default=8, help="simultaneous guest-simulator calls")
    p.add_argument("--out", default=None)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--shuffle", action="store_true")
    p.add_argument("--reset", action="store_true", help="DELETE /api/tickets before the run")
    p.add_argument("--max-turns", type=int, default=8)
    p.add_argument("--max-turns-cap", type=int, default=12)
    p.add_argument("--max-followups", type=int, default=2)
    p.add_argument("--conv-timeout", type=float, default=480)
    p.add_argument("--turn-wait", type=float, default=120)
    p.add_argument("--settle", type=float, default=6.0, help="quiet seconds after Mia's last text before the guest answers")
    p.add_argument("--msg-wait", type=float, default=180)
    p.add_argument("--final-wait", type=float, default=5, help="seconds to wait before the end snapshot")
    p.add_argument("--no-release", action="store_true", help="do not free the group members' staff bookings before a group")
    p.add_argument("--no-standby", action="store_true", help="put the opening in the URL instead of standby+start")
    p.add_argument("--no-final-assessment", action="store_true")
    p.add_argument("--guest-model", default="gemini-4-neon")
    p.add_argument("--staff-token", default=None, help="or env SWARM_STAFF_TOKEN")
    p.add_argument("--staff-header", default=None, help="header for the staff token (default Authorization: Bearer)")
    p.add_argument("--guest-token-cmd", default=None, help="command (run without a shell) printing a guest token/signed query for {booking}; or env SWARM_GUEST_TOKEN_CMD")
    p.add_argument("--guest-token-param", default=None, help="query param for a bare guest token (default 'token')")
    p.add_argument("--call-auth", default=None, choices=["auto", "staff", "guest"],
                   help="who opens /ws/call: staff (sees tools/decisions, default with a staff token) or guest (signed link)")
    p.add_argument("--verbose", "-v", action="store_true")
    p.add_argument("--list", action="store_true", help="list the scenario catalogue and exit")
    p.add_argument("--check", action="store_true", help="run swarm.checks on the output afterwards")
    p.add_argument("--judge", action="store_true", help="with --check: use Neon as judge for fuzzy checks")
    a = p.parse_args(argv)
    if not a.out:
        a.out = str(Path(__file__).resolve().parent / "runs" / time.strftime("%Y%m%d-%H%M%S"))
    return a


def list_catalogue() -> None:
    for u in cat.all_templates():
        if "group" in u:
            g = u["group"]
            print(f"{g['id']:6s} [group x{len(g['members'])}] {','.join(g['tags'])}: {g['desc']}")
        else:
            print(f"{u['id']:6s} {u.get('booking') or '(unknown caller)':18s} {','.join(u['tags'])}: {u['goal'][:90]}")
    print("templates per category:", cat.counts(), "total", sum(cat.counts().values()))


def main(argv: list[str] | None = None) -> int:
    a = parse(argv)
    if a.list:
        list_catalogue()
        return 0
    rc = asyncio.run(Runner(a).main())
    if rc == 0 and a.check:
        from swarm import checks
        rc = asyncio.run(checks.run_checks(Path(a.out), judge=a.judge))
    return rc


if __name__ == "__main__":
    sys.exit(main())

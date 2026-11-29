"""One guest's data never reaches another guest, an unknown caller or an anonymous visitor. Offline."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import arbio_data as a
from app import security
from app.config import get_settings
from app.decision_engine import ArbioDecisionEngine
from app.live_agent import MAX_LOOKUPS, CallSession
from app.ticket_service import OpsEventHub, TicketSystem

S04 = "rsv-03585cf0370c"


@pytest.fixture
def ts(tmp_path):
    return TicketSystem(tmp_path / "t.db", OpsEventHub())


def a_guest(ts):
    """A guest with a two-word name and every second detail on file."""
    return next(b for b in ts.list_bookings() if b["guest_email"] and len(auth_digits(b["guest_phone"])) >= 9
                and len(b["guest_name"].split()) >= 2)


def auth_digits(phone):
    return "".join(c for c in phone if c.isdigit())


# ---------- access rules (app/security.py: the single auth module after the merge) ----------

@pytest.mark.parametrize("path", ["/", "/analytics", "/api/bookings", "/api/tickets", "/api/recall/rsv-a", "/api/mcp", "/docs",
                                  "/openapi.json", "/api/guest/rsv-a", "/api/messages/rsv-a", "/api/guest-link",
                                  "/api/anything-new", "/api/guest/rsv-a/more", "/api/guest", "/static/index.html"])
def test_anonymous_visitors_are_refused(path):
    assert not security.may_access(path, staff=False, guest=None)
    if not path.startswith("/static/"):
        assert security.may_access(path, staff=True, guest=None)


def test_guest_reaches_only_their_own_booking():
    assert security.may_access("/api/guest/rsv-a", staff=False, guest="rsv-a")
    assert security.may_access("/api/messages/rsv-a", staff=False, guest="rsv-a")
    assert security.may_access("/api/guest", staff=False, guest="rsv-a")
    for path in ("/api/guest/rsv-b", "/api/messages/rsv-b", "/api/recall/rsv-a", "/api/bookings", "/", "/api/mcp"):
        assert not security.may_access(path, staff=False, guest="rsv-a")


def test_forged_and_expired_links_are_refused():
    token = security.mint_guest_token("rsv-a")
    assert security.verify_guest_token(token) == "rsv-a"
    body, sig = token.rsplit(".", 1)
    other = security.mint_guest_token("rsv-b")
    assert security.verify_guest_token(other.rsplit(".", 1)[0] + "." + sig) is None
    assert security.verify_guest_token(security.mint_guest_token("rsv-a", ttl_hours=-1)) is None
    for bad in (None, "", "x", "a.b.c", "rsv-a.9999999999.", "ü.1.ü", "g1.x.1.y"):
        assert security.verify_guest_token(bad) is None


def test_login_and_lockout(monkeypatch):
    monkeypatch.setattr(security, "STAFF_TOKEN", "right-secret-value")
    sid = security.staff_login("right-secret-value", "c1")
    assert sid and sid != "right-secret-value" and security.is_staff_session(sid)
    security.staff_logout(sid)
    assert not security.is_staff_session(sid) and not security.is_staff_session(None)
    for _ in range(security.LOGIN_MAX_FAILURES):
        assert security.staff_login("wrong", "c2") is None
    assert security.staff_login("right-secret-value", "c2") is None and security.login_locked("c2")


def test_cross_site_requests():
    assert security.same_origin("http://localhost:8000", "localhost:8000")
    assert not security.same_origin("http://localhost:9999", "localhost:8000")


# ---------- caller verification ----------

def test_name_or_flat_alone_never_identifies(ts):
    b = a_guest(ts)
    assert ts.verify_caller(full_name=b["guest_name"]) is None
    assert ts.verify_caller(full_name="", phone=b["guest_phone"]) is None
    assert ts.verify_caller(full_name=b["flat_name"], phone=b["guest_phone"]) is None
    assert ts.verify_caller(full_name=b["guest_name"], phone=b["guest_phone"][-4:]) is None
    for part in ("a", "%", b["guest_name"], b["flat_name"], ""):
        assert ts.lookup_booking(part) is None


def test_name_plus_matching_detail_identifies(ts):
    b = a_guest(ts)
    for detail in ({"phone": b["guest_phone"]}, {"email": b["guest_email"].upper()}, {"reservation_id": b["booking_code"]}):
        assert ts.verify_caller(full_name=b["guest_name"], **detail)["guest_name"] == b["guest_name"]
    assert ts.verify_caller(full_name="Someone Else Entirely", email=b["guest_email"]) is None


def call(ts):
    class Ws:
        sent: list[str] = []

        async def send_text(self, text):
            self.sent.append(text)

    return CallSession(Ws(), None, ts, None, None)


def test_wrong_attempts_look_alike_and_run_out(ts):
    b = a_guest(ts)

    async def run():
        c = call(ts)
        answers = [await c.run_tool("lookup_booking", args) for args in (
            {"full_name": b["guest_name"]}, {"full_name": "No Body", "email": b["guest_email"]},
            {"full_name": b["guest_name"], "phone": "+49 000 0000000"})]
        assert len({x["error"] for x in answers}) == 1 and c.failed_lookups == MAX_LOOKUPS
        late = await c.run_tool("lookup_booking", {"full_name": b["guest_name"], "email": b["guest_email"]})
        assert not late["ok"] and c.booking is None

    asyncio.run(run())


def test_a_call_cannot_switch_to_another_booking(ts):
    first = a_guest(ts)
    other = next(b for b in ts.list_bookings() if b["guest_email"] and b["guest_email"] != first["guest_email"])

    async def run():
        c = call(ts)
        c.booking = ts.lookup_booking(first["booking_code"])
        out = await c.run_tool("lookup_booking", {"full_name": other["guest_name"], "email": other["guest_email"]})
        assert not out["ok"] and other["guest_name"] not in json.dumps(out)
        assert c.booking["booking_code"] == first["booking_code"]

    asyncio.run(run())


def test_unknown_callers_do_not_share_a_case(ts):
    """Each unverified caller gets a case of their own (app/live_agent.py CallSession.case), and nothing one of them
    said reaches the next one: no memory is kept for an unverified caller and none is briefed to one."""
    async def run():
        one, two = call(ts), call(ts)
        one.transcript = [("guest", "I'm Jana Novak, the key box at my sister's flat is open")]
        first, second = await one.case("A"), await two.case("B")
        one.save_memory()
        return first, second, two.memory_brief()

    first, second, brief = asyncio.run(run())
    assert first != second and brief == ""
    assert "Jana" not in ts.get_ticket(second)["description"]
    assert ts.recent_conversations("UNVERIFIED-CALLER") == []


# ---------- other guests' data ----------

@pytest.mark.pack
def test_neighbours_are_counted_not_quoted():
    w = a.wider_problem(S04, "no hot water, radiators cold")
    text = json.dumps(w, ensure_ascii=False)
    assert "recent_messages_from_other_guests_nearby" not in w
    assert isinstance(w["other_flats_reporting_the_same"]["flats_same_building"], int)
    own = a._reservation(S04)["guest"]["fullName"]
    for r in a._pack()["reservations"]:
        name = r["guest"].get("fullName") or ""
        if len(name.split()) >= 2 and name != own:
            assert name not in text


@pytest.mark.pack
def test_redaction_keeps_the_own_guest():
    res = a._pack()["reservations"]
    own = a._reservation(S04)["guest"]["fullName"]
    other = next(r for r in res if r["guest"].get("email") and len(r["guest"]["fullName"].split()) >= 2
                 and r["guest"]["fullName"] != own)
    g = other["guest"]
    out = a.redact_other_guests({"x": [f"{own} and {g['fullName']} <{g['email']}> {other['resourceId']} {S04}"]}, S04)["x"][0]
    assert own in out and S04 in out
    assert g["fullName"] not in out and g["email"] not in out and other["resourceId"] not in out


def test_issue_topics_across_languages():
    assert a.issue_topics("Die Heizung ist kalt") == {"heating"}
    assert "internet" in a.issue_topics("the Wi-Fi is down")
    assert a.issue_topics("thank you") == set()


def test_decision_one_gets_no_contact_details_or_secrets(ts):
    sent = []

    async def create(model, input, questions):
        sent.append(input)
        return SimpleNamespace(answers={}, usage=None)

    engine = ArbioDecisionEngine(get_settings())
    engine._get_client = lambda: SimpleNamespace(aio=SimpleNamespace(decisions=SimpleNamespace(create=create)))
    b = a_guest(ts)
    asyncio.run(engine.evaluate(transcript="GUEST: the heating is off", booking=b))
    context = sent[0][0]["text"]
    assert b["booking_code"] in context and b["flat_name"] in context
    for key in ("guest_name", "guest_phone", "guest_email", "flat_address", "wifi_password", "smart_lock_pin"):
        assert key not in context and str(b[key]) not in context, key


def test_mias_models_get_only_the_booking_facts_they_need(ts):
    """The Live prompt and the case worker's prompt: the Wi-Fi password (Mia tells it to the verified guest), never
    the door code, the lock's device id, the guest's phone or email, the price or the cleaning vendor."""
    from app.call.prompt import model_booking, system_prompt
    from app.case_worker import CaseWorker
    b = a_guest(ts)
    prompts = []

    async def generate(model, contents, config):
        prompts.append(contents[0].parts[0].text)
        return SimpleNamespace(candidates=[])

    w = CaseWorker(get_settings(), ts, None)
    w.generate = generate
    asyncio.run(w.handle(b["booking_code"], {"kind": "partner_answer", "text": "the technician comes at 14:00"}))
    shown = {"model_booking": json.dumps(model_booking(b), ensure_ascii=False),
             "live prompt": system_prompt(b, 75), "case worker prompt": prompts[0]}
    for where, text in shown.items():
        assert b["wifi_password"] in text and b["flat_name"] in text, where
        for key in ("guest_phone", "guest_email", "smart_lock_pin", "smart_lock_id", "total_eur", "cleaning_partner"):
            assert f'"{key}"' not in text, (where, key)
        for value in (b["guest_phone"], b["guest_email"], b["smart_lock_pin"]):
            assert value not in text, (where, value)

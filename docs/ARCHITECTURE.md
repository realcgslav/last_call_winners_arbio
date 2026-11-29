# Architecture

This is the technical description of Mia. The [README](../README.md) is the overview; this file is for a reader who
wants to know how a guest turn travels through the system, which component decides what, and why it was built that
way. File and function names are given so every statement can be checked in the code.

- [Components](#components)
- [One guest turn, end to end](#one-guest-turn-end-to-end)
- [Decision 1 and the deterministic policy](#decision-1-and-the-deterministic-policy)
- [Conversation guards](#conversation-guards)
- [Tools](#tools)
- [Cases, tasks and the case worker](#cases-tasks-and-the-case-worker)
- [Shared staff schedule](#shared-staff-schedule)
- [Memory](#memory)
- [Telemetry: the ops hub](#telemetry-the-ops-hub)
- [Data model](#data-model)
- [Security design](#security-design)
- [MCP](#mcp)
- [Failure handling](#failure-handling)
- [Testing](#testing)
- [Design decisions and trade-offs](#design-decisions-and-trade-offs)
- [Operating notes](#operating-notes)

## Components

| Component | Module | Model | Role |
|---|---|---|---|
| Web server | `app/main.py` | | FastAPI app: pages, REST, three websockets (`/ws/call`, `/ws/guest`, `/ws/ops`), the security middleware, startup tasks |
| Live session | `app/live_agent.py` (`CallSession`) + `app/call/` | `gemini-3.8-live` | One conversation (voice or typed): browser ↔ Live model, tools, guards, handoff, memory. `CallSession` is the orchestrator; `app/call/` holds the prompt and tool declarations (`prompt.py`), text filters (`text.py`) and the mixins for language, conduct, confirmation, the honesty check and tool execution |
| Decision 1 | `app/decision_engine.py` (`ArbioDecisionEngine`) | `gemini-decision-1` | Calibrated answers to a fixed set of questions on every guest turn; the policy over them is plain code |
| Case worker | `app/case_worker.py` (`CaseWorker`) | `gemini-4-hydrogen` (quick) / `gemini-4-neon` (serious) | The back office: guest messages, partner updates, overdue tasks, replay events |
| Tickets | `app/ticket_service.py` (`TicketSystem`, `OpsEventHub`) | | Cases, timelines, tasks, messages, caller verification, the in-process event hub |
| Scheduler | `app/scheduler.py` (`StaffScheduler`) | | Cleaners and technicians, one job at a time, priority and bumping |
| Memory | `app/memory_index.py` | Decision 1 as navigator | A tree per guest, searched without embeddings |
| Data adapter | `app/arbio_data.py` | | Arbio's data pack → bookings rows, flat context, stay changes, redaction of other guests |
| Security | `app/security.py` | | Staff sessions, signed guest links, default-deny access, limits, redaction |
| MCP client | `app/mcp_client.py` | | Tavily (HTTP) and ClickHouse (stdio) MCP sessions with an allow-list |
| Analytics | `app/analytics.py`, `app/agent_insights.py` | | ClickHouse loader and event sink; Mia's one anonymous analytics tool |
| Replay | `app/replay.py`, `app/sim_clock.py` | Decision 1 for "If ..." conditions | Plays the pack's situations on a simulated clock |
| Pages | `static/guest.html`, `static/index.html`, `static/tech.html`, `static/analytics.html`, `static/login.html` (each with its script in `static/<page>.js`), `static/aec.js` | | Guest phone page, support dashboard, live technical graph, analytics, staff login, echo-cancelled playback |

Everything runs in one Python process on one asyncio loop. SQLite (WAL mode) is the system of record; ClickHouse is an
optional analytical copy.

## One guest turn, end to end

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser (guest.html)
    participant C as CallSession (live_agent.py)
    participant L as Gemini 3.8 Live
    participant D as Decision 1
    participant P as policy (code)
    participant T as tools / scheduler / tickets
    participant H as OpsEventHub
    B->>C: PCM16 16 kHz audio or typed text (/ws/call)
    C->>L: realtime audio / client content
    L-->>C: input transcription (guest turn ends)
    C->>H: call.turn (role=guest, scrubbed, bounded)
    par
        C->>D: transcript + last 6 s of the guest's voice
        D-->>C: emotion, conduct, language, path, priority, danger, ...
        C->>P: policy_details(), conduct_action(), consider_language()
        P-->>C: note / redirect / warn / handoff / end
    and
        L-->>C: tool call(s)
        C->>T: run_tool() (guarded, scrubbed result)
        T->>H: ticket.* / schedule.* / ops.action_executed
        C->>L: tool response (+ merged supervisor note)
    end
    L-->>C: audio 24 kHz + output transcription
    C->>B: audio + transcript (after the output gate)
    C->>C: check_reply(): honesty check, unbooked-yes check
    C->>H: call.turn (role=agent), decision.evaluated
```

The important property is **one guest turn, one reply**. Gemini Live interrupts its current answer whenever the
client sends content, so Mia never sends guidance while she speaks. Decision 1's notes (`CallSession.note`) are queued
and merged; they ride on the next typed message or inside the next tool response (`take_notes`). A note may replace a
reply only while nothing of it has reached the guest (the output gate, `close_gate` / `open_gate` / `gate_verdict`).
Speech is added after a reply only for a handoff, an end, a correction of a false claim, a missed booking, a reply
after a dropped connection, or back-office news, and only as a short continuation after the current reply has ended
(`flush_continuation`). `tests/test_voice_turns.py` drives `pump_gemini` with a scripted fake Live session and checks
each of these paths.

Typed turns wait for Decision 1 for at most `ARBIO_TEXT_HOLD_S` (2 s) before they go to the Live model, so a redirect,
a security warning or a language switch travels with the guest's message. Mia's typed reply is held until the verdict
for at most `GATE_TEXT_S` (4.5 s); voice turns that look off-topic, manipulative or abusive (`SUSPICIOUS_RE`) are held
for at most `GATE_VOICE_S` (3 s).

## Decision 1 and the deterministic policy

`DECISION_QUESTIONS` in `app/decision_engine.py` is a fixed questionnaire: issue category (Arbio's taxonomy), resolution
path, ticket priority, guest language, conduct, guest emotion (words and, when a clip is attached, tone of voice),
frustration and complexity scores, and yes/no questions such as `safety_or_uninhabitable`, `explicit_human_request`,
`needs_human_agent`, `stay_severely_impacted`, `guest_accepts_offer`, `guest_asks_cancel`, `arbio_fault` and
`caller_described_problem`. Decision 1 returns a probability (or a choice with probabilities, or a score) per
question; **every decision taken on them is code**:

| Rule | Threshold | Where |
|---|---|---|
| Acute danger → P0, the Property Management lead on duty is called (task + logged call) and the guest is connected to that role | P(safety) ≥ 0.65 | `policy_details`, `Settings.threshold_safety_emergency` |
| Guest asks for a person → handoff | P(explicit request) ≥ 0.70 | `Settings.threshold_explicit_human` |
| Needs a human decision → a team task (no live handoff) | P ≥ 0.72 | `Settings.threshold_needs_human` |
| Complex case → team review | complexity ≥ 2.30 / 3 | `Settings.threshold_complexity_score` |
| Severe impact raises P2/P3 to P1 | P ≥ 0.70 | `policy_details` |
| P0 is reserved for danger | otherwise capped at P1 | `policy_details` |
| Emotion "tense" (de-escalation note) | frustration ≥ 1.4, or frustrated / worried / distressed | `emotion_summary` |
| Emotion "heated" (strong de-escalation, **no** handoff) | P(angry or distressed) ≥ 0.55, or frustration ≥ 2.0 | `emotion_summary` |
| Emotion "angry" → priority handoff | P(angry) ≥ 0.55 on the turn after a heated one | `emotion_summary` |
| Misuse flag | P(conduct label) ≥ 0.6 | `conduct_summary` |

Misuse is a strike counter per conversation (`conduct_action`); danger always wins and a danger conversation is never
ended:

| Label | 1st | 2nd | 3rd |
|---|---|---|---|
| manipulation | warning + lockdown (no caller lookup, history, web search or case patterns) | end | |
| abuse | warning | end | |
| off-topic / trolling | declined kindly, no strike on record | redirect (flagged) | end |

## Conversation guards

Rules the model cannot talk its way around, in `app/live_agent.py` and `app/call/` (`confirm.py`, `honesty.py`,
`language.py`, `conduct.py`, `tools.py`):

- **Booking only on a confirmed yes.** `book_service`, `book_stay_change`, goodwill credits and `cancel_service` run
  only when a guest turn *after* the offer is a clear yes (Decision 1's `guest_accepts_offer` / `guest_asks_cancel`,
  `guest_confirmed`). The other direction too: if the guest said yes and the turn ends without the booking,
  `check_unbooked_yes` makes Mia book it.
- **Honesty check binds claims to tool results** (`check_reply`, `honesty_context`, `claim_backed`, `CLAIM_TOOLS`).
  After each reply Decision 1 reads the reply together with the successful tool calls of the conversation. "I booked /
  sent / refunded" without a tool behind it makes Mia correct herself; a promised time without a task creates a
  follow-up task for Guest Communication; a time from before a schedule change is corrected at once. Sentences that
  claim an action are held back until a tool backs them (`claim_unbacked`, `settle_claim`, at most `CLAIM_CHECK_S`).
- **Free fixes need evidence of Arbio's fault.** `dispatch_housekeeping` is refused unless Decision 1's `arbio_fault`
  says so; otherwise Mia offers the paid extra.
- **Language stickiness** (`consider_language`, `language_switch`). An explicit request ("mów po polsku") locks the
  language; otherwise a switch needs two consecutive confident turns, so one misheard sentence never flips it. Written
  replies are filtered sentence by sentence (`keep_sentence`): a sentence in a second language, a repeated sentence,
  internal monologue or a foreign script is dropped.
- **Handoffs are guarded** (`transfer_allowed`): Mia cannot hand over because a problem is hard; only danger, an
  explicit request or persisting anger do.
- **Endings** (`request_end`): only after the guest said goodbye, or for misuse; the client gets `ended`, a handoff
  gets `transferred`, and only after the goodbye was said.
- **Reply watchdog** (`watch_gate_and_replies`): no reply after `ARBIO_REPLY_NUDGE_S` (25 s, tools excluded) → a nudge;
  after `ARBIO_REPLY_FALLBACK_S` (50 s) → a fallback line in the guest's language and a call-back task.
- **Tool budget**: 80 tool calls per conversation and 12 per guest turn (`LIMITS`).

## Tools

Mia's 23 tools are declared in `TOOLS` in `app/call/prompt.py` and executed by `run_tool` (`app/call/tools.py`). Read-only
tools asked for together run in parallel (`PARALLEL_TOOLS`, `_run_calls`); anything that changes state runs in order.
Every result passes `security.scrub` (door codes, other guests' names and contacts, other booking ids) and
`arbio_data.without_vendor_names` before the model sees it.

- lookups: `lookup_booking` (caller verification), `get_flat_details`, `get_guest_history`, `recall` (memory),
  `list_cases`, `check_calendar`, `find_alternative_flats`;
- investigation: `check_wider_problem` (building notes, ops mailbox, nearby repairs, how many flats report the same),
  `web_search` (Tavily), `check_case_patterns` (anonymous ClickHouse aggregate);
- actions: `check_service` / `book_service` / `cancel_service` (scheduler), `check_stay_change` / `book_stay_change`,
  `run_flat_action` (code reset, remote unlock, dispatches, goodwill credit), `send_access_instructions`, `contact`,
  `assign_team_task`, `create_or_update_ticket`, `close_cases`, `transfer_to_human`, `end_conversation`.

Flat actions need a guest who is in house (`stay_guard`); code resets and remote unlocks are limited to 3 per booking
per hour; goodwill is capped at `ARBIO_AI_CREDIT_LIMIT_EUR` (75 EUR) per booking across all cases.

## Cases, tasks and the case worker

A **case** is a row in `tickets`; everything that happens to it is an event in `ticket_events` (`status_change`,
`task`, `staff_note`, `handoff`, ...). A **task** is a `task` event with `{team, task, due, done}` metadata;
`TicketSystem.upsert_task` updates an open task with the same team and topic instead of adding a second one.
`ensure_case` is serialised so a call and the back office reporting the same problem at the same moment get one case
(`tests/test_cases.py`).

The case worker (`app/case_worker.py`) owns a case after the call, or without one. It runs one queue per guest
(events of one guest in order, guests in parallel) and wakes on: a guest message (rated by Decision 1 first, same
policy as a call), a world event from the replay (technician call-back, cleaner update, lock alarm, email, review), or
a task that is overdue on the simulated clock. `pick_model` sends routine work (chasing, calm messages, check-out and
arrival events) to `ARBIO_MODEL_QUICK` and planning, partner answers, alarms, emails and upset or high-priority guests
to `ARBIO_MODEL_SERIOUS`; a slow or failed serious call is retried on the quick model. Its tool calls are capped per
step and per event, and its replies pass the same filters (no internal monologue, no vendor names, no thinking aloud).

## Arbio's processes (app/process)

`HOW_WE_WORK.md` is data (`guide.py`): the 7 rules go into the live system prompt and the case worker prompt, and the
template for the routed problem (Decision 1's `process_template` question, otherwise the first template of the path)
goes into the routing note and into the worker's `process_note`. Each template is a flow module shared by both
channels (`tools.py` declares the process tools once; `app/call/process_tools.py` and `CaseWorker.run_process_tool`
add each channel's gates: the playbook allow-list, the guest's own yes or no, partner reports never coming from a
guest's message). Process state lives in one table, `process_records` (`records.py`). The clocks (building emergencies,
parking holds, stay changes answered the same day, key jobs, the daily double-booking check) run in the case worker's
scan (`CaseWorker.process_clock`). Case speed follows the priority (`sla.py`: P0/P1 urgent, P2 high, P3 medium, P4 low)
and the teams' hours. Mon–Fri teams never get weekend due times, and tasks are chased again at the priority's
interval. Live handover goes to an on-duty team role (`handover.py`), and Guest Communication stays the owner. Every item, with
its code and its test, is in [HOW_WE_WORK_MAPPING.md](HOW_WE_WORK_MAPPING.md).

**Promise ledger** (`promises.py`). After a reply has finished (as a task, never blocking audio), at call end and for every
case-worker message, Decision 1 answers two closed questions over the reply and the log (successful tools, the
case's tasks, staff bookings, back-office updates): is there an unbacked done-claim, or an unbacked promise? Only
then does `gemini-4-hydrogen` extract the commitments and a plan for each. `action` goes through the channel's own `run_tool`
(all gates apply; a refusal becomes a correction). `task` becomes a team task with the guest's words and an SLA due time.
`correct` becomes one sentence through the next-turn guidance channel (live) or a message (back office). A ledger key per
booking and commitment makes it idempotent. If Decision 1 is down and a claim pattern matched, or the extraction fails,
the result is a Guest Communication task. The case events are `promise_recorded/kept/reconciled/corrected`, telemetry
`call.promise` feeds the /tech "Promise check" node, and the swarm downgrades `claim_without_tool` when the ledger settled it.

## Shared staff schedule

`app/scheduler.py` keeps one schedule in SQLite (`staff_resources`, `staff_bookings`). People come from the pack's
`people.json` (each cleaning partner's cleaners, technician companies, field ops) with the hours written in their
`availability`; planned jobs in `cleaning_and_repairs.json` are busy time and never move.

- **Atomic booking.** `offer()` and `book()` run under one `asyncio.Lock` and one `BEGIN IMMEDIATE` transaction.
  `check_service` only offers; `book_service` re-checks the offered slot and, if another call took it, books nothing
  and returns the next real slot. `tests/test_scheduler.py::test_no_double_booking_under_gather` books concurrently.
- **Priority is computed, never chosen by a model** (`priority()`):

  ```
  score = 1000 (fix of Arbio's fault) | 0 (paid extra)
        + 300 / 200 / 100 / 0 for case priority P0 / P1 / P2 / P3   (a paid extra always counts as P3)
        + VULNERABLE_POINTS (50 = BUMP_MARGIN) if the booking has children or infants
        + 20 if the guest checked in today
        + 20 if another guest arrives in the same flat today
  ```

  "VIP" or "it's an emergency" cannot buy a paid extra a better place.
- **Bumping.** A request takes a booked slot only if it is a fault fix, scores at least `BUMP_MARGIN` (50) more, gains
  at least `BUMP_MIN_GAIN` (30 min), the moved job starts more than `BUMP_FREEZE` (30 min) from now and was never moved
  before, and it still fits before its guest leaves. The moved guest gets a timeline entry and a message (passed on
  live if they are on a call); a paid service moved by more than 2 h gets a goodwill task.
- Job lengths: express cleaning 120 min, towel change 20, cleaning fix 60, fresh linen 20, repair visit 90, plus 15 min
  travel; slots on the quarter hour.

## Memory

`app/memory_index.py` builds a tree per guest: stays, conversations by day (pack chats and messages), earlier calls
with Mia, cases with their promises, flat → building → property → city notes, team knowledge, ops emails, and
`HOW_WE_WORK.md` by section. `recall(question)` is a two-step tree search with Decision 1 as the navigator: one call
scores every branch, a second scores the entries inside the best branches. There are no embeddings and no vector
store; every recalled entry carries its path as its source. The conversation summary is saved after every reply
(`save_memory`), so an abrupt hang-up loses nothing; flagged conversations are not used as facts.

## Telemetry: the ops hub

`OpsEventHub` (`app/ticket_service.py`) is an in-process pub/sub with bounded subscriber queues (a slow subscriber is
dropped, never waited for). Events:

| Event | Published by |
|---|---|
| `call.started`, `call.ended`, `call.turn`, `call.tool`, `call.note`, `call.identified` | `CallSession.telemetry` (text scrubbed and bounded by `telemetry_text`) |
| `decision.evaluated` | every Decision 1 verdict |
| `ticket.created`, `ticket.updated`, `ticket.escalated`, `tickets.cleared` | `TicketSystem` |
| `message.new` | guest thread messages (both directions) |
| `schedule.updated`, `schedule.bumped`, `schedule.cancelled` | `StaffScheduler` |
| `ops.action_executed` | simulated flat actions |
| `worker.action` | the case worker (model used, model time, action) |
| `security.flag` | misuse flags |
| `replay.state`, `replay.clock` | the day replay |
| `analytics.batch` | the ClickHouse sink's batch report |

Consumers: `/ws/ops` (support dashboard and `/tech`, staff only, starts with a snapshot of tickets and running calls),
`/ws/guest` (filtered on the server: only this booking's `message.new` and its own cases, rewritten to the guest-safe
view by `guest_case`), and `ClickHouseEventSink`, which writes batches to `mia_events` off the event loop and never
stores conversation text.

## Data model

SQLite (`app/database.py`, WAL mode):

| Table | Holds |
|---|---|
| `bookings` | flat booking rows built from the pack (`arbio_data.seed_bookings`) or the built-in samples |
| `tickets` | cases: booking, category, resolution path, priority, status, team, agent, credit, handoff summary |
| `ticket_events` | the timeline of each case, including tasks |
| `guest_messages` | the written thread per booking (`in` / `out`) |
| `mia_conversations` | one row per call: summary and transcript, for memory |
| `decision_logs` | every Decision 1 verdict with its answers and latency |
| `staff_resources`, `staff_bookings` | the shared staff schedule |

ClickHouse (optional, `app/analytics.py`): `pack_*` tables (every file of the pack, nested fields flattened, lists of
objects as child tables), `pack_documents`, and the append-only `mia_events`. Door codes are always masked; guest
names, emails and phones are pseudonymised unless `CLICKHOUSE_LOAD_PII=1`. If the pack's codes cannot be registered
for masking, nothing is loaded.

## Security design

All rules are in `app/security.py`; `app/main.py` enforces them.

- **Default deny.** `SecurityMiddleware` asks `security.may_access(path, staff, guest)` for every HTTP request. Public
  paths are listed in `PUBLIC_PATHS`; a guest reaches only `/api/guest`, `/api/guest/<own>` and `/api/messages/<own>`;
  everything else needs staff. A new endpoint is staff-only until it is opened there. Staff routes also declare
  `Depends(require_staff)`, and websockets check before they accept. `tests/test_route_auth.py` enumerates the route
  table and checks every route as anonymous, as a guest of another booking and as staff.
- **Staff**: one secret (`ARBIO_STAFF_TOKEN`), compared in constant time; `/login` creates a random server-side
  session in an HttpOnly, `SameSite=Strict` cookie (12 h). 5 wrong secrets lock a client for a minute.
- **Guests**: `g1.<booking>.<expiry>.<HMAC-SHA256>` links signed with `ARBIO_LINK_SECRET`. The page link carries the
  token in the URL fragment (never in a server log or `Referer`) and swaps it for an HttpOnly cookie; scripts and
  websockets may send it as `X-Guest-Token` or `?t=` (masked in access logs). The server takes the booking from the
  token, so another booking id gets 403.
- **Cross-site**: every state-changing request and every websocket must come from the same origin; a CSP without
  inline script (page code is in `static/*.js`),
  `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`, COOP, a Permissions-Policy; API responses are
  `no-store`; no CORS; `/docs` and `/openapi.json` are off; access logs mask `token=` and `t=`.
- **Tenant isolation for an agent with tools.** One booking per call: once a call belongs to a booking, no other can
  be looked up (except a caller whose matched stay is over switching to their own current stay, same name and
  contacts). Unknown callers must give the full name plus the reservation id, the last 9 digits of the phone or the
  email; 3 wrong attempts end verification. Two redaction layers remove other guests' names, contacts and booking ids:
  `arbio_data.redact_other_guests` as data is read, `security.scrub` on every tool result. `check_wider_problem`
  returns counts, never what neighbours wrote.
- **Door codes** never leave the server: they are registered at load (`register_codes`) and replaced by
  `[code withheld]` in endpoints, tool results, model contexts, memory, logs and ClickHouse. Access instructions are
  "sent", never spoken.
- **Prompt injection.** Supervisor notes carry a random nonce per conversation (`note_prefix`); text from a guest or
  the web cannot pose as one (`neutralise_markers`). Web and MCP results are marked untrusted.
- **Limits**: 16 Live sessions, 3 per booking and 8 per IP for guest links; standby 180 s, idle 300 s, 30 min max;
  64 KB bodies, 2000-character messages, 8 KB websocket frames, 64 KB audio chunks at ≤ 60/s; 240 REST requests per
  minute per IP without staff credentials; 6 guest messages per minute and 60 per hour per booking.
- **Errors** reach a browser or a model only as a generic message with a reference; details (secrets scrubbed) are in
  the server log.

## MCP

`app/mcp_client.py` keeps one session per server and reopens it after a drop.

| Connection | Transport | Allow-listed tool | Fallback |
|---|---|---|---|
| `tavily` | Streamable HTTP, key in the `Authorization` header | `tavily_search` | Tavily's REST API |
| `clickhouse` | stdio subprocess (`mcp-clickhouse` via `uv`), read-only | `run_query` | direct `clickhouse-connect` query |
| `clickhouse_agent` | stdio subprocess as user `mia_agent` | `run_query` | none: the tool stays off |

Servers run only when configured. Every connect and call has a timeout; a failing server is not retried for 30 s. The
model never names an MCP tool or writes SQL: it calls Mia's own tools, which run fixed code. Results are data, capped
at 2 MB, marked untrusted and scrubbed. `mia_agent` is recreated at each start with a random password and may only
`SELECT` from the view `agent_case_stats` (problem types with at least 5 different bookings); the app verifies the
grants at startup and keeps the tool off if raw data is readable.

## Failure handling

| Failure | Behaviour |
|---|---|
| Live connection drops | session resumption with the last `session_resumption_update` handle (`open_live`, up to 3 attempts); an unanswered turn or tool results that never reached the model are re-sent |
| Live model silent | reply watchdog: nudge at 25 s, fallback line + call-back task at 50 s |
| Decision 1 slow | typed turns go on after 2 s; dispatches wait at most 8 s for the turn's priority (`SCHEDULE_PRIORITY_WAIT_S`) |
| Decision 1 with audio fails | the text-only question set is asked instead |
| Case worker model slow / fails | retried, then on the quick model |
| Tavily MCP down | REST API, whole MCP attempt capped at 12 s |
| ClickHouse down | live operation unaffected (SQLite is the system of record) |
| Event loop blocked > 2 s | `start_loop_watchdog` logs the blocking stack |
| Slow websocket subscriber | dropped by the hub instead of blocking publishers |
| Missing data pack | the app runs on built-in sample bookings and says so at startup; pack tools raise `DataPackMissing` |
| Missing `GEMINI_API_KEY` | the server stops with one line saying what to set |

## Testing

- `tests/` runs offline: `tests/conftest.py` sets a dummy Gemini key, turns MCP and ClickHouse off and gives the run its
  own SQLite file. Model behaviour is replaced by fakes (`FakeEngine`, `FakeSession`, `FakeWS` in
  `tests/test_live_guards.py`), so the guards, the policy, the scheduler and the security rules are tested as code.
- Tests marked `pack` need Arbio's data pack and are skipped without it; `tests/fixtures/pack` is a synthetic pack in
  the same schema on which the adapter and the analytics loader are tested everywhere.
- `swarm/` tests the running system with the real models: `gemini-4-neon` plays guests built on real bookings, many at
  once, and `swarm/checks.py` checks invariants (door codes, other guests' data, claims without tools, strikes,
  danger handling, double bookings, bumps) plus an optional Neon judge. See [swarm/README.md](../swarm/README.md).

## Design decisions and trade-offs

- **A decision model for judgement, code for decisions.** Decision 1 answers narrow, calibrated questions; thresholds,
  strikes, priorities and handoffs are code. The behaviour is testable and explainable (every handoff carries its
  trigger with the probability), at the price of a second model call per turn (run in parallel with the Live model).
- **Speech-to-speech instead of STT → LLM → TTS.** Lower latency and natural turn-taking; the cost is less control over
  the reply, which is why the output gate, the one-reply rule and the honesty check exist.
- **Hand the case to a team, not the guest to a person.** Live handoff only for danger, an explicit request or
  persisting anger; everything else becomes a team task with a due time while Mia stays with the guest.
- **SQLite, one process.** Simple to run and enough for a demo with tens of concurrent calls; the scheduler's lock is
  in-process, so horizontal scaling would need the lock in the database (the `BEGIN IMMEDIATE` transaction already
  makes the write itself safe).
- **No vector store.** The memory per guest is small and structured; a tree searched by the decision model gives a
  source path for every fact and needs no index to keep in sync.
- **Simulated world.** Lock actions, dispatches, refunds, SMS/email and the phone transfer are simulated; the replay
  clock is fixed to the pack's day (28 November 2026, 10:00).

## Operating notes

```bash
TOKEN=$(grep ^ARBIO_STAFF_TOKEN= .env | cut -d= -f2-)          # or: cat .staff_token
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/tickets
# mint a guest link (staff only): {"booking_code", "token", "url", "path", "expires_at"}
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"booking_code": "<booking>"}' http://127.0.0.1:8000/api/guest-link
# or offline, with the server's ARBIO_LINK_SECRET
python -m app.security guest-link <booking> --token
# load the data pack into ClickHouse once, without the server
python -m app.analytics
```

- Staff phone-line call (any booking, or none for an unknown number):
  `ws://127.0.0.1:8000/ws/call?token=$TOKEN&booking=<booking>&mode=text&standby=1`, then send
  `{"type": "start", "mode": "text", "opening": "..."}`. Staff calls receive every internal event; guest calls
  (`?t=<guest token>`) receive none.
- Swarm: `SWARM_STAFF_TOKEN=$TOKEN SWARM_GUEST_TOKEN_CMD='python -m app.security guest-link {booking} --token'`.

| Symptom | Cause and fix |
|---|---|
| `GEMINI_API_KEY is not set` at start | set it in `.env` |
| `[setup] Arbio's data pack was not found` | copy the pack to `data/` or set `ARBIO_DATA_DIR`; delete `arbio_support.db*` after changing the pack (this deletes all cases) |
| A guest link stopped working | older than `ARBIO_GUEST_LINK_TTL_H` (72 h), or `ARBIO_LINK_SECRET` is empty or changed |
| "Too many attempts" at login | 5 wrong secrets lock the client for a minute |
| `[clickhouse] setup failed` | start ClickHouse or leave `CLICKHOUSE_HOST` empty |
| `clickhouse_agent off` | the ClickHouse user may not create users (Docker: `CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1`) |

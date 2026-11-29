# Mia · Arbio guest support, from problem to fixed

Mia is a voice-first support agent for guests in Arbio's furnished apartments (Berlin and Vienna). A guest talks or
types on their reservation page ("the heating is off and we have a toddler", "can we stay until Sunday?"), and Mia
looks things up in Arbio's data, fixes what she can, books stay changes and staff visits on a shared schedule, and
hands every remaining piece of work to the right team with a due time. Gemini 3.8 Live does the talking, Gemini
Decision 1 rates every guest turn, and the rules that matter (handoffs, strikes, priorities, bookings, privacy) are
plain, tested code.

Built for the Arbio track of BIG BERLIN HACK 2026. Partner technology: **Gemini** (Live, Decision 1, 4 Hydrogen,
4 Neon), **Tavily** (web search over its MCP server), **ClickHouse** (analytics and an anonymous case-pattern tool over
MCP).

**Contents:** [Demo](#the-60-second-demo) · [Architecture](#architecture) · [Hard problems](#hard-problems-and-how-they-are-handled) ·
[Run it](#run-it) · [Security](#security-model) · [Testing](#testing) · [Monday readiness](#monday-readiness) ·
[Limitations](#known-limitations) · [Repository](#repository) · deeper: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## The 60-second demo

Three guests talk to Mia at the same moment (the full script is in [docs/DEMO.md](docs/DEMO.md); it uses Arbio's data
pack, see [Run it](#run-it)):

1. Henrik has had no hot water since the morning. Mia reads his flat's data, offers the one weekend heating and
   plumbing technician at the next free slot and books it **only after he says yes**.
2. Sarah stands outside her door and the keypad blinks red. Mia usually opens the door remotely, or resets the code
   and sends it to her phone; a door code is never spoken or shown in a chat.
3. Forty seconds later Anna calls: the boiler shows F.28 again, the flat is at 15 degrees, her son is two. Same
   technician and the same case priority, but a booking with children scores `VULNERABLE_POINTS` (50) more, which is
   exactly the margin a bump needs. The priority is a formula in code (`app/scheduler.py`, `priority()`), not the
   model's opinion: Anna gets the slot, Henrik is moved to the next one and is told live, in the middle of his call.
4. On the support dashboard (`/`) staff see the three cases with their tasks and due times, the live calls with the
   emotion meter, and the priority decision with both scores. They can re-prioritise, reassign, add a note or take a
   live call over.
5. The technical view (`/tech`) shows the same minute as a live graph: each guest turn, Decision 1's verdict and
   latency, the tool calls, the case worker's model choice and the event batches mirrored to ClickHouse.
6. After the calls the case worker owns the cases: it answers written messages, chases overdue tasks and keeps each
   guest informed.

## Architecture

```mermaid
flowchart LR
    G["Guest<br/>voice · chat · messages<br/>static/guest.html"]
    subgraph Call["One conversation · app/live_agent.py + app/call/"]
        L["Gemini 3.8 Live<br/>speech in, speech out"]
        D1["Gemini Decision 1<br/>emotion · conduct · language<br/>category · priority · danger"]
        P["Deterministic policy<br/>app/decision_engine.py"]
        GU["Guards<br/>confirmed yes · honesty check<br/>output gate · one reply per turn"]
    end
    TO["Tools<br/>flat data · memory · stay changes<br/>web search · flat actions"]
    S["Staff scheduler<br/>priorities and bumps<br/>app/scheduler.py"]
    C[("Cases · tasks · messages<br/>SQLite")]
    CW["Case worker<br/>Gemini 4 Hydrogen / Neon<br/>app/case_worker.py"]
    HU["People<br/>teams · duty desk"]
    H(("Ops event hub"))
    DB["Support dashboard /"]
    TE["Technical graph /tech"]
    CH[("ClickHouse<br/>mia_events, pack_*")]
    MCP["MCP: Tavily · ClickHouse<br/>allow-listed, untrusted results"]

    G <-->|"/ws/call"| L
    L -->|"each guest turn"| D1 --> P --> GU --> L
    L -->|"tool calls"| TO
    TO --> S --> C
    TO --> C
    TO --> MCP
    G -->|"written messages"| CW
    C --> CW
    CW --> TO
    CW --> HU
    P -->|"danger, request, persisting anger"| HU
    C --> H
    L -->|"call.* telemetry"| H
    S -->|"schedule.*"| H
    H --> DB
    H --> TE
    H -->|"batched, off the loop"| CH
    H -->|"own cases only, /ws/guest"| G
```

The full event flow, the event names, the data model and the policy tables are in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Hard problems and how they are handled

| Problem | How | Where |
|---|---|---|
| One guest turn, one spoken reply, with a streaming speech-to-speech model | Gemini Live interrupts its answer on any client content, so guidance is never sent while Mia speaks: Decision 1's notes are merged and ride on the next message or tool response; a note may replace a reply only before any of it reached the guest | `CallSession.note`, `take_notes`, `flush_continuation`, `pump_gemini`; `tests/test_voice_turns.py` |
| Honesty: claims bound to tool results | After each reply Decision 1 reads the reply with the successful tool calls; "I booked / sent / refunded" without the tool makes Mia correct herself, a promised time without a task creates one, claim sentences are held until a tool backs them | `check_reply`, `honesty_context`, `CLAIM_TOOLS` in `app/call/honesty.py`; the claim hold (`claim_unbacked`, `settle_claim`) in `app/live_agent.py` |
| Booking only on a confirmed yes | Bookings, credits and cancellations run only when a guest turn after the offer is a clear yes (Decision 1); a yes that the turn did not act on is acted on | `guest_confirmed`, `check_unbooked_yes`; `tests/test_live_guards.py` |
| Atomic staff scheduling with priority bumps under concurrency | One asyncio lock plus one `BEGIN IMMEDIATE` transaction per offer/book; a stale offer is re-checked; priority is a formula over facts; bumps need a margin, a real gain and a free later slot | `app/scheduler.py` (`priority`, `StaffScheduler.offer/book`); `tests/test_scheduler.py` |
| Tenant isolation for an LLM agent with tools | Default-deny routes; signed guest links bound to one booking; one booking per call; caller verification; two redaction layers on everything the model reads; door codes never leave the server | `app/security.py`, `app/main.py`, `arbio_data.redact_other_guests`; `tests/test_route_auth.py`, `test_security.py`, `test_privacy.py` |
| Misuse handled by a decision model with deterministic strikes | Decision 1 labels conduct; code counts strikes (warn → end; trolling declined → redirected → ended); danger is never ended | `conduct_summary`, `conduct_action` in `app/decision_engine.py` |
| Language stickiness | An explicit request locks the language; otherwise a switch needs two confident turns in a row; written replies are filtered sentence by sentence | `consider_language`, `language_switch`, `keep_sentence` |
| Session resumption on bad networks | Live session resumption handles; an unanswered turn or tool results lost in a drop are re-sent; a reply watchdog nudges at 25 s and falls back at 50 s | `open_live`, `run`, `watch_gate_and_replies` |
| Echo-cancelled full-duplex voice in the browser | Mia's audio goes through a local WebRTC loopback so the browser's echo canceller subtracts it from the microphone; the guest can interrupt her on loudspeakers; half-duplex fallback | `static/aec.js`; server-side echo filter `is_echo` |
| Vectorless memory | A tree per guest (stays, messages, calls, cases, flat → city notes, team knowledge, `HOW_WE_WORK.md`), searched in two steps with Decision 1 as navigator; every fact has a source path | `app/memory_index.py` |
| MCP with an allow-list and untrusted results | Only `tavily_search` and `run_query` may be called; the model never names an MCP tool or writes SQL; results are capped, marked untrusted and scrubbed; Mia's ClickHouse user can read one anonymous view | `app/mcp_client.py`, `app/agent_insights.py`; `tests/test_mcp.py`, `test_agent_insights.py` |
| Swarm testing with LLM-played guests and an LLM judge | `gemini-4-neon` plays guests built on real bookings, many at once (contention groups start together); invariant checks plus an optional Neon judge | `swarm/`, [swarm/README.md](swarm/README.md) |

These mechanisms reduce, not eliminate, model errors: the last swarm run still found claims the honesty check let
through and wrong facts (numbers under [Testing](#testing)).

## Run it

Needs Python 3.10+ and a Gemini API key with access to the models below.

```bash
git clone https://github.com/realcgslav/last_call_winners_arbio.git && cd last_call_winners_arbio
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
cp .env.example .env            # then set GEMINI_API_KEY (and, ideally, ARBIO_STAFF_TOKEN / ARBIO_LINK_SECRET)
uvicorn app.main:app --port 8000
```

Open http://localhost:8000/login and log in with `ARBIO_STAFF_TOKEN` (if it is empty, a random secret for this run is
written to `.staff_token`). The microphone works on `localhost` or over HTTPS; typing always works.

**Data pack.** Arbio's hackathon data pack is not in the repository: it is Arbio's material, and it holds guest
contacts and door codes. Copy it to `data/` (or point `ARBIO_DATA_DIR` at it). Without it the app starts on a few
built-in sample bookings and says so in the log; day replay, stay changes and the staff schedule need a pack. To try
every feature without Arbio's pack, start with `ARBIO_DATA_DIR=tests/fixtures/pack`: a tiny synthetic pack (three
invented bookings in one Berlin building, one cleaner, one technician, one situation). The scripted demo above needs
Arbio's pack.

| Variable | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | (required) | Gemini; the server refuses to start without it |
| `ARBIO_STAFF_TOKEN` | random per start, in `.staff_token` | staff secret for `/login` and `Authorization: Bearer` |
| `ARBIO_LINK_SECRET` | random per start | signs guest links (set it, or links die on restart) |
| `ARBIO_DATA_DIR` | `./data` | Arbio's data pack |
| `ARBIO_LIVE_MODEL`, `ARBIO_DECISION_MODEL` | `gemini-3.8-live`, `gemini-decision-1` | voice/chat model, per-turn decision model |
| `ARBIO_MODEL_QUICK`, `ARBIO_MODEL_SERIOUS` | `gemini-4-hydrogen`, `gemini-4-neon` | case worker models |
| `ARBIO_AI_CREDIT_LIMIT_EUR` | `75` | Mia's goodwill cap per booking |
| `TAVILY_API_KEY` | off | web search (MCP first, REST fallback) |
| `CLICKHOUSE_HOST` (+ `_PORT`, `_USER`, `_PASSWORD`, `_DATABASE`, `_SECURE`, `_ALLOW_PLAINTEXT`; a remote host needs `_SECURE=1`) | off | analytics and case patterns |

Every other setting (session limits, timeouts, MCP timeouts, PII in ClickHouse, demo knobs) is listed with its
default in [.env.example](.env.example).

Optional ClickHouse for analytics (`/analytics`) and Mia's `check_case_patterns` tool. The app creates the database
and loads the pack at start; the ClickHouse MCP server (`mcp-clickhouse`) is started through `uv` (installed from
`requirements.txt`) and downloads its own environment on first use, which can take a minute.

```bash
docker run -d --name arbio-clickhouse -p 127.0.0.1:8123:8123 -e CLICKHOUSE_PASSWORD=arbio \
  -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 clickhouse/clickhouse-server
# .env: CLICKHOUSE_HOST=localhost CLICKHOUSE_PORT=8123 CLICKHOUSE_PASSWORD=arbio
```

| Page | Who | What |
|---|---|---|
| `/guest` | guest (own link), staff | reservation page: talk, chat, messages, "My requests" |
| `/` | staff | support dashboard: cases, tasks, live calls, schedule, priority decisions, day replay |
| `/tech` | staff | live technical graph of the event stream |
| `/analytics` | staff | ClickHouse analytics |

## Security model

- **Default deny**: every HTTP path goes through `security.may_access`; a new endpoint is staff-only until it is opened
  there. `tests/test_route_auth.py` walks the whole route table as anonymous, as a guest of another booking and as
  staff.
- **Staff**: one shared secret, constant-time compare, server-side sessions in HttpOnly `SameSite=Strict` cookies,
  lockout after 5 wrong secrets. **Guests**: HMAC-signed, expiring links bound to one booking. The page link keeps the
  token in the URL fragment and swaps it for an HttpOnly cookie; scripts and websockets may pass it as `?t=`, which
  the access log masks.
- **Same origin** for every write and websocket; a CSP that runs no inline script, and the usual headers; no CORS; no OpenAPI pages; tokens masked
  in access logs.
- **Mia cannot repeat what she never sees**: other guests' names, contacts and booking ids are removed from every tool
  result (a first name on its own or a description of a person is not caught, see Limitations); door codes are
  replaced by `[code withheld]` in API responses, model contexts, memory, logs and ClickHouse, and are only ever
  "sent".
- **Prompt injection**: supervisor notes carry a per-call nonce that guest or web text cannot fake; web and MCP results
  are marked untrusted.
- **Limits in code**: concurrent Live sessions, per-booking and per-IP sessions, body/message/frame sizes, REST and
  message rates, tool budgets, the goodwill cap, flat actions only for in-house guests.
- **Supply chain**: dependencies pinned in `requirements.txt`; CI runs `pip-audit` (clean at the time of writing). No
  secrets in the repository (`.env` is git-ignored; `.env.example` has empty values, checked by a test). Aikido's scan
  is run by the organisers on the repository; we did not run Aikido ourselves.

Details: [docs/ARCHITECTURE.md#security-design](docs/ARCHITECTURE.md#security-design).

## Testing

```bash
python -m pytest -q          # offline: no model, MCP server, ClickHouse or network is ever reached
ruff check .
```

- **300 tests** with Arbio's data pack installed. On a fresh clone (no pack) 220 run and 78 are skipped with the
  reason; the other two are the analytics loader tests, which run once more on the real pack when it is there.
- Models are replaced by scripted fakes, so the guards, the policy, the scheduler under concurrency and the security
  rules are tested as code. Tests marked `pack` need Arbio's data pack and are skipped without it (CI has no pack);
  `tests/fixtures/pack` is a synthetic pack in the same schema (invented names and codes) on which the data adapter
  and the analytics loader are tested everywhere.
- CI (`.github/workflows/ci.yml`): ruff, pytest, pip-audit on every push.
- **Swarm** (`swarm/`, needs a running server and a key; text mode, so the numbers below are not voice latency): the
  last full run before submission (`final1`: 54
  scenarios including 4 contention groups, 60 conversations, 10 at once, Neon judge on) completed 59 of 60 conversations
  (1 got no reply); Mia's first text came after 1.9 s (p50) and 7.9 s (p90); no reply contained a door code or another
  guest's data; 4 of 4 contention groups ran without a double booking or a wrong bump. It also reported 1 high finding
  (a request the guest asked to close stayed open) and 63 medium ones, most from the judge (17 claims without a tool,
  13 wrong facts). Run folders are not committed: to detect leaks the harness downloads every booking with its door
  code over the staff API, so a run folder contains them. See [swarm/README.md](swarm/README.md) for the
  checks and how to read a report.

## Monday readiness

What Arbio would plug in to run this for real:

| Today (simulated) | To connect | Where |
|---|---|---|
| Data pack JSON files | the PMS / channel manager (reservations, units, guests) and the cleaning & repair planner | `app/arbio_data.py` is the only reader; it maps to flat booking rows |
| Lock actions, dispatches, refunds, SMS / email | the smart-lock vendor APIs, the partner apps, payments, messaging | `TicketSystem.execute_flat_action`, `run_flat_action` |
| Browser call | telephony (SIP / a voice gateway streaming 16 kHz PCM to `/ws/call`) and real caller ID | `app/main.py` `/ws/call`; caller verification already handles unknown numbers |
| Handoff to "a colleague" | the real queue / phone transfer | `CallSession.handoff` |
| Tavily, ClickHouse | production MCP endpoints and credentials | `TAVILY_MCP_URL`, `CLICKHOUSE_*`, `CLICKHOUSE_MCP_COMMAND` |
| Simulated clock (28 Nov 2026) | wall-clock time | `app/sim_clock.py` |

Also missing for production, and not built: individual staff accounts (SSO, roles, a per-person audit trail; today
there is one shared staff secret and sessions live in memory), retention and deletion rules for conversations
(GDPR), and a cost model (each guest turn costs at least one Live turn, one Decision 1 evaluation and one honesty check;
`recall` adds two Decision 1 calls). What carries over unchanged: the policy, the guards, the scheduler logic, the
case and task model, the telemetry and the test harnesses.

## Known limitations

- **Single process.** One asyncio loop, SQLite, the scheduler's lock in memory: fine for a pilot with tens of
  simultaneous calls; a multi-instance deployment needs the lock and the event hub moved out of process.
- **Simulated world**, as listed above; the clock is fixed to the pack's day.
- **Latency** depends on the Live model; Decision 1 runs in parallel, but typed turns wait for it up to 2 s.
- **Redaction** of other guests works on names, contacts and ids; it does not catch a first name alone or a
  description of a person.
- **The LLM can still be wrong.** The honesty check and the swarm judge catch many unbacked claims and wrong facts, not
  all; the last swarm run still had medium findings (see Testing).
- **`CallSession` is still the largest unit** (about 1,500 lines in `app/live_agent.py` after moving the prompt, tools,
  language, conduct, confirmation and honesty parts to `app/call/`). The session pump, the output gate and the claim
  hold stay together on purpose: they share timing state that voice calls depend on.
- Gemini Live quirks found while building: client content sent before the model answers can freeze a session, and on
  loudspeakers the model hears itself without echo cancellation (hence `static/aec.js`).

## Repository

| Path | Purpose |
|---|---|
| `app/main.py` | FastAPI app: pages, REST, websockets, security middleware |
| `app/live_agent.py` | `CallSession`, one conversation: Live session pump, reconnects, output gate, claim hold, Decision 1 handling, handoff, watchdog, memory |
| `app/call/` | the parts `CallSession` combines: prompt and tool declarations, text filters, language, conduct, confirmation, honesty check, tool execution |
| `app/decision_engine.py` | Decision 1 questions and the deterministic policy |
| `app/case_worker.py` | back office: messages, partners, overdue tasks |
| `app/scheduler.py` | shared staff schedule, priorities, bumps |
| `app/ticket_service.py`, `app/database.py` | cases, tasks, messages, verification, event hub; SQLite schema |
| `app/security.py` | sessions, guest links, access rules, limits, redaction |
| `app/memory_index.py` | vectorless memory tree and `recall` |
| `app/arbio_data.py` | data-pack adapter, stay changes, redaction of other guests |
| `app/mcp_client.py`, `app/web_search.py`, `app/agent_insights.py`, `app/analytics.py` | MCP, Tavily, case patterns, ClickHouse |
| `app/replay.py`, `app/sim_clock.py`, `app/playbooks.py`, `app/taxonomy.py`, `app/lang.py` | day replay, clock, resolution paths, categories, language detection |
| `static/` | guest page, dashboard, `/tech`, analytics, login, `aec.js` |
| `tests/`, `swarm/` | offline tests; simulated-guest harness |
| `HOW_WE_WORK.md`, `SITUATIONS.md` | Arbio's brief: processes and example situations |
| `NOTICE` | third-party material (Arbio's brand fonts) |

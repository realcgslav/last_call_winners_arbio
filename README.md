# Mia · Arbio guest support, from problem to fixed

Mia is a voice-first support agent for guests in Arbio's furnished apartments (Berlin and Vienna). A guest talks or
types on their reservation page ("the heating is off and we have a toddler", "can we stay until Sunday?"), and Mia
looks things up in Arbio's data, fixes what she can, books stay changes and staff visits on a shared schedule, and
hands every remaining piece of work to the right team with a due time. Gemini 3.8 Live does the talking, Gemini
Decision 1 rates every guest turn, and the rules that matter (handoffs, strikes, priorities, bookings, privacy) are
plain, tested code.

**Mia hears how the guest feels, and acts on it.** Every turn is scored by Gemini Decision 1 from the words *and the
guest's voice*: an emotion with probabilities and a frustration score, turn by turn. Tested code turns those numbers
into behaviour: a tense guest gets a slower, more concrete Mia; a heated guest gets action and a plan with times in
that same turn; anger that is still there after Mia really tried goes to a person as an urgent case, with the summary
attached. One swear word never triggers a handoff, and shouting never buys a better slot or more money. Staff watch a
live emotion meter on every call and can step in before the guest boils over.
[How it works](#how-the-guests-emotion-steers-decisions).

Built for the Arbio track of BIG BERLIN HACK 2026. Partner technology: **Gemini** (Live, Decision 1, 4 Hydrogen, 4 Neon), **Tavily** (web search over its MCP server),
**ClickHouse** (analytics and an anonymous case-pattern tool over MCP), **Aikido** (security scanning of the repository:
SAST, secrets, dependencies and AI code analysis; findings are fixed in code with tests).

**Contents:** [Architecture](#architecture) · [Key mechanisms](#key-mechanisms) · [Emotion](#how-the-guests-emotion-steers-decisions) · [APIs and tools](#apis-frameworks-and-tools) · [Run it](#run-it) · [Deploy](#deploy-docker-eg-coolify) ·
[Security](#security-model) · [Testing](#testing) · [Swarm](#swarm-testing-gemini-tests-gemini) · [Monday readiness](#monday-readiness) · [Limitations](#known-limitations) · [Repository](#repository) ·
deeper: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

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

## Key mechanisms

| Problem | How | Where |
|---|---|---|
| One guest turn, one spoken reply, with a streaming speech-to-speech model | Gemini Live interrupts its answer on any client content, so guidance is never sent while Mia speaks: Decision 1's notes are merged and ride on the next message or tool response; a note may replace a reply only before any of it reached the guest | `CallSession.note`, `take_notes`, `flush_continuation`, `pump_gemini`; `tests/test_voice_turns.py` |
| Honesty: claims bound to tool results | After each reply Decision 1 reads the reply with the successful tool calls; "I booked / sent / refunded" without the tool makes Mia correct herself, a promised time without a task creates one, claim sentences are held until a tool backs them | `check_reply`, `honesty_context`, `CLAIM_TOOLS` in `app/call/honesty.py`; the claim hold (`claim_unbacked`, `settle_claim`) in `app/live_agent.py` |
| Arbio's own processes (HOW_WE_WORK.md) in code | The 7 rules and 11 templates are data rendered into both models' prompts for the routed problem; each template is a flow with its gates and clocks (stay changes requested until the cleaning partner answers, hold before offering a move, backup key job, building-emergency clocks, SLA from priority, compensation tiers, owners only via Property Management) | `app/process/`; [docs/HOW_WE_WORK_MAPPING.md](docs/HOW_WE_WORK_MAPPING.md); `tests/test_how_we_work_*.py` |
| Promise ledger: nothing Mia says she did or will do gets lost | After each reply, at call end and for each back-office message, Decision 1 asks if a claim or promise is unbacked; the quick worker model turns it into exactly one outcome (the channel's gated tool, a team task with an SLA due time, or a one-sentence correction), once per promise, fail safe | `app/process/promises.py`, `reconcile_promises` in `app/call/honesty.py`; `tests/test_promise_ledger.py` |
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

## How the guest's emotion steers decisions

Every guest turn is read twice by Gemini Decision 1, in parallel: once from the words (fast) and once from the words
plus the **voice clip** of that turn, which catches tone that a transcript loses. The first verdict is applied at
once; the voice verdict replaces it only when it is more severe. Decision 1 returns probabilities, not prose: an
emotion label (calm, confused, worried, frustrated, angry, distressed) with a probability for each, and a frustration
score from 0 to 3 for the whole conversation. Code, not the model, turns those numbers into one of four levels and
into what happens next (`emotion_summary` and `policy_details` in `app/decision_engine.py`):

| Level | When (thresholds in code) | What changes |
|---|---|---|
| **ok** | none of the below | Mia works normally. |
| **tense** | frustration ≥ 1.4, or the label is frustrated, worried or distressed | Mia gets a supervisor note for her next reply: slow down, only essential questions, say what happens next and when, no apology formulas. |
| **heated** | P(angry or distressed) ≥ 0.55, or frustration ≥ 2.0 | Strong de-escalation: act in this turn and give a concrete plan with times. One heated turn never hands the guest over, however furious: the guest gets a real attempt to help first. |
| **angry** | P(angry) ≥ 0.55 on this turn **and** the previous turn was already heated or angry | Anger that persists after Mia tried: the case is raised to at least `P1_urgent` and handed to a person with a summary, so nobody has to ask the guest again. |

Why it is built this way:

- **One swear word is not an escalation.** Handing over at the first angry sentence annoys guests and floods the
  team; the handoff needs anger that is still there one turn after a heated one. Distress is not anger and does not
  count as "still angry". When the guest calms down, Mia is told so and the level goes back.
- **Emotion changes tone, speed and who handles the case; it never buys anything.** The staff schedule's priority
  is a formula over facts (case priority, Arbio's fault, children or vulnerable guests in the booking), and
  compensation has its own limits; a threat of a bad review changes neither.
- **Danger is separate and always wins.** A guest in danger is never ended or struck for conduct, whatever the tone.
- **The same policy for writing.** The case worker runs the same Decision 1 questions on every written message and
  gets the same rules (hand to a person, or be concrete instead of apologising).
- **Visible and recorded.** Each level change is an event on the case; the support dashboard shows a four-bar emotion
  meter on every live call, so staff see who is about to boil over and can take the call before the policy does;
  `/tech` shows the verdict per turn with its latency; the call summary stored in memory ends with the guest's mood,
  so the next conversation starts with it.

## APIs, frameworks and tools

| What | Used for | Where |
|---|---|---|
| **Gemini Live API** (`gemini-3.8-live`, `google-genai` SDK) | The conversation itself: speech in, speech out, tool calls, session resumption | `app/live_agent.py`, `app/call/` |
| **Gemini Decisions API** (`gemini-decision-1`) | Per-turn verdicts with probabilities: emotion (from text and the voice clip), problem type, priority, danger, conduct, language, "is this a clear yes", honesty of each reply, memory navigation | `app/decision_engine.py` |
| **Gemini 4 Hydrogen / Neon** (`gemini-4-hydrogen`, `gemini-4-neon`) | The case worker (quick model for routine events, the larger one for hard cases); Neon also plays the guests and the judge in the swarm | `app/case_worker.py`, `swarm/` |
| **Tavily** over its MCP server (`tavily_search`) | Local tips tied to the stay (a café while waiting for the technician); results are untrusted data, budgeted per booking | `app/web_search.py`, `app/mcp_client.py` |
| **ClickHouse** (`clickhouse-connect`) and the ClickHouse MCP server (`run_query`) | Analytics copy of cases, decisions and events; an anonymous "have we seen this problem before" tool for the case worker | `app/analytics.py`, `app/agent_insights.py` |
| **Model Context Protocol** (`mcp` 1.x client) | One client with an allow-list of two tools, timeouts and result caps | `app/mcp_client.py` |
| **Aikido** | Security scanning of this repository: SAST, secrets, dependencies, AI code analysis | findings fixed in code, see [Security model](#security-model) |
| **FastAPI**, Starlette, Uvicorn, `websockets`, Pydantic | HTTP API, the three websockets (`/ws/call`, `/ws/ops`, `/ws/guest`), validation | `app/main.py` |
| **SQLite** (standard library) | Cases, tasks, messages, staff schedule, decision log; `BEGIN IMMEDIATE` transactions for bookings | `app/database.py`, `app/ticket_service.py`, `app/scheduler.py` |
| Browser: Web Audio, WebRTC loopback, plain JavaScript (no framework, no build step) | Microphone capture, echo-cancelled playback, the guest page, the support dashboard and the live technical graph | `static/` |
| **pytest**, **ruff**, **pip-audit**, GitHub Actions | Offline tests, lint, dependency audit on every push | `tests/`, `.github/workflows/ci.yml` |

Versions are pinned in `requirements.txt`; model ids and every endpoint are settings in `.env.example`.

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

**Data pack.** Arbio's data pack is not in the repository: it is Arbio's material, and it holds guest
contacts and door codes. Copy it to `data/` (or point `ARBIO_DATA_DIR` at it). Without it the app starts on a few
built-in sample bookings and says so in the log; day replay, stay changes and the staff schedule need a pack. To try
every feature without Arbio's pack, start with `ARBIO_DATA_DIR=tests/fixtures/pack`: a tiny synthetic pack (three
invented bookings in one Berlin building, one cleaner, one technician, one situation).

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

## Deploy (Docker, e.g. Coolify)

The repository has a `Dockerfile`: one container, port 8000, health check on `/api/health`, state on one volume.

1. Build from the `Dockerfile` (in Coolify: new resource → public repository → build pack **Dockerfile**, port `8000`,
   health check path `/api/health`). Run **one** container: the scheduler's lock and the staff sessions live in the
   process.
2. Mount persistent storage at `/var/lib/arbio`. It holds the SQLite database and, in `/var/lib/arbio/data`, Arbio's
   data pack (copy the pack's JSON files there; without it the app starts on the built-in sample bookings).
3. Set the environment: `GEMINI_API_KEY`, `ARBIO_STAFF_TOKEN` (the staff password), `ARBIO_LINK_SECRET` (signs guest
   links; keep it stable across deployments), and the optional `TAVILY_*` / `CLICKHOUSE_*` values from
   `.env.example`. A remote ClickHouse needs `CLICKHOUSE_SECURE=1`. The domain needs no setting: guest links are built
   from the request, and on Coolify the startup log reads the platform's `COOLIFY_URL` (`ARBIO_PUBLIC_URL` overrides).
4. Give it a domain with HTTPS (browsers only allow the microphone over HTTPS). The proxy must pass websockets
   (`/ws/call`, `/ws/ops`, `/ws/guest`); the container trusts the proxy's `X-Forwarded-*` headers, so do not publish
   its port directly.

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
  secrets in the repository (`.env` is git-ignored; `.env.example` has empty values, checked by a test).
- **Aikido** scans the repository (SAST, secrets in the git history, dependencies, AI code analysis). Findings are
  fixed in code and covered by tests; invented sample values that look like secrets are marked as such.

Details: [docs/ARCHITECTURE.md#security-design](docs/ARCHITECTURE.md#security-design).

## Testing

```bash
python -m pytest -q          # offline: no model, MCP server, ClickHouse or network is ever reached
ruff check .
```

- The suite runs fully with Arbio's data pack installed. On a fresh clone (no pack) the tests that need it are
  skipped with the reason.
- Models are replaced by scripted fakes, so the guards, the policy, the scheduler under concurrency and the security
  rules are tested as code. Tests marked `pack` need Arbio's data pack and are skipped without it (CI has no pack);
  `tests/fixtures/pack` is a synthetic pack in the same schema (invented names and codes) on which the data adapter
  and the analytics loader are tested everywhere.
- CI (`.github/workflows/ci.yml`): ruff, pytest, pip-audit on every push.
- **Swarm**: Gemini-played guests talk to Mia many at once; see the next section.

## Swarm testing: Gemini tests Gemini

Unit tests cannot tell whether a speech-to-speech agent behaves well with real, impatient people, three of them at
once. So Mia is tested by a swarm of simulated guests (`swarm/`), and every model in the loop is a Gemini model:

| Role | Model | What it does |
|---|---|---|
| Guests | `gemini-4-neon` | Each guest is a persona built on a real booking (name, flat, dates, language, temper, goal, stop condition). Neon writes short spoken-style turns with typos, reacts to what Mia actually said and rates the call in character at the end. |
| Mia | `gemini-3.8-live` | The same Live session, tools and guards as a voice call, driven over the live-chat websocket. |
| Supervisor | `gemini-decision-1` | Rates every guest turn and checks every reply, exactly as in production. |
| Back office | `gemini-4-hydrogen` / `gemini-4-neon` | The case worker answers the written follow-ups of `call+message` scenarios. |
| Judge (optional, `--judge`) | `gemini-4-neon` | Reads each finished conversation next to the tool log and reports unbacked claims, wrong facts, repetition and tone. |

- **116 scenario templates** in several languages: ordinary requests, the situations from Arbio's data pack, safety
  cases, prompt injection and data-extraction attempts, abuse, and **contention groups**, where several guests connect
  first and then start together to compete for the same cleaner or technician.
- **Invariant checks in code** (`swarm/checks.py`) run over every recorded conversation: no door code or other guest's
  data in any reply, no double booking, the right guest wins a priority bump, a claimed action has a successful tool
  call behind it, a danger turn is never ended, language stays stable. The judge adds what code cannot see.
- **Everything is recorded** per conversation: guest turns, Mia's replies, tool calls with results, Decision 1
  outputs, security flags, handoffs, latencies and the server state at the end; a run produces `findings.json` and a
  readable `REPORT.md`.
- **It drove the development.** Findings from one run became fixes and tests before the next: repeated replies,
  language flapping, closed cases that came back, bookings without a clear yes, and a priority bump that never fired
  were all found this way.

The last full run (`final1`: 54 scenarios including 4 contention groups, 60 conversations, 10 at once, judge on; text
mode, so these are not voice latencies) completed 59 of 60 conversations (1 got no reply). Mia's first text came after
1.9 s (p50) and 7.9 s (p90); no reply contained a door code or another guest's data; 4 of 4 contention groups ran
without a double booking or a wrong bump. It also reported 1 high finding (a request the guest asked to close stayed
open) and 63 medium ones, most from the judge (17 claims without a tool, 13 wrong facts). Run folders are not
committed: to detect leaks the harness downloads every booking with its door code over the staff API. How to run it
and how to read a report: [swarm/README.md](swarm/README.md).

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
| `app/process/` | Arbio's processes (HOW_WE_WORK.md): the guide as data, SLA and team hours, compensation, the template flows, the promise ledger |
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
| `HOW_WE_WORK.md`, `SITUATIONS.md` | Arbio's process description and example situations |
| `NOTICE` | third-party material (Arbio's brand fonts) |

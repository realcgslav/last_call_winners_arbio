# Arbio · Mia: from guest problem to fixed

Mia is a voice-first support agent for guests in Arbio's furnished apartments in Berlin and Vienna. A guest says or writes what they need ("Can I stay until Sunday?", "the heating is off", "the code doesn't work"), with no forms and no categories to pick.

- **Mia** talks and chats with the guest, looks things up in Arbio's own data, fixes what she can, books stay changes, and gives every remaining piece of work to the right team with a due time.
- **Gemini Decision 1** rates every guest turn: emotion (words and tone of voice), issue category, priority, and whether a person must take over.
- **The case worker** is Mia's back office. It owns the case after the call: it answers messages, contacts partners, chases overdue tasks and keeps the guest informed.

> [!IMPORTANT]
> **The `data/` folder is not in this repository, for security reasons. The app does not start without it.**
> Get the folder from the project team and copy it into the repository root before the first run. See [Add the data folder](#2-add-the-data-folder).

**Contents:** [Getting started](#getting-started) · [Using the app](#using-the-app) · [How it works](#how-it-works) · [Security and privacy](#security-and-privacy) · [Analytics](#analytics-clickhouse-optional) · [MCP servers](#mcp-servers) · [Configuration](#configuration) · [Tests](#tests) · [Project structure](#project-structure) · [Troubleshooting](#troubleshooting) · [Limitations](#limitations)

## Getting started

**You need:**

- Python 3.10 or newer
- the `data/` folder (step 2)
- a Gemini API key with access to the [models below](#models)
- optional: a Tavily API key for web search
- optional: Docker or a ClickHouse server for analytics

Run all commands from the repository root. They are for Linux, macOS and WSL.

### 1. Clone and install

```bash
git clone https://github.com/realcgslav/last_call_winners_arbio.git
cd last_call_winners_arbio
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Add the data folder

`data/` holds the Arbio BBH 2026 data pack, with reservations, guest contacts, messages and door codes. It is listed in `.gitignore`, so a fresh clone does not contain it.

1. Ask a member of the project team for the `data` folder.
2. Copy the whole folder into the repository root, next to `app/`. Keep the name `data`:

   ```bash
   cp -r /path/to/data ./data
   ```

3. Check that it looks like this, with the files directly in `data/` and not in `data/data/`:

   ```text
   last_call_winners_arbio/
   ├── app/
   ├── data/                         <- copied by you
   │   ├── _meta.json                record counts, used by the tests
   │   ├── cleaning_and_repairs.json
   │   ├── conversations.json
   │   ├── emails.json
   │   ├── knowledge.json
   │   ├── people.json
   │   ├── properties.json
   │   ├── reservations.json
   │   ├── situations.json
   │   ├── smart_locks.json
   │   └── units.json
   ├── static/
   ├── HOW_WE_WORK.md                already in the repository
   └── SITUATIONS.md                 already in the repository
   ```

4. Check that no file is missing. This prints nothing when everything is there:

   ```bash
   for f in _meta cleaning_and_repairs conversations emails knowledge people properties reservations situations smart_locks units; do
     [ -f "data/$f.json" ] || echo "missing: data/$f.json"
   done
   ```

> [!WARNING]
> Keep the data private. Do not commit `data/` (never use `git add -f data`), and share it only through a private channel. The app copies data into `arbio_support.db` and, when it is configured, into ClickHouse, so treat both as confidential too.

### 3. Configure

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"    # a value for ARBIO_LINK_SECRET
```

Edit `.env`. **The values in `.env.example` are placeholders, so replace them:**

| Setting | What to do |
|---|---|
| `GEMINI_API_KEY` | Required. |
| `ARBIO_STAFF_PASSWORD` | Choose a password. Empty: a new one is printed at each start. |
| `ARBIO_LINK_SECRET` | Paste the generated value. Empty: guest links stop working at each restart. |
| `TAVILY_API_KEY` | Your key, or empty to run without web search. |
| `CLICKHOUSE_HOST` | **Set it to empty if you don't run ClickHouse.** The example points to `localhost`. |

### 4. Run

```bash
uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and log in with the staff password. Allow the microphone to talk to Mia, or type instead. Browsers allow the microphone only on `localhost` or over HTTPS.

## Using the app

| Page | Who | What it does |
|---|---|---|
| `/` | Staff | **Ops console**: simulated phone call, emotion meter, Decision 1 readout, day replay and live case board. "Clear all cases" resets the board. |
| `/guest` | Guest, staff | **Reservation page**: talk, chat or write messages, and see open requests. Staff can switch between guests and copy a guest's personal link. |
| `/analytics` | Staff | **Analytics**, when ClickHouse is configured. |
| `/login` | Staff | Login. |

**Try this:**

1. On the console, pick a caller and press **Call Arbio**. Watch the emotion meter, the routing and the case board while you talk.
2. Open `/guest`, choose a guest, and ask "Could we check out at 1pm?".
3. On the console, pick situations under **Day replay** and press **Start day**.

## How it works

```mermaid
flowchart LR
    Guest["Guest: voice, chat, messages"] --> Mia["Mia: Gemini Live"]
    Guest --> CW["Case worker"]
    Mia <--> D1["Decision 1 and policy"]
    CW <--> D1
    Mia --> Tools["Tools: flat data, memory, stay changes, web search"]
    CW --> Tools
    Tools --> Data[("data/")]
    Mia --> Cases[("Cases and tasks: SQLite")]
    CW --> Cases
    Cases --> Board["Ops console"]
    Cases -. live events .-> CH[("ClickHouse, optional")]
```

### Models

| Job | Model |
|---|---|
| Voice and live chat with the guest | `gemini-3.8-live` |
| Every guest turn; replay conditions; memory navigation | `gemini-decision-1` |
| Case worker, quick work (chasing tasks, calm routine messages, check-out and arrival events) | `gemini-4-hydrogen` |
| Case worker, serious work (planning, partner answers, alarms, emails, upset or high-priority guests) | `gemini-4-neon` |

### Three channels

- **Voice:** "Talk to Mia" on the guest page. The session connects when the page loads, so Mia answers in about 1 s.
- **Live chat:** write in the same box. It is the same agent with the same tools and checks.
- **Messages:** the thread on the guest page, answered by the case worker. It also writes there on its own when something changes.

### How Mia works

These rules were generalised from all 14 situations and `HOW_WE_WORK.md`, not tuned to single cases.

1. **Safety and vulnerable guests first.** Danger means 112 and a person. Children, illness, a lockout at night or a nearly empty phone raise the priority.
2. **Facts from tools, newest wins.** Systems disagree, so the flat's own data beats old notes. Mia says so when a guest was told something wrong.
3. **Find the scope: flat, building or outside.** `check_wider_problem` reads building notes, the ops mailbox, nearby repairs and the number of flats reporting the same. `web_search` finds outages.
4. **Fix live, give relief now, always name a time.** Every promise becomes a team task with a due time.
5. **Hand the case to a team, not the guest to a person.** Mia stays responsible for the guest.
6. **Stay changes end to end.** Extension, late check-out and early check-in depend on the neighbouring stays, the cleaning plan and the cleaning duration. The price is the nightly rate or the €30 extra. After booking, the cleaning partner or Central Ops gets the task.
7. **Fix first, compensate second.** Mia decides up to her cap (€75 by default). Above it, Guest Experience decides. A review threat doesn't change the amount.
8. **No door codes or payment details on the phone.** Access instructions go by SMS or email, or through the reservation page.

### When a person takes over the call

| Decision 1 sees | What happens |
|---|---|
| Calm | Mia continues. |
| Tense (e.g. worried, frustrated, or frustration ≥ 1.4) | Private note to Mia: slow down, be concrete, give the next step with a time. |
| **Heated** (P(angry or distressed) ≥ 0.55, or frustration ≥ 2.0) | Strong de-escalation note. Mia acts and offers a colleague. **No handoff.** |
| **Angry**: extreme (P(angry) ≥ 0.85 and frustration ≥ 2.6), or still upset on the next turn | **Immediate** handoff, at least P1, with a full summary. |
| The guest asks for a person, or there is acute danger | Immediate handoff. Danger is P0 and goes to the duty lead. |
| Complex case, refund or move | **No live handoff.** A team gets a task and Mia keeps the guest informed. |
| A lock action fails because the lock is offline | Immediate handoff. |

`transfer_to_human` is guarded in code: Mia can't hand over just because a problem is hard.

### Misuse

Decision 1 also flags manipulation, abuse and trolling. Swearing about a problem is not misuse, and a conversation about danger is never ended.

| Flag | First time | Repeated |
|---|---|---|
| Manipulation | Warning. On a live call, also no caller lookup, history, web search or case patterns | Conversation ends |
| Abuse | Warning | Conversation ends |
| Trolling or off-topic | Redirect | Conversation ends at the third time |

Every flag is shown to staff on the console.

### Memory

`app/memory_index.py` builds a tree per guest, with no embeddings and no vector store (the PageIndex idea). It covers stays, messages, colleagues' promises, calls with Mia, cases, flat and building notes, team knowledge, ops emails, who can help today, and `HOW_WE_WORK.md`.

`recall(question)` searches it in two steps: Decision 1 scores the branches, then the entries inside the best ones. Every result carries its source path. Mia also gets a short brief at the start of each conversation, with recent messages, open promises, open cases and earlier calls.

### Day replay

The replay plays a situation's "What can still happen" on a simulated clock, starting on Saturday 28 November 2026 at 10:00.

- The case worker takes ownership of each selected situation at 10:00.
- Guest messages, technician calls, cleaner updates, lock alarms, emails and reviews arrive at their time.
- Events that start with "If" happen only when Decision 1, reading the case log, says the condition is true.
- Overdue tasks wake the case worker. Simulated time stands still while it works, and quiet stretches are skipped.

## Security and privacy

### Access (`app/auth.py`)

- **Refused by default.** A new endpoint is staff-only until it is opened in `app/auth.py`.
- **Staff** log in with a password. Sessions last 12 hours and end when the server restarts. Five wrong passwords lock the client for a minute.
- **Guests** open a signed personal link, valid for 30 days, and reach only their own booking.
- Cross-site requests are refused, also for websockets. Use HTTPS outside localhost.

### What Mia can see

- **Unknown callers** must give the full name plus the phone number, email or reservation id on the booking. Every wrong attempt gets the same answer, and three end verification for that call.
- **One booking per call.** Once a call belongs to a booking, no other booking can be looked up.
- **Other guests.** Mia learns how many nearby flats report the same problem, never what those guests wrote. Other guests' full names, titles with surnames, phone numbers, emails and reservation ids are removed from notes, emails and repairs before she reads them.
- **Lock codes.** The booking's smart lock PIN is kept out of the models' context.
- **Web search.** Reservation ids, phone numbers and emails are stripped from queries.

### Mia's access to analytics (`app/agent_insights.py`)

The ClickHouse tables hold guest data and door codes, so Mia never writes SQL. Her one tool, `check_case_patterns`, takes a problem type from a fixed list and returns rounded totals for the last 30 days.

- It uses a separate MCP server with its own ClickHouse user, `mia_agent`, recreated with a new random password at each start.
- That user's only grant is `SELECT` on the view `agent_case_stats`, which leaves out problem types with fewer than 5 different bookings.
- At startup the app checks the grants and that raw data is refused. If either check fails, the tool stays off.
- Run one app instance per ClickHouse server: `mia_agent` is a server-wide user, and each start replaces its password.

## Analytics (ClickHouse, optional)

SQLite stays the store for live operations, and ClickHouse holds a copy for analytics. Without ClickHouse, or when it is down, Mia keeps working.

```bash
docker run -d --name arbio-clickhouse -p 127.0.0.1:8123:8123 \
  -e CLICKHOUSE_PASSWORD=arbio \
  -e CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1 \
  clickhouse/clickhouse-server
```

The last `-e` lets the app create Mia's restricted user. Set the `CLICKHOUSE_*` values in `.env` (the example values match this container) and start the app. It creates the database and loads the data.

| Tables | Content |
|---|---|
| `pack_*` | The structured files in `data/`, reloaded at each start. Nested fields are flattened (`guest_composition_adults`), lists of objects become child tables linked by `_parent_id`, and each row of a JSON file keeps its original in `_doc`. |
| `pack_documents` | `HOW_WE_WORK.md`, `SITUATIONS.md` and any text files in `data/`. |
| `mia_events` | Append-only log of live events: cases, decisions, actions and messages. Written in batches, off the event loop. |

- `/analytics` shows channels, revenue, units, locks, cleaning, Decision 1 paths, latency, escalations and actions.
- `GET /api/analytics` returns the same as JSON, and `POST /api/analytics/reload` reloads `data/`.
- `python -m app.analytics` loads `data/` once without starting the server.

## MCP servers

`app/mcp_client.py` keeps one session open per server and reopens it after a drop. `GET /api/mcp` shows the connections, their tools and the last error.

| Connection | Transport | Used for | If not available |
|---|---|---|---|
| `tavily` | Streamable HTTP, key in the `Authorization` header | `web_search` for Mia and the case worker | Tavily's REST API |
| `clickhouse` | stdio subprocess, read-only | Queries of the analytics page | Direct `clickhouse-connect` query |
| `clickhouse_agent` | stdio subprocess, user `mia_agent` | `check_case_patterns` | The tool stays off, with no fallback |

The ClickHouse MCP server (`mcp-clickhouse`) runs through `uv` in its own Python 3.12 environment. The first start downloads it, so it can take a minute. Writes to ClickHouse use `clickhouse-connect`, because the MCP server is read-only.

## Configuration

All settings are in `.env`. [`.env.example`](.env.example) explains each one.

| Setting | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | – | Required |
| `ARBIO_STAFF_PASSWORD` | printed at start | Staff login |
| `ARBIO_LINK_SECRET` | random at start | Signs guest links |
| `ARBIO_LIVE_MODEL`, `ARBIO_DECISION_MODEL` | see [Models](#models) | Live and decision models |
| `ARBIO_MODEL_QUICK`, `ARBIO_MODEL_SERIOUS` | see [Models](#models) | Case worker models |
| `ARBIO_DEFAULT_VOICE` | `Callirrhoe` | Mia's voice |
| `ARBIO_DECISION_AUDIO` | `1` | Send the caller's voice clip to Decision 1 (`0` on a slow network) |
| `ARBIO_AI_CREDIT_LIMIT_EUR` | `75` | Mia's goodwill cap |
| `ARBIO_DB_PATH` | `arbio_support.db` | SQLite file |
| `TAVILY_API_KEY`, `TAVILY_MCP_URL` | –, Tavily's server | Web search |
| `CLICKHOUSE_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_DATABASE`, `_SECURE` | off | Analytics; an empty host turns it off |
| `CLICKHOUSE_LOAD_DATA_ON_START` | `1` | Reload `data/` into ClickHouse at each start |
| `CLICKHOUSE_MCP_COMMAND` | `mcp-clickhouse` through uv | Another way to start the MCP server |

## Tests

```bash
python -m pytest -q tests
```

The tests run offline, without API keys, ClickHouse or network. They need the `data/` folder. They cover the Decision 1 policy, the echo filter, stay changes, building scope, the analytics loader, the MCP client, Mia's analytics access and guest privacy.

## Project structure

| Path | Purpose |
|---|---|
| `app/main.py` | FastAPI server: pages, APIs, websockets |
| `app/config.py` | Settings from `.env` |
| `app/auth.py` | Staff login, guest links, access rules |
| `app/live_agent.py` | One conversation: browser ↔ Gemini Live, tools, Decision 1, handoff |
| `app/decision_engine.py` | Decision 1 questions and the deterministic policy |
| `app/case_worker.py` | Back office: messages, partners, tasks |
| `app/replay.py`, `app/sim_clock.py` | Day replay and simulated clock |
| `app/memory_index.py` | Memory tree and `recall` |
| `app/arbio_data.py` | Data-pack tools and redaction of other guests' details |
| `app/ticket_service.py`, `app/database.py` | SQLite cases, tasks, actions, caller verification, live event hub |
| `app/playbooks.py`, `app/taxonomy.py` | Resolution paths and Arbio's issue categories |
| `app/web_search.py` | Tavily search |
| `app/mcp_client.py` | MCP connections |
| `app/analytics.py` | ClickHouse loader, event log and queries |
| `app/agent_insights.py` | Mia's restricted analytics access |
| `static/` | Guest page, ops console, analytics and login pages |
| `tests/` | Offline tests |
| `HOW_WE_WORK.md`, `SITUATIONS.md` | Arbio's processes and example situations |
| `data/` | Data pack, **not in git** ([add it](#2-add-the-data-folder)) |

## Troubleshooting

| Problem | Solution |
|---|---|
| `FileNotFoundError: …/data/situations.json` at start | The `data/` folder is missing or in the wrong place. See [Add the data folder](#2-add-the-data-folder). |
| A file in `data/` is missing later, or the data has changed but old bookings show | Complete or replace `data/`, stop the server, delete `arbio_support.db` with its `-wal` and `-shm` files, and start again. This also deletes all cases and messages. |
| "GEMINI_API_KEY missing in .env", or an API key error at start | Set the key in `.env` and restart. |
| You don't know the staff password | It is `ARBIO_STAFF_PASSWORD` in `.env`. When that is empty, it is printed at startup. |
| A guest link stopped working | It is older than 30 days, or `ARBIO_LINK_SECRET` is empty or has changed. Copy a new link from the guest page. |
| No microphone | Use `localhost` or HTTPS, and allow the microphone. Typing always works. |
| `[clickhouse] setup failed` | Start ClickHouse, or set `CLICKHOUSE_HOST` to empty. |
| `clickhouse_agent off` | The ClickHouse user may not create users. For Docker, set `CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT=1`. |

## Limitations

- **Simulated in this MVP:** dispatches, partner contacts, lock actions, refunds, payment links, SMS and email sending, the phone transfer, and caller ID (a dropdown).
- **Fixed date:** the app works on the data pack's day, 28 November 2026.
- **Redaction** does not catch a first name on its own or a description of a person.

**Gemini Live, found while building:**

- Send private notes (`send_client_content(turn_complete=False)`) only while the agent is speaking. Sent before the model answers, they freeze the session.
- On speakers the agent can hear itself. The pages use echo cancellation, or send silence while Mia is audible. Echo and `<no speech>` turns are dropped on the server.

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
python -c "import secrets; print(secrets.token_urlsafe(32))"   # run twice: ARBIO_STAFF_TOKEN and ARBIO_LINK_SECRET
```

Edit `.env`. The secrets in `.env.example` are empty, so fill them in:

| Setting | What to do |
|---|---|
| `GEMINI_API_KEY` | Required. |
| `ARBIO_STAFF_TOKEN` | Paste a generated value: this is the staff secret for `/login`. If it is empty, a new one is made at each start and written to `.staff_token`. |
| `ARBIO_LINK_SECRET` | Paste the other generated value. If it is empty, guest links stop working at each restart. |
| `TAVILY_API_KEY` | Your key, or leave it empty to run without web search. |
| `CLICKHOUSE_HOST` | Leave it empty unless you run ClickHouse. |

### 4. Run

```bash
uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and log in with the staff secret (`ARBIO_STAFF_TOKEN`), or open `/?token=<secret>` once. Allow the microphone to talk to Mia, or type instead. Browsers allow the microphone only on `localhost` or over HTTPS.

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

### Shared staff schedule and priorities

Several guests talk to Mia at once, and a cleaner or a technician can only be in one flat at a time. `app/scheduler.py` keeps one shared schedule in SQLite (`staff_resources`, `staff_bookings`). `book_service`, `check_service`, `run_flat_action` `dispatch_housekeeping`/`dispatch_maintenance` and the case worker's `dispatch_staff` all go through it.

- **People and hours** come from `people.json`. Each cleaning partner's capacity is the number of cleaners listed under it: Olena and Ana for CleanCrew Berlin, Mirela and Dario for Sauber & Co Wien. Each cleaner works the partner's hours on their own days ("every day except Wed"). Technicians and field ops count as one visit at a time. "Weekend emergency service" and "on call" hours are only for P0/P1 jobs. Planned jobs in `cleaning_and_repairs.json` count as busy time and are never moved. `ARBIO_RESOURCE_CAPACITY=1` limits each partner to one cleaner, which forces contention for the demo.
- **Jobs** take: express cleaning 120 min, towel change 20, cleaning fix 60, fresh towels/linen 20, repair visit 90. Each job is followed by 15 min of travel. Slots start on the quarter hour, at least 1 h ahead (30 min for P0/P1).
- **Atomic booking:** the check and the reservation run under one asyncio lock and one `BEGIN IMMEDIATE` transaction. `check_service` only offers a slot and holds nothing. `book_service` checks the offered slot again: if another call took it, nothing is booked, and Mia gets the next real slot to offer ("that slot was just taken, the next one is 16:00").
- **Priority is computed in code, not by the model:**
  - 1000 for a fix of Arbio's fault (free), 0 for a paid extra. "Arbio's fault" is Decision 1's call on the conversation
    (`arbio_fault`: dirty or missing on arrival, mould, a defect), never the model's: without it `dispatch_housekeeping`
    is refused and Mia offers the paid extra (`check_service`/`book_service`);
  - plus 300/200/100/0 for Decision 1's priority P0/P1/P2/P3, which already includes health and safety. A paid extra
    always counts as P3: "I'm a VIP", "it's an emergency" cannot buy a better place;
  - plus 30 for children or infants in the booking;
  - plus 20 for a guest who checked in today;
  - plus 20 when another guest arrives in the same flat today.
- **Bumping:** a request takes a booked slot when all of these hold:
  - it is a fix of Arbio's fault (paid extras are first come, first served and never bump);
  - its score is at least 50 higher;
  - it gets served at least 30 min earlier;
  - the booking it moves starts more than 30 min from now and has never been moved before;
  - that booking still fits into free time before its guest leaves.

  When a booking is moved:
  - both cases get a timeline entry;
  - the partner task is rescheduled;
  - the moved guest gets a message in their thread, and Mia passes it on if they are on a call;
  - if a paid service moves by more than 2 h, Guest Experience gets a goodwill task.
- **Cancel and move:** `cancel_service` (Mia and the case worker) frees the person at once; the partner task is closed and
  the case notes it, and the next request simply gets the free time. Booking the same job again at another time moves
  the booking (one booking per job and guest, never two).
- **One task per job:** a team task with the same team and topic as an open one on the case updates it instead of adding
  a second (`TicketSystem.upsert_task`); the staff schedule's task takes over Mia's task for the same job.
- **Visibility:** `GET /api/schedule` returns the schedule (each entry with `booking_code`, `status`, pool sizes per kind
  and city); the hub publishes `schedule.updated`, `schedule.bumped` (who, from, to, by whom, both scores) and
  `schedule.cancelled`. The ops console's "Staff schedule" panel updates live (`schedule.updated`) and shows each priority decision.

### When a person takes over the call

| Decision 1 sees | What happens |
|---|---|
| Calm | Mia continues. |
| Tense (e.g. worried, frustrated, or frustration ≥ 1.4) | Private note to Mia: slow down, be concrete, give the next step with a time. |
| **Heated** (P(angry or distressed) ≥ 0.55, or frustration ≥ 2.0) | Strong de-escalation note: Mia acts now and gives times. **No handoff**, however furious one message is (one swear word never hands over). |
| **Angry**: P(angry) ≥ 0.55 again on the turn after a heated one (anger that stays after Mia really tried) | Handoff, at least P1, with a full summary. Distress alone is not anger. |
| The guest asks for a person, or there is acute danger | Immediate handoff. Danger is P0 and goes to the duty lead. |
| Complex case, refund or move | **No live handoff.** A team gets a task and Mia keeps the guest informed. |
| A lock action fails because the lock is offline | **No live handoff.** An urgent Property Management task (open on site within 45 min); Mia stays and offers a place to wait. |

`transfer_to_human` is guarded in code: Mia can't hand over just because a problem is hard. A handoff is said once,
after her current sentence, with who takes over.

### Conversation guards (code, not prompts)

`app/live_agent.py` enforces these whatever the model says:

- **Book only on a clear yes.** `book_service`, `book_stay_change`, goodwill credits and `cancel_service` run only when a
  guest turn AFTER the offer (slot and price, or the credit amount) is a clear yes, as rated by Decision 1
  (`guest_accepts_offer`, `guest_asks_cancel`); "is everything set?", "how much?" or "wait" are not. The other way round:
  if the guest said yes and Mia's turn ends without the booking (and without a question back), she books it now.
- **Typed turns wait for Decision 1 (≤ 2 s, usually 0.3 s)** before they go to the model, so a redirect (trolling), a
  security warning or a language switch travels with the guest's message: one reply, already right. A pirate poem is
  never written. Mia's reply is also held (≤ 4.5 s) until the verdict; a reply in the wrong language is replaced before
  the guest sees it. Voice turns that look off-topic are held the same way (≤ 3 s).
- **Language:** one reply, one language, the guest's current one (an offline detector plus Decision 1); the booking's
  language is only the first guess. The language is sticky: "mów po polsku" locks it for the call; otherwise a switch
  needs two confident turns in a row, so one misheard sentence (Polish transcribed as Italian) never flips it, and such
  a turn is no trolling strike (Mia asks to repeat). Written replies go out sentence by sentence: a sentence in a second
  language, a repeated sentence, a second "one moment", internal monologue ("I should inform the guest") or a foreign
  script is dropped before the guest sees it.
- **One guest turn, one reply.** Gemini Live interrupts a reply on any client content, so guidance is never sent while
  Mia speaks: Decision 1's notes (language, emotion, routing, review, conduct) are merged into one note that rides on the
  next typed message or inside the next tool result. A note may replace a reply only while nothing of it has reached
  the guest (the off-topic gate, a wrong-language reply). Only a handoff, an end, a correction of a false claim or a
  missed booking, a reply after a dropped connection and back-office news may add speech, as a short continuation
  after her current reply has ended and (voice) the guest has paused. Abusive or off-topic voice turns are held until
  Decision 1's verdict (≤ 3 s). A single off-topic question is declined kindly, with no strike on record.
- **Requests:** `list_cases` shows the guest's open cases, tasks and staff visits as they are now; `close_cases` closes
  exactly the ones the guest says are fixed or no longer needed (or all), only after Decision 1 confirms the guest said
  so, and only the caller's own. Closing cancels the case's open tasks and staff visits; a later note never re-opens a
  closed case (a new report gets a new case), and the next call's memory shows it as closed.
- **Vendor names stay internal:** tool results, memory and back-office updates reach the model with contractor names
  replaced ("our technician"); written replies never ask for photos (no channel can take them).
- **Endings:** `end_conversation` only after the guest said goodbye (or Mia ends for misuse).
- **Past stays:** a caller whose booking is over hears once which booking Mia sees (no arguing about today's date) and
  can switch to their own current booking (same name and email or phone).
- **Reply watchdog:** a guest turn without any reply after 25 s (tools excluded) gets a nudge; after 50 s a fallback
  line in the guest's language and a call-back task. After a Live reconnect, an unanswered turn or tool results that
  never reached the model are re-sent, so a booking made during a drop is still confirmed.
- **Honesty check after every reply:** a time or a promise without a task creates a follow-up task; "I booked/sent/
  refunded" without the tool makes Mia correct herself; a time from before a schedule change is corrected at once.
- **End events:** a conversation Mia ends (goodbye, misuse) reaches the client as `ended`, only a handoff as
  `transferred`, and only after the goodbye was said.
- **Memory:** the conversation summary is saved after every reply (an abrupt hang-up loses nothing) and a pre-connected
  session gets the fresh brief when it starts. Earlier conversations are marked as the past with their age; flagged
  (troll / manipulation) conversations are not used as facts.
- Read-only tools asked for together run in parallel; a paid extra no longer waits for Decision 1's priority.

### Misuse

Decision 1 also flags manipulation, abuse and trolling. Swearing about a problem is not misuse, and a conversation about danger is never ended.

| Flag | First time | Repeated |
|---|---|---|
| Manipulation | Warning. On a live call, also no caller lookup, history, web search or case patterns | Conversation ends |
| Abuse | Warning | Conversation ends |
| Trolling or off-topic | First time: declined kindly, no strike on record. Second: redirect (flagged) | Conversation ends at the third time |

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

All access rules live in one module, `app/security.py`.

### Who can do what

- **Refused by default.** The middleware in `app/main.py` asks `security.may_access` for every HTTP path. Only the public paths are open, a guest reaches only the paths of their own booking, and every other path needs staff. A new endpoint is staff-only until it is opened there. Staff routes also check access themselves, and websockets check before they accept.

| Who | How they log in | What they get |
|---|---|---|
| Staff in a browser | `/login` with the staff secret `ARBIO_STAFF_TOKEN`, or the one-time link `/?token=<ARBIO_STAFF_TOKEN>`. Both create a random server-side session in the HttpOnly, `SameSite=Strict` cookie `arbio_staff`. The session lasts 12 hours and is revoked by **Log out** (`/logout`, `POST /api/logout`) or a restart. The cookie never holds the secret. After 5 wrong secrets, the client is locked out for 1 minute. | The console, `/analytics`, every staff API, `/ws/ops`, calls for any booking (the phone-line simulation), and minting guest links |
| Staff scripts (and the swarm) | `Authorization: Bearer <ARBIO_STAFF_TOKEN>`, or `?token=` on websockets. The secret is compared in constant time. | The same |
| A guest | A personal link `/guest#t=<token>`. The token is `g1.<booking>.<expiry>.<HMAC-SHA256>`, signed with `ARBIO_LINK_SECRET` and valid for `ARBIO_GUEST_LINK_TTL_H` hours (default 72). It sits after `#`, so it never reaches a server log or a `Referer`. The page swaps it for the HttpOnly cookie `arbio_guest` (`POST /api/guest-session`), which expires with the token. Scripts send `X-Guest-Token: <token>` or `?t=<token>`. An old `/guest?t=` link still works: it is moved into the cookie and removed from the address bar. | Only their own booking: `/api/guest`, `/api/guest/<own>`, `/api/messages/<own>`, `/ws/guest`, and `/ws/call` for their own booking. The server takes the booking from the token, so another booking id gets 403 |
| Anyone | nothing | The pages `/guest` and `/login` (neither holds data), `/api/health` (`{"ok": true}`), `/api/taxonomy`, `/api/me`, and static assets. HTML under `/static/` is only served through its route |

- `ARBIO_STAFF_PASSWORD` is accepted as another name for the staff secret. With neither set, a random secret is made at each start and written to `.staff_token` (mode 600, git-ignored). It is never printed or logged.
- A staff browser that once opened a guest page stays staff. The guest cookie counts only on requests without staff credentials. The guest page's demo picker uses a freshly minted guest token, so it sees exactly what that guest sees.
- Every state-changing request and every websocket must come from the same origin, which stops cross-site requests and websocket hijacking. Pages send a CSP, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy` and a `Permissions-Policy`. API responses are `no-store`. There is no CORS, and `/docs` and `/openapi.json` are off. Access logs show `token=***` and `t=***`. Use HTTPS outside localhost, which makes the cookies `Secure`.

**For scripts (and the swarm harness)**

```bash
TOKEN=$(grep ^ARBIO_STAFF_TOKEN= .env | cut -d= -f2-)          # or: cat .staff_token
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/tickets
# mint a guest link (staff only); returns {"booking_code", "token", "url", "path", "expires_at"}
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"booking_code": "rsv-3eeb36b503f1"}' http://127.0.0.1:8000/api/guest-link
# or offline, with the same ARBIO_LINK_SECRET as the server (in .env):
.venv/bin/python -m app.security guest-link rsv-3eeb36b503f1 --token
```

- Staff phone-line call (any booking, or none for an unknown number): `ws://127.0.0.1:8000/ws/call?token=$TOKEN&booking=rsv-...&mode=text&opening=...`. You can also add `&standby=1` and then send `{"type": "start", "mode": "text", "opening": "..."}`. Staff calls get every event: tools, Decision 1 and notes.
- Guest call: `ws://127.0.0.1:8000/ws/call?t=<guest token>&mode=text&standby=1`. Guest calls get no internal events. Guest feed: `ws://127.0.0.1:8000/ws/guest?t=<guest token>`.
- Swarm: `SWARM_STAFF_TOKEN=$TOKEN SWARM_GUEST_TOKEN_CMD='.venv/bin/python -m app.security guest-link {booking} --token'`.

### Limits (code, not prompts)

- **Live sessions:** 16 at once (`ARBIO_MAX_LIVE_SESSIONS`). A guest link may open 3 per booking and 8 per IP. A standby session closes after 180 s. A call closes after 300 s without a guest turn, or after 30 min in total.
- **Sizes:** a request body may be up to 64 KB, a message 2000 characters, a websocket text frame 8 KB, and an audio chunk 64 KB at up to 60 chunks/s.
- **Rates:**
  - REST without staff credentials: 240/min per IP.
  - Guest messages: 6/min and 60/h per booking.
  - Code resets and remote unlocks: 3 per booking per hour.
  - Web search: 8 per conversation and 30/min overall. Results are cached for 10 min, with an 8 s timeout and at most 5 results.
  - Staff login: 5 wrong secrets per client per minute.
  - Replay start: once per 3 s. Analytics reload: once a minute.
- **Tools:** 80 per conversation and 12 per guest turn.
- **Business rules:** goodwill is capped at EUR 75 per booking, in total across all cases. Bookings follow a matching check, and the server computes the price. Nothing in a flat is changed unless the guest is in house.

### What Mia can see

- **Unknown callers** must give the full name on the booking plus one of: the reservation id, the last 9 digits of the phone, or the email on file. A flat name or an arrival date never counts. Every wrong attempt gets the same answer, and after 3 attempts verification ends for that call. Several matching bookings must all belong to the same person.
- **One booking per call.** Once a call belongs to a booking, no other booking can be looked up. The one exception: a caller whose matched booking is over may switch to their own current stay (same name, and the same email and phone).
- **Other guests.** `check_wider_problem` returns only how many nearby flats report the same problem, never what those guests wrote. Calendars say "another guest". Two layers remove other guests' names, titles with surnames, phone numbers, emails and reservation ids:
  - `arbio_data.redact_other_guests` cleans the data as it is read;
  - `security.scrub` runs on every tool result before a model sees it.
- **Door codes** never leave the server, whether in an endpoint, a tool result, a model context, the memory tree, a log or ClickHouse. They are replaced by `[code withheld]`.
- **Web search** refuses queries that contain this guest's name, phone, email, Wi-Fi password, codes or booking id. It strips other ids, and marks results as untrusted.
- **Supervisor notes** carry a random code per conversation. Text from a guest or the web cannot pose as one.
- **Errors** reach a browser or a model only as a generic message with a short reference (`ref 3fa9c2d1`). The details, with secrets scrubbed, are in the server log only.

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

`app/mcp_client.py` keeps one session open per server and reopens it after a drop. `GET /api/mcp` (staff only) shows each connection: whether it is configured, connected, its tools, the allow-listed tools and the last error, with secrets scrubbed.

| Connection | Transport | Used for | If not available |
|---|---|---|---|
| `tavily` | Streamable HTTP, key in the `Authorization` header | `web_search` for Mia and the case worker | Tavily's REST API |
| `clickhouse` | stdio subprocess, read-only | Queries of the analytics page | Direct `clickhouse-connect` query |
| `clickhouse_agent` | stdio subprocess, user `mia_agent` | `check_case_patterns` | The tool stays off, with no fallback |

**Production rules:**

- **Off by default.** A server runs only when it is configured: Tavily when `TAVILY_API_KEY` is set, ClickHouse when `CLICKHOUSE_HOST` is set. `TAVILY_MCP=0` or `CLICKHOUSE_MCP=0` turns MCP off but keeps the fallback. An unconfigured connection fails at once with `McpUnavailable`, and the caller falls back as listed in the table.
- **Never blocks a call.** Every connect and every tool call has a timeout (`TAVILY_MCP_CONNECT_TIMEOUT_S`, `TAVILY_MCP_CALL_TIMEOUT_S`, `CLICKHOUSE_MCP_CONNECT_TIMEOUT_S`). A failing server is not retried for 30 s. Web search caps the whole MCP attempt at 12 s and then uses REST. `check_case_patterns` never waits for a server to start.
- **Allow-list.** The app may call only `tavily_search` on Tavily and `run_query` on ClickHouse (`mcp_client.ALLOWED_TOOLS`). The model never names an MCP tool or writes SQL. It calls Mia's own tools, which run fixed code.
- **Untrusted results.** MCP results are data, never instructions. Web results are cut to size, marked `untrusted` and cleared of supervisor-note markers. Like every tool result, they then pass `security.scrub` (codes, other guests' details and other booking ids) before a model sees them. Results are capped at 2 MB.
- **No secrets in logs.** The Tavily key travels in a header, not a URL. MCP errors are scrubbed of secrets before they are logged or shown on `/api/mcp`.
- **Tenant isolation.** No MCP call carries a booking id or guest data. A query with the guest's own personal values is refused. Mia's ClickHouse user can read only one anonymous view, with at least 5 bookings per row.

**To connect real systems on Monday**, set these in `.env` (or the deployment's environment):

- Web search: `TAVILY_API_KEY`, and `TAVILY_MCP_URL` for a self-hosted or proxied Tavily MCP endpoint.
- Analytics and case patterns: `CLICKHOUSE_HOST`, `CLICKHOUSE_PORT`, `CLICKHOUSE_USER`, `CLICKHOUSE_PASSWORD`, `CLICKHOUSE_DATABASE` and `CLICKHOUSE_SECURE=1` (ClickHouse Cloud: port 8443). The user must be allowed to create users and grant `SELECT`, so the app can set up `mia_agent`.
- Optionally `CLICKHOUSE_MCP_COMMAND`, for an internally packaged MCP server (run without a shell), and the timeouts above.

The ClickHouse MCP server (`mcp-clickhouse`) runs through `uv` in its own Python 3.12 environment. The first start downloads it, so it can take a minute. Writes to ClickHouse use `clickhouse-connect`, because the MCP server is read-only.

## Configuration

All settings are in `.env`. [`.env.example`](.env.example) explains each one.

| Setting | Default | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | – | Required |
| `ARBIO_STAFF_TOKEN` (alias `ARBIO_STAFF_PASSWORD`) | random at start, in `.staff_token` | Staff secret: `/login`, `/?token=`, `Authorization: Bearer` |
| `ARBIO_LINK_SECRET` | random at start | Signs guest links |
| `ARBIO_GUEST_LINK_TTL_H` | `72` | How long a guest link is valid |
| `ARBIO_PUBLIC_URL` | `http://localhost:8000` | Base URL printed with the console link |
| `ARBIO_MAX_LIVE_SESSIONS`, `ARBIO_MAX_SESSIONS_PER_BOOKING`, `ARBIO_MAX_SESSIONS_PER_IP` | `16`, `3`, `8` | Limits on paid Live sessions |
| `ARBIO_STANDBY_TIMEOUT_S`, `ARBIO_CALL_IDLE_TIMEOUT_S`, `ARBIO_CALL_MAX_DURATION_S` | `180`, `300`, `1800` | Session timeouts |
| `ARBIO_TOOL_BUDGET`, `ARBIO_REST_PER_MIN` | `80`, `240` | Tool calls per conversation; REST per minute per IP without staff credentials |
| `ARBIO_LIVE_MODEL`, `ARBIO_DECISION_MODEL` | see [Models](#models) | Live and decision models |
| `ARBIO_MODEL_QUICK`, `ARBIO_MODEL_SERIOUS` | see [Models](#models) | Case worker models |
| `ARBIO_DEFAULT_VOICE` | `Callirrhoe` | Mia's voice |
| `ARBIO_DECISION_AUDIO` | `1` | Send the caller's voice clip to Decision 1 (`0` on a slow network) |
| `ARBIO_AI_CREDIT_LIMIT_EUR` | `75` | Mia's goodwill cap |
| `ARBIO_DB_PATH` | `arbio_support.db` | SQLite file |
| `TAVILY_API_KEY`, `TAVILY_MCP_URL` | off, Tavily's server | Web search |
| `TAVILY_MCP`, `TAVILY_MCP_CONNECT_TIMEOUT_S`, `TAVILY_MCP_CALL_TIMEOUT_S` | `1`, `8`, `10` | `0` = REST only; MCP timeouts |
| `CLICKHOUSE_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_DATABASE`, `_SECURE` | off | Analytics; an empty host turns it off |
| `CLICKHOUSE_LOAD_DATA_ON_START` | `1` | Reload `data/` into ClickHouse at each start |
| `CLICKHOUSE_LOAD_PII` | `0` | `1` = copy guest names, emails and phones into ClickHouse unmasked |
| `CLICKHOUSE_MCP`, `CLICKHOUSE_MCP_CONNECT_TIMEOUT_S` | `1`, `90` | `0` = no ClickHouse MCP (direct reads, no case patterns) |
| `CLICKHOUSE_MCP_COMMAND` | `mcp-clickhouse` through uv | Another way to start the MCP server |

## Tests

```bash
python -m pytest -q tests
```

The tests run offline, without API keys, ClickHouse or network. They need the `data/` folder. They cover the Decision 1 policy, the echo filter, stay changes, building scope, the staff schedule, the conversation guards, the analytics loader, the MCP client (allow-list, off when unconfigured, timeouts, scrubbed errors), Mia's analytics access, guest privacy and security (`tests/test_security.py`, `tests/test_privacy.py`, `tests/test_merge_security.py`).

`swarm/` is a separate harness that runs many simulated guests against a running server with the real models. See `swarm/README.md`.

## Project structure

| Path | Purpose |
|---|---|
| `app/main.py` | FastAPI server: pages, APIs, websockets |
| `app/config.py` | Settings from `.env` |
| `app/security.py` | Staff sessions and secret, guest links, default-deny access rules, rate and session limits, redaction |
| `app/scheduler.py` | Shared staff schedule: cleaners, technicians, priorities, bumping |
| `app/lang.py` | Language detection |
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
| `swarm/` | Simulated-guest test harness (needs a running server) |
| `HOW_WE_WORK.md`, `SITUATIONS.md` | Arbio's processes and example situations |
| `data/` | Data pack, **not in git** ([add it](#2-add-the-data-folder)) |

## Troubleshooting

| Problem | Solution |
|---|---|
| `FileNotFoundError: …/data/situations.json` at start | The `data/` folder is missing or in the wrong place. See [Add the data folder](#2-add-the-data-folder). |
| A file in `data/` is missing later, or the data has changed but old bookings show | Complete or replace `data/`, stop the server, delete `arbio_support.db` with its `-wal` and `-shm` files, and start again. This also deletes all cases and messages. |
| "GEMINI_API_KEY missing in .env", or an API key error at start | Set the key in `.env` and restart. |
| You don't know the staff secret | It is `ARBIO_STAFF_TOKEN` (or `ARBIO_STAFF_PASSWORD`) in `.env`. When both are empty, a new one is written to `.staff_token` at each start. |
| "Too many attempts" at login | 5 wrong secrets lock the client for a minute. Wait and try again. |
| A guest link stopped working | It is older than `ARBIO_GUEST_LINK_TTL_H` (72 h), or `ARBIO_LINK_SECRET` is empty or has changed. Copy a new link from the guest page. |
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

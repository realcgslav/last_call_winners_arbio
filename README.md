# Arbio · Mia: from guest problem to fixed

A guest just says or writes what they need, for example "Can I stay until Sunday?", "the heating is off", or "the code doesn't work". They don't fill in a form or pick a category.
**Mia** (`gemini-3.8-live`, voice first and text second, one agent for both) works it out with Arbio's own data, fixes what she can on the spot, books stay changes, and hands every piece of work to the right team with a due time.
**Gemini Decision 1** (`gemini-decision-1`) listens to every guest turn. It rates emotion (words and voice tone), assigns Arbio's issue category, sets the priority, and decides whether a person must take over.

Built on the Arbio BBH 2026 data pack (`data/`, original pack README in `data/README.md`; `HOW_WE_WORK.md` and `SITUATIONS.md` at the root) and Arbio's guest page mockup (issue categories, extras prices, design, phone security rule).

## Models

| Job | Model |
|---|---|
| Voice and live chat with the guest | `gemini-3.8-live` |
| Every guest turn: emotion, Arbio category, priority, whether a person must take over; replay conditions; memory navigation | `gemini-decision-1` |
| Case worker, quick work (chasing tasks, calm routine messages, check-out/arrival events) | `gemini-4-hydrogen` |
| Case worker, serious work (planning a situation, partner answers, alarms, emails, upset or high-priority guests) | `gemini-4-neon` |
| Web search (outages, cafés, opening hours) | Tavily |

## Three channels, one agent

- **Voice** (first): "Talk to Mia" on the guest page. The session is pre-connected when the page loads, so Mia answers in about 1 s.
- **Live chat**: write in the same box. Same agent, same tools, same Decision 1 checks.
- **Messages**: the thread on the guest page, answered by the case worker, which also writes there on its own (updates, new times).

## Memory (vectorless, PageIndex-style)

`app/memory_index.py` builds a tree per guest:
- stays;
- conversations by day, from the data pack and from today;
- promises colleagues made, and whether anyone followed up;
- calls with Mia;
- cases with timelines and tasks;
- flat, building and city notes, FAQs, equipment and team knowledge;
- ops emails;
- who can help today;
- Arbio's "how we work" sections.

`recall(question)` searches it in two steps: Decision 1 scores all branches in one call, then the entries inside the best ones. Results come back in about 1 s, with the source path of every entry. Mia also gets a short brief at the start of each conversation, covering recent messages, promises nobody followed up, open cases and her own earlier calls.

## Day replay and the case worker (after the call)

The console's **Day replay** plays a situation's "What can still happen" on a simulated clock:
- At 10:00 the case worker takes ownership of each selected situation.
- Each timed event is delivered at its time: guest messages, technician calls, cleaner updates, lock alarms, emails, reviews.
- "If …" events happen only when Decision 1, reading the case log, says the condition is true. A task given to a team counts as done by the team.
- The case worker replies, contacts partners, plans, completes and chases tasks (overdue tasks wake it up), and hands over to a person when needed.
- Simulated time stands still while it works, and quiet stretches are skipped.

## Run

```bash
cp .env.example .env        # GEMINI_API_KEY, TAVILY_API_KEY
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000
```

- `http://localhost:8000/?token=<ARBIO_STAFF_TOKEN>` opens the ops console (simulated phone call, emotion meter, Decision 1 readout, live case board; "Clear all cases" resets it). The token moves into a cookie; after that `http://localhost:8000` is enough. Without `ARBIO_STAFF_TOKEN` in `.env` the server makes one per start and prints the console URL.
- The console's "Open the guest page →" opens the guest's reservation page ("Tell us what you need", talk or write) with a demo picker. A real guest opens a signed link: `http://localhost:8000/guest?t=<guest token>` (see Security).

## Analytics (ClickHouse, optional)

SQLite stays the store for live operations. ClickHouse holds the analytics copy:

- **`pack_*` tables**: every file in `data/`, plus `HOW_WE_WORK.md` and `SITUATIONS.md` in `pack_documents`. They are reloaded on start. Nested fields are flattened (`guest_composition_adults`). Lists of objects become child tables linked by `_parent_id`, such as `pack_conversations__messages` and `pack_situations__whatcanstillhappen`. Every row keeps its original JSON in `_doc`.
- **`mia_events`**: an append-only log of every live event, covering cases, Decision 1, actions and messages. It is batched once a second, off the event loop.

```bash
docker run -d --name arbio-clickhouse -p 8123:8123 -e CLICKHOUSE_PASSWORD=arbio clickhouse/clickhouse-server
# set the CLICKHOUSE_* values from .env.example; the database is created if it doesn't exist
.venv/bin/python -m app.analytics   # optional: load data/ once without starting the server
```

- http://localhost:8000/analytics shows the analytics page: channels, revenue, units, locks, cleaning plan, Decision 1 paths, latency, escalations and actions.
- `GET /api/analytics` returns the same as JSON. `POST /api/analytics/reload` reloads `data/` (both staff only). Door codes and passwords are masked in ClickHouse; guest names, emails and phones are pseudonymised unless `CLICKHOUSE_LOAD_PII=1`.

With `CLICKHOUSE_HOST` empty, analytics is off. If ClickHouse is down, Mia keeps working.

## How Mia works, for every problem

These rules were generalised from all 14 situations and `HOW_WE_WORK.md`, not tuned to single cases.

1. **Safety and vulnerable guests first:** danger means 112 and a person. Children, asthma, a guest locked out at night or a nearly empty phone raise the priority.
2. **Facts from tools, newest wins.** Systems disagree (old router notes, a washing machine marked "defekt", door codes that change monthly). The flat's own data beats old notes, and Mia says so honestly when a guest was told something wrong.
3. **Scope:** is it this flat, the building or outside? `check_wider_problem` looks at building notes (who runs the central systems), anonymised reports from other guests, the ops mailbox and nearby repairs. `web_search` (Tavily) looks for provider and area outages.
4. **Fix live, give relief now, always a time.** Most anger in the situations comes from silence ("Any news?"), so every promise becomes a team task with a due time.
5. **Hand the case to a team, not the guest to a person.** Property Management, the cleaning partner, Guest Experience and Central Ops get tasks, and Mia stays responsible.
6. **Stay changes, end to end:** `check_stay_change` and `book_stay_change` handle extension, late check-out and early check-in. The next and previous stays, the cleaning plan and the flat's cleaning duration decide what's possible. The price comes from the guest's nightly rate or the €30 extras. The cleaning is moved and the cleaning partner and Central Ops get their tasks.
7. **Money:** fix first, compensate second, within Mia's cap. Above it, Guest Experience decides. A review threat doesn't change the amount.
8. **Security (Arbio's rule):** no door codes, check-in instructions or payment details on the phone. They go by SMS or email (`send_access_instructions`) or via the reservation page.

## Shared staff schedule and priorities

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

## When a person takes over the call

| Decision 1 sees | What happens |
|---|---|
| Calm or worried | Mia continues. |
| Tense | A private note to Mia: slow down, acknowledge, give the next step with a time. |
| **Heated** (e.g. one swear word, P(angry) ≥ 0.55 or frustration ≥ 2.0) | Strong de-escalation note. Mia acts concretely and offers a colleague. **No handoff.** |
| **Angry:** extreme (P(angry) ≥ 0.85 and frustration ≥ 2.6), or still heated on the next turn | **Immediate** warm handoff with a P1 case and a full summary. |
| The guest asks for a person or accepts Mia's offer, or there's danger | Immediate handoff (danger: P0 to the duty lead). |
| Complex, refund, move, failed action | **No live handoff.** A task for the right team, and Mia keeps the guest informed. |

`transfer_to_human` is guarded in code: Mia can't hand over just because a problem is hard.

## Conversation guards (code, not prompts)

`app/live_agent.py` enforces these whatever the model says:

- **Book only on a clear yes.** `book_service`, `book_stay_change`, goodwill credits and `cancel_service` run only when a
  guest turn AFTER the offer (slot and price, or the credit amount) is a clear yes, as rated by Decision 1
  (`guest_accepts_offer`, `guest_asks_cancel`); "is everything set?", "how much?" or "wait" are not. The other way round:
  if the guest said yes and Mia's turn ends without the booking, she gets a note to book it now.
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
- **Notes never interrupt.** Decision 1's guidance (language, emotion, routing, review, conduct once Mia's reply is
  being said) is merged into one note and delivered with the next typed message, or in voice at the start of Mia's
  next reply. Only a handoff, an end, danger and code-level corrections (an unbooked yes, an unbacked claim, a moved
  time) may cut in. No note asks Mia to "answer again".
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

## Security

**Who can do what**

| Who | How they prove it | What they get |
|---|---|---|
| Staff (ops console, scripts) | `ARBIO_STAFF_TOKEN` as `Authorization: Bearer <token>`, or the HttpOnly `SameSite=Strict` cookie set by `/?token=<token>`, or `?token=<token>` on websockets. Compared in constant time. | Every endpoint: console, `/api/bookings`, `/api/tickets`, `/api/decisions`, `/api/schedule`, `/api/situations`, replay, analytics, clear, recall, decide, `/ws/ops`, calls for any booking (the phone-line simulation), minting guest links. |
| A guest | A signed link token: `g1.<booking>.<expiry>.<HMAC-SHA256>`, keyed with `ARBIO_LINK_SECRET`, valid `ARBIO_GUEST_LINK_TTL_H` (72 h). | Only their own booking: `/guest`, `/api/guest`, `/api/messages/<own booking>`, `/ws/guest` (their own messages, filtered on the server), `/ws/call` for their own booking. The server takes the booking from the token; another booking id gets 403. |
| Anyone | nothing | `/api/health` (`{"ok": true}`), `/api/taxonomy`, `/api/playbooks`, static files. |

Cookie-authenticated state changes and every websocket check the `Origin` (cross-site requests and cross-site websocket hijacking are refused). Pages send `Referrer-Policy: no-referrer` (the guest token is in the URL), a CSP, `X-Frame-Options: DENY` and `nosniff`. Access logs show `token=***`, `t=***`, `opening=***`.

**For scripts (and the swarm harness)**

```bash
TOKEN=$(grep ^ARBIO_STAFF_TOKEN= .env | cut -d= -f2-)          # or the one printed at startup
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/tickets
# mint a guest link (staff only); returns {"booking_code", "token", "url", "expires_at"}
curl -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"booking_code": "rsv-3eeb36b503f1"}' http://127.0.0.1:8000/api/guest-link
# or offline, with the same ARBIO_LINK_SECRET as the server (in .env):
.venv/bin/python -m app.security guest-link rsv-3eeb36b503f1 --token
```

- Staff REST: `Authorization: Bearer $TOKEN`. Staff ops feed: `ws://127.0.0.1:8000/ws/ops?token=$TOKEN`.
- Staff phone-line call (any booking, or none for an unknown number): `ws://127.0.0.1:8000/ws/call?token=$TOKEN&booking=rsv-...&mode=text&opening=...` (or `&standby=1`, then send `{"type": "start", "mode": "text", "opening": "..."}`). Staff calls get every event (tools, Decision 1, notes).
- Guest REST: header `X-Guest-Token: <guest token>` (or `?t=<guest token>`), e.g. `GET/POST /api/messages/<that booking>`, `GET /api/guest`.
- Guest call: `ws://127.0.0.1:8000/ws/call?t=<guest token>&mode=text&standby=1` (`token=` works too; `booking=` may be left out and must match if given). Guest calls get no internal events (no tool results, Decision 1, supervisor notes or security flags). Guest feed: `ws://127.0.0.1:8000/ws/guest?t=<guest token>`.
- Swarm: `SWARM_STAFF_TOKEN=$TOKEN SWARM_GUEST_TOKEN_CMD='.venv/bin/python -m app.security guest-link {booking} --token'`. For many parallel guest conversations from one machine raise `ARBIO_MAX_SESSIONS_PER_IP` / `ARBIO_MAX_LIVE_SESSIONS`.

**Limits (code, not prompts)**

- Live sessions: 16 at once (`ARBIO_MAX_LIVE_SESSIONS`); per guest link 3 per booking and 8 per IP. Standby (pre-connected) sessions close after 180 s, calls after 300 s without a guest turn or 30 min in total; the guest page re-warms only while visible, at most 5 times.
- Sizes: request body 64 KB, message/opening 2000 characters, websocket text frame 8 KB, audio chunk 64 KB and 60 chunks/s.
- Rates: unauthenticated and guest REST 240/min per IP; guest messages 6/min and 60/h per booking; 3 code resets/remote unlocks per booking per hour; web search 8 per conversation, 6 per guest per hour in the back office, 30/min overall (cached 10 min, 8 s timeout, 5 results); replay start once per 3 s; analytics reload once per minute (page data cached 5 s).
- Tools: 80 per conversation and 12 per guest turn (live); 6 per step and 24 per event (case worker). Case-worker queues hold 50 events per guest and are removed after 5 idle minutes; event-hub queues are bounded and slow subscribers dropped.
- Business rules: goodwill at most EUR 75 per booking in total, across all its cases (checked under a lock); stay changes and services are booked only after the matching check in the same conversation, prices computed on the server, quantities 1-10; nothing is sent to or changed in a flat unless the guest is in house (live tools, case worker, scheduler); Mia cannot close another guest's case or a case a colleague owns; `transfer_to_human` is guarded.

**Data that never leaves, or is reduced**

- Door and key-box codes never leave the server on any endpoint, tool result, model context, memory tree, handoff summary, decision log or ClickHouse row (known codes and "code: 1234"-style text are replaced by `[code withheld]`).
- Other guests: `check_wider_problem` says "another guest in the same building reported no hot water today at 09:10" (no names, flats or text); calendars and alternatives show availability, not people; other guests' names, emails and phones are removed from anything sent to Gemini or Tavily.
- Guests see the teams' work only as guest-safe steps ("Our maintenance team takes care of it · today by 11:30"), in
  their language, deduplicated: never the internal task text, review tasks, probabilities, vendor names or other
  guests' names (`ticket_service.guest_steps`, `guest_title`), on the call sheet and on the reservation page.
- Unknown callers are verified: full name plus the reservation id, the phone or email on file, or flat name and arrival date. One booking per conversation, no switching.
- Guest text never enters a supervisor note: real notes carry a per-conversation random code, `ARBIO SUPERVISOR NOTE` markers are stripped from typed text, `opening` is sent as the guest's own words, `issue` must be a taxonomy label, back-office updates and web results are quoted data.
- Web search refuses queries that contain this guest's name, phone, email, wifi password, codes or booking id, and marks results as untrusted.
- ClickHouse: codes and passwords always masked; guest names, emails and phones pseudonymised unless `CLICKHOUSE_LOAD_PII=1`.
- Errors reaching a browser or a model are generic with a short reference (`ref 3fa9c2d1`); details are only in the server log, with secrets scrubbed.

## Files

- `app/live_agent.py`: the agent harness for one conversation. It connects the browser to Gemini Live, runs the tools, runs Decision 1 after every turn and applies the policy (notes, priority, tasks, handoff).
- `app/decision_engine.py`: Decision 1 questions (Arbio issue category, emotion, frustration, danger, request for a person, problem described) and the deterministic policy.
- `app/arbio_data.py`: data-pack tools for flat and stay context, wider problems, calendar, alternatives, stay changes and who can help today.
- `app/taxonomy.py`: Arbio's issue categories from the guest page mockup.
- `app/web_search.py`: Tavily search. Queries with the guest's personal data are refused, ids/phones/emails stripped; rate-limited, cached, results marked untrusted.
- `app/security.py`: staff token, signed guest links, rate and session limits, redaction of codes and third-party data, log redaction.
- `app/ticket_service.py`: SQLite cases, team tasks, actions and the live event hub.
- `app/scheduler.py`: the shared staff schedule (cleaners, technicians, priorities, bumping).
- `static/guest.html` is the guest page (Arbio design). `static/index.html` is the ops console.
- `tests/`: offline tests for the policy, the echo filter, stay changes, building scope, the staff schedule and security (`tests/test_security.py`) (`.venv/bin/python -m pytest -q tests`).

## Gemini Live notes (found while building)

- Send private notes (`send_client_content(turn_complete=False)`) only while the agent is speaking. Sent before the model answers, they freeze the session.
- On speakers the agent hears itself, so the mic sends silence while Mia is audible. Echo and `<no speech>` turns are dropped on the server.

## Simulated in this MVP

Dispatches, payment links, SMS and email sending, the phone transfer, and caller ID (a dropdown).

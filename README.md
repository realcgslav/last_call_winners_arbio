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

- http://localhost:8000/guest is the guest's reservation page with "Tell us what you need" (talk or write).
- http://localhost:8000 is the ops console: simulated phone call, emotion meter, Decision 1 readout and the live case board ("Clear all cases" resets it).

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
- `GET /api/analytics` returns the same as JSON. `POST /api/analytics/reload` reloads `data/`.

With `CLICKHOUSE_HOST` empty, analytics is off. If ClickHouse is down, Mia keeps working.

## How Mia works, for every problem

These rules were generalised from all 14 situations and `HOW_WE_WORK.md`, not tuned to single cases.

1. **Safety and vulnerable guests first:** danger means 112 and a person. Children, asthma, a guest locked out at night or a nearly empty phone raise the priority.
2. **Facts from tools, newest wins.** Systems disagree (old router notes, a washing machine marked "defekt", door codes that change monthly). The flat's own data beats old notes, and Mia says so honestly when a guest was told something wrong.
3. **Scope:** is it this flat, the building or outside? `check_wider_problem` looks at building notes (who runs the central systems), other guests' messages, the ops mailbox and nearby repairs. `web_search` (Tavily) looks for provider and area outages.
4. **Fix live, give relief now, always a time.** Most anger in the situations comes from silence ("Any news?"), so every promise becomes a team task with a due time.
5. **Hand the case to a team, not the guest to a person.** Property Management, the cleaning partner, Guest Experience and Central Ops get tasks, and Mia stays responsible.
6. **Stay changes, end to end:** `check_stay_change` and `book_stay_change` handle extension, late check-out and early check-in. The next and previous stays, the cleaning plan and the flat's cleaning duration decide what's possible. The price comes from the guest's nightly rate or the €30 extras. The cleaning is moved and the cleaning partner and Central Ops get their tasks.
7. **Money:** fix first, compensate second, within Mia's cap. Above it, Guest Experience decides. A review threat doesn't change the amount.
8. **Security (Arbio's rule):** no door codes, check-in instructions or payment details on the phone. They go by SMS or email (`send_access_instructions`) or via the reservation page.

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

## Files

- `app/live_agent.py`: the agent harness for one conversation. It connects the browser to Gemini Live, runs the tools, runs Decision 1 after every turn and applies the policy (notes, priority, tasks, handoff).
- `app/decision_engine.py`: Decision 1 questions (Arbio issue category, emotion, frustration, danger, request for a person, problem described) and the deterministic policy.
- `app/arbio_data.py`: data-pack tools for flat and stay context, wider problems, calendar, alternatives, stay changes and who can help today.
- `app/taxonomy.py`: Arbio's issue categories from the guest page mockup.
- `app/web_search.py`: Tavily search. Booking ids, phone numbers and emails are stripped from queries.
- `app/ticket_service.py`: SQLite cases, team tasks, actions and the live event hub.
- `static/guest.html` is the guest page (Arbio design). `static/index.html` is the ops console.
- `tests/`: offline tests for the policy, the echo filter, stay changes and building scope (`.venv/bin/python -m pytest -q tests`).

## Gemini Live notes (found while building)

- Send private notes (`send_client_content(turn_complete=False)`) only while the agent is speaking. Sent before the model answers, they freeze the session.
- On speakers the agent hears itself, so the mic sends silence while Mia is audible. Echo and `<no speech>` turns are dropped on the server.

## Simulated in this MVP

Dispatches, payment links, SMS and email sending, the phone transfer, and caller ID (a dropdown).

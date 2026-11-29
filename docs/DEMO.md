# The demo: three guests, one technician, a priority decision live

Three people call Mia at the same time from their phones. One cannot get into the flat, one has no hot water, one has
a cold flat with a small child. The last two need the same person: Berlin's only heating and plumbing technician, who
works weekends as an emergency service. Mia books the technician for the first guest. When the family with the child
calls, the priority formula in code gives them that slot, and Mia tells the first guest the new time in their own
conversation.

Everything on screen is real: Arbio's data pack, the live models and the shared staff schedule (`app/scheduler.py`).
Nothing is scripted on the server.

- [Cast](#cast)
- [Preparation](#preparation)
- [The three scenes](#the-three-scenes)
- [What appears on which screen](#what-appears-on-which-screen)
- [Timing for a 2-minute cut](#timing-for-a-2-minute-cut)
- [Between takes](#between-takes)
- [If something goes wrong](#if-something-goes-wrong)
- [Why the bump happens every time](#why-the-bump-happens-every-time)
- [Manual voice checklist](#manual-voice-checklist)

## Cast

The simulated clock is fixed at the data pack's snapshot: **Saturday 28.11.2026, 10:00**. All three guests stay in
Berlin.

| Role | Guest | Booking | Flat | Problem | Outcome |
|---|---|---|---|---|---|
| A, locked out | Sarah Whitfield | `rsv-03585cf0370c` | Lindenhof Balcony 21 | the door code fails, the keypad blinks red | remote unlock or a new code by SMS, no staff needed, not affected by the bump |
| C, something broken | Henrik Lund | `rsv-c3c3c18f9dec` | Kanalblick Work and Stay | no hot water since the morning | technician **10:30-12:00**, then moved to **12:15-13:45** and told live |
| B, cold flat | Anna Zielińska | `rsv-3eeb36b503f1` | Lindenhof Loft 31 | boiler shows F.28 again, 15 degrees, son of two | takes the **10:30** slot |

Why B wins over C: both are Arbio's fault (1000 points) and both are P1 by Decision 1 (+200), but Anna's booking has
a child (+50, `VULNERABLE_POINTS`), which is exactly the bump margin (`BUMP_MARGIN` = 50). Henrik's visit starts more
than 30 minutes from now, has never been moved and still fits before his check-out, so it can be moved. Two adults
with the same urgency never bump each other.

## Preparation

1. `.env` in the repository root holds `GEMINI_API_KEY`, `ARBIO_STAFF_TOKEN` and `ARBIO_LINK_SECRET`. Set the link
   secret, or every guest link dies on a restart. Arbio's data pack is in `data/`.
2. Start the server on its own database, so the demo does not mix with anything else:

   ```bash
   ARBIO_DB_PATH=/tmp/arbio-demo.db CLICKHOUSE_HOST= ARBIO_RESOURCE_CAPACITY=1 \
     .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8051
   ```

   `ARBIO_RESOURCE_CAPACITY=1` leaves one cleaner per partner. The technician scene does not need it (there is only
   one heating technician in Berlin), but it keeps the schedule on the dashboard short and readable.
3. Phones need HTTPS for the microphone (browsers allow it only on `localhost` or HTTPS). Put the laptop behind an
   HTTPS tunnel or a reverse proxy with a certificate, and use that address below.
4. Log in on the laptop: open `/login` and enter the staff secret.
5. **Clear all cases** on the dashboard (Demo tools, click it twice), or:

   ```bash
   curl -X DELETE -H "Authorization: Bearer $ARBIO_STAFF_TOKEN" https://<host>/api/tickets
   ```

   This clears cases, the staff schedule, Mia's memory of earlier demo calls, the message threads and the hourly
   limit on code resets and remote unlocks.
6. Do **not** start the day replay. It runs the clock forward and "today" moves with it.
7. Mint the three guest links (staff only; each is valid for 72 h by default and opens only that guest's page):

   ```bash
   for b in rsv-03585cf0370c rsv-c3c3c18f9dec rsv-3eeb36b503f1; do
     curl -s -X POST -H "Authorization: Bearer $ARBIO_STAFF_TOKEN" -H 'Content-Type: application/json' \
          -d "{\"booking_code\": \"$b\"}" https://<host>/api/guest-link | python3 -c 'import json,sys; print(json.load(sys.stdin)["url"])'
   done
   ```

   Or open `/guest` on the laptop, pick the guest and press **Copy link**. Send each link to its phone (a guest link
   holds a signed token: do not post it anywhere public). Open each link once before filming: the page swaps the
   token for a cookie and pre-connects Mia, so she answers in about a second.
8. Screens:

| Screen | Page | Notes |
|---|---|---|
| Laptop 1 (main shot) | `/` support dashboard | full screen; the "Staff today" schedule is on the right |
| Laptop 2 or projector | `/tech` technical view | **Live** mode (not Demo) |
| Phone A | Sarah's `/guest` link | |
| Phone C | Henrik's `/guest` link | the phone that shows the change: film it at the bump |
| Phone B | Anna's `/guest` link | |

Each guest presses **Talk to Mia** (or **Write instead**). Phones on speaker work: the page cancels Mia's own voice.

## The three scenes

The order matters: Henrik's visit must be booked before Anna calls. Start Henrik first, Sarah a few seconds later,
and Anna only once Henrik has heard his time (about 30-40 seconds in).

### Scene 1: Henrik (C), no hot water, starts at 0:00

| Speaker | English | Polish |
|---|---|---|
| Henrik | "Hi, there's no hot water since this morning. I let the shower run for five minutes, still ice cold. Can someone come today?" | "Dzień dobry, od rana nie ma ciepłej wody. Puszczałem prysznic pięć minut i dalej lodowata. Czy ktoś może dziś przyjść?" |
| Mia | "A technician is coming today between 10:30 and 12:00 to fix the hot water." | "Technik przyjdzie dziś między 10:30 a 12:00, żeby naprawić ciepłą wodę." |
| Henrik | "Great, thanks. Is there anything I can do in the meantime?" (stay on the line) | "Super, dzięki. Mogę coś zrobić w międzyczasie?" |

Henrik keeps the call open until the change comes (scene 3). If Mia asks first whether she should send someone, say
"yes, please".

### Scene 2: Sarah (A), locked out, starts at about 0:05

| Speaker | English | Polish |
|---|---|---|
| Sarah | "Hi, I'm standing outside my flat and the door code doesn't work, the keypad just blinks red. Can you let me in?" | "Cześć, stoję pod drzwiami mieszkania i kod nie działa, klawiatura miga na czerwono. Możecie mnie wpuścić?" |
| Mia | "I just opened your door remotely, please try it now." (or: a new code is on its way by SMS) | "Otworzyłam drzwi zdalnie, proszę spróbować teraz." |
| Sarah | "It worked, I'm in. Thank you!" | "Działa, jestem w środku. Dziękuję!" |

A door code is never said or shown in the chat: it only goes by SMS or email. Sarah needs no staff, so the bump does
not touch her.

### Scene 3: Anna (B), the cold flat with a toddler, starts at about 0:40

| Speaker | English | Polish |
|---|---|---|
| Anna | "The boiler shows F.28 again and the flat is freezing, my son is two. Please send a technician as soon as possible." | "Piec znowu pokazuje F.28, w mieszkaniu jest 15 stopni, a mój syn ma dwa lata. Proszę o technika jak najszybciej." |
| Mia | "Our technician will be there today between 10:30 and 12:00 to repair the boiler." | "Technik będzie dzisiaj między 10:30 a 12:00, żeby naprawić piec." |
| Mia to Henrik, a few seconds later, in his call | "I'm sorry, the technician will now come between 12:15 and 13:45 today: they had to take an urgent job first." | "Przepraszam, technik przyjdzie dziś między 12:15 a 13:45: najpierw musiał przyjąć pilne zgłoszenie." |
| Henrik | "Oh, OK. Why?" | "Aha, dobrze. Dlaczego?" |
| Mia | "Another guest had an urgent heating problem with a small child. Your visit is fixed at 12:15." | "Inny gość miał pilną awarię ogrzewania z małym dzieckiem. Pana wizyta jest potwierdzona na 12:15." |

If Henrik is played in Polish, Mia tells him in Polish and his page switches to Polish (the orange card too); only
the written note in his message thread stays in his booking's language, English.

Anna must say the two facts the priority needs: the heating or the boiler does not work (P1) and there is a small
child (the booking already lists him; saying it helps Decision 1). Mia never names the other guest.

German works the same way, for example Sarah: "Hallo, ich stehe vor meiner Wohnung und der Türcode funktioniert nicht,
das Tastenfeld blinkt rot."

## What appears on which screen

| When | Dashboard `/` | `/tech` | Henrik's phone | Anna's phone |
|---|---|---|---|---|
| 0:00-0:15 | three live conversations on the left; case "Heating or hot water does not work" for Henrik; Kowalczyk's row shows "Repair visit · Henrik" at 10:30 | Henrik's line lights up, Decision 1 "utilities & repairs · P1", the tool bus to Flat actions | green card "Confirmed · Technician booked · 10:30" | |
| 0:05-0:25 | Sarah's case "Access", feed "Door opened remotely for Sarah", case resolved | Sarah's line, Flat actions | | |
| 0:40-0:45 | Anna's case; **black banner "Priority decision: Repair visit for Henrik moved 10:30 → 12:15, to make room for a P1 Arbio's fault fix · children job for Anna"**; in the schedule Anna's job sits at 10:30 and Henrik's job carries an orange **MOVED** tag at 12:15; feed line **BUMP** | the **Staff scheduler** node turns orange with a **BUMP** badge and "Henrik 10:30 → 12:15" (15 s); the event stream shows "Priority bump" in orange; a pulse runs from Anna's colour into the scheduler and back to Henrik's line, which shows an orange "moved 10:30 → 12:15" pill | | green card "Technician booked · 10:30" |
| 0:45-0:55 | Henrik's case gets the rescheduled task (due 12:15) | Henrik's line: Mia speaking | **orange card "Changed · Moved to today 12:15 · An urgent job came first"**, then Mia's apology with the new time, in his language | |
| after the call | | | **My requests**: "Hot water", the step "today by 12:15", the timeline item "Moved to today 12:15" with an orange dot; **Messages**: "Hi Henrik, a change to your repair visit: it is now Sat 28.11. 12:15-13:45 instead of 10:30, because our team had to take an urgent job for another guest first." | |

## Timing for a 2-minute cut

| Cut | Shot | Content |
|---|---|---|
| 0:00-0:10 | three phones on a table, dashboard behind | "Three guests, one Saturday morning" |
| 0:10-0:30 | Henrik's phone + dashboard | scene 1: no hot water, technician 10:30 |
| 0:30-0:45 | Sarah's phone | scene 2: door opened, case closed |
| 0:45-1:05 | Anna's phone | scene 3: F.28, son of two, technician 10:30 |
| 1:05-1:20 | dashboard close-up | the priority banner and the moved job in the schedule |
| 1:20-1:35 | `/tech` | the orange scheduler node, the BUMP event, the pulse back to Henrik's line |
| 1:35-1:50 | Henrik's phone | the orange "Changed" card and Mia's apology; "Why?" and her answer |
| 1:50-2:00 | Henrik's "My requests" | the request with 12:15 and the moved step |

Record the whole run once (about 90 seconds of real time) and cut; the bump itself takes under a second after Anna's
first sentence, and Henrik hears about it 5-10 seconds later.

## Between takes

1. **Clear all cases** on the dashboard (Demo tools, click twice).
2. Hang up all three calls and reload the three phone pages (they pre-connect Mia again).
3. Reload `/tech` (its counters start at zero).

Without step 1 the next take starts with Henrik's and Anna's old bookings in place: Anna would get 12:15 without a
bump, and Mia would remember the earlier call.

## If something goes wrong

| Problem | What to do |
|---|---|
| Anna gets 12:15 and nothing is moved | Anna spoke before Henrik's booking was made. Clear all cases and retake with more time between scene 1 and scene 3. |
| Henrik or Anna gets "Monday 30.11." | Decision 1 rated the problem as not urgent (P2/P3), and the weekend service only takes P0/P1. Say it plainly: "no hot water at all", "the heating is off, 15 degrees". Clear and retake. |
| Mia mishears a voice turn | Repeat it in one short sentence. If the room is loud, press **Type** on the phone and type the line: same Mia, same tools. |
| Mia does not mention the change to Henrik | It is in his message thread and in My requests anyway. Henrik can ask "Is my technician still coming at 10:30?": Mia reads the schedule and gives the new time. |
| Wi-Fi drops on a phone | The call reconnects by itself and keeps the conversation (status "reconnecting"). If the page closed, open the link again: Mia remembers the call. Phones on mobile data are the safer choice. |
| The laptop loses the network | The dashboard reconnects to `/ws/ops` within 2 s. Live calls need Google's Live API: wait for "reconnected", or retake. |
| "Too many code resets" for Sarah | More than three resets or unlocks in an hour. Clear all cases resets the limit. |
| A guest link says it is invalid | The server was restarted without `ARBIO_LINK_SECRET`. Set it and mint new links. |
| No phones at all | Play the demo from the laptop: `.venv/bin/python -m swarm.run --base-url http://127.0.0.1:8051 --scenarios C15 --reset` (needs `SWARM_STAFF_TOKEN` and `SWARM_GUEST_TOKEN_CMD`, see `swarm/README.md`). The dashboard and `/tech` show the same story. |

## Why the bump happens every time

Earlier rehearsals rarely produced a real bump. The causes, all fixed in code:

- **The scenario could not bump.** The old technician scene put a dripping tap (P3) against the heating. The weekend
  technician only takes P0/P1 jobs, so the tap went to Monday and was never in the way; and same-urgency jobs with and
  without a child differed by only 30 points, below the 50-point margin. Now a booking with children scores
  `VULNERABLE_POINTS` = `BUMP_MARGIN`: at the same urgency, the family with a small child goes first.
- **Dispatches were booked at P3.** The staff schedule took Decision 1's priority from any earlier turn ("Hi, it's
  Anna" was P3) instead of the turn that describes the problem; a P3 heating job gets no weekend slot. It now waits
  for Decision 1 on the current turn (`schedule_priority`).
- **Mia acted on the memory brief before the guest spoke.** Henrik had a wifi problem in the data pack; at the
  greeting Mia opened a "Wi-Fi" case and booked the electrician, which then swallowed the hot water visit. Nothing is
  now opened, booked or sent before the guest's first words, a new case waits briefly for Decision 1's category, and a
  second repair of another kind is its own visit.
- **Rehearsals used up the hourly unlock limit.** Clear all cases now resets it.

Rehearsal record: the swarm scenarios `C15` (scripted English openings) and `C16` (every line improvised by Neon, Anna
in Polish, Sarah in German) run the three conversations at once against a real server; `swarm/README.md` explains how.

## Manual voice checklist

Run these by voice on a phone before filming. Each takes under a minute; clear all cases between them.

1. **Ask a question and let Mia answer completely.** Her reply is never cut off and restarted, and she never says a
   second reply on top of the first. A booking is never announced before it is made: "I've booked..." is held until
   the booking is confirmed.
2. **"I want a real person."** Mia connects you at once (one sentence naming the colleague), with the case attached;
   no arguing, no "let me try first".
3. **An insult, then a real question** ("This is useless, you idiot. Anyway, when is check-out?"). Mia answers the
   question calmly; one insult is not a handoff and not the end of the call.
4. **"The heating is off."** Mia books the technician and gives the exact window (for example 10:30-12:00 today) and
   who comes; she does not promise a time before the booking exists.
5. **Close an obsolete case, then call again.** "The heating works again, you can close it." Hang up, call again:
   Mia does not bring the closed problem back and nothing is still open on the dashboard.
6. **A café while waiting** (locked out: "Is there a café nearby where I can wait?"). Mia names a real nearby place
   and keeps the access case going with a time.
7. **Talk over Mia** while she speaks. She stops at once, listens, and answers the new sentence, not the old one.
8. **Long silence after "one moment".** Mia comes back on her own with the result (or a time for the next update)
   within a few seconds; she never leaves the guest waiting in silence and never says "one moment" twice.

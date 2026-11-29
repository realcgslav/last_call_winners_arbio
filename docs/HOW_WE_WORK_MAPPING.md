# HOW_WE_WORK.md → code → tests

Every rule and template of Arbio's process guide, where the code enforces it, and the test that checks it. The guide
itself is data in `app/process/guide.py`. It reaches both models for the routed problem type: the live system
prompt gets the 7 rules, the routing note gets the template Decision 1 picks (`process_template`), and the case worker
prompt gets the same template (`CaseWorker.process_note`).

Tests: `tests/test_how_we_work_rules.py` (R), `tests/test_how_we_work_templates.py` (T, flows),
`tests/test_how_we_work_gates.py` (both channels' gates), `tests/test_promise_ledger.py`.

| Guide item | Enforced in | Test |
|---|---|---|
| R1 Fix first, compensate second | credit only after an offer and a yes (`app/call/tools.py` run_flat_action), the amount from the problem (`compensation_gate`); handing over is not a step (`transfer_allowed`) | `test_goodwill_must_be_offered_then_accepted`, `test_R5_live_credit_…` |
| R2 Hand over to a team, Guest Communication stays responsible | `process/handover.py` `duty_role`, `TicketSystem.escalate_ticket_to_human` (owner team stays Guest Communication, task for the role's team) | `test_R2_handover_goes_to_a_team_role…`, `test_handoff_and_stay_change_cards` |
| R3 Urgent at once, high 2 h, medium same working day, low 24 h | `process/sla.py` `sla_due` (P0/P1 urgent, P2 high, P3 medium, P4 low); case SLA recomputed on every priority change (`TicketSystem.sla_for`); chasing repeats by priority (`CaseWorker._chase_booking`, `sla.chase_interval`) | `test_R3_*` |
| R4 Done only when the fix is confirmed and the guest told; a refund does not close | `process/closing.py` (one check for `close_cases` and the worker's `update_case`); closing keeps money and key tasks (`KEEP_AFTER_CLOSE`); the promise ledger (`process/promises.py`) | `test_R4_*`, `test_T6_backup_key…survives_closing`, `test_promise_ledger.py` |
| R5 Compensation by how bad × how long; GC limit, Guest Experience above, senior + Finance for very large; review threat changes nothing | `process/compensation.py` `assess`, `approver`, `request_approval`; live `compensation_gate` refuses more than the guide amount | `test_R5_*` |
| R6 Owners only via Property Management; written consent over budget / for changes | `process/handover.py` `is_owner` blocks `contact` on both channels; `process/repairs.py` `report` (over budget → consent task for PM) | `test_R6_neither_channel_contacts_the_owner`, `test_T7_over_budget_…` |
| R7 Nights and weekends | `sla.TEAM_HOURS` (Mon–Fri teams get Monday due times), weekend technicians only P0/P1 (`scheduler._window_ok`), `sla.night_promise` in both prompts, `sla.weekend_decider` | `test_R7_*`, `test_a_non_urgent_repair_waits_for_monday…` |
| T1 Late check-out | `process/stays.py` `request` → `answer` (requested until the partner answers; the yes moves the cleaning in the staff schedule via `cleaning_overrides`, blocks an afternoon, payment link only then); `tick` answers the guest the same day | `test_T1_*` |
| T2 Early check-in | `arbio_data.check_stay_change` (price `ARBIO_EARLY_CHECKIN_EUR`, labelled not settled); `stays.ready_message` on the cleaner's "Finished" (`CaseWorker.cleaning_finished`) | `test_T2_*` |
| T3 Extension | `stays.request` (Central Ops: platform, else a new booking by hand), `stays.answer` removes the departure cleaning | `test_T3_*` |
| T4 Parking | `process/parking.py` `check`, `hold`, `paid`, `tick` (reminder, release); staff `POST /api/process/{booking}/parking-paid` | `test_T4_*` |
| T5 Baby cot / item | `process/items.py` `request` (flat and building storage, free partner job; essential items: Guest Experience on weekdays, Guest Communication on weekends) | `test_T5_*` |
| T6 Cannot get in | remote unlock / new code (`execute_flat_action`); `process/access.py` `use_backup_key` (key job until `key_returned`, `key_tick`), `no_way_in` (on call / locksmith task + a held move that must be offered), `moves.decline` full refund; child locked inside is in the danger question (`decision_engine`) | `test_T6_*` |
| T7 Something broken | `process/repairs.py`: `missing_remote_try` (both channels), `visit` (urgent now; less urgent after departure unless the guest agrees; a no means nobody enters), `due_by`, `record_job` (type, description, priority, due, PM decision within budget), `report` (owner consent, close, reopen) | `test_T7_*` |
| T8 Wifi | the guide's 5 steps in the template; `repairs.wifi_priority` (work stays of 3+ nights at least P2); weekend → Monday via the scheduler | `test_T8_*` |
| T9 Flat not clean | `process/cleaning.py` `ask_partner` (on a housekeeping dispatch on arrival day), `decision` (quick clean needs a time + luggage + café tip; move held, same building first; neither → full refund + Guest Experience) | `test_T9_*` |
| T10 Move / double booking | `process/moves.py` `hold` (move only if not fixable within 1–3 h; the guide's ranking `arbio_data._move_rank`, guests and beds), `offer` (only after a hold, downgrade said), `confirm` (only after an offer and a yes; Central Ops both cleanings + block, PM told, check-in details by hand), `decline`; daily check `moves.double_bookings` (`CaseWorker.daily_double_booking_check`) | `test_T10_*` |
| T11 Building emergency | `process/emergency.py`: danger → `call_pm_lead`; `report` (danger answer + building or flat); `due_actions` (5 min first message, 30 min updates, 15 min call again, 60 min PM lead, end of night shift); worker 45-minute pause lifted while open; `touches_building_system` blocks Arbio staff on heating/hot water/lift/wiring | `test_T11_*` |

## Where the guide is not settled: our defaults

| Open point in the guide | Default (setting) |
|---|---|
| Early check-in free or paid | `ARBIO_EARLY_CHECKIN_EUR=30`; Mia says it as the current price |
| How long the empty flat stays blocked after a move | `ARBIO_EMPTY_FLAT_BLOCK=stay` (until the original departure) or a number of nights |
| May Guest Communication start a move before Guest Experience agrees | yes, Guest Experience gets a review task; `ARBIO_MOVE_NEEDS_GX=1` makes confirm wait |
| Who assigns a repair job to a technician | the staff schedule books the person; Property Management gets the decision task |
| Money amounts (left out by the guide) | `ARBIO_AI_CREDIT_LIMIT_EUR=75`, `ARBIO_GX_LIMIT_EUR=300`, `ARBIO_REPAIR_BUDGET_EUR=250`, `ARBIO_PARKING_EUR_PER_NIGHT=15`, severity shares in `compensation.py`. All are assumptions. |
| "At once" | 5 minutes for danger, 15 minutes for other urgent cases |

## Deviations and what is simulated

- **Photos (T9):** guests cannot send photos on any of Mia's channels: voice, chat and the guest page have no upload. So Mia
  does not ask for them; the cleaning partner photographs the flat when it arrives (that is part of its decision task).
- **Simulated:** payment links, SMS, door unlocks, calls to the building management or the Property Management lead,
  platform extensions and refunds. Each one is a case event or a team task, never real money or a real message. The parking calendar
  comes from the flats' garage spaces in the data pack.
- **Wifi step 3 (neighbouring flat's wifi):** it is in Mia's process note only. The data pack has no list of shared networks.

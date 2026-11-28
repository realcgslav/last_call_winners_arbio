# Arbio · From Guest Problem to Fixed

Data pack for the Arbio track at BIG BERLIN HACK, 28 and 29 November 2026.

Arbio rents out furnished apartments to travellers and business guests. When a guest has a problem, it often ends up with a person who reads the whole conversation, opens tickets, sends them to the right teams and then has to keep track of all of them. This pack gives you a small, made up version of our world so you can build something that does better.

**Everything here is invented.** The apartments, guests, colleagues, owners, codes and messages do not exist. The *shape* of the data is close to our real systems: field names, values, IDs and how things link.

## What is in here

| File | What it is |
|---|---|
| `data/units.json` | 10 apartments in Berlin and Vienna |
| `data/properties.json` | Cities, properties and buildings above the units |
| `data/reservations.json` | About 100 reservations around the snapshot date, from Airbnb, Booking.com, Expedia, Vrbo and direct bookings |
| `data/conversations.json` | Guest chats, each with its messages: from the guest, from the automatic replies and from our team |
| `data/knowledge.json` | Knowledge entries written by the team |
| `data/people.json` | Teams, colleagues, cleaners, technicians and owners, with languages and when they are available |
| `data/cleaning_and_repairs.json` | The plan cleaners and technicians work from: departure cleanings, extra cleanings and repairs, with their notes |
| `data/smart_locks.json` | Lock devices and the access codes per reservation |
| `data/emails.json` | The shared ops mailbox |
| `data/situations.json` | 14 example situations (same as `SITUATIONS.md`) |
| `data/_meta.json` | Snapshot time and counts |
| `SITUATIONS.md` | The example situations, readable |
| `HOW_WE_WORK.md` | How we handle some common cases today, and which teams take part |

## No tickets in here

There are no tickets in the data. How a guest problem becomes a ticket, who owns it, how it is split into work, how it changes when something new happens and when it is done: that is up to you.

`HOW_WE_WORK.md` shows how we do some of it today, so you know which teams exist and who usually does what. It is a starting point, not the answer.

## The snapshot

The data is a snapshot taken on **Saturday 28 November 2026 at 10:00 (Europe/Berlin)**. Everything that happened before is in the files. Some guests are in their apartments right now, some leave today, some arrive today.

Each situation in `SITUATIONS.md` says **what is going on** at 10:00 and **what can still happen** after 10:00: new guest messages, a technician calling back, a new booking coming in, a lock running out of battery. Every event has a time, so you can replay a day and test how your system reacts when things change. Events that start with "If" only happen if someone acts, or does not.

The situations do not tell you everything. The data holds more than the text says.

## The challenge, in short

Fix the guest's problem without a person if you can. When you cannot, take the grunt work off the person who steps in, and chase the fix through the teams until it is actually done.

The three layers from the track text are a suggestion, not a rule:

1. Solve the guest problem without a person (chat or voice).
2. Help the person who takes over (listen, suggest, look things up).
3. Manage everything behind the problem (tickets that know who still has to do what, and change when something new happens).

Pick one, combine them, or solve the problem from a different angle. There is no expected output, and you do not have to use every file or every situation.

## What is not in here

**All the rules for what to do.** `HOW_WE_WORK.md` has a few examples. Most of it lives in people's heads. Our mentors on site handle these cases every day. Ask them how it really works.

## How the files connect

```
city ─ property ─ building ─ unit            (properties.json + units.json, linked by pmsId / parent)
                               │
                               ├─ reservation          reservation.unitResourceId = unit.resourceId
                               │     ├─ conversation   conversation.reservationResourceId
                               │     ├─ access codes   smart_locks.accessCodes[].reservationResourceId
                               │     └─ cleaning       cleaning_and_repairs[].reservationResourceId (departure cleaning)
                               │
                               ├─ repairs              cleaning_and_repairs[].unitResourceId (department "maintenance")
                               │
                               ├─ knowledge            knowledge[].links[].resourceId (unit, property or city)
                               │
                               └─ locks                checkInSteps[].lock.smartLockResourceId = smart_locks.devices[].resourceId
                                                       (check-in steps sit on the unit, the building and the property)

people:  knowledge[].latestRevision.createdBy = people[]._id
         messages[].sentBy and cleaning_and_repairs[].assignees use the person's name
emails:  not linked by id. Like real mail, they name addresses, flats and people in plain text.
```

**Inheritance.** A unit inherits fields from its building, property and city, and its own values win. In the files they are stored per layer, like in our database. Example: the check-in steps of a Lindenhof unit come from the property (gate), the building (house door) and the unit (apartment door).

**IDs.** Resource IDs are a prefix plus 12 hex characters, for example `unt-a80ad179fd0b`. Prefixes: `cty` city, `prp` property, `bld` building, `unt` unit, `rsv` reservation, `sml` smart lock, `slc` access code, `cis` check-in step, `acm` access method, `ame` equipment or amenity, `kne` knowledge entry. People have MongoDB style ObjectIds (`_id`).

## Useful values

- `reservation.lifecycleState`: `booked, confirmed, pre_checkin, during_stay, post_checkout, completed, cancelled, expired, no_show`
- `reservation.paymentState`: `pending, awaiting_charge, payment_invalid, charge_failed, partially_paid, paid, refunded, partially_refunded`
- `reservation.channelName`: `airbnbOfficial, bookingcom, expedia, homeaway` (Vrbo), `direct`
- `reservation.sourcePms`: `channel_manager`. Bookings from all channels come together in one booking system, called a channel manager.
- `messages[].sentBy`: `Auto-reply` is the automatic replies, `Arbio (automatic message)` is the booking confirmation and the check-in message, anything else is a colleague.
- `unit.equipmentAndAmenities[].status`: `operational, out_of_order, maintenance, not_available, to_be_replaced`
- `smart_locks.devices[].provider`: `vendor_a` are pin pads at gates and house doors, `vendor_b` are smart locks with a keypad on apartment doors. Only `vendor_b` runs on batteries.
- `cleaning_and_repairs[].department`: `housekeeping, maintenance`. `status`: `not_started, finished`

## Who is who

- **Guest Communication** (`guest_comm_de_at`) answers guests in all channels. Shifts from 07:00 to 23:00. At night one person is on call by phone.
- **Property Management** (`property_management_de` for Berlin, `property_management_at` for Vienna) is the local team on the ground: owners, technicians, cleaning partners, visits.
- **Guest Experience** handles compensation, refunds and reviews.
- **Central Ops** handles calendars, availability, relocations and the listings on Airbnb, Booking.com and Expedia.
- **FinOps** handles payments and deposits.
- **Cleaning partners** (CleanCrew in Berlin, Sauber & Co in Vienna) clean after every departure.
- **Technicians** are external companies.
- **Owners** own the apartments. Arbio runs them.
- **Building management** (Hausverwaltung) runs the common parts of a building, like central heating, the house door or the garage. It is not Arbio and not the owner.
- **Automatic replies** answer guests from the unit data and the knowledge entries. When they are not sure, they hand the chat over to Guest Communication.

## Words we use

- **Case**: our word for a ticket.
- **Check-in guide**: the automatic message with codes and steps, sent two days before arrival.
- **Channel manager**: the booking system where reservations from all channels come together.
- **Cleaning and repair plan**: where cleanings and repairs are planned for cleaners and technicians.

## Known messiness (on purpose, and also real)

- Knowledge entries are written by different people, in English and German, and some of them are out of date.
- The same fact can be stored in several places, and the places do not always agree.
- Important information sometimes arrives outside the systems, for example by email.

## Simplifications

- Reservations show only the current version. In our system every change writes a new row.
- `emails.json` and the "what can still happen" events do not exist in our systems. They stand for the world around them.
- Some detail objects (extras, pet fee) are shortened.
- A few fields were added to make the pack easier to use and are not in our schema: `messages[].sentBy`, `pricing.accommodation`, `pricing.nightlyRate`, `pricing.extras`, `guest.preferredLanguage`, `operationalData.guestNotes`, `operationalData.invoiceTo`, `cancelledAt`, `cleaning_and_repairs[].reservationResourceId`, `cleaning_and_repairs[].assignees`, `cleaning_and_repairs[].notes`, `smart_locks.devices[].lastSeenAt`.
- `smart_locks.accessCodes` is simplified. In our system access codes are managed per lock provider.

## About the knowledge entries

They are notes written by colleagues over time. Some say how one person handled something once. They are not a rulebook, and they are not always right.

## Contact data

All names, emails and phone numbers are made up. Guest emails use relay addresses like the booking channels do. Phone numbers come from ranges reserved for film and TV (Germany, UK, US, France, Ireland, Sweden) or cannot be dialled. Please do not try to call or email anyone from this pack.

## Questions

Ask us on site or in the Arbio channel on Discord.

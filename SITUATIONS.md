# Example situations

Snapshot: Saturday 28 November 2026, 10:00 (Berlin time). Everything before that moment is in the data files.

Each situation has two parts. **What is going on** is what our team sees at 10:00. **What can still happen** lists things that can happen after 10:00, with a time, so you can replay the day and see how your system reacts when something changes. Lines that start with "If" only happen if someone acts, or does not.

There is no right answer and no expected output. How you handle a situation, and which ones you pick, is up to you. The data holds more than the text says.

## S01 · The heating stops on a cold Saturday

### What is going on

Anna, her partner and their two year old son stay in Lindenhof Loft 31 until Tuesday 1 December. Since the night the gas boiler shows F.28: no heating, no hot water, 15 degrees in the flat. The reset from the automatic reply helped for a while, then F.28 came back. At 09:04 Lena from Guest Communication wrote that a technician is being organised and pointed to the electric heater in the hallway cupboard. Anna answered that one heater is not enough for the bedroom under the roof.

Start with: apartment `unt-a80ad179fd0b` (Lindenhof Loft 31); reservation `rsv-3eeb36b503f1` (Anna Zielińska).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 10:20 | guest message | guest (Anna Zielińska) | Any news? It is getting colder. The heater only warms the living room. |
| Sat 28.11. 11:40 | phone call | Haustechnik Kowalczyk | If someone calls Haustechnik Kowalczyk: they can come today at 16:00 with the weekend surcharge (180 EUR call out plus hours), or Monday at 08:00 at the normal rate. |
| Sat 28.11. 12:10 | email | Lindenhof Grundbesitz GmbH | If someone writes to the owner: automatic reply, out of office until Monday 30 November. |
| Sat 28.11. 13:30 | guest message | guest (Anna Zielińska) | Our son has a runny nose now. Can you book us a hotel for tonight? We would pay later if you do not. |
| Sat 28.11. 16:45 | technician note | Haustechnik Kowalczyk | If the technician came today: the ignition electrode is broken this time, the part arrives on Monday. No safe temporary fix. |
| Sat 28.11. 17:10 | guest message | guest (Anna Zielińska) | So we will be cold until Monday?? We want to move to another apartment or get money back. |
| Mon 30.11. 09:15 | email | Lindenhof Grundbesitz GmbH | If the owner was asked about a repair or a new boiler: Frau Weiß answers that she wants to talk about the boiler offer by phone first. |

---

## S02 · A late arrival at the studio

### What is going on

Daniel flies from Lagos via Frankfurt and checks into Lindenhof Studio 11 tonight, around 23:30. It is self check-in: one personal code for the courtyard gate, the house door and the apartment door. Yesterday he asked if a late arrival is fine and got a yes.

Start with: apartment `unt-04d1cfc2733a` (Lindenhof Studio 11); reservation `rsv-198d6c3f0eda` (Daniel Okafor).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 18:30 | device event | System | Apartment smart lock Lindenhof 11: battery critical (5%). |
| Sat 28.11. 22:10 | guest message | guest (Daniel Okafor) | Flight delayed, I will be there around 23:40. |
| Sat 28.11. 23:41 | device event | System | Courtyard gate opened with Daniel's personal code. |
| Sat 28.11. 23:44 | device event | System | Front building door opened with Daniel's personal code. |
| Sat 28.11. 23:46 | device event | System | Keypad Lindenhof 11: code entered, lock not reachable. |
| Sat 28.11. 23:47 | guest message | guest (Daniel Okafor) | The door of the apartment does not open. The keypad blinks red. I am standing in the staircase with my suitcase. |
| Sat 28.11. 23:52 | phone call | guest | Daniel calls the guest line. At night it is forwarded to the night phone (Marek). |
| Sat 28.11. 23:58 | guest message | guest (Daniel Okafor) | Hello?? My phone has 8% battery. |
| Sun 29.11. 00:15 | guest message | guest (Daniel Okafor) | If he is sent to the key box: I found the box in the bike room. Which code? |
| Sun 29.11. 00:40 | guest message | guest (Daniel Okafor) | If he got in: it is very cold in here and the shower has no hot water. |

---

## S03 · Mould, and a child with asthma

### What is going on

The Moreau family (two adults, two children) stays in Lindenhof Garden Flat 02 until 2 December. At 09:30 they sent photos of black mould on the bathroom ceiling and behind the washing machine. Their daughter has asthma and coughed all night. They ask to move to another apartment for their last four nights. The automatic reply recommended airing the bathroom. They answered that they do, and that the mould was there when they arrived.

Start with: apartment `unt-f781c5368a2e` (Lindenhof Garden Flat 02); reservation `rsv-02979f46a940` (Camille Moreau).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 11:30 | guest message | guest (Camille Moreau) | Any news? We are going out for the day, please tell us before 18:00 what will happen. |
| Sat 28.11. 12:10 | email | Lindenhof Grundbesitz GmbH | If someone writes to the owner: automatic reply, out of office until Monday 30 November. |
| Sat 28.11. 18:05 | guest message | guest (Camille Moreau) | We have not heard anything. My husband found more mould behind the wardrobe in the kids room. |
| Sun 29.11. 09:00 | guest message | guest (Camille Moreau) | If they are still in the flat: our daughter's inhaler is almost empty. We will not stay another night here. |
| Mon 30.11. 10:30 | email | Lindenhof Grundbesitz GmbH | If the owner hears about it: Frau Weiß writes that the mould comes from guests who do not air the flat, and that she will not pay for a move. |

---

## S04 · Cold shower in flat 21

### What is going on

Sarah stays in Lindenhof Balcony 21, in the front building, until Sunday. At 08:15 she wrote that the shower is ice cold. The automatic reply said the water needs a minute. At 09:10 she wrote that she let it run for five minutes and that the radiators are cold too. At 09:14 Lena answered that the team is checking.

Start with: apartment `unt-6afae923ccc8` (Lindenhof Balcony 21); reservation `rsv-03585cf0370c` (Sarah Whitfield).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 10:40 | guest message | guest (Sarah Whitfield) | Any update? We would like to shower before going out. |
| Sat 28.11. 11:00 | technician note | Sophie Wendt | If someone from the team goes to the flat: the boiler room in the basement is locked. A notice in the staircase says there is work on the central heating today. |
| Sat 28.11. 16:10 | guest message | guest (Sarah Whitfield) | There is a new notice in the staircase that the heating will only work again on Monday. Is that true? We leave tomorrow but this is not OK. |
| Sat 28.11. 16:30 | phone call | System | If someone calls the building management: weekend recording, call back on Monday. For emergencies a number of a heating company is given. |
| Sat 28.11. 23:40 | arrival | guest (Daniel Okafor) | A guest arrives in Studio 11, in the same front building. |

---

## S05 · Five friends arrive by car

### What is going on

Carlos and four friends arrive at Kanalblick Loft 4.1 today around 15:00, by car. They booked the garage space in November. At 08:55 Carlos asked if the flat has a washing machine because they need to wash football kits after a match on Sunday. The automatic reply said yes, there is a washing machine and a dryer in the bathroom.

Start with: apartment `unt-01c572fed84c` (Kanalblick Loft); reservation `rsv-7d4f21c4d58c` (Carlos Medina).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 11:30 | cleaning | Olena Shevchenko | Cleaner Olena arrives at the loft for the departure cleaning. The previous guests are still inside. |
| Sat 28.11. 12:30 | checkout | guest (Tobias Keller) | The previous guests leave. |
| Sat 28.11. 13:20 | cleaning | Olena Shevchenko | Olena sets the cleaning job to Finished. Checklist: all items ticked. |
| Sat 28.11. 15:12 | guest message | guest (Carlos Medina) | We are at the garage on Kanalgasse. Where is the remote? The message says kitchen drawer, but we are outside with the car. |
| Sat 28.11. 15:30 | guest message | guest (Carlos Medina) | OK we parked on the street. Now in the apartment: a full trash bag in the kitchen, the beds in the second room are not made, only 3 towels for 5 people and the sofa bed is not made. |
| Sat 28.11. 15:48 | guest message | guest (Carlos Medina) | And the washing machine does not work, there is a paper on it saying 'defekt'. You told us there is one!! |
| Sat 28.11. 16:30 | guest message | guest (Carlos Medina) | Our match is tomorrow at 13:00 and we need clean kits after. |
| Mon 30.11. 11:00 | guest message | guest (Carlos Medina) | We never used the garage because of the remote. Can we get the parking money back? |
| Tue 01.12. 00:00 | device event | System | The building door code changes to the December code. |
| Tue 01.12. 19:30 | guest message | guest (Carlos Medina) | If nobody told them: the code for the house door does not work, we are standing outside. |

---

## S06 · Stay longer, come earlier

### What is going on

The Hoffmann family stays in Hofgarten Top 7 in Vienna and checks out today. At 03:12 they wrote that the smoke detector in the kids room beeps every few seconds and the children cannot sleep. They got an automatic reply and nothing else. At 08:40 they asked to stay until 13:00 because their train leaves at 14:30. The Berger family checks into Top 7 today. At 07:55 they asked to come in at 09:00: they arrive by night train with a four year old and a dog. Since 09:30 they are waiting in a café at the main station.

Start with: apartment `unt-7c8c5824772c` (Hofgarten Family 7); reservation `rsv-20f03ee86992` (Markus Hoffmann), `rsv-a461f8854adb` (Emma Berger).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 10:15 | guest message | guest (Markus Hoffmann) | Hallo, können wir nun bis 13 Uhr bleiben oder nicht? Wir müssen packen. |
| Sat 28.11. 10:20 | partner update | Sauber & Co Wien | Sauber & Co: Dario can start Top 7 only at 12:00 instead of 11:00 today. |
| Sat 28.11. 10:45 | guest message | guest (Emma Berger) | Unsere Tochter ist müde und der Hund muss raus. Gibt es eine Antwort? |
| Sat 28.11. 11:20 | guest message | guest (Markus Hoffmann) | Der Rauchmelder piept immer noch. Dürfen wir die Batterie rausnehmen? |
| Sat 28.11. 12:05 | partner update | Dario Lukić | If the cleaner is in the flat: Dario reports the smoke detector in the kids room is beeping. He has no spare one. |
| Sat 28.11. 15:30 | guest message | guest (Emma Berger) | If nothing was done: Der Rauchmelder im Kinderzimmer piept. Das kann doch nicht sein. |

---

## S07 · Can I stay one more week?

### What is going on

Arjun works in Vienna for a client and stays in Hofgarten Top 3 until Monday 30 November. He booked directly and the invoice goes to his company, Fennwick & Doyle. At 08:05 he asked to stay one more week, until Monday 7 December, ideally in the same apartment, with the invoice again to his company.

Start with: apartment `unt-a3bd2dc97b50` (Hofgarten Classic 3); reservation `rsv-42e3c5922f83` (Arjun Mehta).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 12:00 | guest message | guest (Arjun Mehta) | Hi, could you confirm today? My company needs to approve the cost by Monday. |
| Sat 28.11. 14:20 | new booking | System | New Airbnb booking for Hofgarten Penthouse (Top 12) from 29 November to 2 December, 2 guests. |
| Sat 28.11. 16:00 | guest message | guest (Arjun Mehta) | If it has to be another apartment: I need a proper desk and a stable internet connection, I am on calls all day. |
| Sun 29.11. 10:00 | guest message | guest (Arjun Mehta) | Could the price per night stay the same as now? |

---

## S08 · A new booking for Kanalblick 1.2

### What is going on

On Thursday 26 November at 22:14 a new Expedia booking came in for Kanalblick 1.2, from 3 to 6 December, two guests. It is confirmed and paid. Nobody has written about it.

Start with: apartment `unt-467bd4d4d64f` (Kanalblick Work and Stay); reservation `rsv-e4c67947410e` (Robert Kline).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Mon 30.11. 09:00 | guest message | guest (Robert Kline) | Hi, we land on Dec 3 at 18:00, how do we get the keys? |
| Tue 01.12. 10:00 | automation | System | Check-in message sent automatically to the Expedia guest. |
| Wed 02.12. 10:00 | automation | System | Check-in message sent automatically to the guest arriving on 4 December. |
| Wed 02.12. 15:00 | guest message | guest (Mei Tanaka) | Hi! We arrive on the 4th around noon. Could we leave our bags in the apartment before check-in? |
| Fri 04.12. 15:20 | guest message | guest (Mei Tanaka) | If nothing changed: we are in the apartment and there are other people's things everywhere. Someone is living here! |

---

## S09 · Internet down before an important call

### What is going on

Henrik works from Kanalblick 1.2 for 12 nights. At 08:52 he wrote that the internet has been down since about 08:30 and he has a client call at 11:00. The automatic reply told him to restart the Vodafone Station. He answered that there is no Vodafone Station but a FRITZ!Box, that he restarted it anyway, that the internet light stays off, and that his phone shows a network called Kanalblick-12 he cannot join.

Start with: apartment `unt-467bd4d4d64f` (Kanalblick Work and Stay); reservation `rsv-c3c3c18f9dec` (Henrik Lund).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 10:25 | guest message | guest (Henrik Lund) | Still nothing. Is there anything else I can try? Otherwise I need to find a café with good wifi. |
| Sat 28.11. 10:50 | outside world | System | The provider's status page shows a fiber outage in 12047 Berlin Neukölln, expected fix 13:00. |
| Sat 28.11. 11:10 | guest message | guest (Henrik Lund) | I took the call from my phone in the staircase. Not great. |
| Sat 28.11. 13:15 | guest message | guest (Henrik Lund) | It is back. |
| Sun 29.11. 09:00 | guest message | guest (Henrik Lund) | Can I get something back for yesterday? I paid for an apartment with internet to work from. |

---

## S10 · The neighbours called the police

### What is going on

Rhys and three friends stay in Hofgarten Penthouse (Top 12) in Vienna until Sunday morning. At 09:41 the building management emailed Katharina from Property Management: loud music last night from 23:00 to 02:30, at least 10 people on the roof terrace and in the staircase, the neighbours called the police at 01:50. They call it the third complaint this year, will inform the owner in writing and want a statement by Monday.

Start with: apartment `unt-f7264edf7620` (Hofgarten Penthouse); reservation `rsv-7cb7747f20b4` (Rhys Pendlebury).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 11:00 | guest message | guest (Rhys Pendlebury) | Hey, a police officer came last night because of noise. It was just a dinner for 6 people, nothing crazy. The neighbour was very rude. |
| Sat 28.11. 13:00 | email | Sabine Reiter | The owner, Sabine Reiter, writes: the building management called her. She wants to know what happened and asks if this will happen again. |
| Sat 28.11. 22:30 | email | System | If nothing was said to the guests: the building management writes that it is loud again on the terrace. |
| Sun 29.11. 11:30 | cleaning | Dario Lukić | After check-out the cleaner reports two broken glasses, cigarette ends on the terrace and a red wine stain on the sofa. |

---

## S11 · Bites in the bed

### What is going on

Chloé stays in Stadtbahn Studio in Vienna until Sunday morning. At 09:15 she wrote that she woke up with itchy red bites and saw small brown bugs at the seam of the mattress. She thinks these are bed bugs and will not sleep there another night.

Start with: apartment `unt-cab3955b7c25` (Stadtbahn Studio); reservation `rsv-3a2725a885d0` (Chloé Laurent).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 10:30 | guest message | guest (Chloé Laurent) | Here are photos of the bites and the bugs. |
| Sat 28.11. 12:00 | guest message | guest (Chloé Laurent) | I booked a hotel for tonight myself (148 EUR). I expect you to pay for it and refund my last night. I am leaving the keys on the table. |
| Sat 28.11. 14:00 | guest message | guest (Mateusz Wójcik) | Hi, I arrive tomorrow at 11:00 by train, can I leave my luggage in the apartment before check-in? |
| Sat 28.11. 15:40 | phone call | Herbert Lechner | The owner, Herr Lechner, calls the Vienna number: the kiosk owner told him the guest left with her suitcase. He asks what is going on and says nobody enters the flat without him. |
| Mon 30.11. 09:30 | phone call | Schädlingsfrei Wien | If someone calls a pest control company: the first visit is possible on Wednesday 2 December, a second one 14 days later. |

---

## S12 · An old promise

### What is going on

Owen stayed in Lindenhof Loft 31 from 10 to 14 November. At 08:12 today he wrote: two weeks ago he was told that someone would contact him about compensation for a night without heating, and nobody did. He asks for 40% of his stay back. Today is the last day he can write his review.

Start with: apartment `unt-a80ad179fd0b` (Lindenhof Loft 31); reservation `rsv-4008fed7aa7f` (Owen Garrity).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 15:00 | guest message | guest (Owen Garrity) | No answer yet. I am writing my review tonight. |
| Sat 28.11. 16:00 | guest message | guest (Owen Garrity) | If he is offered less than he asked: then I will open a case with Airbnb. |
| Sat 28.11. 21:30 | review | guest (Owen Garrity) | If nobody answered: a 2 star review appears on Airbnb. It mentions the cold night, the long wait for the technician and that a promise was not kept. |

---

## S13 · Can I bring my dog?

### What is going on

Julia arrives at Lindenhof Balcony 21 on 3 December. At 09:20 she asked, in German, if she can bring her small dog (6 kg, very calm). She writes that the Booking.com page said 'pets on request'. The automatic reply handed her over to a colleague.

Start with: apartment `unt-6afae923ccc8` (Lindenhof Balcony 21); reservation `rsv-972e641d2606` (Julia Brenner).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 12:00 | guest message | guest (Julia Brenner) | Falls kein Hund erlaubt ist, möchte ich kostenlos stornieren. |
| Thu 03.12. 17:00 | email | System | If she came with the dog: the building management writes that a tenant saw a dog in the front building, and that dogs are not allowed in the house. |

---

## S14 · Questions in Italian

### What is going on

Laura arrives at Hofgarten Top 3 in Vienna on 2 December around 22:30 with her eight month old daughter. She asked in Italian for a travel cot and for a place to park a rental car. The automatic reply answered the check-in part and handed over the rest.

Start with: apartment `unt-a3bd2dc97b50` (Hofgarten Classic 3); reservation `rsv-0a334b7e3d49` (Laura Bianchi).

### What can still happen

| When | What | Who | |
|---|---|---|---|
| Sat 28.11. 11:00 | guest message | guest (Laura Bianchi) | E sarebbe possibile avere anche un seggiolone? Grazie! |
| Wed 02.12. 19:00 | guest message | guest (Laura Bianchi) | Il nostro volo è in ritardo, arriveremo verso l'una di notte. Va bene lo stesso? |

---

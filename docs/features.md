# Features

What Jarvis can do, and how to set up each part. If you don't have it running yet, start with [the setup](../README.md#setup). [Settings](settings.md) explains every setting and limit named here, and how to change one.

You can also ask Jarvis itself, such as "What does Snooze do?".

## Google Sheets

Jarvis finds the right sheet in one shared Drive folder, reads it, changes cells, and adds rows and tabs. It saves a clear request without asking, and confirms it in a short sentence. If two rows or files could match, it asks which one.

**Try it:** "Watered the calathea", "Add a row: soil, 25.00", "Which invoices aren't paid?"

**Set up:** Share a folder with your bot's address. **This address is different for every deployment**, because it contains your project's ID: `assistant@PROJECT_ID.iam.gserviceaccount.com`. This command shows yours:

    terraform -chdir=infra/bootstrap output assistant_email

1. In Google Drive, share the folder with that address as **Editor**.
2. Set `folder_id` to the last part of the folder's address in the browser, then deploy.
3. Put the sheets that Jarvis may use in the folder or in its subfolders. It needs nothing else to find a new one.

**Settings and limits:** `folder_id`, and `decimal_separator` if your sheets write 7,5 instead of 7.5. One read shows at most 200 rows and 40 columns, so Jarvis reads a big sheet in parts.

**It can't:** reach a file outside the folder, delete rows, tabs or files, change colours and other formatting, or share files.

## Formulas and approval

Jarvis can explain how a value is calculated, and write formulas. It asks first if a change would add or replace a formula, or type over a cell that another cell's formula fills. The message shows the exact change with **Approve** and **Cancel**. Nothing is saved before you tap Approve, and the cells are checked again first.

**Try it:** "How is the next watering date calculated?", "Make it 5 days instead of 4"

**Set up:** Nothing to set up.

**Settings and limits:** `limits.approval_hours` is how long the buttons work.

**It can't:** notice a formula that fills a cell but leaves it looking empty. Typing there saves without asking, and can stop the formula. Undo brings it back.

## Undo

Jarvis records every change it makes to a sheet. Undo takes back the latest one, and asking again takes back the one before.

**Try it:** "Undo"

**Set up:** Nothing to set up.

**Settings and limits:** None.

**It can't:** remove a tab or a sheet that it made, or undo a change if the cells have changed since. Calendar events, reminders and remembered facts aren't covered: ask Jarvis to change them. If the old values of an event are still in the chat, it can change the event back.

## Files and photos

Jarvis answers questions about files that you send in the chat or keep in the folder: photos, PDFs, text files, Google Docs and Slides, and Word, Excel and PowerPoint files. Pictures can be JPEG, PNG, WebP or GIF, and Office files docx, xlsx or pptx. It can save something from a file to a sheet or your calendar, or set a reminder from it, if you ask.

**Try it:** a photo of a receipt with "How much was the soil?"

**Set up:** Nothing to set up for the chat. For other files, put them in the shared folder.

**Settings and limits:** `limits.file_mb` and `limits.pdf_pages`. Only the first 200,000 characters of a long text or Office file are read, and Jarvis says so. Each question about a file reads it again, so big files cost more.

**It can't:** open older Office files (doc, xls, ppt) or HEIC photos, which iPhones make, unless you save them in another format. A photo sent in Telegram as a photo, not as a file, is already a JPEG. It also can't change these files, listen to voice notes, watch videos, or open a file that needs a password.

## Reminders

A reminder sends a text at a set time, once or every day, week or month. Its message has two buttons. **Done** only confirms, and a repeating reminder still comes again. **Snooze** sends it again in an hour, unless its next regular time is sooner. Sending one doesn't use Claude, so it costs nothing there and works even after the daily limit. Setting, moving or cancelling one is a normal request.

**Try it:** "Remind me tomorrow at 15 to call the dentist", "Which reminders do I have?", "Move it to 16", "Cancel the dentist one"

**Set up:** Nothing to set up. Check that `time_zone` is right.

**Settings and limits:** `time_zone`, and `limits.approval_hours` for the buttons. Jarvis looks every minute for what is due. A message that is more than 5 minutes late says so.

**It can't:** repeat every year or every few days or weeks. It also can't do work that needs judgement at a set time, such as "every Friday, sum up my week". Its text is fixed when you set it. For something in your calendar, use an [event reminder](#google-calendar), which follows the event.

## Sheet checks

A sheet check looks at a column of dates at a set time, and writes to you only if something is due or a date can't be read. **Done** writes today's date for every row listed. **Tomorrow** checks again the next day. If only some rows are done, write their names instead of tapping Done.

**Try it:** "Every day at 9 tell me which plants need water"

**Set up:** The sheet needs these columns, and Jarvis finds them itself:

| Column | Example | Rules |
|---|---|---|
| A name for each row | Calathea | A row without a name is skipped |
| The next due date | 2026-12-25 | Real dates, not text, with at least one when you set up the check. A formula that uses the next column |
| The date it was last done | 2026-12-21 | Typed dates, not formulas, because Done writes here |

**The due date must change when the last column is filled in.** The check looks only at the due date, and Done writes only in the last column. If you type the due dates yourself, a row that is done is listed again at every check. With the date it was last done in column C, use a formula such as:

- for something that repeats, here every 4 days: `=C2+4`
- for something that happens once, with its date typed in column B: `=IF(C2="", B2, "")`

In some countries, Google Sheets needs `;` instead of `,` in a formula. When no row has a due date left, the check says that it found none, so cancel it or add a new row.

**Settings and limits:** `time_zone`, and `limits.approval_hours` for the buttons. If Google is down, the check keeps trying for up to an hour. If the sheet still can't be read, Jarvis says so and tries again the next day.

**It can't:** mark only some of the rows with the button, or check anything but dates.

## Creating sheets

Jarvis suggests a name and columns for a new sheet, with **Create** and **Change**. It makes the sheet in the shared folder only after you tap Create.

**Try it:** "Start a book list"

**Set up:** This is optional. The bot's own account can't own files, so it needs a sign-in of yours. Follow [Letting the bot create sheets](../infra/README.md#letting-the-bot-create-sheets), which ends with setting `file_creation_enabled = true` and deploying. Without it, Jarvis can still use sheets that you make yourself.

**Settings and limits:** `file_creation_enabled`, and `limits.approval_hours` for the buttons. With your sign-in, Jarvis can only create files and edit the ones it made.

**It can't:** create other types of files, or undo a created sheet. Delete it in Google Drive.

## Google Calendar

Jarvis answers questions about the events in the calendars that you share with it: what is on a day, in a week or between other dates, and an event's details, such as its place, description and guests. Repeating events are listed on each of their days. Events that you declined and working locations are left out.

It also creates events, once or repeating, and changes an event's title, time, place or description. New events go in the first calendar in `calendar_ids`. A clear request is saved without asking, except in the cases below that wait for a tap. An event lasts one hour if you don't say when it ends, and keeps its length if you only move its start. Nothing is saved if the event changed since Jarvis read it. If Google fails, or a request is cut off while an event is being saved, and Jarvis can't confirm the result, it says so and asks you to check the calendar.

A change or deletion of a repeating event can cover:

- **only this event**;
- **this and following events**. A change ends the old series before this event and starts a new one from it. The new one keeps the title, place, description, colour, visibility and whether you are busy. Notifications that you set in Google Calendar aren't copied. If only one of the two steps works, Jarvis says which series are in the calendar and from which date;
- **all events**, also past ones. There is no undo.

If you don't say which, Jarvis asks. A new time moves the other events by as much as the one you name, and a weekly event can move to other weekdays. The number of events stays the same.

Three things wait for a tap on a button:

- **Deleting an event.** Jarvis shows its title, time and calendar, and how much of a repeating event goes. For this and following events, it lists those that you moved by hand to the other side of that date: what counts is the date they were planned for. It says so if the series is too long to check all of it for guests or events changed by hand. The buttons are **Delete** and **Keep**.
- **Changing an event with guests.** Jarvis shows the old and new values and who will be emailed, with **Confirm** and **Cancel**.
- **Changing a series that could lose something.** If the series moves or is split, events that you changed one by one can lose their own time, text, colour, video link and files, and ones that you cancelled can come back. Jarvis lists up to 5 of them and the number of the rest, or says that the series is too long to check all of it. In such a long series, a change of all events waits for a tap even if only a text changes, because there may be guests further on. If Jarvis found no guests in such a series, nobody is emailed, and the message says so. A series without an end is always too long. A video link or files aren't copied to a new series. If you moved an event by hand to the other side of the date where the series is split, Jarvis lists it, because what counts is the date it was planned for. The buttons are **Confirm** and **Cancel**.

Until you tap, nothing changes and nobody is emailed. Then Jarvis reads the event again, and does nothing if it, or what could be lost, changed since the message. If the event has guests, it asks Google to email all of them, also about a deletion, and says so if it can't confirm that. An event whose only guest is you counts as having none. If Google is busy and nothing was sent, you can tap the button again.

**Event reminders** tell you in Telegram about an event before it starts, and follow it if it moves. They work for every event that Jarvis can read, also one that it can't change:

> Reminder: Dentist at 14:00, 12 High Street

- **When:** up to 4 weeks before the start, in minutes, hours or days, or up to 60 days before at a time that you choose. An event that lasts all day needs the second form. If you don't say when, Jarvis asks. It refuses a time that has passed, or one after the event starts.
- **One event or every one:** for a repeating event, Jarvis asks which you mean. A reminder for every event goes on to the next one by itself.
- **If the event moves,** the reminder moves with it. If it was already sent, it is sent again for the new time, or at once if that time has passed.
- **If the event is cancelled,** the reminder is removed and one message says so. If only one event of a series is cancelled, a reminder for every event goes on to the next in silence. When a series ends, one message says that too.
- **If the event started before Jarvis could remind you,** for example because the calendar was closed to it, one message says so.
- **If you change this and following events with Jarvis,** the reminder goes on with the new series.
- **Done** only confirms. **Snooze** sends the reminder again in an hour, or when the event starts if that is sooner. Jarvis reads the event again first. If it is gone or has started, it says so instead. If it has moved, the reminder comes at the new time. If one message named several events, each of them comes back in a message of its own.
- **If Google can't be reached,** the reminder comes at the last known time, and says that the time couldn't be checked. If the calendar is no longer shared or listed, the next reminder still comes that way. Then it pauses, says so once, and goes on when Jarvis can open the calendar again.

Jarvis looks at these events about every 5 minutes, and again just before it sends a reminder. This doesn't use Claude. "Which reminders do I have?" lists them too, and "Remind me an hour before instead" changes the time.

**Try it:** "Remind me half an hour before the dentist", "Remind me of every yoga class the day before at 18:00", "What's my schedule for today?", "Am I free on Friday afternoon?", "Who is coming to the review?", "Add the dentist on Friday at 14:00", "Move the dentist to 15:00", "Yoga every Monday at 18:00 until June", "Move yoga to Tuesdays from next week on", "Delete the dentist on Friday"

> Today:
> 09:30–10:00 Stand-up
> 14:00–15:00 Dentist, 12 High Street
> All day: Ada's birthday

Before a change to an event with guests:

> Change this event in Home?
> Review, 2027-01-04 14:00-15:00
> Time: 2027-01-04 14:00-15:00 -> 2027-01-04 16:00-17:00
> Google will email the guests: ada@example.com

**Set up:** This is optional. Without it, Jarvis says that the calendar isn't set up.

1. Find your bot's address. **It is different for every deployment**, because it contains your project's ID: `assistant@PROJECT_ID.iam.gserviceaccount.com`. This command shows yours:

        terraform -chdir=infra/bootstrap output assistant_email

2. Open [Google Calendar](https://calendar.google.com) on a computer. On the left, under **My calendars**, point at the calendar, click **More** (three dots), then **Settings and sharing**.
3. Under **Shared with**, click **Add people and groups**. Enter the bot's address, choose the permission **Make changes and see event details**, and click **Send**. The bot doesn't have to accept anything. Don't take the similar "Make changes (see private events as free/busy)", because it hides your private events.
4. On the same page, click **Integrate calendar** and copy the **Calendar ID**. For your main calendar, it is usually your own email address. For others, it is a long text that ends in `@group.calendar.google.com`.
5. In `infra/main/terraform.tfvars`, add this line with your ID, in quotes and square brackets:

        calendar_ids = ["YOUR_CALENDAR_ID"]

   For more calendars, share each one, and separate the IDs with commas. New events go in the first.
6. Run `uv run python scripts/deploy.py`. It also switches on the Google Calendar service in your project.
7. Ask Jarvis "What's my schedule for today?".

To turn it off, remove the line and deploy. Then stop sharing the calendar under **Shared with**.

**If it doesn't work:**

| What you see | Why, and what to do |
|---|---|
| "The calendar isn't set up yet" | `calendar_ids` is empty, or wasn't deployed yet. Do steps 5 and 6 |
| "I can't open calendar 1 in the settings" | The number is the calendar's place in `calendar_ids`. It isn't shared with the bot, or the ID is wrong. The message names the address to share it with. Do steps 3 and 4 again. If you changed only the sharing, you don't have to deploy, but it can take a few minutes |
| Questions work, but a change gives that same message | The permission only allows reading. Choose **Make changes and see event details** |
| Jarvis sees only that you are busy, or misses private events | The permission hides them. Choose **Make changes and see event details** |
| "The Google Calendar service isn't switched on in the bot's project" | Deploying switches it on. If you just did, wait a few minutes. Otherwise run `deploy.py` again |
| Google doesn't let you share the calendar, or choose that permission | With a work or school account, the administrator decides what can be shared outside the organisation. Ask them, or use a calendar of a personal account |
| A calendar is missing from the answers, or new events go in the wrong one | Check that its ID is in `calendar_ids`, and which is first. A change works only after you deploy |

To check the access without your own events, make a new, empty calendar, share it in the same way, and run `uv run python scripts/calendar_access_test.py --calendar YOUR_CALENDAR_ID`. It says what the bot can do there, and deletes what it makes. This needs the service from step 6 and the sign-ins from [the setup](../README.md#2-get-the-code-and-sign-in).

**Your data:** Claude gets the events that it reads to answer you, with their details and guests. Reminders and what Jarvis asks you about events go through Telegram. Your Google Cloud project keeps the chats, also the descriptions and guests' addresses that Claude read in them, and for each event reminder the IDs of the calendar and event, the title, the place and the times. It also keeps sent reminders, for their buttons, and changes that waited for a tap, with the event's title and the new values. If a change splits a series, that is the whole new series, also its unchanged place and description. Nothing deletes the chats, the sent reminders or these changes by itself.

**Settings and limits:** `calendar_ids`, and `time_zone` for all times, whatever zone the calendar uses. `limits.calendar_days` and `limits.calendar_events` limit one listing. Jarvis says so if a list was cut off. `limits.calendar_events` is also how many events of a series are checked before it is moved or split. `limits.approval_hours` is how long the buttons work, also those of an event reminder.

**It can't:** follow a reminder to the new part of a series that you split in Google Calendar itself: it says that the old series has ended, or that it can't find the event, so ask for a new reminder. It also can't invite or remove guests, change how often an event repeats, or switch a series between all day and a time. It can't change this and following events if they have guests, because it can't add them to the new series. It refuses to move or split a series if it can't do that safely, such as moving "every second Tuesday of the month" to another day, moving a series whose first event isn't on a day that its rule names, or splitting a series with a set number of events that is too long to count. It can't change or delete events that someone else organises, or birthdays, focus time, out of office and events made from Gmail. Use Google Calendar for those. [Undo](#undo) doesn't cover events. Jarvis also can't see a calendar that isn't both shared with it and listed in `calendar_ids`. If the permission hides an event's details, it sees only that you are busy.

## Remembered facts

Jarvis keeps lasting facts that you tell it, such as which file is for what, and uses them in later chats.

**Try it:** "Remember that bills are in the Home sheet", "Forget that"

**Set up:** Nothing to set up. For longer rules, use [personal instructions](#personal-instructions).

**Settings and limits:** A fact has at most 2,000 characters.

**It can't:** bring back a fact after you ask it to forget it.

## Personal instructions

A file of your own that tells Jarvis how your sheets work, and what you mean by short messages. It is added to the general instructions, and can't lift their safety rules.

**Try it:** after the setup, ask "How do you log my workouts?"

**Set up:** This is optional.

1. `cp instructions.example.md instructions.md`, and change it. Git ignores this file.
2. Set `instructions_file = "instructions.md"` in `infra/main/terraform.tfvars`.
3. Deploy. Do this after each change to the file too.

**Never put passwords in it.** The text is sent to Claude with each request, and is stored in the Terraform state and in Cloud Run's settings.

**Settings and limits:** `instructions_file`. The file can have 20,000 characters and 30,000 bytes. Letters such as ż take two bytes.

**It can't:** change by itself. Jarvis can't edit this file.

## Chats and questions

Jarvis remembers the current chat, so you can write "and the other one too". When something is unclear, it asks, often with a button for each answer. You can also type the answer. Messages that you send while it works wait in a queue.

**Try it:** "/new" for a new chat, or "What can you do?"

**Set up:** Nothing to set up.

**Settings and limits:** `limits.idle_hours` without a message starts a new chat. So does an update that changes Jarvis's instructions or tools. A new chat forgets the old one, but not reminders, remembered facts or what undo needs. `limits.approval_hours` is how long the answer buttons work.

**It can't:** look things up in an earlier chat, search the web, or talk to anyone but you.

## Limits

Jarvis stops slow requests and too many of them, and always says what was saved. A slow request shows a **Stop** button. What was already saved stays saved.

**Try it:** "How many requests do I have a day?"

**Set up:** This is optional. Set `limits` in `infra/main/terraform.tfvars`, then deploy:

    limits = { daily_runs = 30, idle_hours = 8 }

**Settings and limits:** [All limits](settings.md#limits), with their defaults.

**It can't:** limit what Claude costs. Set a [spend limit](https://platform.claude.com/settings/limits) in the Claude Console for that.

## Alerts and budget

Google emails you when Jarvis logs an error, when requests fail, when reminders have stopped for about 10 minutes, and when your Google Cloud costs reach 50%, 90% or 100% of a monthly amount.

**Try it:** the emails come by themselves. There is nothing to ask.

**Set up:** Set `alert_email`, which the setup already asks for. To change the amount, set `monthly_budget`. Then deploy.

**Settings and limits:** `alert_email`, `billing_account` and `monthly_budget`.

**It can't:** stop any spending. The budget only sends emails, and leaves out Claude, which Anthropic bills separately.

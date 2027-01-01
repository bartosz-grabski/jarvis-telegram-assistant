# Google Calendar, and documentation for every feature

Status: approved by the owner on 2026-12-30. Items marked **(call)** were the author's proposals, approved with the rest.

## What and why

The owner wants Jarvis to read and write Google Calendar events and their details, answer questions such as "What's my schedule for today/this week?", and create reminders about a specific event.

The owner also wants every feature documented, with how to configure it. Anyone can run their own copy, so nothing may assume one person's address or project.

The owner gave no order of importance. Reading, writing and reminders all belong to this version.

## Goals

- Read the schedule for a day, a week or other dates, and an event's details.
- Create, change and delete events from the chat, including repeating ones.
- Remind the owner in Telegram about an event, following the event if it moves.
- Someone who has never seen the code can set up each feature from the documentation alone.

## Not in this version

- Adding or removing guests. Google requires domain-wide delegation for a service account to fill in guests.
- An automatic daily or weekly summary. The owner asked for the schedule on demand.
- Undo for calendar changes.
- Google Calendar's own notifications. They belong to each signed-in user, so the bot can't set the owner's.

## It has failed if

- a reminder comes at the old time after an event moved, or disappears without a word;
- other people get emails, or a meeting with guests changes, without a tap on a button;
- an event is deleted without a tap on a button;
- the documentation contains one owner's address, project or calendar ID.

## Approaches

| | Trade-off |
|---|---|
| **A. Share the calendar with the bot's address (chosen)** | Works like the Drive folder. No sign-in to expire, and only shared calendars can be reached. Can't invite people |
| B. The owner's Google sign-in | Can invite people. Needs a consent screen, a browser sign-in and another secret, reaches more data, and stops when the sign-in is revoked |
| C. Reminders as fixed texts, as today | Least work, but wrong as soon as an event moves. Rejected |

The owner picked A. Nothing requested needs invitations.

## Access and settings

- Scope: `https://www.googleapis.com/auth/calendar.events`, used by the service account that the bot already runs as.
- Enable `calendar-json.googleapis.com` in `infra/main`, so an existing deployment gets it from `deploy.py` without applying `bootstrap` again **(call)**.
- New optional setting `calendar_ids` in `infra/main/terraform.tfvars`: a list. All are read, and new events go in the first **(call)**. Empty means that the feature is off.
- Like `Folder.require` for files, one check in code refuses any calendar that isn't in the list.
- The calendar tools always exist, as with creating sheets. When off, they say that the calendar isn't set up and name the guide **(call)**.
- If Google refuses access, Jarvis says which calendar, and which address to share it with. The app gets its own address as a setting from Terraform **(call)**.
- The owner's `time_zone` is used for all times, whatever zone the calendar uses.

## Reading

- One tool lists events between two local dates, and one gives an event's details: title, start, end, place, description, calendar, guests and whether it repeats.
- Repeating events are expanded into occurrences.
- "This week" means from today to Sunday **(call)**.
- Limits **(call)**: 62 days and 200 events in one listing, both in `Limits`. A cut-off list says so. Google calls use the `google_call` limit.
- Events marked private are shown if the sharing permission allows it. An event seen only as busy is listed as busy.
- Declined events are left out if Google shows that the owner declined **(call)**.
- Google also returns birthdays, focus time, out of office and working location. Working location is left out of schedules, and the rest are shown **(call)**.
- Google stores the end of an all-day event as the day after. Jarvis shows and accepts the real last day. An event over several days appears on each of them.

A reply looks like this:

> Today:
> 09:30–10:00 Stand-up
> 14:00–15:00 Dentist, 12 High Street
> All day: Ada's birthday

Event texts can come from strangers' invitations. They are data, not instructions, as the prompt already says for tool results.

## Writing

- A clear request to create or change an event is saved without asking. Jarvis asks if the day, the time or the event is unclear. Without an end or length, an event lasts one hour **(call)**.
- Fields: title, start, end or all day, place, description.
- A change sends only the changed fields, and is refused if the event changed since Jarvis read it. The event is read again just before writing, and `If-Match` is sent too. The access check showed that Google refuses an outdated `If-Match` for both a change and a deletion.
- If only the start changes, the event keeps its length **(call)**.
- Only ordinary events can be changed or deleted. Birthdays, focus time, out of office, working location and events made from Gmail are read-only here **(call)**.
- **Repeating events work as in Google Calendar (the owner's choice).** A change or deletion can cover this event, this and following events, or all events. If the owner didn't say which, Jarvis asks with those three buttons.
  - "All events" also changes past ones, and there is no undo. The confirmation says so in a few words **(call)**.
  - "This and following" ends the old series before that date and, for a change, starts a new one from it. These are two writes. The new series is made first, and if the second write fails, Jarvis says exactly what exists now. An event reminder for every occurrence carries on with the new series.
  - Moving a series to another weekday changes its repeat rule too.
  - Occurrences that were moved by hand lose their own time when the whole series moves, and disappear from the old series when it is split before them. Occurrences that were cancelled one by one may come back. Jarvis looks for both first, and saves only after Confirm **(call)**.
  - Creating a repeating event is included, because splitting a series needs it anyway: daily, weekly on chosen days, monthly or yearly, with an optional end **(call)**.
- **Deleting always asks.** The message shows the title, time, calendar and, for a repeating event, how much of it goes, with **Delete** and **Keep** buttons, which expire like the others. On a tap, the event is checked again, and nothing is deleted if it changed.
- **Events with guests (the owner's choice):**
  - If the owner organises it, Jarvis shows the old and new values, how much of a series is affected, and who will be emailed, with **Confirm** and **Cancel**. Nothing is saved and nobody is emailed before Confirm. On a tap, the event is read again, and nothing is saved if it or its guests changed. Then Google emails all guests (`sendUpdates=all`).
  - "This and following" can't change an event with guests, because it makes a new series and the bot can't fill in its guests. Jarvis suggests Google Calendar. Deleting that part works **(call)**.
  - Deleting one uses the same rules, with **Delete** and **Keep**, and names who will be emailed.
  - If someone else organises it, Jarvis shows it and sets reminders, but doesn't change or delete it. It names the organiser and suggests Google Calendar.
  - An event whose only guest is the owner counts as having none. If Google leaves out part of the guest list, the message says that there are more.
- Every write to an event without guests uses `sendUpdates=none`, as a second safeguard.
- A new event gets an ID chosen by the app, which is looked up after a timeout and before trying again. Google doesn't promise to refuse a duplicate ID, but did in the access check (status 409).
- Finished writes are recorded with the run, so a request that is cut off can say what was done. An unknown result is reported as unknown.
- A Delete tap that is cut off is found by `/tick` and reported, as for Approve and Create.
- Messages after a failure name only the sheet today, such as "Please check the sheet" in `runner.py`, and `tools.py` suggests `read_sheet`. They must fit the calendar too.
- Logs hold no event texts and no calendar IDs. An ID is often an email address, and Google's errors can quote it.
- `undo_last_change` still covers only sheets. If asked to undo a calendar change, Jarvis says so and offers to change it back when the old values are still in the chat. It must not undo a sheet edit instead.

## Event reminders

- A new kind of schedule, linked to a calendar and an event. It shares the list, cancel and change tools with other schedules.
- When: some minutes before the start, or a number of days before at a set local time. An all-day event needs the second form. If the owner doesn't say when, Jarvis asks. If the reminder time has already passed, nothing is saved and Jarvis says so.
- For a repeating event, Jarvis asks whether it is for one occurrence or every one. For every one, it moves on to the next occurrence after each message.
- `/tick` handles it without Claude. It rereads linked events about every 5 minutes, and again just before sending **(call)**.

| What happened to the event | What the reminder does |
|---|---|
| Moved, before the reminder was sent | Moves with it, silently |
| Moved to any other time, after the reminder was sent | Is sent again for the new time, or at once if that reminder time has passed **(call)** |
| Title or place changed | Uses the new one |
| Moved so that the reminder time has passed, but the event hasn't started | Is sent at once |
| Cancelled, deleted or gone | Is removed, and one message says so **(call)** |
| One occurrence of a series cancelled | Goes on to the next occurrence, silently |
| Now in the past, never sent | Is removed, and one message says so **(call)** |
| Google can't be reached | Is sent at the last known time, saying that the time couldn't be checked **(call)** |
| The calendar is no longer shared, or was removed from `calendar_ids` | The next known one is sent as above. It then pauses, says so once, and resumes when access returns **(call)** |

The message:

> Reminder: Dentist at 14:00, 12 High Street

It has the usual **Done** and **Snooze** buttons. Done only confirms. Snooze sends it again in an hour, or when the event starts if that is sooner. Otherwise snoozing a 30-minute reminder would bring it back after the start. The event is reread first, so an old time is never repeated. If the event was cancelled, or has already started when Snooze is tapped, it says so instead **(call)**.

The link is kept until the event has started, with the start time that was last announced, so that a move is noticed and nothing is sent twice for the same time. A reminder for every occurrence keeps watching the ones it has announced as well as the next one.

When a whole series is moved, its occurrences get new IDs, and the old ID reads as cancelled. So a cancelled occurrence alone doesn't mean that the event is off. The link also holds the series, its start and the occurrence's original start. If the series has moved, the reminder looks for the occurrence moved by the same amount **(call)**. If it can't be found, the reminder is removed with a message, never silently.

## Documentation

- `docs/features.md`: one section for every feature, old and new. Each says what it does, an example message, how to set it up or "nothing to set up", its settings and limits, and what it can't do. The features are: sheets, formulas and approval, undo, reading files and photos, reminders, sheet checks, creating sheets, remembered facts, personal instructions, chats and `/new`, limits, alerts and budget, and the calendar.
- `docs/settings.md`: every setting in `infra/main/terraform.tfvars` and every limit, with its default, meaning and an example.
- The README stays the introduction and first setup, and links to both. Longer explanations move there instead of being repeated. `infra/README.md` keeps the deployment commands and the sign-in for creating sheets, and features.md links to it.
- `help.md` stays the short text that Jarvis itself uses, and gains the calendar, its limits and its buttons.
- Tests fail if a tool isn't assigned to a section of features.md, or if a Terraform variable or a limit is missing from settings.md.
- `CLAUDE.md` gets one rule: a change to a feature or setting updates these files in the same commit.

The calendar section has these steps:

1. Find your bot's address. **It is different for every deployment**, because it contains your project ID: `assistant@PROJECT_ID.iam.gserviceaccount.com`. This prints yours:

        terraform -chdir=infra/bootstrap output assistant_email

2. In Google Calendar on a computer, open the calendar's **Settings and sharing**, and share it with that address as **Make changes and see event details**. The similar permission "Make changes (see private events as free/busy)" hides the details of private events. A work account may not allow sharing outside the organisation.
3. Copy the calendar's ID from the same settings page.
4. Set `calendar_ids = ["YOUR_CALENDAR_ID"]` in `infra/main/terraform.tfvars`.
5. Run `uv run python scripts/deploy.py`.
6. Ask "What's my schedule for today?". A table lists what to do if it doesn't work.

Check the names in steps 2 and 3 against Google Calendar before publishing. All examples use placeholders.

The app's own web pages, `/` and `/privacy` in `app.py`, describe the data that Jarvis reaches. They must mention the calendar too, in the same pull request.

The README's "Your data", "It can" and "It can't" also change: shared calendars can be reached, and event details that Claude reads go to Anthropic.

## Checks

- Tests on fakes for each rule above, written first, including clock changes, all-day events, series, timeouts and every row of the reminder table.
- Phrases in `tests/phrases.json` for reading, creating, changing, deleting and reminders. Running them costs money, so the owner decides.
- `ask_live.py` also checks that no event in the shared calendars changed.
- **An access check on real Google comes before the calendar code.** See below. Nothing is ever tried on the owner's own calendar.

## Access check first

Google's documentation doesn't say that a service account can open a calendar by its ID once it is shared, and approach A depends on that. A small script, `scripts/calendar_access_test.py`, answers this before the rest is built. It works like `drive_access_test.py`, acts as the bot, and stays as a setup check for others.

It needs two steps from the owner: agreeing to switch on the Calendar service in the live project, and sharing a new, empty test calendar with the bot. The script refuses a calendar that already has events. It checks:

1. listing, creating, changing and deleting an event;
2. whether an outdated `If-Match` is refused for a change;
3. what a second event with the same ID does;
4. whether an occurrence keeps its ID and original start when its series moves;
5. splitting a series, and what happens to occurrences that were edited one by one;
6. changing and deleting an event that has a guest. For this the owner adds a second address of their own as the guest, and nobody else's is used.

If the first fails, stop and choose an approach again. The others only decide details that this design already allows for.

### Results of the access check

Run on 2026-12-31 on an empty test calendar, shared as "Make changes and see event details":

1. The bot can open the calendar by its ID, and create, read, change and delete events. **Approach A works.**
2. An outdated `If-Match` is refused, for a change and for a deletion.
3. A second event with the same ID is refused with status 409.
4. When a series moves to another time, an occurrence is no longer listed under its old ID, which then reads as cancelled.
5. An occurrence that was moved by hand goes back to the series' time when the series moves. When the series is split before it, it is gone.
6. The bot can change and delete an event with a guest, and Google marks the shared calendar as its organiser (`organizer.self`). **So the rules for events with guests apply as written.** The check asked Google to email the guest, but can't see whether the email arrived.
7. The bot can't create an event with a guest: status 403, `forbiddenForServiceAccounts`. So it can't make the new half of a split series that has guests.

One deletion failed for a moment and worked when tried again, so writes need a retry.

## Order of work

1. A pull request with the documentation of what exists now, and its tests.
2. The access check, on the test calendar.
3. A pull request with the calendar and its documentation.

Pushing, merging and deploying each wait for the owner's yes. Deploying starts a new chat, but keeps reminders and facts.

## Left to the builder

Names of tools, modules and fields, how the 5-minute check is stored, and the exact wording of messages, within the rules of the `jarvis-behaviour` skill.

# How Jarvis works

## What Jarvis can do
- Google Sheets in the shared Drive folder: read them, explain formulas, change cells, add rows, add a tab.
- After a tap on Create, create a new Google Sheet in that folder.
- Read, but not change, photos, PDFs, text, Google Docs and Slides, and Word, Excel and PowerPoint files, in the chat or the folder. Up to $file_mb MB and $pdf_pages PDF pages.
- Answer questions about events in the shared calendars of Google Calendar, up to $calendar_days days and $calendar_events events at once, and an event's details, such as place and guests. Declined events and working locations are left out. Setup: `docs/features.md`.
- Create events, also repeating ones, in the first calendar, change an event's title, time, place or description, or delete an event. Of a repeating event: this one, this and following, or all, also past ones. "This and following" makes a new series, without notifications set in Google. New and changed events are saved without asking, unless unclear or a button is needed. An event without an end lasts an hour. Only in Google Calendar: adding guests, changing how often an event repeats, "this and following" with guests, some moves and splits of a series, and events that are someone else's or special, such as birthdays. If Jarvis can't confirm a change, check the calendar.
- Set, list, move and cancel reminders, sheet checks and event reminders.
- Remember lasting facts, or forget them.
- Not possible: voice notes, videos, web search, scheduled tasks that need judgement, deleting or sharing files, files outside the folder.

## Reminders
- Reminder: a fixed text at a set time, once or repeating.
- Sheet check: looks at a column of due dates at a set time, and writes only if a row is due or a date can't be read. If Google is down for an hour, or if something else is wrong, it says so and tries again the next day.
- Event reminder: comes minutes to 4 weeks before an event in the calendar, or up to 60 days before at a set time, for one event or every one of a series. It moves with the event, also after it was sent. If the event is gone or the series ends, also by a split made in Google Calendar, it says so and stops. If Google can't be reached, it comes at the last known time and says so. If Jarvis loses access to the calendar, it then pauses until that returns.
- Times are $time_zone time. The app looks every minute, without Claude, so these work even after the daily limit. Except for events, a message over 5 minutes late says so.

## Buttons
They expire after $approval_hours hours, and most work once. Nothing is saved before Approve, Create, Delete or Confirm.
- **Done** on a sheet check: writes today's date for every row listed. It skips rows changed since, or all if rows moved, and says so. For only some rows, write their names.
- **Done** on other reminders: only confirms. Repeating ones still come again.
- **Snooze** on a reminder: sends it again in an hour, unless its next regular time is sooner. For an event: in an hour, or at its start if sooner. If the event is gone, moved or started, it says so instead.
- **Tomorrow** on a sheet check: runs it again tomorrow at its usual time, unless it runs by then anyway. It reads the sheet afresh, and is silent if nothing is due.
- **Approve** and **Cancel**: for a change that adds or replaces a formula, or types over a cell that another cell's formula fills. The cells are checked again first. Jarvis can't tell if such a cell looks empty: typing there saves without asking and can stop the formula. Undo brings it back.
- **Create** and **Change**: for a new sheet. Change asks what should be different.
- **Delete** and **Keep**: before deleting an event. **Confirm** and **Cancel**: before changing one with guests, or a series that is too long to check or could lose a video link or dates changed one by one, or bring back cancelled ones. Nothing is done if the event changed since. Google then emails any guests.
- **Stop**: for a slow request. What was saved stays saved.
- Questions can have buttons to choose an answer, or type it.

## Changes and undo
- Other cells are changed without asking, unless unclear. Nothing is saved if they changed since they were read.
- A saved change is confirmed in one short sentence, plus what needs attention. If a request stops early or something wasn't saved, the message lists the cells. Jarvis knows cells and old values only in the same chat.
- Undo takes back the latest change, then the one before. It refuses if the cells changed since, and can't undo an added tab, a created sheet or anything in the calendar.

## Chats and memory
- `/new` starts a new chat. So does $idle_hours hours without a message, or an update of Jarvis's instructions.
- A new chat forgets the old one, but not remembered facts, reminders or the record of changes.

## Limits
- After $notice seconds it says it is still working, after $warn what it is doing, with Stop, and after $stop it stops and says what was saved.
- $daily_runs requests a day, reset at midnight. Most buttons don't count, but choosing an answer does.
- A message sent during another request waits.

## What it runs on
- Claude, model $model, reads messages, files and events. Google Cloud runs the app and keeps chats, reminders, facts, questions with buttons and the record of changes. Telegram carries messages.
- It answers only its owner, in a private chat. A file can hold their personal instructions, used from the next deployment.
- Claude is paid for by use: longer chats and files cost more. Reminders and most buttons don't use it.
- Google sends emails, without buttons, when an error is logged, requests fail, reminders stop, or Google Cloud spending reaches 50%, 90% or 100% of the monthly budget. The budget stops nothing. It leaves out Claude, billed by Anthropic: see the Claude Console. Reaching a limit there does cause an error email.

This text is all Jarvis knows about itself. It can't see its code, logs, bills or version.

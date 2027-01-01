# Jarvis

A Telegram assistant for one person. It keeps your Google Sheets and Google Calendar up to date and sends reminders. You run your own copy in your own Google Cloud project, with your own Claude key.

> **You:** watered the calathea
> **Jarvis:** Watered the calathea.
>
> **You:** every day at 9 tell me which plants need water
> **Jarvis:** I'll check every day at 09:00, starting tomorrow.
>
> **You:** *(photo of a receipt)* how much was the soil?
> **Jarvis:** 25.00.
>
> **You:** remind me half an hour before the dentist
> **Jarvis:** I'll remind you on Monday at 13:30.

**It can**

- update and add rows in the Google Sheets of one shared Drive folder, and undo its changes to cells;
- ask when something is unclear, and ask before it touches a formula;
- read photos, PDFs, text files, Google Docs and Slides, and Word, Excel and PowerPoint files, up to 10 MB and 50 PDF pages;
- send reminders, and check sheets for dates that are due;
- answer questions about your Google Calendar, and create, change and delete events, also repeating ones (optional setup). It asks before it deletes an event or changes one with guests;
- remind you about an event, or every event of a series. The reminder moves with the event;
- create new sheets, after you approve them (optional setup);
- explain how it works, if you ask it.

[Features](docs/features.md) explains each of these, how to set it up and what it can't do.

**It can't** read voice notes or videos, search the web, run scheduled tasks that need judgement, delete or share files, invite guests to events, undo changes to events, or reach files outside the folder and calendars that you didn't share with it.

This is a personal project, shared as it is. There is no promised support.

## What you need

- A Telegram account.
- An [Anthropic API key](https://platform.claude.com/) with credit. A Claude subscription is not the same thing.
- A Google account, and a [Google Cloud billing account](https://console.cloud.google.com/billing).
- [git](https://git-scm.com/), [uv](https://docs.astral.sh/uv/), [Docker Desktop](https://www.docker.com/products/docker-desktop/), [Terraform](https://developer.hashicorp.com/terraform/install) 1.17 or newer, and the [gcloud CLI](https://cloud.google.com/sdk/docs/install).

It helps to have used Google Cloud before. You fill in settings, but don't need to change any code.

## What it costs

Prices checked on 2026-12-29. Yours depend on how you use it.

- **Claude:** about $0.06 for a request in a new chat, measured on this project's test phrases before it could use the calendar. The calendar's tools should add about $0.02 to that, also if you don't use it. Long chats and big files cost more. Claude Opus 5.6 costs $4 per million tokens in and $20 out. Reminders and most buttons don't use Claude.
- **Google Cloud:** close to nothing for one person, because the usage should fit in the free allowances of Cloud Run, Firestore, Cloud Tasks and Cloud Scheduler. Stored container images cost about $0.10 per GB a month above the first 0.5 GB. Google plans to charge for alerts from September 2027 at the earliest.

**Set limits before you start:**

- Set a [spend limit](https://platform.claude.com/settings/limits) in the Claude Console. It is the only thing that stops Claude spending.
- Jarvis takes at most 100 requests a day. You can lower that with `limits = { daily_runs = 30 }`, one of the [limits](docs/settings.md#limits) you can change.
- `monthly_budget` makes Google email you about its costs. It stops nothing.

## Setup

Allow about an hour, mostly for accounts and waiting.

**These steps haven't been tried from start to finish in a new Google project yet.** If one doesn't work, please open an issue.

### 1. Make the bot

1. In Telegram, send `/newbot` to [@BotFather](https://t.me/BotFather) and follow the steps. Keep the token it gives you.
2. Open the chat with your new bot and tap **Start**. A bot can't write to you before that.
3. Find your own Telegram ID, a number. Bots such as [@userinfobot](https://t.me/userinfobot) tell you. Jarvis answers only this ID.

### 2. Get the code and sign in

Clone this repository. In its folder:

    uv sync
    gcloud auth login
    gcloud auth application-default login

Both sign-ins are needed. Use the account that can use your billing account.

Make a file named `.env.telegram`, which git ignores:

    CHAT_TOKEN=the token from BotFather
    CHAT_ID=your Telegram ID
    ANTHROPIC_API=your Anthropic API key

### 3. Create the Google project

    cp infra/bootstrap/example.tfvars.txt infra/bootstrap/terraform.tfvars

Fill in `infra/bootstrap/terraform.tfvars`:

- `project_id`: a new name that nobody else in Google Cloud uses, with 6 to 30 lowercase letters, digits and hyphens.
- `billing_account`: `gcloud billing accounts list` shows it.
- `owner_email`: the Google account you signed in with.
- `region`: a [region](https://cloud.google.com/run/docs/locations) near you. It can't be changed later, because the database can't move.

Then create it. Terraform shows what it will do, and waits for you to type `yes`:

    terraform -chdir=infra/bootstrap init
    terraform -chdir=infra/bootstrap apply

If it says that a Google service is not enabled yet, wait a few minutes and apply again.

**Keep a copy of `infra/bootstrap/terraform.tfstate`** somewhere safe. Terraform needs it if you ever change this part.

### 4. Share a Drive folder

1. Make a folder in Google Drive for the sheets that Jarvis may use.
2. Show the bot's address:

       terraform -chdir=infra/bootstrap output assistant_email

3. Share the folder with that address as **Editor**. Jarvis can't reach any of your other files. It reaches a calendar only if you [share that too](docs/features.md#google-calendar).
4. Note the folder's ID: the last part of its address in the browser.

### 5. Fill in the settings

    cp infra/main/example.tfvars.txt infra/main/terraform.tfvars

Fill in `infra/main/terraform.tfvars`. Use the same `project_id`, `billing_account` and `region` as in step 3.

- `alert_email`: where Google sends emails when something fails.
- `folder_id`: the ID from step 4.
- `owner_name`: what Jarvis calls you.
- `time_zone`: a name from [this list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones), such as `Europe/London`.
- `decimal_separator`: set it to `","` if your sheets write 7,5 and not 7.5.

[Settings](docs/settings.md) explains these and all the optional ones.

### 6. Deploy

Start Docker, then:

    uv run python scripts/deploy.py

It checks what is missing, creates everything, builds the app and connects Telegram. The first time, it shows two plans, and each is applied only after you type `yes`. If it stops, fix what it says and run it again: it goes on from there.

### 7. Say hello

Send your bot "Which files can you see?". If it lists the sheets in your folder, it works.

## Optional

- **Your own instructions** tell Jarvis how your sheets work, and what you mean by short messages. See [Personal instructions](docs/features.md#personal-instructions).
- **Google Calendar** needs a calendar that you share with the bot, and one setting. See [Google Calendar](docs/features.md#google-calendar).
- **Creating sheets from the chat** needs a Google sign-in of yours. See [Creating sheets](docs/features.md#creating-sheets).
- **Limits**, such as the number of requests a day, can be changed. See [Settings](docs/settings.md#limits).

## Your data

- **Jarvis can reach** the shared folder, the calendars that you share with it and list in `calendar_ids`, its own database, and its own keys. If you set up creating sheets, it can also create files in your Drive, and edit the ones it made.
- **Google Cloud**, in your project, keeps the chats, reminders, remembered facts, the record of edits, and what Jarvis asked you with buttons. A reminder about an event holds the IDs of the calendar and event, the title, the place and the times. A change or deletion that waited for your tap holds those IDs, the title and any new values. If a change splits a series, that is the whole new series, also its unchanged place and description. The chats hold what Claude read for you too, such as parts of files, and the descriptions of events and their guests' addresses. Chats, sent reminders and these questions stay until you delete them in the database: nothing does it by itself. The logs hold no messages, file contents, events or calendar IDs.
- **Anthropic** receives your messages, your instructions, the parts of files that Claude reads, and the events that it reads, with their details and guests. A reminder that was sent goes along with your next message, so that Claude understands your answer to it.
- **Telegram** carries the messages, also reminders and questions about events. Chats with bots are not end-to-end encrypted.
- The service's address is public, because Telegram must reach it. It checks every request, and ignores everybody but you.

## Updating

    git pull
    uv run python scripts/deploy.py

Read the plan before you type `yes`. An update of the instructions starts a new chat: Jarvis forgets the current one, but not your reminders or the facts it remembers.

After you change `time_zone`, a repeating reminder comes once more at its old moment, and then at the right local time.

## If something doesn't work

| What you see | What to do |
|---|---|
| "Google services that were just enabled can need a few minutes" | Wait, then run `deploy.py` again |
| The bot doesn't answer at all | `uv run python scripts/set_webhook.py --info` shows Telegram's last error. Check that `CHAT_ID` is your own ID, and `owner_id` in `terraform.tfvars` too |
| It says that something went wrong | Google emails you the reason. Often the Anthropic credit or spend limit has run out |
| It sees no files | Share the folder itself with the bot's address, as Editor, and check `folder_id` |
| It can't open your calendar, or says that it isn't set up | See the table under [Google Calendar](docs/features.md#google-calendar) |
| It says that creating files isn't set up | See [Creating sheets](docs/features.md#creating-sheets) |

More commands, such as going back to an earlier version, are in [infra/README.md](infra/README.md).

## Removing everything

This deletes the database with it. Google keeps a deleted project for 30 days before it is gone for good.

    gcloud projects delete PROJECT_ID

Then delete the bot with `/deletebot` in BotFather, delete the key in the Claude Console, and stop sharing the folder and calendars. If you set up creating sheets, also remove the sign-in at <https://myaccount.google.com/permissions>.

## How it works

One Python service on Cloud Run. `/telegram` receives messages and button taps. Cloud Tasks passes each message to `/run`, where Claude works on it with the tools in `tools.py`. Cloud Scheduler calls `/tick` every minute for reminders, without Claude. Firestore holds the state.

In `src/assistant/`, `main.py` puts the parts together, `prompt.py` has Claude's general instructions, `config.py` the settings and limits, and `help.md` what Jarvis knows about itself.

## Changing the code

    uv sync
    git config core.hooksPath .githooks       # once: looks for keys before each commit
    uv run python scripts/check.py            # style and keys, in seconds
    uv run python scripts/check.py tests      # the tests; no accounts needed
    uv run python scripts/check.py all        # everything; needs Docker

The checks and hooks also need [gitleaks](https://github.com/gitleaks/gitleaks). GitHub runs all of them on each pull request. Pull requests are welcome, but may wait a while for an answer.

A change to a feature or setting also updates [Features](docs/features.md) and [Settings](docs/settings.md). `CLAUDE.md` and `.claude/skills/` have the rules for working on this with Claude Code.

| Script in `scripts/` | What it does |
|---|---|
| `deploy.py` | Deploys, the first time and every time after |
| `check.py` | Runs the checks above |
| `check_phrases.py` | **Optional, and costs Claude credit** (about $1.40 for 22 phrases in December 2026, and there are more now). Sends the phrases in `tests/phrases.json` to the real Claude, on made-up sheets and a made-up calendar in memory, and checks what it changed. Four replies are left for you to read, because a script can't judge their words. Useful after changing the instructions or tools. Nothing runs it by itself |
| `prompt_size.py` | Shows how much longer the instructions and tools got. Free, but needs an Anthropic key |
| `push_secrets.py`, `set_image.py`, `set_webhook.py` | The single steps of `deploy.py` |
| `ask_live.py` | Asks the deployed bot one question, and checks that no sheet or calendar event changed |
| `authorize_drive.py`, `drive_access_test.py` | Set up and test creating sheets |
| `calendar_access_test.py` | Checks what the bot can do with a shared Google Calendar, on an empty one made for the test. Useful if the calendar doesn't work |

## Licence

[MIT](LICENSE)

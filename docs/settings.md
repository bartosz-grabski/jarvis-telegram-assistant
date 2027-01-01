# Settings

Your settings are in `infra/main/terraform.tfvars`. Git ignores this file, so your values stay on your computer. To make it, copy `infra/main/example.tfvars.txt`, as in [the setup](../README.md#5-fill-in-the-settings).

A changed setting works from the next deployment:

    uv run python scripts/deploy.py

Keys and tokens are not settings. They go in `.env.telegram`, as in [the setup](../README.md#2-get-the-code-and-sign-in). What each feature needs is in [Features](features.md).

## Required

| Setting | Default | What it does | Example |
|---|---|---|---|
| `project_id` | none | The ID of your Google project. The same as in `infra/bootstrap/terraform.tfvars` | `"my-jarvis-123"` |
| `region` | none | Where Google runs Jarvis and keeps its database. The same as in `infra/bootstrap/terraform.tfvars`. It can't be changed later | `"europe-west1"` |
| `billing_account` | none | The billing account that the budget emails are about | `"XXXXXX-XXXXXX-XXXXXX"` |
| `alert_email` | none | Where Google sends emails about errors and the budget | `"ada@example.com"` |
| `folder_id` | none | The shared Drive folder: the last part of its address in the browser | `"FOLDER_ID"` |
| `owner_name` | none | What Jarvis calls you. One line, at most 60 characters | `"Ada"` |
| `time_zone` | none | Your time zone, with a name from [this list](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones). Reminders and words such as "tomorrow" follow it | `"Europe/London"` |

## Optional

| Setting | Default | What it does | Example |
|---|---|---|---|
| `decimal_separator` | `"."` | What your sheets write decimals with. Use `","` for numbers such as 7,5 | `","` |
| `instructions_file` | `""` | A file with your own instructions, as a path from the root of the repository. See [Personal instructions](features.md#personal-instructions) | `"instructions.md"` |
| `file_creation_enabled` | `false` | Lets Jarvis create sheets. Turn it on only after you have stored a sign-in, or Jarvis can't start. See [Creating sheets](features.md#creating-sheets) | `true` |
| `calendar_ids` | `[]` | The calendars that Jarvis may use, shared with the bot's address. All are read, and new events go in the first. Without any, the calendar is off. If you take one out, Jarvis can't use it any more, and reminders about its events pause after the next one, until it is back. See [Google Calendar](features.md#google-calendar) | `["YOUR_CALENDAR_ID"]` |
| `monthly_budget` | `20` | The Google Cloud cost a month that you want emails about, as a whole number in your billing account's currency. It stops nothing, and leaves out Claude | `10` |
| `limits` | `{}` | The limits below that should differ from their defaults | `{ daily_runs = 30 }` |

## Filled in by the scripts

You don't need to write these yourself.

| Setting | Default | What it does | Filled in by |
|---|---|---|---|
| `owner_id` | none | Your Telegram ID, from `CHAT_ID` in `.env.telegram`. Jarvis answers only this person. If you change `CHAT_ID` later, change this line too | `deploy.py` |
| `image` | `""` | The version of the app that runs. Don't remove the line: without it, Terraform removes the service | `deploy.py` |

## Limits

Write them together in `limits`, without `limits.` in front. All are whole numbers above zero.

    limits = { daily_runs = 30, idle_hours = 8 }

| Limit | Default | Unit | What it does |
|---|---|---|---|
| `limits.notice` | 15 | seconds | After this, Jarvis says that it is still working |
| `limits.warn` | 60 | seconds | After this, it says what it is doing and shows **Stop** |
| `limits.stop` | 180 | seconds | After this, it stops the request and says what was saved. At most 240 |
| `limits.daily_runs` | 100 | requests a day | More are refused until midnight in your time zone. It limits the number of requests, not what they cost |
| `limits.approval_hours` | 24 | hours | How long buttons work |
| `limits.idle_hours` | 4 | hours | After this long without a message, the next one starts a new chat |
| `limits.file_mb` | 10 | MB | The biggest file that Jarvis reads. Telegram gives bots only files of up to 20 MB, so a higher value helps only for files in the folder |
| `limits.pdf_pages` | 50 | pages | The longest PDF that Jarvis reads |
| `limits.calendar_days` | 62 | days | The longest stretch of the calendar that Jarvis lists at once |
| `limits.calendar_events` | 200 | events | The most events in one listing. A longer list says that it was cut off. Also how many events of a series are checked before it is moved or split |
| `limits.wrap_up` | 135 | seconds | Internal: when Claude is told to finish. Keep it below `stop` |
| `limits.google_call` | 15 | seconds | Internal: how long one call to Google may take. Also how long one look at the event of a reminder may take in all. After that, Jarvis goes by the last known time |
| `limits.max_rounds` | 15 | steps | Internal: how many times Claude may use its tools in one request |

Terraform refuses a name that isn't in this list.

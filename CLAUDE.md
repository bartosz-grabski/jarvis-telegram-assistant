# Jarvis

A Telegram assistant for one person, the owner. It works on their real Google Sheets. `README.md` explains how to set it up and how it works, and `infra/README.md` how to deploy it step by step.

The code must fit any owner. Names, places, time zones and rules about particular sheets belong in the settings or in `instructions.md`, never in the code or in `prompt.py`.

## Rules

- **Changes go through pull requests.** Push, merge and deploy only after the owner says yes to that step.
- **Never open or print secrets:** `.env*`, `credentials*.json`, `*.tfvars`, Terraform state, `instructions.md` and `.claude/settings.local.json`. Scripts may read a value from them, but never show it.
- **The live bot is only ever asked questions,** with `scripts/ask_live.py`. Never ask it for a change.
- **Keep `src/assistant/help.md` true.** It is what Jarvis tells the owner about itself. Any change to what it can do, its buttons, messages, limits, reminders, undo, costs or alerts updates it in the same commit, even if the change is in `infra/`.
- **Keep `docs/features.md` and `docs/settings.md` true.** A change to a feature, setting or limit updates them in the same commit, including how to set it up. Examples never hold anyone's real address, project or IDs.
- **`scripts/check_phrases.py` costs money and is optional.** Ask the owner before every run.
- Test everything else on the fakes in `tests/fakes.py`, or on a throwaway sheet.

## Checks

    uv run python scripts/check.py          # style and secrets, in a second
    uv run python scripts/check.py tests    # everything but the database
    uv run python scripts/check.py all      # all of it, about a minute, needs Docker

Write a failing test before a fix. The hooks need `git config core.hooksPath .githooks` once per clone.

## Skills

- `review-change`: before a pull request
- `jarvis-behaviour`: when changing what Jarvis says or can do
- `deploy-jarvis`: only when the owner asks to deploy

## Answers to the owner

Short and in plain words. Start with the result and what needs their attention.

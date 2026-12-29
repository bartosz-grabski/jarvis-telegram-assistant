---
name: jarvis-behaviour
description: Use when changing how Jarvis talks or acts, such as its instructions in prompt.py, a tool or its description in tools.py, a button, a limit, an alert, the wording or length of replies and reminders, or when adding an ability.
---

# Change how Jarvis behaves

**Replies**
- After an edit, one short sentence says what was saved. The owner doesn't want to read the details.
- Add only what needs their attention: something skipped, unclear, partly saved or unexpected. Never leave that out to be brief.
- Texts that the app writes without Claude, such as reminders and buttons, follow the same rules. They are in `schedules.py`, `app.py` and `runner.py`.

**A new tool** in `tools.py`
- Is marked `read` or `write`. After an unexpected failure of a `write` tool, Claude is told to check before trying again.
- Reaches files only through `Folder.require`, so that it stays in the shared folder.
- Has a limit on time and size, taken from `Limits` in `config.py`.
- If it edits: goes through `Sheets`, which gives approval for formulas, the edit record and undo.
- Says plainly what went wrong, without quoting file contents in a log.

**Instructions**
- `prompt.py` is for every owner. What is only about one owner's sheets goes in their `instructions.md`.
- Say what to do and why in one sentence. Look first for a sentence to change instead of adding one, because each is paid for in every chat.
- What the code can guarantee belongs in the code, not in the instructions.
- If Jarvis gains an ability, remove it from "These aren't available yet" in `prompt.py`, `TEXT_ONLY` in `app.py` and the README.

**What Jarvis knows about itself**
- `src/assistant/help.md` answers the owner's questions about how Jarvis works. Read it with every change, correct what is no longer true and add what is new, in one line where possible.
- Write a limit as its name in `Limits`, such as `$approval_hours`, never as a number.
- `tests/test_help.py` fails for a tool, button or limit that is missing. It can't see that a sentence is wrong, so compare the text with the code.
- Only `read_help` loads it, so details about the app go there and not in `prompt.py`.

**Before the pull request**
1. Add a phrase to `tests/phrases.json` for each new behaviour, with what must change and what must not.
2. `uv run python scripts/prompt_size.py` shows what the change adds.
3. Offer to try the phrases with the real Claude. It costs money, so it is the owner's choice. The `review-change` skill says how, and keeps the result.
4. Tell the owner that deploying starts a new chat, so Jarvis forgets the current one but not the remembered facts.

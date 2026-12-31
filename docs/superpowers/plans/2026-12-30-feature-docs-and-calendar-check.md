# Feature Documentation and Calendar Access Check Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Document every feature and setting that Jarvis has today, and find out on real Google what the bot can do with a shared calendar.

**Architecture:** Two new pages, `docs/features.md` and `docs/settings.md`, are kept complete by tests that compare them with the code. A separate script acts as the bot on an empty test calendar and prints what Google allows. This plan covers steps 1 and 2 of the spec's "Order of work". Step 3, the calendar itself, gets its own plan after the check, because the results decide how it stores links and saves changes.

**Tech Stack:** Python 3.14, pytest, google-api-python-client, Markdown.

**Spec:** `docs/superpowers/specs/2026-12-30-google-calendar-design.md`

## Global Constraints

- Pushing, opening a pull request, merging, deploying and switching on a Google service each need the owner's yes.
- Never open or print `.env*`, `credentials*.json`, `*.tfvars`, Terraform state, `instructions.md` or `.claude/settings.local.json`.
- Documentation and code hold no person's name, address, project ID or calendar ID. Use `PROJECT_ID`, `YOUR_CALENDAR_ID` and `ada@example.com`.
- The bot's address is written as `assistant@PROJECT_ID.iam.gserviceaccount.com`, and the text says that it differs for every deployment.
- Nothing is ever tried on the owner's own calendar. The script refuses a calendar that isn't empty.
- Scope for the calendar: `https://www.googleapis.com/auth/calendar.events`.
- Plain, short sentences, as in the README. Lines of code have at most 100 characters.
- Don't document the calendar as a feature yet: it doesn't exist.

## Review Focus

- A calendar ID that is wrong or not shared: the script says to share it and names the bot's address, without a traceback. (Task 3)
- A calendar that has events: the script stops before writing anything. (Task 3)
- The script fails halfway: it still deletes the events it made, and says so if it can't. (Task 3)
- A limit's default changes in `config.py` but not in the page: a test fails. (Task 1)
- A reader follows a link from the README to a heading that was renamed: a test fails. (Task 2)

## Files

| File | Responsibility |
|---|---|
| `docs/settings.md` (new) | Every Terraform setting and limit |
| `docs/features.md` (new) | Every feature: use, setup, limits |
| `tests/test_docs.py` (new) | Both pages match the code, and links work |
| `README.md`, `infra/README.md`, `CLAUDE.md` | Links to the pages, and the rule to keep them true |
| `scripts/calendar_access_test.py` (new) | Tries the test calendar as the bot |
| `tests/test_calendar_access.py` (new) | The script, on a fake calendar |

---

### Task 1: Settings page

**Files:**
- Create: `docs/settings.md`, `tests/test_docs.py`
- Modify: `README.md` (setup step 5 and "What it costs"), `infra/README.md` ("Changing limits")

**Interfaces:**
- Produces: in `tests/test_docs.py`, `ROOT: Path`, `SETTINGS: str` and `rows(text: str) -> dict[str, list[str]]`, which maps the name in backticks in a table's first column to its other cells.

- [ ] **Step 1: Write the failing tests**

```python
VARIABLES = (ROOT / "infra" / "main" / "variables.tf").read_text()

def test_every_setting_is_explained():
    assert set(re.findall(r'^variable "(\w+)"', VARIABLES, re.MULTILINE)) <= set(rows(SETTINGS))

def test_every_limit_is_explained_with_its_default():
    shown = {name: cells[0] for name, cells in rows(SETTINGS).items() if name.startswith("limits.")}
    assert shown == {f"limits.{f.name}": str(f.default) for f in fields(Limits)}

def test_examples_hold_no_real_addresses():
    found = set(re.findall(r"[\w.+-]+@[\w.-]+\w", SETTINGS))
    assert found <= {"ada@example.com", "assistant@PROJECT_ID.iam.gserviceaccount.com"}
```

- [ ] **Step 2: Run them**

Run: `uv run python -m pytest tests/test_docs.py -q`
Expected: FAIL, because `docs/settings.md` doesn't exist.

- [ ] **Step 3: Write `docs/settings.md`**

Start with where settings live (`infra/main/terraform.tfvars`, ignored by git) and that a change needs `uv run python scripts/deploy.py`. Then two tables:
- Settings: name, default or "required", meaning, example. Group them as required, optional, and filled in by scripts (`owner_id`, `image`). Take the meanings from `variables.tf`.
- Limits: name as `limits.NAME`, default, unit, what the owner notices. Mark `wrap_up`, `google_call` and `max_rounds` as internal. Say that `stop` can be at most 240, and that `daily_runs` limits requests, not Claude's cost.

End with one example block that sets two limits.

- [ ] **Step 4: Link to it**

In the README's step 5, keep the settings needed for the first deployment and link to the page for the rest. In `infra/README.md`, replace the text under "Changing limits" with one sentence and the link.

- [ ] **Step 5: Run the tests again**

Run: `uv run python -m pytest tests/test_docs.py -q`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add docs/settings.md tests/test_docs.py README.md infra/README.md
git commit -m "Document every setting and limit"
```

### Task 2: Features page

**Files:**
- Create: `docs/features.md`
- Modify: `tests/test_docs.py`, `README.md` ("It can", "Optional"), `CLAUDE.md` (Rules)

**Interfaces:**
- Consumes: `ROOT` and `SETTINGS` from Task 1; `build_registry()` from `assistant.tools`.
- Produces: `FEATURES: str` and `TOOL_SECTIONS: dict[str, str]`, tool name to heading. The calendar plan adds to both.

- [ ] **Step 1: Write the failing tests**

```python
TOOL_SECTIONS = {
    "list_files": "Google Sheets", "read_sheet": "Google Sheets",
    "change_cells": "Google Sheets", "append_row": "Google Sheets", "add_tab": "Google Sheets",
    "read_formulas": "Formulas and approval", "undo_last_change": "Undo",
    "read_file": "Files and photos",
    "create_reminder": "Reminders", "list_schedules": "Reminders",
    "change_schedule": "Reminders", "cancel_schedule": "Reminders",
    "create_sheet_check": "Sheet checks", "create_sheet_file": "Creating sheets",
    "remember": "Remembered facts", "forget": "Remembered facts",
    "ask_choice": "Chats and questions", "read_help": "Chats and questions",
}
OTHER_SECTIONS = {"Personal instructions", "Limits", "Alerts and budget"}
PARTS = ("**Try it:**", "**Set up:**", "**Settings and limits:**", "**It can't:**")

def sections(text): ...  # "## " heading -> its text

def test_every_tool_has_a_section():
    assert {s["name"] for s in build_registry().schemas()} == set(TOOL_SECTIONS)
    assert set(sections(FEATURES)) == set(TOOL_SECTIONS.values()) | OTHER_SECTIONS

def test_every_section_has_the_same_parts():
    missing = [(h, p) for h, body in sections(FEATURES).items() for p in PARTS if p not in body]
    assert missing == []

def test_links_between_pages_work():
    # For README.md, infra/README.md and docs/*.md: each relative link's file exists, and its
    # #anchor is a heading there (lowercase, punctuation removed, spaces as hyphens).
    assert broken_links() == []
```

Also run the address test from Task 1 on `FEATURES`, by parametrizing it.

- [ ] **Step 2: Run them**

Run: `uv run python -m pytest tests/test_docs.py -q`
Expected: FAIL, because `docs/features.md` doesn't exist.

- [ ] **Step 3: Write `docs/features.md`**

One `##` section for each heading in the test, starting with one or two sentences on what it does, then the four parts. "Set up" says "Nothing to set up." where that is true. Check each statement against the code, not only against `help.md`. These need the most care:
- Google Sheets: how to find the bot's address with `terraform -chdir=infra/bootstrap output assistant_email`, that it differs for every deployment, and sharing the folder as Editor.
- Sheet checks: the columns a sheet needs, that Done writes the day's date, and that the done column can't hold formulas.
- Creating sheets: link to "Letting the bot create sheets" in `infra/README.md`, without repeating its steps.
- Personal instructions: move the README's three steps here, with the 20,000 character limit and the warning about passwords.
- Alerts and budget: `alert_email`, `monthly_budget`, that the budget stops nothing, and the separate Claude spend limit.

- [ ] **Step 4: Update the README and `CLAUDE.md`**

README: link the "It can" list to the page, and shorten "Optional" to links. Add to the rules in `CLAUDE.md`:

> - **Keep `docs/features.md` and `docs/settings.md` true.** A change to a feature, setting or limit updates them in the same commit, including how to set it up. Examples never hold anyone's real address, project or IDs.

- [ ] **Step 5: Run every fast check and test**

Run in one call: `uv run python scripts/check.py & uv run python scripts/check.py tests & wait`
Expected: every line starts with `pass`.

- [ ] **Step 6: Commit**

```bash
git add docs/features.md tests/test_docs.py README.md CLAUDE.md
git commit -m "Document every feature and how to set it up"
```

- [ ] **Step 7: Review, then ask for the first pull request**

Use the `review-change` skill. Then ask the owner before pushing and opening the pull request.

### Task 3: Calendar access check

**Files:**
- Create: `scripts/calendar_access_test.py`, `tests/test_calendar_access.py`
- Modify: `README.md` (script table)

**Interfaces:**
- Consumes: `ScriptError` and `setting` from `push_secrets`; `services_for`'s pattern of one connection for each request, in `assistant/drive.py`.
- Produces:

```python
@dataclass(frozen=True)
class Finding:
    question: str
    answer: str
    ok: bool = True  # False only if the calendar feature can't work

def calendar_service(assistant: str) -> Any  # impersonates the bot, like bot_services
def check(service: Any, calendar: str) -> list[Finding]
def check_guest(service: Any, calendar: str) -> list[Finding]
def show(findings: list[Finding]) -> int  # prints one line each; 1 if any is not ok
```

- [ ] **Step 1: Write a small fake calendar and the failing tests**

`FakeCalendar` in the test file supports `events().list/get/insert/patch/delete/instances`, honours `request.headers["If-Match"]`, and can be told to refuse with a status. Tests:

```python
def test_a_calendar_with_events_is_left_alone():
    calendar = FakeCalendar(events=[{"id": "a", "summary": "Mine"}])
    with pytest.raises(ScriptError, match="not empty"):
        check(calendar, "test")
    assert calendar.writes == []

@pytest.mark.parametrize("status", [403, 404])
def test_a_calendar_that_is_not_shared_is_explained(status):
    with pytest.raises(ScriptError, match="Share the calendar"):
        check(FakeCalendar(refuse=status), "test")

def test_everything_it_made_is_deleted_even_after_a_failure():
    calendar = FakeCalendar(fail_on="patch")
    check(calendar, "test")
    assert calendar.events == {}

def test_a_failed_change_means_the_feature_cannot_work():
    assert not all(f.ok for f in check(FakeCalendar(fail_on="patch"), "test"))

def test_an_ignored_if_match_is_only_reported():
    findings = check(FakeCalendar(ignores_etags=True), "test")
    assert all(f.ok for f in findings)
    assert any("If-Match" in f.question and f.answer == "no" for f in findings)

def test_guest_check_touches_only_the_event_made_for_it():
    # Refuses unless the calendar's only event is titled "Jarvis guest test".
    with pytest.raises(ScriptError, match="Jarvis guest test"):
        check_guest(FakeCalendar(events=[{"id": "a", "summary": "Mine"}]), "test")

def test_errors_never_quote_the_calendar():
    with pytest.raises(ScriptError) as caught:
        check(FakeCalendar(refuse=404), "secret-calendar-id")
    assert "secret-calendar-id" not in str(caught.value)
```

- [ ] **Step 2: Run them**

Run: `uv run python -m pytest tests/test_calendar_access.py -q`
Expected: FAIL, because the script doesn't exist.

- [ ] **Step 3: Implement the script**

`--calendar YOUR_CALENDAR_ID`, and `--guest` for the second mode. `check` asks, in this order:
1. Can it list, create, change and delete an event? `ok=False` if not.
2. Is a change with an outdated `If-Match` refused, for `patch` and for `delete`?
3. What does a second `insert` with the same ID give? Answer: the status.
4. In a weekly series of four, after its start moves by an hour, does the third occurrence keep its `id` and `originalStartTime`?
5. After one occurrence was moved by hand, what happens to it when the whole series moves, and when the series is split by ending the old one with `UNTIL` and inserting a new one?

Events are created 30 days ahead with `sendUpdates="none"`, and deleted in `finally`. If deleting fails, print the titles to delete by hand.

`check_guest` changes the title of the event with `sendUpdates="all"`, reads it back, and deletes it. It reports whether each was allowed, and whether `organizer.self` is true.

Google's error texts can quote the calendar ID, so print only the type and status. A 403 for a service that isn't switched on (reason `accessNotConfigured`) gets its own message, not the one about sharing.

- [ ] **Step 4: Run the tests, then all checks**

Run in one call: `uv run python -m pytest tests/test_calendar_access.py -q & uv run python scripts/check.py & wait`
Expected: PASS, and every check passes.

- [ ] **Step 5: Add the script to the README's table and commit**

```bash
git add scripts/calendar_access_test.py tests/test_calendar_access.py README.md
git commit -m "Add a check of what the bot can do with a shared calendar"
```

### Task 4: Run the check with the owner

**Files:**
- Modify: `docs/superpowers/specs/2026-12-30-google-calendar-design.md`

- [ ] **Step 1: Ask the owner for two things**

1. A yes to `gcloud services enable calendar-json.googleapis.com --project=PROJECT_ID` in the live project. The service itself is free. Terraform takes it over in the calendar plan.
2. A new, empty calendar, shared with the bot's address as **Make changes and see event details**, and its ID.

- [ ] **Step 2: Run the first mode**

Run: `uv run python scripts/calendar_access_test.py --calendar YOUR_CALENDAR_ID`
Expected: an answer to all five questions, and an empty calendar afterwards.

If question 1 fails, stop. Tell the owner, and go back to choosing an approach.

- [ ] **Step 3: Run the guest mode**

Ask the owner to add one event titled "Jarvis guest test", with a second address of their own as its only guest. Tell them that Google will email that address. Then run the command with `--guest`.

- [ ] **Step 4: Write the answers into the spec and commit**

Add "Results of the access check" with one line for each answer, and correct any rule in the spec that they change. No calendar ID or address goes in.

```bash
git add docs/superpowers/specs/2026-12-30-google-calendar-design.md
git commit -m "Record what Google allows on a shared calendar"
```

- [ ] **Step 5: Write the calendar plan**

Use superpowers:writing-plans for the spec's step 3, with these results. The owner reviews that plan before any calendar code is written.

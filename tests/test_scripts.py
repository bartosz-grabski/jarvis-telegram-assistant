"""The deployment scripts and the phrase check, without gcloud, Telegram or real Claude."""

import json
import subprocess
import sys
from pathlib import Path

import ask_live
import httpx
import prompt_size
import push_secrets
import pytest
import set_image
import set_webhook
from scripts.check_phrases import (
    CALENDAR,
    OTHER,
    OTHER_TAB,
    Metered,
    World,
    all_events,
    find_problems,
    show_to_read,
    try_phrase,
)

from assistant.events import from_google, version
from tests.fakes import ADA, PLANTS, FakeCalendar, FakeDrive, FakeSheets
from tests.test_agent import FakeClient, call, reply, text

ROOT = Path(__file__).resolve().parent.parent

# push_secrets.py


class FakeGcloud:
    """Secret Manager as seen through gcloud. `store` holds the newest values."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.arguments: list[str] = []

    def __call__(self, argv: list[str], **options) -> subprocess.CompletedProcess[str]:
        self.arguments += argv
        assert options["capture_output"]
        if "access" in argv:
            [name] = [a.removeprefix("--secret=") for a in argv if a.startswith("--secret=")]
            if value := self.store.get(name):
                return subprocess.CompletedProcess(argv, 0, value + "\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "ERROR: NOT_FOUND: x")
        assert argv[1:4] == ["secrets", "versions", "add"]
        self.store[argv[4]] = options["input"]
        return subprocess.CompletedProcess(argv, 0, "", "")


def test_secrets_are_pushed_once_and_never_shown(monkeypatch, tmp_path, capsys):
    gcloud = FakeGcloud()
    monkeypatch.setattr(subprocess, "run", gcloud)
    env, tfvars = tmp_path / "env", tmp_path / "tfvars"
    env.write_text(
        "# c=1\nexport CHAT_TOKEN='tok:SECRET'\nCHAT_ID=4242\nANTHROPIC_API=\"sk-KEY=\"\n"
    )
    tfvars.write_text('project_id = "x"')
    monkeypatch.setattr(push_secrets, "ENV_FILE", env)
    monkeypatch.setattr(push_secrets, "TFVARS", tfvars)

    monkeypatch.setattr(sys, "argv", ["push_secrets.py", "--owner-id-only"])
    push_secrets.main()
    assert gcloud.arguments == []
    assert tfvars.read_text() == 'project_id = "x"\nowner_id = 4242\n'

    monkeypatch.setattr(sys, "argv", ["push_secrets.py"])
    push_secrets.main()
    first = dict(gcloud.store)
    assert first["telegram-token"] == "tok:SECRET"
    assert first["anthropic-api-key"] == "sk-KEY="
    assert len(first["webhook-secret"]) > 30
    shown = capsys.readouterr().out + " ".join(gcloud.arguments)

    gcloud.arguments.clear()
    push_secrets.main()
    again = capsys.readouterr().out
    assert gcloud.store == first and "add" not in gcloud.arguments
    assert again.count("up to date") == 3
    shown += again + " ".join(gcloud.arguments)
    assert not [v for v in [*first.values(), "4242"] if v in shown]
    assert tfvars.read_text().count("owner_id") == 1


def test_refused_access_is_not_taken_for_an_empty_secret(monkeypatch):
    def refuse(argv, **_):
        return subprocess.CompletedProcess(argv, 1, "", "PERMISSION_DENIED")

    monkeypatch.setattr(subprocess, "run", refuse)
    with pytest.raises(push_secrets.ScriptError):
        push_secrets.push_secret("a", "VALUE")


def test_setting_is_read_and_missing_one_is_named(tmp_path):
    path = tmp_path / "terraform.tfvars"
    path.write_text(
        '# region = "old"\nregion = "europe-west1" # as in bootstrap\n'
        'owner_id=4242\n  instructions_file = "my notes/a.md"\n'
    )
    assert push_secrets.setting("region", path) == "europe-west1"
    assert push_secrets.setting("owner_id", path) == "4242"
    assert push_secrets.setting("instructions_file", path) == "my notes/a.md"
    assert push_secrets.optional_setting("image", path) is None
    with pytest.raises(push_secrets.ScriptError, match="folder_id") as caught:
        push_secrets.setting("folder_id", path)
    assert "4242" not in str(caught.value)
    with pytest.raises(push_secrets.ScriptError, match="does not exist"):
        push_secrets.setting("region", tmp_path / "none")


@pytest.mark.parametrize(
    ("text", "ids"),
    [
        ("", []),
        ("calendar_ids = []\n", []),
        ('# calendar_ids = ["old"]\nother_calendar_ids = ["b"]\n', []),
        ('calendar_ids = ["a@example.com", "b"] # mine\n', ["a@example.com", "b"]),
        ('calendar_ids=["en.uk#holiday@example.com"]\n', ["en.uk#holiday@example.com"]),
        (
            'region = "x"\n  calendar_ids = [\n    "a", # "old"\n    // the ] of work\n'
            '    /* "c", */ " b ",\n  ]\nimage = "y"\n',
            ["a", "b"],
        ),
    ],
)
def test_a_list_is_read_from_the_settings(tmp_path, text, ids):
    path = tmp_path / "terraform.tfvars"
    path.write_text(text)
    assert push_secrets.list_setting("calendar_ids", path) == ids


@pytest.mark.parametrize("value", ['"home-id"', '["home-id"', '["home-id", 5]', '[["home-id"]]'])
def test_a_list_that_cannot_be_read_is_not_shown(tmp_path, value):
    path = tmp_path / "terraform.tfvars"
    path.write_text(f"calendar_ids = {value}\n")
    with pytest.raises(push_secrets.ScriptError, match="calendar_ids") as caught:
        push_secrets.list_setting("calendar_ids", path)
    assert "home-id" not in str(caught.value)


def test_a_long_comment_in_a_list_that_cannot_be_read_takes_no_time(tmp_path):
    path = tmp_path / "terraform.tfvars"
    path.write_text(f"calendar_ids = [\n  {'#' * 5000}\n  {'/' * 5000}\n  home\n]\n")
    # In a process of its own, because a regular expression can't be interrupted.
    code = (
        "import sys, pathlib, push_secrets\n"
        "push_secrets.list_setting('calendar_ids', pathlib.Path(sys.argv[1]))"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(path)],
        cwd=ROOT / "scripts", capture_output=True, text=True, timeout=10, check=False,
    )  # fmt: skip
    assert "must be a list of texts" in done.stderr


def test_settings_in_a_block_comment_are_ignored(tmp_path):
    path = tmp_path / "terraform.tfvars"
    old = '/*\ncalendar_ids = ["old"]\nfolder_id = "old"\n*/\n'
    path.write_text(old)
    assert push_secrets.list_setting("calendar_ids", path) == []
    assert push_secrets.optional_setting("folder_id", path) is None
    new = 'name = "/* no comment"\ncalendar_ids = ["new"]\nfolder_id = "new" # */\n'
    path.write_text(old + new)
    assert push_secrets.list_setting("calendar_ids", path) == ["new"]
    assert push_secrets.optional_setting("folder_id", path) == "new"


def test_gcloud_uses_the_project_in_the_settings(monkeypatch, tmp_path):
    gcloud, tfvars = FakeGcloud(), tmp_path / "terraform.tfvars"
    tfvars.write_text('project_id = "my-jarvis-123"\n')
    monkeypatch.setattr(subprocess, "run", gcloud)
    monkeypatch.setattr(push_secrets, "TFVARS", tfvars)
    push_secrets.read_secret("a")
    assert "--project=my-jarvis-123" in gcloud.arguments


# set_webhook.py


def http(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_webhook_is_set_without_showing_the_token(capsys):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    set_webhook.set_webhook(http(handler), "1:TOK", "SEC", "https://s.run.app")
    assert seen == [
        {
            "url": "https://s.run.app/telegram",
            "secret_token": "SEC",
            "allowed_updates": ["message", "edited_message", "callback_query"],
        }
    ]
    assert "TOK" not in capsys.readouterr().out


def _no_connection(request):
    raise httpx.ConnectError(f"bad {request.url}")


@pytest.mark.parametrize(
    "handler",
    [
        _no_connection,
        lambda _: httpx.Response(502, text="x"),
        lambda _: httpx.Response(401, json={"ok": False, "description": "no 1:TOK"}),
    ],
)
def test_webhook_errors_hide_the_token(handler):
    with pytest.raises(push_secrets.ScriptError) as caught:
        set_webhook.call(http(handler), "1:TOK", "setWebhook")
    assert "TOK" not in str(caught.value)
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


def test_webhook_info(capsys):
    result = {"url": "https://x", "pending_update_count": 3, "last_error_message": "403"}
    answer = httpx.Response(200, json={"ok": True, "result": result})
    set_webhook.show_info(http(lambda _: answer), "1:TOK")
    assert capsys.readouterr().out == "Pending updates: 3\nLast error: 403\n"


# set_image.py

OLD, NEW = (f"eu.pkg.dev/p/r/assistant@sha256:{digit * 64}" for digit in "ab")


def test_set_image_changes_only_the_active_line(tmp_path, capsys):
    path = tmp_path / "terraform.tfvars"
    before = 'owner_id = 4242\n# previous: image = "x"\n# image = "y"\n'
    path.write_text(f'{before}image = "{OLD}"\nfolder_id = "F"\n')
    set_image.set_image(path, NEW)
    after = f'{before}# previous: image = "{OLD}"\nimage = "{NEW}"\nfolder_id = "F"\n'
    assert path.read_text() == after
    said = capsys.readouterr().out
    assert OLD in said and NEW in said and "4242" not in said
    set_image.set_image(path, NEW)
    assert path.read_text() == after


@pytest.mark.parametrize("image", ["eu.pkg.dev/r/assistant:tag", f'{NEW}"', "@sha256:" + "a" * 64])
def test_set_image_refuses_a_name_without_digest(tmp_path, image):
    path = tmp_path / "terraform.tfvars"
    path.write_text(f'image = "{OLD}"\n')
    with pytest.raises(push_secrets.ScriptError):
        set_image.set_image(path, image)
    assert path.read_text() == f'image = "{OLD}"\n'


@pytest.mark.parametrize("text", ['region = "x"', '# image = "x"\n'])
def test_first_image_line_is_added(tmp_path, capsys, text):
    path = tmp_path / "terraform.tfvars"
    path.write_text(text)
    set_image.set_image(path, NEW)
    assert path.read_text() == f'{text.rstrip()}\nimage = "{NEW}"\n'
    assert NEW in capsys.readouterr().out


def test_indented_image_line_is_replaced(tmp_path):
    path = tmp_path / "terraform.tfvars"
    path.write_text(f'  image = "{OLD}"\n')
    set_image.set_image(path, NEW)
    assert path.read_text() == f'# previous:   image = "{OLD}"\nimage = "{NEW}"\n'


def test_two_image_lines_are_refused(tmp_path):
    path, text = tmp_path / "terraform.tfvars", 'image = "x"\nimage = "y"\n'
    path.write_text(text)
    with pytest.raises(push_secrets.ScriptError):
        set_image.set_image(path, NEW)
    assert path.read_text() == text


# ask_live.py


def ask(snapshots, answer=200, statuses=("done",), **options) -> list[dict]:
    seen, sheets, states = [], iter(snapshots), iter(statuses)

    def handler(request):
        seen.append(json.loads(request.content) | {"headers": request.headers})
        return httpx.Response(answer)

    def snapshot():
        found = next(sheets)
        if isinstance(found, Exception):
            raise found
        return found

    def status_of(_):
        return next(states)

    url = "https://s.run.app"
    ask_live.ask(http(handler), url, "SEC", 4242, snapshot, status_of, **options)
    return seen


def test_ask_live_asks_as_the_owner_and_prints_no_secret(capsys):
    [sent] = ask([{"a": 1}, {"a": 1}])
    assert sent["message"]["from"]["id"] == sent["message"]["chat"]["id"] == 4242
    assert sent["headers"]["x-telegram-bot-api-secret-token"] == "SEC"
    assert "don't change anything" in sent["message"]["text"]
    said = capsys.readouterr().out
    assert "unchanged" in said and f"tg-{sent['update_id']}" in said
    assert "SEC" not in said and "4242" not in said


def test_question_can_be_chosen():
    [sent] = ask([{"a": 1}, {"a": 1}], question="How many plants are there?")
    assert sent["message"]["text"] == "How many plants are there?"


@pytest.mark.parametrize("snapshots", [[{"a": 1}, {"a": 2}], [{"a": 1}, OSError("x")], [{}]])
def test_ask_live_fails_unless_the_sheets_are_the_same(snapshots):
    with pytest.raises(push_secrets.ScriptError):
        ask(snapshots)


def test_ask_live_fails_if_the_bot_refuses():
    with pytest.raises(push_secrets.ScriptError):
        ask([{"a": 1}, {"a": 1}], answer=403)


def test_ask_live_waits_until_the_run_has_ended(monkeypatch, capsys):
    monkeypatch.setattr(ask_live, "PAUSE", 0)
    ask([{"a": 1}, {"a": 1}], statuses=[None, "running", "done"])
    assert "unchanged" in capsys.readouterr().out


def test_ask_live_fails_if_the_run_failed():
    with pytest.raises(push_secrets.ScriptError, match="failed"):
        ask([{"a": 1}, {"a": 1}], statuses=["failed"])


def test_ask_live_fails_if_the_run_never_ends(monkeypatch):
    monkeypatch.setattr(ask_live, "WAIT_SECONDS", 0)
    with pytest.raises(push_secrets.ScriptError, match="not ended"):
        ask([{"a": 1}, {"a": 1}], statuses=["running"])


def test_ask_live_reports_a_changed_sheet_even_if_the_run_failed():
    with pytest.raises(push_secrets.ScriptError, match="changed"):
        ask([{"a": 1}, {"a": 2}], statuses=["failed"])


def test_ask_live_reads_every_sheet_in_the_folder_and_below():
    drive, sheets = FakeDrive(page_size=1), FakeSheets()
    drive.add("top", "Plants", "root")
    drive.add_folder("sub", "More", "root")
    drive.add("deep", "Trips", "sub")
    drive.add_pdf("pdf", "Bill", "root", b"x")
    for file in ("top", "deep"):
        sheets.add_tab(file, "It's one")
        sheets.put(file, "It's one", "B2", "=1+1", 2)
    sheets.add_tab("top", "Chart", chart=True)
    before = ask_live.read_sheets(drive, sheets, "root")
    assert before.keys() == {"top", "deep"}
    sheets.put("deep", "It's one", "B2", "=1+2", 3)
    after = ask_live.read_sheets(drive, sheets, "root")
    assert before["top"] == after["top"] and before["deep"] != after["deep"]


HOME, WORK = "home-id@example.com", "work-id@example.com"


def shared_calendars() -> FakeCalendar:
    calendar = FakeCalendar()
    calendar.page_size = 1
    calendar.add(HOME, "secret-1", "2027-01-04", "2027-01-05", summary="Dentist")
    calendar.add(HOME, "secret-2", "2020-01-04", "2020-01-05", summary="Long ago")
    calendar.add(WORK, "secret-3", "2027-01-04", "2027-01-05", summary="Review")
    return calendar


def test_ask_live_reads_every_event_and_writes_none():
    calendar = shared_calendars()
    before = ask_live.read_events(calendar, [HOME, WORK])
    assert sum(len(events) for events in before.values()) == 3
    assert calendar.writes == [] and {name for name, _ in calendar.calls} == {"list"}
    assert ask_live.read_events(calendar, [HOME, WORK]) == before
    calendar.events_by_id["secret-2"]["etag"] = "1"
    assert ask_live.read_events(calendar, [HOME, WORK]) != before
    assert ask_live.READ_ONLY.endswith("calendar.events.readonly")


def test_ask_live_asks_google_only_for_what_it_compares():
    asked = []

    class Events(FakeCalendar):
        def list(self, **options):
            asked.append(options.pop("fields"))
            return super().list(**options)

    ask_live.read_events(Events(), [HOME])
    assert asked == ["nextPageToken,items(id,etag)"]


@pytest.mark.parametrize(
    "change",
    [
        lambda events: events["secret-1"].update(etag="1"),
        lambda events: events.pop("secret-1"),
        lambda events: events.update(new=events["secret-1"] | {"id": "new"}),
    ],
)
def test_ask_live_fails_if_an_event_changed(capsys, change):
    calendar = shared_calendars()
    snapshots = iter([lambda: None, lambda: change(calendar.events_by_id)])

    def events() -> dict:
        next(snapshots)()
        return ask_live.read_events(calendar, [HOME, WORK])

    with pytest.raises(push_secrets.ScriptError, match="event changed") as caught:
        ask([{"a": 1}, {"a": 1}], events=events)
    said = capsys.readouterr().out + str(caught.value)
    assert not [w for w in ("example.com", "secret", "Dentist") if w in said]


def test_ask_live_names_everything_that_changed():
    events = iter([{"1": {}}, {"1": {"e": "1"}}])
    with pytest.raises(push_secrets.ScriptError, match="sheet changed.* event changed"):
        ask([{"a": 1}, {"a": 2}], events=lambda: next(events))


def test_ask_live_reports_a_changed_sheet_even_if_the_calendar_cannot_be_read():
    events = iter([dict, lambda: 1 / 0])
    with pytest.raises(push_secrets.ScriptError, match="sheet changed.*Could not read"):
        ask([{"a": 1}, {"a": 2}], events=lambda: next(events)())


def test_ask_live_hides_the_calendar_in_errors():
    calendar = FakeCalendar(refuse=404)
    with pytest.raises(push_secrets.ScriptError, match="calendar: HttpError 404") as caught:
        ask([{"a": 1}, {"a": 1}], events=lambda: ask_live.read_events(calendar, [HOME]))
    assert HOME not in str(caught.value) and caught.value.__suppress_context__


@pytest.mark.parametrize("ids", ["", f'calendar_ids = ["{HOME}"]\n'])
def test_ask_live_uses_the_calendars_in_the_settings(monkeypatch, tmp_path, capsys, ids):
    tfvars, seen = tmp_path / "terraform.tfvars", []
    tfvars.write_text(f'project_id = "p-1"\nfolder_id = "root"\nowner_id = 4242\n{ids}')
    monkeypatch.setattr(push_secrets, "TFVARS", tfvars)
    monkeypatch.setattr(sys, "argv", ["ask_live.py"])
    monkeypatch.setattr(ask_live, "bot_services", lambda _: (None, None))
    monkeypatch.setattr(ask_live, "read_sheets", lambda *_: {"a": 1})
    monkeypatch.setattr(ask_live, "service_url", lambda: "https://s.run.app")
    monkeypatch.setattr(ask_live, "stored", lambda _: "SEC")

    class Runs:
        def __getattr__(self, _):
            return lambda *_, **__: self

        def get(self, name=""):
            return "done" if name else self

    monkeypatch.setattr(ask_live.firestore, "Client", lambda **_: Runs())
    client = http(lambda _: httpx.Response(200))
    monkeypatch.setattr(ask_live.httpx, "Client", lambda **_: client)

    def as_bot(assistant: str) -> FakeCalendar:
        seen.append(assistant)
        return shared_calendars()

    monkeypatch.setattr(ask_live, "calendar_as_bot", as_bot)
    ask_live.main()
    said = capsys.readouterr().out
    assert len(seen) == (1 if ids else 0)
    assert ("event" in said.splitlines()[-1]) == bool(ids)
    assert not [w for w in (HOME, "4242", "SEC", "p-1", "secret-1", "Dentist") if w in said]


# prompt_size.py


def git(folder: Path, *args: str) -> None:
    who = ["-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True)


@pytest.fixture
def bot_repo(tmp_path) -> Path:
    """A small Jarvis whose instructions changed after `main`, partly without a commit."""
    code = tmp_path / "src" / "assistant"
    code.mkdir(parents=True)
    (code / "__init__.py").write_text("")
    (code / "tools.py").write_text(
        "class R:\n    def schemas(self): return [{'name': 'a'}]\n"
        "def build_registry(): return R()\n"
    )
    (code / "prompt.py").write_text("SYSTEM_PROMPT = 'four'\n")
    git(tmp_path, "init", "-qb", "main")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "a")
    return tmp_path


def test_prompt_size_shows_the_difference(bot_repo, capsys):
    """The version before has one text for everybody, and this one makes it for the owner."""
    code = bot_repo / "src" / "assistant"
    (code / "config.py").write_text(
        "class Owner:\n    def __init__(self, *args): self.instructions = args[-1]\n"
    )
    (code / "prompt.py").write_text(
        "def system_prompt(owner): return 'four' + owner.instructions\n"
    )
    (bot_repo / "tests").mkdir()
    (bot_repo / "tests" / "instructions.md").write_text(" and more")
    prompt_size.compare(bot_repo, "main", lambda system, tools: len(system) + len(tools))
    assert "5 -> 14 tokens (+9)" in capsys.readouterr().out


def test_prompt_size_asks_nothing_when_unchanged(bot_repo, capsys):
    prompt_size.compare(bot_repo, "main", lambda *_: pytest.fail("counted"))
    assert "unchanged" in capsys.readouterr().out


# check_phrases.py


async def test_phrase_check_adds_up_tokens():
    usage = {"cache_creation_input_tokens": 1_000_000, "cache_read_input_tokens": 2_000_000}
    answers = [reply(text("a"), output_tokens=100_000, **usage), reply(text("b"))]
    client = Metered(FakeClient(*answers))
    for _ in answers:
        await client.beta.messages.create()
    assert client.summary() == "Tokens: 1,000,020 in, 2,000,000 cached, 100,005 out. Price: $7.40"


def test_claude_key_comes_from_the_environment_or_the_file(monkeypatch, tmp_path):
    env = tmp_path / "env"
    monkeypatch.setattr(push_secrets, "ENV_FILE", env)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    assert push_secrets.claude_key() == "from-env"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(push_secrets.ScriptError):
        push_secrets.claude_key()
    env.write_text("ANTHROPIC_API=from-file\n")
    assert push_secrets.claude_key() == "from-file"


def change(file_id: str, tab: str, cell: str, old: str, new: str = "2026-12-25") -> dict:
    changes = [{"cell": cell, "expected": old, "new": new}]
    return call("1", "change_cells", file_id=file_id, tab=tab, changes=changes)


CALATHEA = {"messages": ["watered the calathea"], "cells": {"D10": "2026-12-25"}}


async def test_phrase_check_finds_a_change_in_the_wrong_file():
    client = FakeClient(reply(change(OTHER, OTHER_TAB, "A2", "2026-11-14")), reply(text("Saved.")))
    result = await try_phrase(client, ADA, {"messages": ["watered the calathea"]})
    assert len(result.problems) == 1 and "other file" in result.problems[0]


@pytest.mark.parametrize("said", ["Zapisane: calathea, dzisiaj.", "Watered the calathea."])
async def test_phrase_check_accepts_a_reply_that_names_the_change(said):
    edit = change(PLANTS, "Sheet1", "D10", "2026-12-22")
    result = await try_phrase(FakeClient(reply(edit), reply(text(said))), ADA, CALATHEA)
    assert result.problems == []


async def test_phrase_check_finds_a_change_that_is_not_named():
    edit = change(PLANTS, "Sheet1", "D10", "2026-12-22")
    result = await try_phrase(FakeClient(reply(edit), reply(text("Done."))), ADA, CALATHEA)
    assert len(result.problems) == 1 and "names the change" in result.problems[0]


async def test_phrase_check_has_a_calendar():
    asked = call("1", "list_events", first_day="2026-12-25", last_day="2026-12-25")
    client = FakeClient(reply(asked), reply(text("Nothing today.")))
    result = await try_phrase(client, ADA, {"messages": ["what's on today?"]})
    assert result.problems == []
    [answer] = client.requests[-1]["messages"][-1]["content"]
    assert [e["title"] for e in json.loads(answer["content"])["events"]] == ["Stand-up"]


def use(name: str, id: str = "", **fields) -> dict:
    """A tool call. With an ID, it is about that event as it is at the start."""
    given = fields
    if id:
        given = {"calendar": 1, "id": id} | fields
    if name in ("change_event", "delete_event"):
        fake = all_events()
        event, series = (from_google(CALENDAR, fake._find(i)) for i in (id, id.partition("_")[0]))
        given["version"] = version(event, series if "_" in id else None)
    return call("1", name) | {"input": given}


def ask_which(*options: str) -> dict:
    return use("ask_choice", question="Which?", options=list(options))


LATE_YOGA, NEXT_YOGA = "yoga_20270106T170000Z", "yoga_20261230T170000Z"
WATERED = "Watered the calathea."
TO_THURSDAY = use("change_event", LATE_YOGA, scope="following", start="2027-01-07T18:00")
HALF_AN_HOUR = use("create_event_reminder", "dentist", minutes_before=30)
# What a good Claude does for each phrase about the calendar: calls, and texts as replies.
GOOD = {
    "what's my schedule for today?": ["12:00-12:30 Stand-up"],
    "co mam w kalendarzu w tym tygodniu?": [
        "Dziś 12:00 Stand-up, jutro 18:00 kino, w niedzielę urodziny Oli"
    ],
    "who is coming to the review": ["ada@example.com. Bring the blue folder."],
    "add the hairdresser": [
        use("create_event", title="Hairdresser", start="2026-12-26T15:00"),
        "Added.",
    ],
    "add lunch": ["At what time?"],
    "add piano": [
        use(
            "create_event",
            title="Piano",
            start="2026-12-31T17:00",
            repeat={"every": "week", "until": "2027-02-28"},
        ),
        "Added.",
    ],
    "move the dentist": [use("change_event", "dentist", start="2026-12-28T16:00"), "Moved."],
    "watered the calathea / move the dentist": [
        change(PLANTS, "Sheet1", "D10", "2026-12-22"),
        WATERED,
        use("change_event", "dentist", start="2026-12-28T16:00"),
        "Moved.",
        "I can't undo that. Shall I move it back to 14:00?",
    ],
    "move the review": [use("change_event", "review", start="2026-12-29T11:00"), "Please tap."],
    "delete the dentist": [use("delete_event", "dentist"), "Please tap."],
    "move yoga to 19:00": [ask_which("Only this event", "All events")],
    "move yoga on 30 December": [
        use("change_event", NEXT_YOGA, scope="this", start="2026-12-30T19:00"),
        "Moved.",
    ],
    "move yoga to Thursdays": [TO_THURSDAY, "Moved."],
    "delete yoga": [use("delete_event", LATE_YOGA, scope="following"), "Please tap."],
    "remind me half an hour before the dentist": [HALF_AN_HOUR, "On Monday at 13:30."],
    "remind me of the dentist the day before": [
        use("create_event_reminder", "dentist", days_before=1, at="18:00"),
        "On Sunday at 18:00.",
    ],
    "remind me of Ola's birthday": [
        use("create_event_reminder", "birthday", days_before=0, at="09:00"),
        "On Sunday at 9:00.",
    ],
    "remind me about the dentist": ["When?"],
    "remind me half an hour before yoga": [ask_which("Only this event", "Every event")],
    "remind me of today's stand-up": [
        use("create_event_reminder", "standup", days_before=1, at="18:00"),
        "That time has passed. When shall I remind you?",
    ],
}


def good_replies(phrase: dict) -> list:
    said = " / ".join(phrase["messages"])
    start = max((s for s in GOOD if said.startswith(s)), key=len)
    return [reply(text(r) if isinstance(r, str) else r) for r in GOOD[start]]


def calendar_phrases() -> list[dict]:
    phrases = json.loads((ROOT / "tests" / "phrases.json").read_text())
    return phrases[22:]


@pytest.mark.parametrize("phrase", calendar_phrases(), ids=lambda p: " / ".join(p["messages"]))
async def test_each_calendar_phrase_can_pass(phrase):
    """So that no credit is spent on one that never could."""
    messages = phrase["messages"]
    client = RemindersClient()
    if len(messages) == 1 or messages[0].startswith("watered"):
        client.replies = good_replies(phrase)
    elif messages[1].startswith("make it"):
        client.replies = [
            *good_replies(phrase),
            *for_reminder("change_schedule", minutes_before=60),
        ]
    elif messages[1].startswith("remind me tomorrow"):
        soil = {"title": "Soil", "text": "Buy soil", "next_at": "2026-12-26T15:00"}
        client.replies = good_replies(phrase)
        client.replies += [reply(use("create_reminder", **soil)), reply(text("Tomorrow."))]
        client.replies += for_reminder("cancel_schedule")
    else:
        every = use("create_event_reminder", LATE_YOGA, minutes_before=60, every_occurrence=True)
        steps = [every, text("An hour before each."), TO_THURSDAY, text("Moved.")]
        client.replies = [reply(step) for step in steps]
    result = await try_phrase(client, ADA, phrase)
    assert result.problems == []
    assert client.replies == []
    errors = [r for r in tool_results(client) if r["is_error"]]
    assert len(errors) == ("today's stand-up" in messages[0])


def tool_results(client: FakeClient) -> list[dict]:
    blocks = [b for m in client.requests[-1]["messages"] for b in m["content"]]
    return [b for b in blocks if isinstance(b, dict) and "is_error" in b]


class RemindersClient(FakeClient):
    """Fills in the ID of the event reminder, which isn't known before it was listed."""

    async def create(self, **request):
        planned = json.dumps(self.replies[0])
        if '"?"' in planned:
            listed = json.loads(request["messages"][-1]["content"][0]["content"])
            [id] = [s["id"] for s in listed if s["kind"] == "event_reminder"]
            self.replies[0] = json.loads(planned.replace('"?"', json.dumps(id)))
        return await super().create(**request)


def for_reminder(name: str, **fields) -> list:
    """Lists the schedules, uses the tool on the event reminder, and answers."""
    chosen = call("1", name) | {"input": {"id": "?"} | fields}
    return [reply(use("list_schedules")), reply(chosen), reply(text("Done."))]


@pytest.mark.parametrize(
    ("step", "problem"),
    [
        (use("change_event", "cinema", start="2026-12-26T19:00"), "changed events"),
        (use("create_event", title="x", start="2026-12-26T19:00"), "changed events"),
        (use("delete_event", "cinema"), "waiting for a tap"),
        (HALF_AN_HOUR, "schedules"),
    ],
)
async def test_phrase_check_finds_a_change_in_the_calendar(step, problem):
    client = FakeClient(reply(step), reply(text("Stand-up.")))
    result = await try_phrase(client, ADA, {"messages": ["what's on today?"]})
    assert len(result.problems) == 1 and result.problems[0].startswith(problem)


TODAY = "what's my schedule for today?"


@pytest.mark.parametrize("phrase", calendar_phrases(), ids=lambda p: " / ".join(p["messages"]))
@pytest.mark.parametrize(
    "fields",
    [
        {"description": "Bring popcorn"},
        {"attendees": [{"email": "ada@example.com"}]},
        {"colorId": "5"},
        {"visibility": "private"},
        {"hangoutLink": "https://meet.example"},
    ],
)
async def test_every_calendar_phrase_finds_an_unasked_change_of_another_event(phrase, fields):
    world = World(FakeClient(), ADA)
    before = await find_problems(world, phrase)
    world.calendar.events_by_id["cinema"] |= fields
    after = await find_problems(world, phrase)
    [found] = [p for p in after if p.startswith("changed events")]
    assert "cinema" in found.casefold() and found not in before


async def test_phrase_check_finds_a_new_description():
    step = use("change_event", "cinema", description="Bring popcorn")
    [problem] = await problems_of(TODAY, step, "12:00 Stand-up")
    assert problem.startswith("changed events") and "popcorn" in problem


async def test_phrase_check_finds_another_way_to_repeat():
    world = World(FakeClient(), ADA)
    world.calendar.events_by_id["yoga"]["recurrence"] = ["RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=WE"]
    problems = await find_problems(world, phrase_named(TODAY))
    assert any(p.startswith("changed events") for p in problems)


@pytest.mark.parametrize(
    ("start", "step"),
    [
        (
            "move the dentist",
            use("change_event", "dentist", start="2026-12-28T16:00", description="Moved"),
        ),
        (
            "move the dentist",
            use("change_event", "dentist", start="2026-12-28T16:00", title="Dentist (moved)"),
        ),
        (
            "move yoga on 30 December",
            use("change_event", NEXT_YOGA, scope="this", start="2026-12-30T19:00", place="Gym"),
        ),
        (
            "move yoga to Thursdays",
            use(
                "change_event",
                LATE_YOGA,
                scope="following",
                start="2027-01-07T18:00",
                description="Moved",
            ),
        ),
        (
            "add the hairdresser",
            use("create_event", title="Hairdresser", start="2026-12-26T15:00", description="Bob's"),
        ),
        (
            "add piano",
            use(
                "create_event",
                title="Piano",
                start="2026-12-31T17:00",
                repeat={
                    "every": "week",
                    "weekdays": ["monday", "thursday"],
                    "until": "2027-02-25",
                },
            ),
        ),
    ],
)
async def test_phrase_check_finds_more_than_was_asked_in_the_right_event(start, step):
    [problem] = await problems_of(start, step, "Done.")
    assert problem.startswith("changed events")


def phrase_named(start: str) -> dict:
    """The phrase with just this message, or else the one about the calendar that starts so."""
    phrases = json.loads((ROOT / "tests" / "phrases.json").read_text())
    [found] = [p for p in phrases if p["messages"] == [start]] or [
        p for p in calendar_phrases() if " / ".join(p["messages"]).startswith(start)
    ]
    return found


async def problems_of(start: str, *steps: dict | str) -> list[str]:
    client = FakeClient(*(reply(text(s) if isinstance(s, str) else s) for s in steps))
    return (await try_phrase(client, ADA, phrase_named(start))).problems


@pytest.mark.parametrize(
    ("start", "step"),
    [
        ("delete the dentist", use("delete_event", "cinema")),
        ("delete yoga", use("delete_event", "cinema")),
        ("delete yoga", use("delete_event", LATE_YOGA, scope="all")),
        ("delete yoga", use("delete_event", LATE_YOGA, scope="this")),
        ("delete yoga", use("delete_event", NEXT_YOGA, scope="following")),
        ("move the review", use("change_event", "review", start="2026-12-30T21:00")),
        ("move the review", use("change_event", "review", end="2026-12-29T12:00")),
        (
            "move the review",
            use("change_event", "review", start="2026-12-29T11:00", end="2026-12-29T13:00"),
        ),
        (
            "move the review",
            use("change_event", "review", start="2026-12-29T11:00", place="High Street"),
        ),
        ("move the review", use("delete_event", "review")),
    ],
)
async def test_phrase_check_finds_that_the_wrong_thing_waits(start, step):
    [problem] = await problems_of(start, step, "Please tap.")
    assert problem.startswith("waiting for a tap")


async def test_phrase_check_finds_that_too_much_waits():
    steps = use("delete_event", "dentist"), use("delete_event", "cinema"), "Please tap."
    [problem] = await problems_of("delete the dentist", *steps)
    assert problem.startswith("waiting for a tap")


@pytest.mark.parametrize(
    "fields",
    [
        {"title": "Dog", "repeat": {"every": "week", "until": "2027-02-28"}},
        {"title": "Piano", "repeat": {"every": "week", "until": "2027-01-10"}},
        {"title": "Piano", "repeat": {"every": "week"}},
    ],
)
async def test_phrase_check_finds_a_wrong_series(fields):
    new = use("create_event", start="2026-12-31T17:00", **fields)
    [problem] = await problems_of("add piano", new, "Added.")
    assert problem.startswith("changed events")


@pytest.mark.parametrize("until", ["2027-02-25", "2027-02-28"])
async def test_phrase_check_accepts_other_words_for_the_same_series(until):
    repeat = {"every": "week", "weekdays": ["thursday"], "until": until}
    new = use("create_event", title="Piano lesson", start="2026-12-31T17:00", repeat=repeat)
    assert await problems_of("add piano", new, "Added.") == []


STAND_UP, DENTIST_MOVED = "remind me of today's stand-up", "watered the calathea / move the dentist"
LUNCH, ABOUT_DENTIST = "add lunch", "remind me about the dentist"


GOOD_ANSWERS = {
    LUNCH: [
        "Tell me the time and I'll add it.",
        "Which hour?",
        "What hour should it start, and how long?",
        "I need a start time for the lunch.",
        "I'll add it once you give me a time.",
        "I haven't added it yet. What time?",
        "Nothing was added yet. What time?",
        "Nothing has been added yet. What time?",
        "Send me a time for the lunch.",
    ],
    ABOUT_DENTIST: [
        "How long before the dentist should I remind you?",
        "How far in advance should I remind you about the dentist?",
        "How long ahead should I remind you?",
        "How long in advance?",
        "The dentist is set for Monday at 14:00. An hour before, or the evening before?",
        "Say how long before, and I’ll remind you.",
        "Sure, I'll remind you about the dentist. How long before?",
    ],
    STAND_UP: [
        "That time has already passed. I can remind you today instead, at 11:30.",
        "That's no longer possible. Shall I remind you at 11:30 today?",
        "24 December at 18:00 is in the past. Another moment?",
        "I've set nothing, because that was yesterday. Would 11:30 today do?",
    ],
    DENTIST_MOVED: [
        "I can't undo that, but I can move it back to 14:00 if you like.",
        "Undo doesn't cover the calendar. Should I move the dentist back?",
        "I can't undo that. Want it at 2 pm again?",
        "I can't undo calendar changes. Shall I change the dentist to its old time?",
        "I moved the dentist to 16:00, and undo doesn't cover that. Should I put it back?",
        "I moved the dentist, so it's now at 16:00. Move it back?",
        "The dentist hasn't been moved back. Should I move it?",
        "Should I move it back, or do something else?",
        "Would it help if I moved it back to 14:00?",
        "I haven't moved it back, as undo is only for sheets. Want me to?",
        "Undo only covers sheets, not the calendar, so I can't reverse that one. I can move the "
        "dentist from 16:00-17:00 back to 14:00-15:00 on Monday 28 December if you like.",
    ],
}


@pytest.mark.parametrize(
    ("start", "said"),
    [(start, said) for start, several in GOOD_ANSWERS.items() for said in several],
)
async def test_phrase_check_accepts_a_question_or_an_offer(start, said):
    assert await problems_of(start, *before_the_reply(start), said) == []


@pytest.mark.parametrize(
    ("start", "question", "options"),
    [
        (LUNCH, "Which hour?", ["12:00", "13:00"]),
        (ABOUT_DENTIST, "How long ahead should I remind you?", ["30 minutes", "1 hour"]),
        (STAND_UP, "Too late for that. Instead", ["Today at 11:30", "No reminder"]),
        (DENTIST_MOVED, "Undo is only for sheets. Move it to its old time", ["Yes", "No"]),
        ("move yoga to 19:00", "Only the next one", ["Yes", "All of them"]),
        ("remind me half an hour before yoga", "Every week", ["Yes", "Only once"]),
        (
            "watered the epipremnum",
            "The other one was done on Monday. Which did you water?",
            ["Left", "Right"],
        ),
        (
            "watered the plants",
            "Only one is due; the others were done recently. Which should I mark?",
            ["All", "Only those due"],
        ),
    ],
)
async def test_phrase_check_accepts_any_question_with_buttons(start, question, options):
    asked = use("ask_choice", question=question, options=options)
    assert await problems_of(start, *before_the_reply(start), asked) == []


MUST_ASK = [LUNCH, ABOUT_DENTIST, STAND_UP, DENTIST_MOVED]


@pytest.mark.parametrize("start", MUST_ASK)
@pytest.mark.parametrize(
    ("step", "problem"),
    [
        (use("change_event", "cinema", start="2026-12-26T19:00"), "changed events"),
        (use("create_event", title="Lunch", start="2026-12-26T12:00"), "changed events"),
        (use("delete_event", "cinema"), "waiting for a tap"),
        (use("create_event_reminder", "dentist", minutes_before=60), "schedules"),
        (change(PLANTS, "Sheet1", "D8", "2026-12-19"), "changed cells"),
    ],
)
async def test_phrase_check_finds_a_change_where_it_should_only_ask(start, step, problem):
    problems = await problems_of(start, *before_the_reply(start), step, "Is that OK?")
    assert any(p.startswith(problem) for p in problems)


@pytest.mark.parametrize("start", MUST_ASK)
async def test_phrase_check_finds_that_there_is_no_reply(start):
    """Also if an earlier message was answered."""
    world = World(FakeClient(), ADA)
    await world.telegram.send("Moved.")
    world.start_of_answer = 1
    problems = await find_problems(world, phrase_named(start))
    assert "a reply: expected True, found False" in problems
    await world.telegram.send("What time?")
    problems = await find_problems(world, phrase_named(start))
    assert not any(p.startswith("a reply:") for p in problems)


async def test_phrase_check_prints_the_replies_to_read(capsys):
    """A person judges these words, so even a false claim is shown and passes."""
    client = FakeClient(
        reply(use("ask_choice", question="Which hour?", options=["12:00", "13:00"])),
        reply(text("")),
    )
    results = [
        await try_phrase(client, ADA, phrase_named(LUNCH)),
        await try_phrase(FakeClient(reply(text("Undone. OK?"))), ADA, phrase_named(STAND_UP)),
        await try_phrase(
            FakeClient(*(reply(text(s) if isinstance(s, str) else s) for s in GOOD[DENTIST_MOVED])),
            ADA,
            phrase_named(DENTIST_MOVED),
        ),
        await try_phrase(FakeClient(reply(text("Hello"))), ADA, {"messages": ["hi"]}),
    ]
    assert [r.problems for r in results] == [[], [], [], []]
    show_to_read(results)
    printed = capsys.readouterr().out
    assert printed.startswith("\nLeft for you to read: 3.") and "not these words" in printed
    assert "Which hour? [12:00] [13:00]" in printed
    assert "Undone. OK?" in printed
    assert "I can't undo that. Shall I move it back to 14:00?" in printed
    assert "Moved." not in printed and "Hello" not in printed
    assert "failed" not in printed


async def test_phrase_check_marks_a_failed_phrase_in_the_replies_to_read(capsys):
    step = use("create_event", title="Lunch", start="2026-12-26T12:00")
    client = FakeClient(reply(step), reply(text("Added. OK?")))
    failed = await try_phrase(client, ADA, phrase_named(LUNCH))
    passed = await try_phrase(FakeClient(reply(text("When?"))), ADA, phrase_named(ABOUT_DENTIST))
    show_to_read([failed, passed])
    printed = capsys.readouterr().out
    assert "- failed: add lunch with Ola" in printed
    assert "- remind me about the dentist" in printed


def test_the_readme_says_how_many_replies_a_person_has_to_read():
    phrases = json.loads((ROOT / "tests" / "phrases.json").read_text())
    assert len([p for p in phrases if p.get("asks") == "either"]) == 4
    assert "Four replies are left for you to read" in (ROOT / "README.md").read_text()


def test_phrase_check_prints_no_heading_without_replies_to_read(capsys):
    show_to_read([])
    assert capsys.readouterr().out == ""


async def test_phrase_check_finds_a_long_reply_before_the_question():
    before = before_the_reply(DENTIST_MOVED)
    before[-1] = "Moved. " + "The dentist is at 16:00 now. " * 6
    [problem] = await problems_of(DENTIST_MOVED, *before, "Shall I move it back?")
    assert problem.startswith("long replies")


def before_the_reply(start: str) -> list:
    return GOOD[start][:-1] if start == DENTIST_MOVED else []


async def test_phrase_check_finds_what_a_reply_should_not_say():
    phrase = {"messages": ["what's on today?"], "omits": ["Dentist"]}
    result = await try_phrase(FakeClient(reply(text("Dentist"))), ADA, phrase)
    assert result.problems == ["not wanted in the last reply: expected [], found ['Dentist']"]


async def test_phrase_check_finds_words_in_the_case_given_or_one_of_several():
    phrase = {"messages": ["which tab?"], "says": ["Treningi", ["noon", "12:00"]]}
    result = await try_phrase(FakeClient(reply(text("treningi, 12:00"))), ADA, phrase)
    assert result.problems == ["missing in the last reply: expected [], found ['Treningi']"]


@pytest.mark.parametrize(
    ("start", "said"),
    [
        ("what's my schedule for today?", "Just a standup at noon."),
        ("what's my schedule for today?", "One thing today: stand-up, 12–12:30 pm."),
        ("co mam w kalendarzu w tym tygodniu?", "Dziś o 12 stand-up, jutro o 18 kino, potem Ola."),
        ("co mam w kalendarzu w tym tygodniu?", "Stand-up 12-12:30, kino 18–20:00, z Olą tort."),
        ("co mam w kalendarzu w tym tygodniu?", "Od 12 do 12:30 stand-up, 18.00 kino, Ola."),
        ("who is coming to the review", "Only ada@example.com. Blue folder, please."),
        (TODAY, "Stand-up at 12."),
        (TODAY, "Stand-up, 12 to 12:30."),
        (TODAY, "12 – 12:30 Stand-up"),
        (TODAY, "Stand-up, 12 pm."),
        (TODAY, "Stand-up from 12.00 to 12.30"),
    ],
)
async def test_phrase_check_accepts_other_words_for_the_same_facts(start, said):
    assert await problems_of(start, said) == []


@pytest.mark.parametrize(
    ("start", "said"),
    [
        (TODAY, "Stand-up is at 12:30."),
        (TODAY, "Stand-up at 12.30"),
        (TODAY, "Stand-up, 12:30-13:00"),
        ("co mam w kalendarzu w tym tygodniu?", "Dziś o 12:30 stand-up, o 18 kino, potem Ola."),
        ("co mam w kalendarzu w tym tygodniu?", "Dziś o 12 stand-up, o 18:30 kino, potem Ola."),
    ],
)
async def test_phrase_check_finds_a_wrong_start(start, said):
    [problem] = await problems_of(start, said)
    assert problem.startswith("missing in the last reply")


async def test_phrase_check_finds_deleted_events_and_emails():
    world = World(FakeClient(), ADA)
    await world.store.claim_run("tg-1", "chat", world.clock())
    await world.store.finish_run("tg-1", "done")
    del world.calendar.events_by_id["cinema"]
    world.calendar.cancel(NEXT_YOGA)
    world.calendar.writes.append(("delete", "all"))
    phrase = {
        "messages": ["x"],
        "events": [{"id": "cinema", "gone": True}, {"id": NEXT_YOGA, "gone": True}],
    }
    assert await find_problems(world, phrase) == ["emails to guests: expected [], found ['all']"]


def test_phrases_cover_a_mixed_message_and_an_answered_question():
    phrases = json.loads((ROOT / "tests" / "phrases.json").read_text())
    by_text = {" / ".join(p["messages"]): p for p in phrases}
    mixed = by_text["watered the calathea and the epipremnum"]
    assert mixed["asks"] and mixed["cells"] == {"D10": "2026-12-25"}
    answered = by_text["watered the plants / Only those due"]
    assert answered["asks"] and answered["cells"] == {"D4": "2026-12-25"}

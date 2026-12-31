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
from scripts.check_phrases import OTHER, OTHER_TAB, Metered, try_phrase

from tests.fakes import ADA, PLANTS, FakeDrive, FakeSheets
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
    assert json.loads(answer["content"]) == {"events": [], "truncated": False}


def test_phrases_cover_a_mixed_message_and_an_answered_question():
    phrases = json.loads((ROOT / "tests" / "phrases.json").read_text())
    by_text = {" / ".join(p["messages"]): p for p in phrases}
    mixed = by_text["watered the calathea and the epipremnum"]
    assert mixed["asks"] and mixed["cells"] == {"D10": "2026-12-25"}
    answered = by_text["watered the plants / Only those due"]
    assert answered["asks"] and answered["cells"] == {"D4": "2026-12-25"}

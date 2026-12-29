"""scripts/deploy.py with made-up commands. Nothing here runs a real one."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import deploy
import push_secrets
import pytest

DIGEST = "sha256:" + "a" * 64
NAME = "europe-west1-docker.pkg.dev/my-jarvis-123/jarvis-bot/assistant"
SETTINGS = """\
project_id = "my-jarvis-123"
region = "europe-west1"
owner_name = "Ada"
time_zone = "Europe/London"
"""
ENV = "CHAT_TOKEN=1:TOKEN\nCHAT_ID=4242\nANTHROPIC_API=sk-KEY\n"


class World:
    """The programs and the other scripts. `events` holds the steps that change something."""

    def __init__(self, root: Path) -> None:
        self.root, self.infra = root, root / "infra" / "main"
        self.infra.mkdir(parents=True)
        self.tfvars, self.env = self.infra / "terraform.tfvars", root / ".env.telegram"
        self.tfvars.write_text(SETTINGS)
        self.env.write_text(ENV)
        self.plan = self.infra / "main.tfplan"
        self.events: list[str] = []
        self.commands: list[list[str]] = []
        self.plans: list[int] = []  # exit codes of the coming plans; 2 means changes
        self.fail: dict[str, int] = {}  # event => exit code
        self.missing: set[str] = set()
        self.answers: list[str] = []
        self.asked = 0
        self.state: dict = {"format_version": "1.0"}  # what an empty one looks like

    def run(self, args: list[str], show: bool = False) -> subprocess.CompletedProcess[str]:
        self.commands.append(args)
        words = [word for word in args if not word.startswith("-chdir")]
        event = next((e for e in ("init", "plan", "apply", "build") if e in words[1:3]), "")
        out = ""
        if event:
            self.events.append(event)
        if event == "plan":
            self.plan.write_text("the plan")
            return subprocess.CompletedProcess(args, self.plans.pop(0) if self.plans else 2, "", "")
        if event == "build" and event not in self.fail:
            found = Path(args[args.index("--metadata-file") + 1])
            found.write_text(json.dumps({"containerimage.digest": DIGEST}))
        if "output" in words:
            out = NAME
        if "show" in words:
            out = json.dumps(self.state)
        if words[:2] == ["git", "rev-parse"]:
            out = "abc1234\n"
        if "print-access-token" in words:
            out = "ya29.GOOGLE-TOKEN"
        name = event or " ".join(words[:2])
        return subprocess.CompletedProcess(args, self.fail.get(name, 0), out, "")

    def ask(self, question: str) -> str:
        self.asked += 1
        assert self.plan.exists() and "yes" in question
        return self.answers.pop(0) if self.answers else "yes"

    def deploy(self) -> None:
        def note(event: str):
            return lambda: self.events.append(event)

        def set_image(image: str) -> None:
            self.events.append("image")
            self.tfvars.write_text(f'{self.tfvars.read_text()}image = "{image}"\n')

        steps = deploy.Steps(
            which=lambda name: None if name in self.missing else f"/bin/{name}",
            add_owner_id=lambda: None,
            save_secrets=note("secrets"),
            set_image=set_image,
            connect=note("webhook"),
            show_status=lambda: None,
        )
        deploy.deploy(self.run, self.ask, steps)


@pytest.fixture
def world(monkeypatch, tmp_path) -> World:
    world = World(tmp_path)
    monkeypatch.setattr(deploy, "ROOT", tmp_path)
    monkeypatch.setattr(push_secrets, "TFVARS", world.tfvars)
    monkeypatch.setattr(push_secrets, "ENV_FILE", world.env)
    return world


def with_image(world: World) -> None:
    world.tfvars.write_text(f'{SETTINGS}image = "{NAME}@sha256:{"b" * 64}"\n')


FIRST = ["init", "plan", "apply", "secrets", "build", "image", "plan", "apply", "webhook"]


def test_first_deployment_runs_in_order(world):
    world.deploy()
    assert world.events == FIRST and world.asked == 2
    [init] = [c for c in world.commands if "init" in c]
    assert "-backend-config=bucket=my-jarvis-123-tfstate" in init and "-reconfigure" in init
    [build] = [c for c in world.commands if "build" in c]
    assert build[build.index("-t") + 1] == f"{NAME}:abc1234"
    assert f'image = "{NAME}@{DIGEST}"' in world.tfvars.read_text()


def test_later_deployment_skips_the_first_plan(world):
    with_image(world)
    world.deploy()
    assert world.events == ["init", "secrets", "build", "image", "plan", "apply", "webhook"]


@pytest.mark.parametrize("answer", ["", "y", "no", "YES please"])
def test_only_yes_applies(world, answer):
    with_image(world)
    world.answers = [answer]
    with pytest.raises(push_secrets.ScriptError, match=r"Nothing was applied\."):
        world.deploy()
    assert "apply" not in world.events and "webhook" not in world.events
    assert not world.plan.exists()


def test_no_input_counts_as_no(world):
    def closed(_: str) -> str:
        raise EOFError

    world.ask = closed
    with pytest.raises(push_secrets.ScriptError, match="Nothing was applied"):
        world.deploy()
    assert not world.plan.exists()


def test_only_the_shown_plan_is_applied(world):
    world.deploy()
    applies = [c for c in world.commands if "apply" in c]
    assert len(applies) == 2 and all(c[-1] == "main.tfplan" for c in applies)
    assert not any("auto-approve" in word for c in world.commands for word in c)
    assert not world.plan.exists()


def test_no_changes_asks_nothing(world):
    with_image(world)
    world.plans = [0]
    world.deploy()
    assert world.asked == 0 and "apply" not in world.events


def test_a_plan_that_fails_applies_nothing(world):
    with_image(world)
    world.plans = [1]
    with pytest.raises(push_secrets.ScriptError):
        world.deploy()
    assert world.asked == 0 and "apply" not in world.events
    assert not world.plan.exists()


def test_new_image_needs_no_restart(world, capsys):
    with_image(world)
    world.deploy()
    assert "gcloud run services update" not in capsys.readouterr().out


def test_a_live_bot_is_not_taken_for_a_first_deployment(world):
    """On a new computer the settings have no image yet, and Terraform would remove the bot."""
    live = [{"type": "google_cloud_run_v2_service", "values": {"project": "SECRET"}}]
    world.state = {"values": {"root_module": {"resources": live}}}
    with pytest.raises(push_secrets.ScriptError, match=r"set_image\.py") as caught:
        world.deploy()
    assert world.events == ["init"] and "SECRET" not in str(caught.value)


def test_failed_apply_says_to_try_again(world):
    world.fail = {"apply": 1}
    with pytest.raises(push_secrets.ScriptError, match="few minutes"):
        world.deploy()
    assert world.events == ["init", "plan", "apply"] and not world.plan.exists()


@pytest.mark.parametrize("plan", [0, 2])
def test_restart_is_explained_when_the_image_stays_the_same(world, capsys, plan):
    """A key may have changed, now or in an earlier run. The plan may change only the budget."""
    world.tfvars.write_text(f'{SETTINGS}image = "{NAME}@{DIGEST}"\n')
    world.plans = [plan]
    world.deploy()
    said = capsys.readouterr().out
    assert "gcloud run services update" in said and "--project=my-jarvis-123" in said


def test_every_missing_thing_is_named_before_anything_runs(world):
    world.missing = {"terraform", "docker"}
    world.fail = {"gcloud auth": 1}
    world.env.unlink()
    world.tfvars.write_text('project_id = "my-jarvis-123"\n')
    with pytest.raises(push_secrets.ScriptError) as caught:
        world.deploy()
    for word in ("terraform", "docker", ".env.telegram", "region", "OWNER_NAME", "gcloud auth"):
        assert word in str(caught.value), word
    assert world.events == []


def test_missing_settings_file_is_named(world):
    world.tfvars.unlink()
    with pytest.raises(push_secrets.ScriptError, match=r"terraform\.tfvars"):
        world.deploy()
    assert world.events == []


@pytest.mark.parametrize(
    ("old", "new", "word"),
    [("Europe/London", "London", "TIME_ZONE"), ("ANTHROPIC_API=", "OTHER=", "ANTHROPIC_API")],
)
def test_wrong_setting_stops_before_the_build(world, old, new, word):
    for path in (world.tfvars, world.env):
        path.write_text(path.read_text().replace(old, new))
    with pytest.raises(push_secrets.ScriptError, match=word):
        world.deploy()
    assert world.events == []


def test_uncommitted_work_is_not_deployed(world):
    run = world.run

    def changed(args, show=False):
        done = run(args, show)
        return (
            done if args[:2] != ["git", "status"] else subprocess.CompletedProcess(args, 0, " M a")
        )

    world.run = changed
    with pytest.raises(push_secrets.ScriptError, match="[Cc]ommit"):
        world.deploy()
    assert world.events == []


@pytest.mark.parametrize("text", [None, "a" * 20_001, "ż" * 16_000])
def test_missing_or_too_big_instructions_stop_before_the_build(world, text):
    world.tfvars.write_text(SETTINGS + 'instructions_file = "instructions.md"\n')
    if text:
        (world.root / "instructions.md").write_text(text, encoding="utf-8")
    with pytest.raises(push_secrets.ScriptError, match=r"instructions|INSTRUCTIONS"):
        world.deploy()
    assert world.events == []


def test_it_continues_after_a_failed_build(world):
    world.fail = {"build": 1}
    with pytest.raises(push_secrets.ScriptError, match="image"):
        world.deploy()
    assert world.events == FIRST[:5]
    world.events, world.fail, world.asked, world.plans = [], {}, 0, [0, 2]
    world.deploy()
    assert world.events == ["init", "plan", *FIRST[3:]] and world.asked == 1


def test_secrets_are_never_printed_or_passed_as_arguments(world, capsys):
    world.deploy()
    shown = capsys.readouterr()
    everything = shown.out + shown.err + json.dumps(world.commands)
    assert [s for s in ("1:TOKEN", "sk-KEY", "4242", "GOOGLE-TOKEN") if s in everything] == []


def test_a_stopped_command_can_finish_its_work(tmp_path):
    """Terraform saves its state after Ctrl-C, which reaches every program in the terminal."""
    ready, saved = tmp_path / "ready", tmp_path / "saved"
    slow = f"""
import signal, sys, time
from pathlib import Path
def stop(*_):
    time.sleep(1)
    Path({str(saved)!r}).touch()
    sys.exit(1)
signal.signal(signal.SIGINT, stop)
Path({str(ready)!r}).touch()
time.sleep(30)
"""
    # The first line undoes what a shell does to programs that it starts in the background.
    script = f"""
import signal, sys, deploy
signal.signal(signal.SIGINT, signal.default_int_handler)
deploy.run_command([sys.executable, "-c", {slow!r}], show=True)
"""
    scripts = str(Path(deploy.__file__).parent)
    env = os.environ | {"PYTHONPATH": scripts}
    command = [sys.executable, "-c", script]
    with subprocess.Popen(
        command, env=env, start_new_session=True, stderr=subprocess.PIPE, text=True
    ) as running:
        until = time.monotonic() + 15
        while not ready.exists() and time.monotonic() < until:
            time.sleep(0.05)
        os.killpg(running.pid, signal.SIGINT)
        _, errors = running.communicate(timeout=15)
    assert saved.exists()
    assert "KeyboardInterrupt" in errors

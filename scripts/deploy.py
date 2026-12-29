"""Deploy Jarvis: the first time, and every time after that.

Shows each Terraform plan, and applies it only after you type yes. It can be run again after
stopping anywhere. The README says what it needs.

    uv run python scripts/deploy.py
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import push_secrets
import set_webhook
from push_secrets import ROOT, ScriptError, optional_setting, setting
from set_image import set_image

from assistant.config import Owner

TOOLS = ("git", "gcloud", "terraform", "docker")
# A sign-in is there if Google gives a token for it. The tokens are thrown away.
SIGN_INS = {
    "gcloud auth login": ["gcloud", "auth", "print-access-token"],
    "gcloud auth application-default login": [
        "gcloud", "auth", "application-default", "print-access-token",
    ],
}  # fmt: skip
SECRETS = ("CHAT_TOKEN", "CHAT_ID", "ANTHROPIC_API")
# Terraform refuses more too, but only after the image is built.
INSTRUCTION_BYTES = 30_000
PLAN = "main.tfplan"

# Runs a command. With show=True its output goes to the terminal as it comes.
type Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Steps:
    """What the other scripts do, so that tests can replace it."""

    which: Callable[[str], str | None]
    add_owner_id: Callable[[], None]
    save_secrets: Callable[[], None]
    set_image: Callable[[str], None]
    connect: Callable[[], None]
    show_status: Callable[[], None]


def deploy(run: Run, ask: Callable[[str], str], steps: Steps) -> None:
    check_ready(run, steps.which)
    steps.add_owner_id()
    connect_state(run)
    before = optional_setting("image")
    if not before:
        check_nothing_runs(run)
        _say("Creating everything except the running service")
        plan_and_apply(run, ask)
    _say("Saving the secrets")
    steps.save_secrets()
    _say("Building the image")
    image = build_image(run)
    steps.set_image(image)
    _say("Deploying the service")
    plan_and_apply(run, ask)
    if image == before:
        _say_how_to_restart()
    _say("Connecting Telegram")
    steps.connect()  # each time, because the webhook secret may be new
    steps.show_status()


# What must be there


def check_ready(run: Run, which: Callable[[str], str | None]) -> None:
    """Names every problem at once, before anything is changed."""
    missing = [tool for tool in TOOLS if not which(tool)]
    problems = [f"{tool} is not installed." for tool in missing]
    if "docker" not in missing and run(["docker", "info"]).returncode != 0:
        problems.append("Docker isn't running. Start it and try again.")
    if "gcloud" not in missing:
        for sign_in, check in SIGN_INS.items():
            if run(check).returncode != 0:
                problems.append(f"You aren't signed in to Google. Run: {sign_in}")
    if "git" not in missing:
        status = run(["git", "status", "--porcelain"])
        if status.returncode != 0 or status.stdout.strip():
            problems.append("Commit your changes first: the image is named after the last commit.")
    problems += _wrong_secrets() + _wrong_settings()
    if problems:
        raise ScriptError(
            "\n".join(["Before this can be deployed:", *(f"- {p}" for p in problems)])
        )


def _wrong_secrets() -> list[str]:
    path = push_secrets.ENV_FILE
    if not path.exists():
        return [f"{path.name} is missing. The README says what goes in it."]
    values = push_secrets.parse_env(path.read_text())
    return [f"{key} is missing from {path.name}." for key in SECRETS if not values.get(key)]


def _wrong_settings() -> list[str]:
    """The app would refuse these too, but only once it is deployed."""
    try:
        problems = [
            f"{name} is missing from {push_secrets.TFVARS.name}."
            for name in ("project_id", "region")
            if not optional_setting(name)
        ]
        env = {
            "OWNER_NAME": optional_setting("owner_name") or "",
            "TIME_ZONE": optional_setting("time_zone") or "",
            "DECIMAL_SEPARATOR": optional_setting("decimal_separator") or "",
            "INSTRUCTIONS": _instructions(),
        }
    except ScriptError as error:
        return [str(error)]
    try:
        Owner.from_env(env)
    except ValueError as error:
        problems.append(f"{error}. Set it in {push_secrets.TFVARS.name}.")
    return problems


def _instructions() -> str:
    name = optional_setting("instructions_file")
    if not name:
        return ""
    try:
        data = (ROOT / name).read_bytes()
        text = data.decode()
    except (OSError, ValueError) as error:
        raise ScriptError(
            f"instructions_file: {name} can't be read ({type(error).__name__})."
        ) from None
    if len(data) > INSTRUCTION_BYTES:
        raise ScriptError(
            f"instructions_file: {name} is too big. Cloud Run allows {INSTRUCTION_BYTES:,} bytes, "
            "and letters such as ż take two."
        )
    return text


# Terraform


def connect_state(run: Run) -> None:
    """Never moves any state: -reconfigure only says where it is."""
    bucket = f"-backend-config=bucket={setting('project_id')}-tfstate"
    if terraform(run, "init", "-input=false", "-reconfigure", bucket).returncode != 0:
        raise ScriptError("Terraform could not start. Has infra/bootstrap been applied?")


def terraform(
    run: Run, command: str, *options: str, show: bool = True
) -> subprocess.CompletedProcess[str]:
    return run(["terraform", f"-chdir={ROOT / 'infra' / 'main'}", command, *options], show=show)


def check_nothing_runs(run: Run) -> None:
    """Without an image in the settings, Terraform would remove a bot that is already live."""
    found = terraform(run, "show", "-json", show=False)  # holds private values, so never shown
    state = json.loads(_output(found, "the Terraform state"))
    resources = state.get("values", {}).get("root_module", {}).get("resources", [])
    if any(resource["type"] == "google_cloud_run_v2_service" for resource in resources):
        raise ScriptError(
            f"The bot is already running, but {push_secrets.TFVARS.name} has no image line, so "
            'Terraform would remove it. Find its image with the first command under "Going back '
            'to an earlier version" in infra/README.md, and set it with scripts/set_image.py.'
        )


def plan_and_apply(run: Run, ask: Callable[[str], str]) -> None:
    """Only the plan that was shown is ever applied."""
    try:
        planned = terraform(run, "plan", "-input=false", "-detailed-exitcode", f"-out={PLAN}")
        if planned.returncode == 0:
            return
        if planned.returncode != 2:
            raise ScriptError("The plan failed, so nothing was applied.")
        if _answer(ask) != "yes":
            raise ScriptError("Nothing was applied.")
        if terraform(run, "apply", "-input=false", PLAN).returncode != 0:
            raise ScriptError(
                "The apply failed, and may have done part of the work. Google services that were "
                "just enabled can need a few minutes. Wait, then run this again."
            )
    finally:
        (ROOT / "infra" / "main" / PLAN).unlink(missing_ok=True)


def _answer(ask: Callable[[str], str]) -> str:
    try:
        return ask("\nApply this plan? Type yes: ").strip()
    except EOFError:
        return ""


# The image


def build_image(run: Run) -> str:
    """Build and push the last commit. Returns the image's name with its digest."""
    name = _output(terraform(run, "output", "-raw", "image_name", show=False), "the image's name")
    commit = _output(run(["git", "rev-parse", "--short", "HEAD"]), "the last commit")
    registry = name.partition("/")[0]
    if run(["gcloud", "auth", "configure-docker", registry, "--quiet"]).returncode != 0:
        raise ScriptError(f"Docker could not be signed in to {registry}.")
    with tempfile.TemporaryDirectory() as folder:
        details = Path(folder) / "image.json"
        build = ["docker", "buildx", "build", "--pull", "--platform", "linux/amd64"]
        build += ["--provenance=false", "--push", "--metadata-file", str(details)]
        if run([*build, "-t", f"{name}:{commit}", "."], show=True).returncode != 0:
            raise ScriptError("The image was not built and pushed. Nothing was deployed.")
        digest = json.loads(details.read_text())["containerimage.digest"]
    return f"{name}@{digest}"


def _output(done: subprocess.CompletedProcess[str], what: str) -> str:
    if done.returncode != 0 or not done.stdout.strip():
        raise ScriptError(f"Could not read {what}.")
    return done.stdout.strip()


# Texts and the real programs


def _say(title: str) -> None:
    print(f"\n== {title}", flush=True)


def _say_how_to_restart() -> None:
    project, region = setting("project_id"), setting("region")
    print(
        "\nThe image is the same as before. If you changed a key, it may use the old one until "
        "you run:\n"
        f"gcloud run services update jarvis-bot --project={project} --region={region} "
        '--update-labels=restarted="$(date +%s)"'
    )


def run_command(args: list[str], show: bool = False) -> subprocess.CompletedProcess[str]:
    # gcloud otherwise keeps a log of each command in the home folder.
    env = {**os.environ, "CLOUDSDK_CORE_DISABLE_FILE_LOGGING": "1"}
    if not show:
        return subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    # Ctrl-C reaches the program too. subprocess.run would kill it a moment later, but Terraform
    # needs time to save its state and unlock it.
    stopped = False
    with subprocess.Popen(args, cwd=ROOT, env=env) as program:
        while program.returncode is None:
            try:
                program.wait()
            except KeyboardInterrupt:
                stopped = True
    if stopped:
        raise KeyboardInterrupt
    return subprocess.CompletedProcess(args, program.returncode, "", "")


def _telegram[T](action: Callable[[httpx.Client, str], T]) -> T:
    with httpx.Client(timeout=15) as http:
        return action(http, set_webhook.stored(push_secrets.TELEGRAM_TOKEN))


def _connect(http: httpx.Client, token: str) -> None:
    secret = set_webhook.stored(push_secrets.WEBHOOK_SECRET)
    set_webhook.set_webhook(http, token, secret, set_webhook.service_url())


def main() -> None:
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()
    steps = Steps(
        which=shutil.which,
        add_owner_id=push_secrets.add_owner_id,
        save_secrets=push_secrets.save_secrets,
        set_image=lambda image: set_image(push_secrets.TFVARS, image),
        connect=lambda: _telegram(_connect),
        show_status=lambda: _telegram(set_webhook.show_info),
    )
    deploy(run_command, input, steps)
    print("\nDone. Send your bot a message in Telegram.")


if __name__ == "__main__":
    try:
        main()
    except ScriptError as error:
        sys.exit(f"\n{error}")
    except KeyboardInterrupt:
        sys.exit("\nStopped. Run it again to continue.")

"""Copy local values from .env.telegram to where the deployment needs them.

CHAT_TOKEN and ANTHROPIC_API go to Secret Manager, together with a webhook secret
generated on the first run. CHAT_ID goes to owner_id in infra/main/terraform.tfvars.
Values are never printed or passed as arguments.

    uv run scripts/push_secrets.py [--owner-id-only]
"""

import argparse
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env.telegram"
TFVARS = ROOT / "infra" / "main" / "terraform.tfvars"

TELEGRAM_TOKEN = "telegram-token"  # noqa: S105, a name and not a value
WEBHOOK_SECRET = "webhook-secret"  # noqa: S105, a name and not a value
ANTHROPIC_API_KEY = "anthropic-api-key"
# A text, or a comment in one of the three forms that Terraform knows. A text can hold a "#".
TEXT_OR_COMMENT = re.compile(r'"(?:[^"\\\n]|\\.)*"|#[^\n]*|//[^\n]*|/\*.*?(?:\*/|\Z)', re.DOTALL)
LIST_ITEM = re.compile(r'[\s,]*(?:"(?P<text>[^"\\\n]*)"|(?P<end>\]))')  # the next text, or the end


class ScriptError(Exception):
    """A problem to show the user. The message must not contain secret values."""


def _without_comments(text: str) -> str:
    """With spaces in their place, so that each setting still starts its line."""

    def blank(found: re.Match[str]) -> str:
        part = found[0]
        return part if part.startswith('"') else re.sub(r"[^\n]", " ", part)

    return TEXT_OR_COMMENT.sub(blank, text)


def setting(name: str, path: Path | None = None) -> str:
    """A value from terraform.tfvars. The rest of the file is never shown."""
    if value := optional_setting(name, path):
        return value
    raise ScriptError(f"{name} is missing from {(path or TFVARS).name}")


def optional_setting(name: str, path: Path | None = None) -> str | None:
    path = path or TFVARS
    if not path.exists():
        raise ScriptError(f"{path} does not exist. The README says how to make it.")
    line = rf'^[ \t]*{name}[ \t]*=[ \t]*(?:"([^"\n]*)"|([\w.-]+))'
    found = re.search(line, _without_comments(path.read_text()), re.MULTILINE)
    return (found[1] or found[2]) if found else None


def list_setting(name: str, path: Path | None = None) -> list[str]:
    """The texts of a list in terraform.tfvars. Empty if it isn't there."""
    path = path or TFVARS
    if not path.exists():
        raise ScriptError(f"{path} does not exist. The README says how to make it.")
    text = _without_comments(path.read_text())
    found = re.search(rf"^[ \t]*{name}[ \t]*=[ \t]*(\[)?", text, re.MULTILINE)
    if not found:
        return []
    items, at = [], found.end()
    while found[1] and (item := LIST_ITEM.match(text, at)):
        if item["end"]:
            return items
        items.append(item["text"].strip())
        at = item.end()
    # Without the value, which can be private.
    raise ScriptError(f"{name} in {path.name} must be a list of texts in double quotes")


def parse_env(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        line = line.strip().removeprefix("export ")
        key, separator, value = line.partition("=")
        if separator and not line.startswith("#"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            values[key.strip()] = value.strip()
    return values


def required(values: dict[str, str], key: str) -> str:
    if not values.get(key):
        raise ScriptError(f"{key} is missing from {ENV_FILE.name}")
    return values[key]


def claude_key() -> str:
    """For local checks: from ANTHROPIC_API_KEY, or else from .env.telegram."""
    if key := os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return key
    return required(parse_env(ENV_FILE.read_text()) if ENV_FILE.exists() else {}, "ANTHROPIC_API")


def gcloud(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gcloud", *args, f"--project={setting('project_id')}", "--quiet"],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        # gcloud otherwise keeps a log of each command in the home folder.
        env={**os.environ, "CLOUDSDK_CORE_DISABLE_FILE_LOGGING": "1"},
    )


def read_secret(name: str) -> str | None:
    """The newest value, or None if there is no usable one."""
    result = gcloud("secrets", "versions", "access", "latest", f"--secret={name}")
    if result.returncode == 0:
        return result.stdout.strip()
    # FAILED_PRECONDITION: the newest version is disabled or destroyed.
    if "NOT_FOUND" in result.stderr or "FAILED_PRECONDITION" in result.stderr:
        return None
    raise ScriptError(f"Could not read {name}: {result.stderr.strip()}")


def push_secret(name: str, value: str) -> None:
    if read_secret(name) == value:
        print(f"{name}: already up to date")
        return
    result = gcloud("secrets", "versions", "add", name, "--data-file=-", stdin=value)
    if result.returncode != 0:
        raise ScriptError(f"Could not save {name}: {result.stderr.strip()}")
    print(f"{name}: saved")


def write_owner_id(path: Path, chat_id: str) -> None:
    if not re.fullmatch(r"[0-9]+", chat_id):
        raise ScriptError("CHAT_ID must be a personal chat's ID: digits only")
    text = path.read_text() if path.exists() else ""
    if re.search(r"^\s*owner_id\s*=", text, re.MULTILINE):
        print("owner_id: already set")
        return
    separator = "" if not text or text.endswith("\n") else "\n"
    with path.open("a") as file:
        file.write(f"{separator}owner_id = {chat_id}\n")
    print("owner_id: added to terraform.tfvars")


def add_owner_id() -> None:
    write_owner_id(TFVARS, required(_local_values(), "CHAT_ID"))


def save_secrets() -> None:
    values = _local_values()
    wanted = {
        TELEGRAM_TOKEN: required(values, "CHAT_TOKEN"),
        ANTHROPIC_API_KEY: required(values, "ANTHROPIC_API"),
    }
    # Kept once made: a new one would make the bot reject Telegram until the webhook is set again.
    wanted[WEBHOOK_SECRET] = read_secret(WEBHOOK_SECRET) or secrets.token_urlsafe(32)
    for name, value in wanted.items():
        push_secret(name, value)


def _local_values() -> dict[str, str]:
    if not ENV_FILE.exists():
        raise ScriptError(f"{ENV_FILE} does not exist")
    return parse_env(ENV_FILE.read_text())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--owner-id-only",
        action="store_true",
        help="only fill in terraform.tfvars, for use before the secrets exist",
    )
    args = parser.parse_args()

    add_owner_id()
    if not args.owner_id_only:
        save_secrets()


if __name__ == "__main__":
    try:
        main()
    except ScriptError as error:
        sys.exit(str(error))

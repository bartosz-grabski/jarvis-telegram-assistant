"""Compare the size of Jarvis's instructions and tools with an earlier version, in tokens.

Uses Claude's token counting, which is free, and the personal instructions in tests/instructions.md.
Uncommitted changes count too.

    uv run python scripts/prompt_size.py [--base origin/main]
"""

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from anthropic import Anthropic, APIError
from check import export
from push_secrets import ROOT, ScriptError, claude_key

from assistant.agent import MODEL

READ = """
import json
from pathlib import Path
from zoneinfo import ZoneInfo
from assistant import prompt
from assistant.tools import build_registry
if hasattr(prompt, "system_prompt"):
    from assistant.config import Owner
    personal = Path("../tests/instructions.md").read_text()
    system = prompt.system_prompt(Owner("Alex", ZoneInfo("Europe/Warsaw"), ",", personal))
else:  # versions before 2026-12-29
    system = prompt.SYSTEM_PROMPT
print(json.dumps([system, build_registry().schemas()]))
"""
Count = Callable[[str, list[dict]], int]


def compare(root: Path, base: str, count: Count) -> None:
    """Compare with where this branch left `base`, so that newer changes there don't count."""
    commit = _output(["git", "merge-base", base, "HEAD"], root)
    with tempfile.TemporaryDirectory() as folder:
        export(root, commit, Path(folder) / "base")
        before = _prompt(Path(folder) / "base")
    now = _prompt(root)
    if now == before:
        print("Instructions and tools: unchanged")
        return
    old, new = count(*before), count(*now)
    print(f"Instructions and tools: {old:,} -> {new:,} tokens ({new - old:+,})")
    print("They are sent with each new chat. Deploying this starts a new chat.")


def _prompt(root: Path) -> list:
    return json.loads(_output([sys.executable, "-c", READ], root / "src"))


def _output(command: list[str], folder: Path) -> str:
    # Python looks in the current folder first, so this is the code of that version.
    done = subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise ScriptError(done.stderr.strip())
    return done.stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="origin/main", help="the version to compare with")
    base = parser.parse_args().base
    message = {"role": "user", "content": "Hi"}

    def count(system: str, tools: list[dict]) -> int:
        with Anthropic(api_key=claude_key()) as client:
            answer = client.messages.count_tokens(
                model=MODEL, system=system, tools=tools, messages=[message]
            )
        return answer.input_tokens

    try:
        compare(ROOT, base, count)
    except APIError as error:
        raise ScriptError(f"Claude could not count the tokens: {type(error).__name__}") from None


if __name__ == "__main__":
    try:
        main()
    except ScriptError as error:
        sys.exit(str(error))

"""Run the automatic checks. The git hooks, GitHub and a deployment all use this.

    uv run python scripts/check.py [GROUP|all] [--history]

Checks run at the same time, and only the output of failed ones is shown. A check that can't run
counts as failed.
"""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = {
    "docker": "install Docker Desktop",
    "gitleaks": "brew install gitleaks",
    "ruff": "uv sync, and start this script with uv run",
    "terraform": "brew install hashicorp/tap/terraform",
}
EMULATOR = "gcr.io/google.com/cloudsdktool/google-cloud-cli:emulators"
EMULATOR_SECONDS = 60
# Known vulnerabilities in the exact versions we use.
AUDIT = ("uv", "audit", "--locked", "--preview-features", "audit-command")
# Without the lines themselves, which could hold a key.
LINT = ("ruff", "check", "--output-format", "concise", ".")
FORMATTING = ("ruff", "format", "--check", "--output-format", "concise", ".")
PRIVATE = (".terraform", "*.tfvars", "*.tfstate*", "*.tfplan", "*_override.tf")


@dataclass(frozen=True)
class Result:
    ok: bool
    output: str


@dataclass(frozen=True)
class Check:
    name: str
    tool: str  # the program it needs
    run: Callable[[], Result]


NO_DOCKER = Result(False, "Docker isn't running. Start Docker Desktop and try again.")


def run_checks(checks: Sequence[Check]) -> bool:
    """Whether all of them passed. Each result is printed as soon as it is known."""
    with ThreadPoolExecutor(max_workers=len(checks)) as pool:
        running = {pool.submit(_timed, check): check for check in checks}
        passed = []
        for done in as_completed(running):
            result, seconds = done.result()
            passed.append(result.ok)
            word = "pass" if result.ok else "FAIL"
            print(f"{word}  {running[done].name}  {seconds:.1f} s", flush=True)
            if not result.ok:
                print(result.output.strip() or "It gave no output.", flush=True)
    return all(passed)


def _timed(check: Check) -> tuple[Result, float]:
    started = time.monotonic()
    if shutil.which(check.tool) is None:
        how = INSTALL.get(check.tool, "see the README")
        result = Result(False, f"{check.tool} is not installed. To get it: {how}")
    else:
        try:
            result = check.run()
        except Exception as error:
            result = Result(False, f"{type(error).__name__}: {error}")
    return result, time.monotonic() - started


def run(
    *args: str | Path,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        env=os.environ | (env or {}),
        timeout=timeout,
        capture_output=True,
        text=True,
        check=False,
    )


def command(*args: str | Path, cwd: Path = ROOT, env: dict[str, str] | None = None) -> Result:
    done = run(*args, cwd=cwd, env=env)
    return Result(done.returncode == 0, done.stdout + done.stderr)


# Secrets


def scan_secrets(
    root: Path = ROOT, commits: str | None = None, history: bool = False, staged: bool = False
) -> Result:
    """Scan one of these, or else all that main on GitHub doesn't have yet."""
    if (root / ".gitleaksignore").exists():
        return Result(False, "Remove .gitleaksignore. Exceptions belong in .gitleaks.toml.")
    if history:
        return _scan_commits(root, "--all")
    if commits:
        return _scan_commits(root, commits)
    if staged:
        return _scan_staged(root)
    parts = [_scan_commits(root, "origin/main..HEAD"), _scan_staged(root), _scan_files(root)]
    return Result(all(part.ok for part in parts), "".join(part.output for part in parts))


def _scan_commits(root: Path, commits: str) -> Result:
    # Gitleaks may pass when git can't find the commits.
    found = command("git", "rev-list", "--count", *commits.split(), "--", cwd=root)
    if not found.ok:
        return found
    # Git leaves out what a merge added and files it takes for binary, unless told otherwise.
    return _gitleaks("git", f"--log-opts=-m --text {commits}", root)


def _scan_staged(root: Path) -> Result:
    """What the next commit would hold, which may differ from the files on disk."""
    changed = ("git", "diff", "-z", "--cached", "--name-only", "--diff-filter=d")
    staged = command(*changed, cwd=root)
    names = [name for name in staged.output.split("\0") if name]
    if not staged.ok or not names:
        return staged
    with tempfile.TemporaryDirectory() as folder:
        copied = command("git", "checkout-index", f"--prefix={folder}/", "--", *names, cwd=root)
        return _gitleaks("dir", folder) if copied.ok else copied


def _scan_files(root: Path) -> Result:
    """Changed and new files, but never ignored ones, which hold the real secrets."""
    changed = command("git", "ls-files", "-z", "-mo", "--exclude-standard", cwd=root)
    if not changed.ok:
        return changed
    with tempfile.TemporaryDirectory() as folder:
        for name in filter(None, changed.output.split("\0")):
            source, copy = root / name, Path(folder) / name
            if source.is_file() and not source.is_symlink():
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, copy)
        return _gitleaks("dir", folder)


def _gitleaks(*args: str | Path) -> Result:
    options = ["--redact", "--no-banner", "--no-color", "-v", "--ignore-gitleaks-allow"]
    config = ("--config", ROOT / ".gitleaks.toml")
    return command("gitleaks", args[0], *options, *config, *args[1:])


# Tests


def check_tests() -> Result:
    """All but the database tests, which would be skipped here."""
    return command(sys.executable, "-m", "pytest", "-q", "--ignore=tests/test_store.py")


def check_database() -> Result:
    """The database tests, on an emulator of its own."""
    if not _docker_runs():
        return NO_DOCKER
    start = "gcloud emulators firestore start --host-port=0.0.0.0:8080"
    started = run("docker", "run", "--rm", "-d", "-p", "127.0.0.1::8080", EMULATOR, *start.split())
    container = started.stdout.strip()
    if started.returncode != 0 or not container:
        return Result(False, started.stdout + started.stderr)
    try:
        if not _emulator_is_ready(container):
            return Result(False, f"The emulator did not start in {EMULATOR_SECONDS} s.")
        address = run("docker", "port", container, "8080").stdout.split()[0]
        env = {"FIRESTORE_EMULATOR_HOST": address}
        result = command(sys.executable, "-m", "pytest", "-q", "tests/test_store.py", env=env)
        skipped = re.search(r"\d+ skipped", result.output)
        return Result(result.ok and not skipped, result.output)
    finally:
        run("docker", "rm", "-f", container)


def _docker_runs() -> bool:
    try:
        return run("docker", "info", timeout=10).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def _emulator_is_ready(container: str) -> bool:
    until = time.monotonic() + EMULATOR_SECONDS
    while True:
        logs = run("docker", "logs", container)
        if "is now running" in logs.stdout + logs.stderr:
            return True
        if time.monotonic() >= until:
            return False
        time.sleep(0.5)


# Deployment


def check_terraform(infra: Path = ROOT / "infra") -> Result:
    """Works in a copy, so that it can't touch the real state, and needs no sign-in."""
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "infra"
        shutil.copytree(infra, copy, ignore=shutil.ignore_patterns(*PRIVATE))
        steps = [(copy, ("fmt", "-check", "-recursive"))]
        for module in sorted(p for p in copy.iterdir() if p.is_dir()):
            steps.append((module, ("init", "-backend=false", "-lockfile=readonly", "-no-color")))
            steps.append((module, ("validate", "-no-color")))
        # Both modules use the same large plugin, so it is downloaded only once.
        plugins = Path(folder) / "plugins"
        plugins.mkdir()
        for place, args in steps:
            env = {"TF_PLUGIN_CACHE_DIR": str(plugins), "TF_IN_AUTOMATION": "1"}
            result = command("terraform", *args, cwd=place, env=env)
            if not result.ok:
                return result
    return Result(True, "")


def check_image() -> Result:
    """The image builds as it would for Cloud Run, and the app in it can be loaded."""
    if not _docker_runs():
        return NO_DOCKER
    name, platform = "jarvis-bot:check", ("--platform", "linux/amd64")
    built = command("docker", "build", "--pull", *platform, "-t", name, ".")
    if not built.ok:
        return built
    load = ("python", "-c", "import assistant.main")
    return command("docker", "run", "--rm", *platform, name, *load)


# Groups


def groups(scan: Callable[[], Result] = scan_secrets, root: Path = ROOT) -> dict[str, list[Check]]:
    return {
        "fast": [
            Check("lint", "ruff", partial(command, *LINT, cwd=root)),
            Check("formatting", "ruff", partial(command, *FORMATTING, cwd=root)),
            Check("secrets", "gitleaks", scan),
        ],
        "tests": [Check("tests", "gitleaks", check_tests)],
        "database": [Check("database", "docker", check_database)],
        "terraform": [Check("terraform", "terraform", check_terraform)],
        "packages": [Check("packages", "uv", partial(command, *AUDIT))],
        "image": [Check("image", "docker", check_image)],
    }


def before_commit() -> bool:
    """Only the keys, so that unfinished work can be saved."""
    return run_checks(
        [Check("secrets", "gitleaks", partial(scan_secrets, Path.cwd(), staged=True))]
    )


def before_push(lines: Iterable[str]) -> bool:
    """The fast checks, for what git tells the hook: names and commits, one line for each branch."""
    pushed = [line.split()[1] for line in lines if line.strip()]
    pushed = {commit for commit in pushed if commit.strip("0")}  # all zeros deletes a branch
    if not pushed:
        return True
    root = Path.cwd()  # git starts a hook in the folder of the repository
    new = " ".join([*pushed, "--not", "--remotes=origin"])
    with tempfile.TemporaryDirectory() as folder:
        for commit in pushed:  # the files on disk may be different
            export(root, commit, Path(folder) / commit[:7])
        return run_checks(groups(partial(scan_secrets, root, new), Path(folder))["fast"])


def export(root: Path, commit: str, folder: Path) -> None:
    """Put the files of a commit in a new folder."""
    archive = folder.with_suffix(".tar")
    made = command("git", "archive", "-o", archive, commit, cwd=root)
    if not made.ok:
        raise RuntimeError(made.output)
    with tarfile.open(archive) as files:
        files.extractall(folder, filter="data")


def _stop(number: int, _frame: object) -> None:
    sys.exit(128 + number)  # unlike the signal itself, this lets the checks clean up


def main(args: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("group", nargs="?", default="fast", choices=[*groups(), "all"])
    parser.add_argument("--history", action="store_true", help="scan every commit for secrets")
    parser.add_argument("--hook", choices=["commit", "push"], help="used by .githooks")
    chosen = parser.parse_args(args)
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)
    if chosen.hook == "commit":
        return 0 if before_commit() else 1
    if chosen.hook == "push":
        return 0 if before_push(sys.stdin) else 1
    found = groups(partial(scan_secrets, history=chosen.history))
    names = found if chosen.group == "all" else [chosen.group]
    return 0 if run_checks([check for name in names for check in found[name]]) else 1


if __name__ == "__main__":
    sys.exit(main())

"""The automatic checks in scripts/check.py, .gitleaks.toml and the git hooks."""

import json
import os
import random
import signal
import string
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from scripts import check
from scripts.check import Check, Result, run_checks, scan_secrets

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / ".gitleaks.toml"


def letters(count: int, alphabet: str = string.ascii_letters + string.digits) -> str:
    return "".join(random.choices(alphabet, k=count))


def sample(kind: str) -> str:
    """A made-up secret of the right shape. Never written out here, or git would hold it."""
    return {
        "claude": lambda: "sk-ant-" + "api03-" + letters(93) + "AA",
        "telegram": lambda: letters(10, "123456789") + ":" + "AA" + letters(33),
        "google_client": lambda: "GOC" + "SPX-" + letters(28),
        "google_sign_in": lambda: "1/" + "/0" + letters(100),
        "google_service_account": lambda: (
            "-----BEGIN " + "PRIVATE KEY-----" + letters(400) + "-----END " + "PRIVATE KEY-----"
        ),
        "billing_account": lambda: "-".join(letters(6, "0123456789ABCDEF") for _ in range(3)),
    }[kind]()


KINDS = [
    "claude",
    "telegram",
    "google_client",
    "google_sign_in",
    "google_service_account",
    "billing_account",
]


def scan(folder: Path) -> subprocess.CompletedProcess[str]:
    command = ["gitleaks", "dir", "--redact", "--no-banner", "-v", "--config", CONFIG, folder]
    return subprocess.run(command, capture_output=True, text=True, check=False)


# The secrets scan


@pytest.mark.parametrize("kind", KINDS)
def test_secret_scan_finds(kind, tmp_path):
    secret = sample(kind)
    (tmp_path / "notes.json").write_text(json.dumps({"value": secret}))
    result = scan(tmp_path)
    assert result.returncode == 1 and "leaks found" in result.stderr
    assert secret not in result.stdout + result.stderr


def test_finds_a_telegram_token_in_a_web_address(tmp_path):
    (tmp_path / "a.txt").write_text(f"https://api.telegram.org/bot{sample('telegram')}/getMe")
    assert scan(tmp_path).returncode == 1


def test_secret_scan_passes_ordinary_code(tmp_path):
    (tmp_path / "code.py").write_text('token = "1:TOK"\nat = "10:30"\nid = "a1b2c3-d4"\n')
    result = scan(tmp_path)
    assert result.returncode == 0, result.stdout


# check.py


def passing(name: str, run=lambda: Result(True, "fine")) -> Check:
    return Check(name, "git", run)


def test_prints_output_only_of_failed_checks(capsys):
    bad = Check("b", "git", lambda: Result(False, "broken here"))
    assert not run_checks([passing("a"), bad])
    said = capsys.readouterr().out
    assert "pass  a" in said and "FAIL  b" in said
    assert "broken here" in said and "fine" not in said


def test_all_passing_checks_pass():
    assert run_checks([passing("a"), passing("b")])


def test_missing_tool_fails_with_how_to_install(capsys, monkeypatch):
    monkeypatch.setitem(check.INSTALL, "no-such-tool", "brew install no-such-tool")
    assert not run_checks([Check("a", "no-such-tool", lambda: Result(True, ""))])
    assert "brew install no-such-tool" in capsys.readouterr().out


def test_a_check_that_raises_counts_as_failed(capsys):
    def explode() -> Result:
        raise OSError("disk is full")

    assert not run_checks([passing("a", explode)])
    assert "disk is full" in capsys.readouterr().out


def test_checks_run_at_the_same_time():
    both = threading.Barrier(2, timeout=5)

    def meet() -> Result:
        both.wait()
        return Result(True, "")

    assert run_checks([passing("a", meet), passing("b", meet)])


# check.py: which secrets it scans


def git(folder: Path, *args: str) -> str:
    # A hook that runs these tests would otherwise point git at its own repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": "/dev/null"}
    who = ["-c", "user.name=T", "-c", "user.email=t@example.com"]
    command = ["git", *who, *args]
    return subprocess.run(
        command, cwd=folder, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(folder: Path, name: str, content: str) -> str:
    (folder / name).write_text(content)
    git(folder, "add", name)
    git(folder, "commit", "--no-verify", "-qm", f"Change {name}")
    return git(folder, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path) -> Path:
    """A clone with one harmless commit, which its remote has too."""
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "remote")
    git(tmp_path, "clone", "-q", "remote", "clone")
    folder = tmp_path / "clone"
    git(folder, "switch", "-qc", "main")
    commit(folder, ".gitignore", "ignored.txt\n")
    git(folder, "push", "-q", "origin", "main")
    return folder


def test_clean_changes_have_no_secrets(clone):
    commit(clone, "a.txt", "hello")
    (clone / "b.txt").write_text("hello")
    result = scan_secrets(clone)
    assert result.ok, result.output


def test_finds_a_key_in_a_new_file(clone):
    (clone / "new.txt").write_text(sample("claude"))
    result = scan_secrets(clone)
    assert not result.ok and "new.txt" in result.output


def test_finds_a_key_in_an_added_file(clone):
    (clone / "new.txt").write_text(sample("claude"))
    git(clone, "add", "new.txt")
    assert not scan_secrets(clone).ok


def test_finds_an_added_key_that_is_gone_from_the_file_on_disk(clone):
    (clone / "new.txt").write_text(sample("claude"))
    git(clone, "add", "new.txt")
    (clone / "new.txt").write_text("gone")
    assert not scan_secrets(clone).ok


def test_finds_a_key_that_a_later_commit_removed(clone):
    commit(clone, "a.txt", sample("claude"))
    commit(clone, "a.txt", "gone")
    assert not scan_secrets(clone).ok


def test_does_not_scan_ignored_files(clone):
    (clone / "ignored.txt").write_text(sample("claude"))
    assert scan_secrets(clone).ok


def test_history_covers_what_main_already_has(clone):
    commit(clone, "a.txt", sample("claude"))
    git(clone, "push", "-q", "origin", "main")
    assert scan_secrets(clone).ok
    assert not scan_secrets(clone, history=True).ok


def test_unknown_commits_are_a_failure(clone):
    assert not scan_secrets(clone, commits="nowhere..HEAD").ok


def test_a_deleted_file_is_not_a_problem(clone):
    (clone / ".gitignore").unlink()
    assert scan_secrets(clone).ok


def test_finds_a_key_added_by_a_merge(clone):
    git(clone, "switch", "-qc", "side")
    commit(clone, "side.txt", "hello")
    git(clone, "switch", "-q", "main")
    commit(clone, "a.txt", "hello")
    git(clone, "merge", "-q", "--no-commit", "side")
    commit(clone, "merged.txt", sample("claude"))
    assert not scan_secrets(clone).ok


@pytest.mark.parametrize("start", ["", "\0"])
def test_finds_a_key_in_a_file_git_shows_as_binary(clone, start):
    commit(clone, ".gitattributes", "" if start else "a.txt -diff\n")
    commit(clone, "a.txt", f"{start}\n{sample('claude')}\n")
    assert not scan_secrets(clone).ok


def test_a_comment_cannot_switch_the_scan_off(clone):
    commit(clone, "a.txt", sample("claude") + " # gitleaks:allow")
    assert not scan_secrets(clone).ok


def test_an_ignore_file_is_refused(clone):
    (clone / ".gitleaksignore").write_text("")
    result = scan_secrets(clone)
    assert not result.ok and ".gitleaksignore" in result.output


# check.py: stopping it


@pytest.mark.parametrize("sent", [signal.SIGTERM, signal.SIGHUP])
def test_a_stopped_run_still_cleans_up(tmp_path, sent):
    code = """
import sys, time
from pathlib import Path
from scripts import check
def slow():
    try:
        print("started", flush=True)
        time.sleep(1)
        return check.Result(True, "")
    finally:
        Path(sys.argv[1]).write_text("removed")
check.groups = lambda *_: {"fast": [check.Check("slow", "git", slow)]}
sys.exit(check.main([]))
"""
    command = [sys.executable, "-c", code, str(tmp_path / "cleaned")]
    with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, text=True) as running:
        assert running.stdout.readline() == "started\n"
        running.send_signal(sent)
        assert running.wait(timeout=10) != 0
    assert (tmp_path / "cleaned").exists()


# check.py: tests, database, Terraform and image


class FakePrograms:
    """Records each command and answers it by its first words that match."""

    def __init__(self, monkeypatch, **answers) -> None:
        self.ran: list[list[str]] = []
        self.folders: list[Path] = []
        self.answers = {
            "docker run": "c0ffee\n",
            "docker port": "127.0.0.1:5555\n",
            "docker logs": "Dev App Server is now running.\n",
        } | {name.replace("_", " "): answer for name, answer in answers.items()}
        self.env: dict[str, str] = {}
        monkeypatch.setattr(check, "run", self)

    def __call__(self, *args, cwd=ROOT, env=None, timeout=None):
        words = [str(a) for a in args]
        self.ran.append(words)
        self.folders.append(Path(cwd))
        self.env |= env or {}
        line = " ".join(words)
        answer = next((a for start, a in self.answers.items() if start in line), "")
        if isinstance(answer, BaseException):
            raise answer
        code, out = answer if isinstance(answer, tuple) else (0, answer)
        return subprocess.CompletedProcess(words, code, out, "")

    @property
    def removed(self) -> list[list[str]]:
        return [words[2:] for words in self.ran if words[:2] == ["docker", "rm"]]


def test_database_tests_use_the_emulator_and_remove_it(monkeypatch):
    programs = FakePrograms(monkeypatch, pytest="3 passed in 1s")
    assert check.check_database().ok
    assert programs.env["FIRESTORE_EMULATOR_HOST"] == "127.0.0.1:5555"
    assert programs.removed == [["-f", "c0ffee"]]


def test_skipped_database_test_fails(monkeypatch):
    FakePrograms(monkeypatch, pytest="3 passed, 1 skipped in 1s")
    result = check.check_database()
    assert not result.ok and "skipped" in result.output


@pytest.mark.parametrize("problem", [(1, "1 failed"), OSError("gone"), KeyboardInterrupt()])
def test_emulator_is_removed_after_a_problem(monkeypatch, problem):
    programs = FakePrograms(monkeypatch, pytest=problem)
    if isinstance(problem, tuple):
        assert not check.check_database().ok
    else:
        with pytest.raises(type(problem)):
            check.check_database()
    assert programs.removed == [["-f", "c0ffee"]]


def test_emulator_that_never_starts_is_a_failure(monkeypatch):
    programs = FakePrograms(monkeypatch, docker_logs="starting")
    monkeypatch.setattr(check, "EMULATOR_SECONDS", 0)
    result = check.check_database()
    assert not result.ok and "did not start" in result.output
    assert programs.removed == [["-f", "c0ffee"]]


@pytest.mark.parametrize("name", ["check_database", "check_image"])
@pytest.mark.parametrize("answer", [(1, ""), subprocess.TimeoutExpired("docker", 10)])
def test_docker_not_running_is_a_clear_failure(monkeypatch, name, answer):
    programs = FakePrograms(monkeypatch, docker_info=answer)
    result = getattr(check, name)()
    assert not result.ok and "Docker isn't running" in result.output
    assert len(programs.ran) == 1


def test_terraform_runs_in_a_copy_without_private_files(monkeypatch, tmp_path):
    module = tmp_path / "infra" / "main"
    (module / ".terraform").mkdir(parents=True)
    for name in (
        "main.tf",
        "terraform.tfvars",
        "terraform.tfstate",
        "main.tfplan",
        "backend_override.tf",
    ):
        (module / name).write_text("x")
    seen = []

    def look(*args, cwd, env=None, timeout=None):
        seen.append((Path(cwd), sorted(p.name for p in Path(cwd).rglob("*"))))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(check, "run", look)
    assert check.check_terraform(tmp_path / "infra").ok
    assert len(seen) == 3  # formatting, then init and validate for the one module
    for folder, names in seen:
        assert not folder.is_relative_to(tmp_path / "infra")
        assert set(names) <= {"main", "main.tf"}


def test_terraform_stops_at_the_first_problem(monkeypatch):
    programs = FakePrograms(monkeypatch, terraform_init=(1, "no provider"))
    result = check.check_terraform()
    assert not result.ok and "no provider" in result.output
    assert not any("validate" in words for words in programs.ran)


def test_image_must_be_able_to_load_the_app(monkeypatch):
    programs = FakePrograms(monkeypatch, docker_run=(1, "No module named assistant"))
    result = check.check_image()
    assert not result.ok and "No module" in result.output
    assert "--pull" in programs.ran[1] and "--push" not in programs.ran[1]


def test_all_covers_every_group():
    names = {c.name for found in check.groups().values() for c in found}
    assert names == {
        "lint", "formatting", "secrets", "tests", "database", "terraform", "packages", "image",
    }  # fmt: skip


# The hook before a commit


def test_commit_with_a_key_is_stopped(hooked):
    before, secret = git(hooked, "rev-parse", "HEAD"), sample("claude")
    (hooked / "a.txt").write_text(secret)
    git(hooked, "add", "a.txt")
    (hooked / "a.txt").write_text("gone")  # what is committed counts, not the file on disk
    with pytest.raises(subprocess.CalledProcessError) as stopped:
        git(hooked, "commit", "-qm", "Add a key")
    said = stopped.value.stdout + stopped.value.stderr
    assert "FAIL  secrets" in said and "a.txt" in said and secret not in said
    assert git(hooked, "rev-parse", "HEAD") == before


def test_unfinished_work_can_be_committed(hooked):
    (hooked / "a.py").write_text("import os\n")
    (hooked / "not added.txt").write_text(sample("claude"))
    (hooked / ".gitignore").unlink()
    git(hooked, "add", "a.py", ".gitignore")
    git(hooked, "commit", "-qm", "Not finished")
    assert git(hooked, "status", "--short") == '?? "not added.txt"'


def test_commit_of_all_changes_is_scanned_too(hooked):
    (hooked / ".gitignore").write_text(sample("telegram"))
    with pytest.raises(subprocess.CalledProcessError):
        git(hooked, "commit", "-qam", "Add a key")


# The hook before a push


@pytest.fixture
def hooked(clone) -> Path:
    """The clone with the hooks on. Lint and formatting pass, because it has no Python code."""
    git(clone, "config", "core.hooksPath", str(ROOT / ".githooks"))
    return clone


def on_remote(folder: Path) -> str:
    return git(folder, "ls-remote", "origin")


def test_ordinary_push_goes_through(hooked):
    new = commit(hooked, "a.txt", "hello")
    git(hooked, "push", "-q", "origin", "main")
    assert new in on_remote(hooked)


@pytest.mark.parametrize("branch", ["main", "new-branch"])
def test_push_with_a_key_is_stopped(hooked, branch):
    if branch != "main":
        git(hooked, "switch", "-qc", branch)
    before = on_remote(hooked)
    secret = sample("claude")
    commit(hooked, "a.txt", secret)
    commit(hooked, "a.txt", "gone")
    with pytest.raises(subprocess.CalledProcessError) as stopped:
        git(hooked, "push", "-q", "origin", branch)
    assert "FAIL  secrets" in stopped.value.stdout + stopped.value.stderr
    assert secret not in stopped.value.stdout + stopped.value.stderr
    assert on_remote(hooked) == before


def test_key_in_another_branch_does_not_stop_a_push(hooked):
    git(hooked, "switch", "-qc", "other")
    commit(hooked, "a.txt", sample("claude"))
    git(hooked, "switch", "-q", "main")
    git(hooked, "push", "-q", "origin", "main")


def test_deleting_a_branch_is_allowed(hooked):
    git(hooked, "push", "-q", "origin", "main:old")
    git(hooked, "push", "-q", "origin", "--delete", "old")
    assert "refs/heads/old" not in on_remote(hooked)


def push(folder: Path) -> str:
    """What a refused push says."""
    with pytest.raises(subprocess.CalledProcessError) as stopped:
        git(folder, "push", "-q", "origin", "main")
    return stopped.value.stdout + stopped.value.stderr


def test_lint_and_formatting_do_not_print_a_key(hooked):
    commit(hooked, "pyproject.toml", '[tool.ruff.lint]\nselect = ["E", "S"]\n')
    secrets = [sample("claude"), sample("telegram"), letters(20)]
    commit(hooked, "a.py", "".join(f"password   =   '{secret}'\n" for secret in secrets))
    said = push(hooked)
    assert all(f"FAIL  {name}" in said for name in ("lint", "formatting", "secrets"))
    assert "a.py" in said and not any(secret in said for secret in secrets)


def test_a_file_that_is_not_valid_python_is_not_printed(hooked):
    secret = letters(20)
    commit(hooked, "a.py", f"password = = '{secret}'\n")
    said = push(hooked)
    assert "FAIL  lint" in said and secret not in said


def test_the_hook_checks_the_commit_and_not_the_files_on_disk(hooked):
    commit(hooked, "a.py", "import os\n")
    (hooked / "a.py").write_text("")
    assert "FAIL  lint" in push(hooked)
    commit(hooked, "a.py", "")
    (hooked / "unfinished.py").write_text("import os\n")
    git(hooked, "push", "-q", "origin", "main")

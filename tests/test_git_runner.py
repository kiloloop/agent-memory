# SPDX-FileCopyrightText: 2026 Kiloloop
# SPDX-License-Identifier: Apache-2.0
"""What a git that cannot be started looks like: to the runner, and to the verbs that need it."""

from __future__ import annotations

import errno
import json
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import pytest

from agent_memory import sync
from agent_memory.cli import main
from agent_memory.git_runner import EXIT_NOT_FOUND, EXIT_NOT_STARTED, GitResult, run_git

from conftest import synced_home

NOT_FOUND = "git: command not found"
NOT_EXECUTABLE = "git: could not be started: Permission denied"
NOT_A_PROGRAM = "git: could not be started: Exec format error"


def _break_git(kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave PATH with no git, or with one the system refuses to run. Build the home first."""
    directory = tmp_path / "broken-bin"
    directory.mkdir()
    if kind != NOT_FOUND:
        git = directory / "git"
        git.write_text("not a program\n", encoding="utf-8")
        git.chmod(0o755 if kind == NOT_A_PROGRAM else 0o644)
    monkeypatch.setenv("PATH", str(directory))


broken_git = pytest.mark.parametrize("reason", [NOT_FOUND, NOT_EXECUTABLE, NOT_A_PROGRAM])


@broken_git
def test_a_git_that_cannot_be_started_is_a_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    _break_git(reason, tmp_path, monkeypatch)
    code = EXIT_NOT_FOUND if reason == NOT_FOUND else EXIT_NOT_STARTED
    result = run_git(["--version"], cwd=tmp_path)
    assert result == GitResult(code, "", reason, started=False)
    assert not result.ok


def test_a_system_out_of_processes_is_a_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    monkeypatch.setattr(subprocess, "run", refuse)
    assert run_git(["--version"], cwd=tmp_path) == GitResult(
        EXIT_NOT_STARTED, "", "git: could not be started: Resource temporarily unavailable", started=False
    )


def test_a_directory_git_cannot_run_in_is_not_a_missing_git(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    assert run_git(["--version"], cwd=missing) == GitResult(
        EXIT_NOT_STARTED, "", f"git: cannot run in {missing}: No such file or directory", started=False
    )
    file = tmp_path / "file"
    file.write_text("", encoding="utf-8")
    assert run_git(["--version"], cwd=file) == GitResult(
        EXIT_NOT_STARTED, "", f"git: cannot run in {file}: Not a directory", started=False
    )


def test_a_git_that_ran_and_failed_did_start(tmp_path: Path, git_env: None) -> None:
    result = run_git(["rev-parse", "HEAD"], cwd=tmp_path)
    assert result.started and not result.ok


@broken_git
@pytest.mark.parametrize("verb, prefix", [("push", ""), ("pull", ""), ("enable", "")])
def test_a_sync_verb_says_why_git_did_not_start(
    tmp_path: Path,
    git_env: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verb: str,
    prefix: str,
    reason: str,
) -> None:
    home, _ = synced_home(tmp_path)
    _break_git(reason, tmp_path, monkeypatch)
    capsys.readouterr()
    assert main([verb, "--home", str(home)]) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", f"agent-memory: error: {prefix}{reason}\n")


@broken_git
def test_a_forced_clone_without_git_puts_the_home_back(
    tmp_path: Path, git_env: None, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    home, remote = synced_home(tmp_path)
    before = sorted(path.name for path in home.iterdir())
    _break_git(reason, tmp_path, monkeypatch)
    with pytest.raises(sync.SyncError, match=reason):
        sync.clone(home, str(remote), force=True)
    assert sorted(path.name for path in home.iterdir()) == before
    assert not list(tmp_path.glob("home.backup-*"))


@broken_git
def test_startup_still_prints_the_manifest(
    tmp_path: Path, git_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reason: str
) -> None:
    home, _ = synced_home(tmp_path)
    _break_git(reason, tmp_path, monkeypatch)
    capsys.readouterr()
    assert main(["startup", "--pull", "--runtime", "claude", "--home", str(home), "--json"]) == 0
    assert f"memory pull: {reason}" in json.dumps(json.loads(capsys.readouterr().out))


def test_a_forced_clone_whose_hook_names_a_missing_program_puts_the_home_back(
    tmp_path: Path, git_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # git clone exits with the hook's own 127: git ran, and left a clone behind.
    home, remote = synced_home(tmp_path)
    (home / "private.txt").write_text("mine\n", encoding="utf-8")
    hooks = tmp_path / "template" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "post-checkout").write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    (hooks / "post-checkout").chmod(0o755)
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(hooks.parent))
    with pytest.raises(sync.SyncError, match="git clone failed"):
        sync.clone(home, str(remote), force=True)
    assert (home / "private.txt").read_text(encoding="utf-8") == "mine\n"
    assert not list(tmp_path.glob("home.backup-*"))


def _git(*args: str, cwd: Path) -> str:
    result = run_git(args, cwd=cwd)
    assert result.ok, result.output
    return result.stdout.strip()


def _published(repository: Path) -> Dict[str, str]:
    """Each branch of a repository and the files on it."""
    branches = _git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=repository).splitlines()
    return {name: _git("ls-tree", "-r", "--name-only", name, cwd=repository) for name in branches}


class _OneLaunchFails:
    """The real runner, except that launch number ``failing`` never starts, as on a system out of processes."""

    def __init__(self, failing: int = 0) -> None:
        self.failing = failing
        self.launches: List[str] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: Optional[float] = None) -> GitResult:
        self.launches.append(" ".join(args))
        if len(self.launches) == self.failing:
            return GitResult(EXIT_NOT_STARTED, "", "git: could not be started: busy", started=False)
        return run_git(args, cwd=cwd, timeout=timeout)


VERBS: Dict[str, Callable[[Path, _OneLaunchFails], sync.Outcome]] = {
    "push": lambda home, runner: sync.push(home, runner=runner),
    "pull": lambda home, runner: sync.pull(home, agent="demo", runner=runner),
    "enable": lambda home, runner: sync.init(home, runner=runner),
}


@pytest.mark.parametrize("verb", VERBS)
def test_no_single_failed_launch_changes_where_notes_are_published(tmp_path: Path, git_env: None, verb: str) -> None:
    """Two remotes, a branch other than main and no upstream: every answer git gives picks a place."""

    template = tmp_path / "template"
    home = template / "home"
    assert sync.init(home).ok
    _git("checkout", "--quiet", "-b", "draft", cwd=home)
    for remote in ("archive", "origin"):
        _git("init", "--quiet", "--bare", f"{remote}.git", cwd=template)
        _git("remote", "add", remote, f"../{remote}.git", cwd=home)
    (home / "org-memory").mkdir()
    (home / "org-memory/new.md").write_text("new\n", encoding="utf-8")

    def published(root: Path) -> List[Dict[str, str]]:
        return [_published(root / name) for name in ("home", "archive.git", "origin.git")]

    def run(name: str, failing: int) -> Tuple[bool, List[Dict[str, str]], str, List[str]]:
        root = tmp_path / name
        shutil.copytree(template, root, symlinks=True)
        runner = _OneLaunchFails(failing)
        try:
            ok = VERBS[verb](root / "home", runner).ok
        except sync.SyncError:
            ok = False
        return ok, published(root), _git("symbolic-ref", "--short", "HEAD", cwd=root / "home"), runner.launches

    before = published(template)
    ok, healthy, branch, launches = run("healthy", 0)
    assert ok and branch == "draft" and "org-memory/new.md" in healthy[0]["draft"]
    # `git remote` lists by name, so the notes go to archive.
    assert (healthy[1], healthy[2]) == (({}, {}) if verb == "enable" else ({"draft": healthy[0]["draft"]}, {}))

    for number, launch in enumerate(launches, start=1):
        ok, after, branch, _ = run(f"failing-{number}", number)
        assert branch == "draft", launch
        for was, now, expected in zip(before, after, healthy):
            assert now in (was, expected), launch
        assert not ok or after == healthy, launch


def test_enable_still_starts_a_repository_where_there_is_none(tmp_path: Path, git_env: None) -> None:
    home = tmp_path / "home"
    outcome = sync.init(home)
    assert outcome.ok and _git("symbolic-ref", "--short", "HEAD", cwd=home) == sync.DEFAULT_BRANCH

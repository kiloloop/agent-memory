# SPDX-FileCopyrightText: 2026 Kiloloop
# SPDX-License-Identifier: Apache-2.0
"""Many writers: captures at once in one home, and machines that each saved before syncing."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List

import pytest

from agent_memory import doctor, layout, org, startup, sync, workflow
from agent_memory.cli import main
from agent_memory.git_runner import GitResult, run_git

from conftest import git

pytestmark = pytest.mark.usefixtures("git_env")
LOG = "projects/demo/memory/decision_log.md"


def _home(path: Path) -> Path:
    org.init(path, project="demo")
    return path


def _capture(home: Path, text: str) -> None:
    assert workflow.capture(home, "demo", text, agent="a")["written"]


def _log(home: Path) -> str:
    return (home / LOG).read_text(encoding="utf-8")


def _session_start(home: Path) -> dict:
    return startup.build_manifest(home, runtime="claude", project="demo", pull=True)["pull"]


@pytest.fixture
def machines(tmp_path: Path) -> List[Path]:
    """Three clones of one synced home."""
    remote = tmp_path / "remote.git"
    git("init", "--bare", "--quiet", str(remote), cwd=tmp_path)
    seed = _home(tmp_path / "seed")
    assert sync.init(seed, remote=str(remote)).ok
    homes = [tmp_path / name for name in ("m1", "m2", "m3")]
    for home in homes:
        assert sync.clone(home, str(remote)).ok
    return homes


# --- one home, many writers ---------------------------------------------------


def test_captures_at_once_are_all_kept(tmp_path: Path) -> None:
    home = _home(tmp_path / "home")
    with ThreadPoolExecutor(25) as pool:
        list(pool.map(lambda n: _capture(home, f"note-{n:03d}."), range(200)))
    assert [n for n in range(200) if f"note-{n:03d}." not in _log(home)] == []


def test_capture_processes_at_once_are_all_kept(tmp_path: Path) -> None:
    home = _home(tmp_path / "home")
    running = [
        subprocess.Popen(
            [sys.executable, "-m", "agent_memory", "capture", f"note-{n:03d}.", "--home", str(home), "--project", "demo"],
            stdout=subprocess.DEVNULL,
        )
        for n in range(20)
    ]
    assert [process.wait(timeout=60) for process in running] == [0] * 20
    assert [n for n in range(20) if f"note-{n:03d}." not in _log(home)] == []


def test_a_capture_that_cannot_lock_fails_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    locking = pytest.importorskip("agent_memory.locking")
    home = _home(tmp_path / "home")
    before = _log(home)
    monkeypatch.setattr(locking, "HOME_LOCK_WAIT_SECONDS", 0.1)
    with locking.home_lock(home):
        with pytest.raises(workflow.WorkflowError, match="nothing was written"):
            workflow.capture(home, "demo", "x")
        assert workflow.capture(home, "demo", "x", dry_run=True)["written"] is False
    assert _log(home) == before


def test_the_lock_file_never_syncs_and_a_dry_run_does_not_create_it(tmp_path: Path) -> None:
    home = _home(tmp_path / "home")
    workflow.capture(home, "demo", "x", dry_run=True)
    assert not (home / ".agent-memory.lock").exists()
    assert sync.init(home).ok
    _capture(home, "x")
    assert (home / ".agent-memory.lock").exists() and not layout.is_allowed_memory_path(".agent-memory.lock")
    assert git("status", "--porcelain", cwd=home).split() == ["M", LOG]


def test_captures_during_syncs_lose_nothing_from_either_machine(machines: List[Path]) -> None:
    done = threading.Event()

    def save(home: Path) -> None:
        for n in range(25):
            _capture(home, f"{home.name}-{n:02d}.")

    def keep_syncing(home: Path) -> None:
        while not done.is_set():
            sync.push(home, agent="a")

    pair = machines[:2]
    with ThreadPoolExecutor(4) as pool:
        syncing = [pool.submit(keep_syncing, home) for home in pair]
        saving = [pool.submit(save, home) for home in pair]
        try:
            for future in saving:
                future.result()
        finally:
            done.set()
        for future in syncing:
            future.result()
    for home in (*pair, *pair):
        assert sync.push(home, agent="a").ok
    for home in pair:
        assert [f"{m.name}-{n:02d}." for m in pair for n in range(25) if _log(home).count(f"{m.name}-{n:02d}.") != 1] == []


# --- machines that saved before syncing -----------------------------------------


def test_machines_that_each_saved_deliver_and_keep_receiving(machines: List[Path]) -> None:
    for home in machines:
        _capture(home, f"from {home.name}.")
    for home in machines:
        assert _session_start(home)["status"] == "pushed"
    (machines[0] / "org-memory/later.md").write_text("later\n", encoding="utf-8")
    for home in machines:
        assert _session_start(home)["ok"]
    for home in machines:
        assert all(_log(home).count(f"from {other.name}.") == 1 for other in machines)
        assert _log(home).count("\n## ") == 1
        assert (home / "org-memory/later.md").exists()
        assert git("status", "--porcelain", cwd=home) == ""


def test_a_home_an_older_version_left_stuck_recovers_at_the_next_session_start(machines: List[Path]) -> None:
    first, second, _ = machines
    _capture(first, "one.")
    assert sync.push(first, agent="a").ok
    # The state the old conflict abort left: committed, clean, diverged.
    _capture(second, "two.")
    git("commit", "-qam", "memory: stuck", cwd=second)
    git("fetch", "-q", cwd=second)
    assert _session_start(second)["status"] == "pushed"
    assert "one." in _log(second) and "two." in _log(second)
    assert sync.pull(first).ok and "two." in _log(first)


def test_session_start_delivers_commits_a_failed_push_left(machines: List[Path]) -> None:
    first, second, _ = machines
    _capture(first, "one.")
    git("commit", "-qam", "memory: undelivered", cwd=first)
    assert sync.pull(first).status == "ahead"
    assert _session_start(first)["status"] == "pushed"
    assert sync.pull(second).ok and "one." in _log(second)


def test_lines_both_rewrote_are_both_kept_and_named(machines: List[Path]) -> None:
    first, second, _ = machines
    facts = "projects/demo/memory/project_facts.md"
    for home, text in ((first, "- port 1\n"), (second, "- port 1\n")):
        (home / facts).write_text(text, encoding="utf-8")
        assert sync.push(home, agent="a").ok
    (first / facts).write_text("- port 2\n", encoding="utf-8")
    (second / facts).write_text("- port 3\n", encoding="utf-8")
    assert sync.push(first, agent="a").ok
    outcome = sync.push(second, agent="a")
    assert outcome.status == "pushed"
    assert (second / facts).read_text(encoding="utf-8") == "- port 2\n- port 3\n"
    assert any("coordinator" in line and facts in line for line in outcome.lines)


def test_a_push_another_machine_beats_is_updated_and_retried(machines: List[Path]) -> None:
    first, second, _ = machines
    _capture(first, "one.")
    _capture(second, "two.")
    raced = []

    def runner(args, *, cwd, timeout=None):
        if args[0] == "push" and not raced:
            raced.append(True)
            assert sync.push(first, agent="a").ok
        return run_git(args, cwd=cwd, timeout=timeout)

    outcome = sync.push(second, agent="a", runner=runner)
    assert outcome.status == "pushed" and not any("rejected" in line for line in outcome.lines)
    assert "one." in _log(second) and "two." in _log(second)


def test_a_save_made_during_the_fetch_rides_along(machines: List[Path]) -> None:
    first, second, _ = machines
    _capture(first, "one.")
    assert sync.push(first, agent="a").ok
    _capture(second, "two.")
    saved = []

    def runner(args, *, cwd, timeout=None):
        if args[0] == "fetch" and not saved:
            saved.append(True)
            _capture(second, "three.")
        return run_git(args, cwd=cwd, timeout=timeout)

    assert sync.push(second, agent="a", runner=runner).status == "pushed"
    assert sync.pull(first).ok
    assert all(text in _log(first) for text in ("one.", "two.", "three."))


def test_session_start_never_delivers_a_committed_file_outside_the_allowlist(machines: List[Path], capsys) -> None:
    first, second, _ = machines
    remote = first.parent / "remote.git"
    _capture(first, "one.")
    assert sync.push(first, agent="a").ok
    (second / "runtime.txt").write_text("private\n", encoding="utf-8")
    git("add", "-f", "runtime.txt", cwd=second)
    git("commit", "-qm", "by hand", cwd=second)
    # Added and removed again: the end state is clean, the history is not.
    git("rm", "-q", "runtime.txt", cwd=second)
    git("commit", "-qm", "and removed", cwd=second)
    pulled = _session_start(second)
    assert not pulled["ok"] and pulled["status"] == "outside_allowlist"
    assert any("runtime.txt" in line for line in pulled["lines"])
    assert "one." in _log(second)  # it still receives
    assert "by hand" not in git("--git-dir", str(remote), "log", "--format=%s", "main", cwd=first)
    code, out = _doctor(second, capsys)
    assert code == 1 and "runtime.txt" in out
    assert "Run: agent-memory push" not in out


@pytest.mark.parametrize(
    "config",
    [
        [("push.default", "matching")],
        [("remote.origin.push", "refs/heads/main"), ("remote.origin.push", "refs/heads/other")],
        [("push.followTags", "true")],
    ],
    ids=["matching", "push-refspecs", "tags"],
)
def test_session_start_delivers_only_the_history_it_checked(machines: List[Path], config) -> None:
    first, second, _ = machines
    remote = first.parent / "remote.git"
    git("push", "-q", "origin", "main:other", cwd=first)
    git("fetch", "-q", cwd=second)
    git("checkout", "-q", "other", cwd=second)
    (second / "runtime.txt").write_text("private\n", encoding="utf-8")
    git("add", "-f", "runtime.txt", cwd=second)
    git("commit", "-qm", "by hand", cwd=second)
    git("checkout", "-q", "main", cwd=second)
    _capture(second, "one.")
    git("commit", "-qam", "note", cwd=second)
    git("tag", "-a", "-m", "local", "mine", cwd=second)
    for key, value in config:
        git("config", "--add", key, value, cwd=second)
    before = git("--git-dir", str(remote), "rev-parse", "other", cwd=first)
    assert _session_start(second)["status"] == "pushed"
    assert git("--git-dir", str(remote), "rev-parse", "other", cwd=first) == before
    assert git("--git-dir", str(remote), "tag", cwd=first) == ""
    assert sync.pull(first).ok and "one." in _log(first)
    assert sync.git_state(second).ahead == 0


def test_session_start_keeps_commits_local_when_pushes_are_set_to_go_elsewhere(machines: List[Path]) -> None:
    home = machines[0]
    _capture(home, "one.")
    git("remote", "add", "elsewhere", str(home.parent / "nowhere.git"), cwd=home)
    git("config", "remote.pushDefault", "elsewhere", cwd=home)
    pulled = _session_start(home)
    assert pulled["status"] == "no_destination" and not pulled["ok"]
    assert sync.git_state(home).ahead == 1


def test_session_start_sets_the_upstream_of_a_home_that_never_pushed(machines: List[Path]) -> None:
    home = machines[0]
    git("branch", "--unset-upstream", cwd=home)
    _capture(home, "one.")
    assert _session_start(home)["status"] == "pushed"
    state = sync.git_state(home)
    assert state.has_upstream and state.ahead == 0


def test_removing_a_file_the_remote_already_has_is_delivered(machines: List[Path]) -> None:
    first, second, _ = machines
    (first / "runtime.txt").write_text("x\n", encoding="utf-8")
    git("add", "-f", "runtime.txt", cwd=first)
    git("commit", "-qm", "old mistake", cwd=first)
    git("push", "-q", cwd=first)
    assert sync.pull(second).ok
    git("rm", "-q", "runtime.txt", cwd=second)
    git("commit", "-qm", "cleanup", cwd=second)
    assert _session_start(second)["status"] == "pushed"


def test_a_clean_diverged_session_start_names_the_lines_both_rewrote(machines: List[Path]) -> None:
    first, second, _ = machines
    facts = "projects/demo/memory/project_facts.md"
    (first / facts).write_text("- port 1\n", encoding="utf-8")
    assert sync.push(first, agent="a").ok and sync.pull(second).ok
    (first / facts).write_text("- port 2\n", encoding="utf-8")
    assert sync.push(first, agent="a").ok
    (second / facts).write_text("- port 3\n", encoding="utf-8")
    git("commit", "-qam", "local", cwd=second)
    pulled = _session_start(second)
    assert pulled["status"] == "pushed"
    assert any("coordinator" in line and facts in line for line in pulled["lines"])


def test_a_capture_in_flight_never_publishes_its_staging_file(
    machines: List[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    home = machines[0]
    _capture(home, "one.")
    git("commit", "-qam", "undelivered", cwd=home)
    staged, resume = threading.Event(), threading.Event()
    replace = os.replace

    def paused(source, target):
        if str(target).endswith("decision_log.md"):
            staged.set()
            assert resume.wait(30)
        replace(source, target)

    monkeypatch.setattr(workflow.os, "replace", paused)
    saves = []

    def runner(args, *, cwd, timeout=None):
        if args[0] == "fetch" and not saves:
            saves.append(threading.Thread(target=_capture, args=(home, "two.")))
            saves[0].start()
            assert staged.wait(30)
            threading.Timer(0.5, resume.set).start()
        return run_git(args, cwd=cwd, timeout=timeout)

    assert sync.pull(home, agent="a", runner=runner).ok
    saves[0].join()
    assert sync.push(home, agent="a").ok
    assert ".tmp" not in git("log", "--format=", "--name-only", "origin/main", cwd=home)
    assert git("status", "--porcelain", cwd=home) == "" and "two." in _log(home)
    leftover = home / "projects/demo/memory/.decision_log.md.0a1b2c3d.tmp"
    leftover.write_text("a capture that was killed\n", encoding="utf-8")
    assert sync.push(home, agent="a").ok
    assert ".tmp" not in git("log", "--format=", "--name-only", "origin/main", cwd=home)


def test_a_late_save_that_cannot_be_committed_fails_the_sync(machines: List[Path]) -> None:
    first, second, _ = machines
    _capture(first, "one.")
    assert sync.push(first, agent="a").ok
    _capture(second, "two.")
    adds = []

    def runner(args, *, cwd, timeout=None):
        if args[0] == "fetch":
            (second / "org-memory/later.md").write_text("later\n", encoding="utf-8")
        if "add" in args:
            adds.append(True)
            if len(adds) == 2:
                return GitResult(128, "", "fatal: Unable to create index.lock")
        return run_git(args, cwd=cwd, timeout=timeout)

    outcome = sync.push(second, agent="a", runner=runner)
    assert not outcome.ok and outcome.status == "commit_failed"
    assert outcome.committed == (LOG,) and any("index.lock" in line for line in outcome.lines)
    assert "two." not in git("show", "origin/main:" + LOG, cwd=second)


# --- doctor on a stuck home ------------------------------------------------------


def _doctor(home: Path, capsys) -> tuple:
    capsys.readouterr()
    code = main(["doctor", "--home", str(home)])
    return code, capsys.readouterr().out


def test_doctor_reports_every_way_a_home_is_stuck(machines: List[Path], capsys) -> None:
    diverged, foreign, rebasing = machines
    event = "org-memory/events/20261224-000000-same.md"
    (foreign / "runtime.txt").write_text("staged\n", encoding="utf-8")
    git("add", "-f", "runtime.txt", cwd=foreign)
    seed = diverged.parent / "seed"
    (seed / event).write_text("seed\n", encoding="utf-8")
    assert sync.push(seed, agent="a").ok
    for home in (diverged, rebasing):
        (home / event).write_text(f"{home.name}\n", encoding="utf-8")
        assert sync.push(home, agent="a").status == "diverged"
    assert not run_git(["rebase", "origin/main"], cwd=rebasing).ok

    for home, name in ((diverged, "DIVERGED"), (foreign, "runtime.txt"), (rebasing, "unfinished")):
        code, out = _doctor(home, capsys)
        assert code == 1 and name in out and "No issues found." not in out
    assert "No issues found." in _doctor(seed, capsys)[1]
    assert any(row.name == "sync-operation" for row in doctor.run_doctor(rebasing)[1].results)
    assert os.path.exists(rebasing / ".git/rebase-merge")

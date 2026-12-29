from __future__ import annotations

import os
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

import pytest

from agent_memory import layout, sync
from agent_memory.git_runner import EXIT_TIMEOUT, GitResult, run_git

from conftest import PROMPT_ONLY_FAILURES, FetchBlockedByCredentialHelper

GOLDEN = Path(__file__).resolve().parent / "golden" / "canonical_memory_gitignore.txt"
CANONICAL = layout.gitignore_text()
MARKER = layout.MARKER_FILE
RUNTIME_FILE = "projects/demo/agents/test/status.yaml"


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "init.defaultBranch")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "main")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Memory Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "memory-test@example.invalid")
    monkeypatch.delenv(sync.ENV_AGENT, raising=False)
    monkeypatch.delenv("AGENT_NAME", raising=False)


# --- helpers ----------------------------------------------------------------


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({completed.returncode}): {completed.stdout}\n{completed.stderr}")
    return completed.stdout.strip()


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _create_remote(tmp_path: Path) -> Tuple[Path, Path]:
    """A bare remote seeded with one memory commit on ``main``, plus the seed clone."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    _git("init", "--bare", "--quiet", str(remote), cwd=tmp_path)
    _git("init", "--quiet", str(seed), cwd=tmp_path)
    _write(seed / ".gitignore", CANONICAL)
    _write(seed / MARKER, "memory sync enabled\n")
    _write(seed / "org-memory" / "recent.md", "seed\n")
    _git("add", ".gitignore", MARKER, "org-memory/recent.md", cwd=seed)
    _git("commit", "--quiet", "-m", "seed memory", cwd=seed)
    _git("remote", "add", "origin", str(remote), cwd=seed)
    _git("push", "--quiet", "-u", "origin", "main", cwd=seed)
    _git("--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/main", cwd=tmp_path)
    return remote, seed


def _commit_and_push(repo: Path, relative_path: str, content: str) -> None:
    _write(repo / relative_path, content)
    _git("add", relative_path, cwd=repo)
    _git("commit", "--quiet", "-m", f"update {relative_path}", cwd=repo)
    _git("push", "--quiet", cwd=repo)


def _head_paths(repo: Path) -> List[str]:
    return sorted(line for line in _git("show", "--format=", "--name-only", "HEAD", cwd=repo).splitlines() if line)


def _staged(repo: Path) -> List[str]:
    return sorted(line for line in _git("diff", "--cached", "--name-only", cwd=repo).splitlines() if line)


def _commit_count(repo: Path) -> int:
    completed = subprocess.run(
        ["git", "rev-list", "--count", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=False
    )
    return int(completed.stdout.strip()) if completed.returncode == 0 else 0


def _remote_has(remote: Path, path: str) -> bool:
    completed = subprocess.run(
        ["git", "--git-dir", str(remote), "cat-file", "-e", f"main:{path}"], capture_output=True, check=False
    )
    return completed.returncode == 0


def _local_home(tmp_path: Path, name: str = "home") -> Path:
    home = tmp_path / name
    assert sync.init(home).ok
    return home


class RecordingRunner:
    """Answers scripted git calls without a repository and records every call with its timeout."""

    def __init__(self, answers: Optional[Dict[Tuple[str, ...], str]] = None) -> None:
        self.calls: List[Tuple[Tuple[str, ...], Optional[float]]] = []
        self.answers = answers or {}

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: Optional[float] = None) -> GitResult:
        call = tuple(args)
        self.calls.append((call, timeout))
        for prefix, stdout in self.answers.items():
            if call[: len(prefix)] == prefix:
                return GitResult(0, stdout)
        return GitResult(0, "")

    def timed(self, *prefix: str) -> List[Optional[float]]:
        return [timeout for call, timeout in self.calls if call[: len(prefix)] == prefix]


class FetchTimesOut:
    """The real runner, except that every fetch reports a timeout."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, ...]] = []

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: Optional[float] = None) -> GitResult:
        self.calls.append(tuple(args))
        if args and args[0] == "fetch":
            return GitResult(EXIT_TIMEOUT, "", "git fetch --quiet: timed out after 30s")
        return run_git(args, cwd=cwd, timeout=timeout)


# --- the network verbs carry the timeout -----------------------------------


def test_fetch_pull_push_and_clone_receive_network_timeouts(tmp_path: Path) -> None:
    root = tmp_path / "home"
    (root / ".git").mkdir(parents=True)
    _write(root / MARKER, "memory sync enabled\n")
    common = {
        ("rev-parse", "--is-inside-work-tree"): "true",
        ("rev-parse", "--show-toplevel"): str(root),
        ("rev-parse", "--git-path", sync.LOCK_FILE): f".git/{sync.LOCK_FILE}",
        ("remote",): "origin",
        ("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"): "origin/main",
    }
    puller = RecordingRunner({**common, ("rev-list", "--left-right", "--count", "HEAD...origin/main"): "0 1"})
    pulled = sync.pull(root, runner=puller)
    pusher = RecordingRunner({**common, ("rev-list", "--left-right", "--count", "HEAD...origin/main"): "1 0"})
    pushed = sync.push(root, runner=pusher)
    cloner = RecordingRunner()
    sync.clone(tmp_path / "clone", "example.invalid/repo.git", runner=cloner)

    assert pulled.status == "synced"
    assert pushed.status == "pushed"
    assert puller.timed("fetch", "--quiet") == [sync.NETWORK_TIMEOUT_SECONDS]
    assert puller.timed("pull", "--ff-only") == [sync.NETWORK_TIMEOUT_SECONDS]
    assert pusher.timed("push") == [sync.NETWORK_TIMEOUT_SECONDS]
    assert cloner.timed("clone") == [sync.NETWORK_TIMEOUT_SECONDS]
    local_verbs = [call for call, timeout in puller.calls + pusher.calls if timeout is not None]
    assert all(call[0] in {"fetch", "pull", "push"} for call in local_verbs)


def test_fetch_timeout_on_pull_changes_nothing_and_is_its_own_status(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/new.md", "remote update\n")
    runner = FetchTimesOut()

    outcome = sync.pull(home, runner=runner)

    assert outcome.status == "fetch_timed_out"
    assert not outcome.ok
    assert "timed out" in outcome.lines[0]
    assert not (home / "org-memory" / "new.md").exists()
    assert not any(call[0] == "pull" for call in runner.calls)


def test_fetch_timeout_on_push_keeps_the_commit_local_and_skips_the_push(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "local.md", "local update\n")
    runner = FetchTimesOut()

    outcome = sync.push(home, runner=runner)

    assert outcome.status == "fetch_timed_out"
    assert not outcome.ok
    assert outcome.committed == ("org-memory/local.md",)
    assert "remains local" in outcome.lines[-1]
    assert _head_paths(home) == ["org-memory/local.md"]
    assert not any(call[0] == "push" for call in runner.calls)
    assert not _remote_has(remote, "org-memory/local.md")


def test_a_sandboxed_credential_helper_is_named_as_its_own_failure(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "local.md", "local update\n")

    outcome = sync.push(home, runner=FetchBlockedByCredentialHelper())

    assert outcome.status == "credential_helper_blocked"
    assert not outcome.ok
    assert outcome.committed == ("org-memory/local.md",)
    said = outcome.lines[-1]
    assert "credential helper" in said and "sandbox off" in said
    assert "The commit remains local." in said
    assert "was rejected" not in said and "the fetch failed" not in said
    assert _head_paths(home) == ["org-memory/local.md"]
    assert not _remote_has(remote, "org-memory/local.md")


@pytest.mark.parametrize("platform", sorted(PROMPT_ONLY_FAILURES))
def test_a_prompt_failure_without_helper_evidence_is_not_a_blocked_helper(platform: str) -> None:
    """Both halves are required, and the second one has to come from the helper."""
    assert not sync.credential_helper_blocked(PROMPT_ONLY_FAILURES[platform])


def test_helper_evidence_alongside_the_prompt_failure_is_the_signature() -> None:
    assert sync.credential_helper_blocked(FetchBlockedByCredentialHelper.OUTPUT)


@pytest.mark.parametrize("platform", sorted(PROMPT_ONLY_FAILURES))
def test_a_prompt_failure_keeps_the_generic_diagnostic_through_delivery(
    tmp_path: Path, platform: str
) -> None:
    """The whole path, not just the predicate: no helper evidence, no sandbox claim."""
    output = PROMPT_ONLY_FAILURES[platform]

    class FetchFailsWithoutAHelper:
        def __call__(self, args: Sequence[str], *, cwd: Path, timeout: Optional[float] = None) -> GitResult:
            if args and args[0] == "fetch":
                return GitResult(128, "", output)
            return run_git(args, cwd=cwd, timeout=timeout)

    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "local.md", "local update\n")

    outcome = sync.push(home, runner=FetchFailsWithoutAHelper())

    assert outcome.status == "fetch_failed"
    assert not outcome.ok
    said = outcome.lines[-1]
    assert output in said and "The commit remains local." in said
    assert "sandbox" not in said and "credential helper" not in said


# --- the selected root must be the worktree root ---------------------------


@pytest.mark.parametrize("verb", ["init", "push", "pull"])
def test_home_nested_inside_another_repository_is_refused_before_anything_is_written(
    tmp_path: Path, verb: str
) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    _git("init", "--quiet", cwd=outer)
    home = outer / "home"
    home.mkdir()
    _write(home / MARKER, "memory sync enabled\n")
    _write(home / "org-memory" / "recent.md", "nested\n")

    with pytest.raises(sync.SyncError, match="root mismatch"):
        getattr(sync, verb)(home)

    assert not (home / ".gitignore").exists()
    assert not (home / ".git").exists()
    assert _commit_count(outer) == 0
    assert _staged(outer) == []


def test_marker_without_a_repository_is_an_error(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / MARKER, "memory sync enabled\n")
    with pytest.raises(sync.SyncError, match="not a git repository"):
        sync.push(home)
    with pytest.raises(sync.SyncError, match="not a git repository"):
        sync.pull(home)


# --- the managed ignore block ----------------------------------------------


def test_init_writes_the_golden_gitignore_on_a_fresh_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    outcome = sync.init(home)
    assert outcome.ok and outcome.status == "local_only"
    assert outcome.receipt is not None and outcome.receipt.action == "created"
    assert (home / ".gitignore").read_bytes() == GOLDEN.read_bytes()
    assert (home / MARKER).is_file()
    assert _head_paths(home) == [".gitignore", MARKER]


def test_reinit_keeps_custom_gitignore_lines_and_returns_a_receipt(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    custom = "# unrelated existing rules\nprivate-notes/\n"
    _write(home / ".gitignore", custom)

    outcome = sync.init(home)

    assert outcome.ok
    receipt = outcome.receipt
    assert receipt is not None and receipt.action == "updated"
    assert receipt.before == custom
    assert receipt.after == CANONICAL + custom
    assert (home / ".gitignore").read_text(encoding="utf-8") == CANONICAL + custom
    assert ".gitignore before:" in outcome.lines and ".gitignore after:" in outcome.lines
    assert "    private-notes/" in outcome.lines
    assert _head_paths(home) == [".gitignore"]


@pytest.mark.parametrize(
    "existing",
    [CANONICAL, CANONICAL + "private-notes/\n", "# mine first\nprivate-notes/\n" + CANONICAL + "tail/\n"],
    ids=["exact", "custom-tail", "custom-head-and-tail"],
)
def test_init_leaves_a_gitignore_that_already_carries_the_block_untouched(tmp_path: Path, existing: str) -> None:
    home = _local_home(tmp_path)
    _write(home / ".gitignore", existing)
    before_count = _commit_count(home)

    outcome = sync.init(home)

    assert outcome.ok
    assert outcome.receipt is not None and outcome.receipt.action == "unchanged"
    assert (home / ".gitignore").read_text(encoding="utf-8") == existing
    assert _commit_count(home) == before_count + (1 if existing != CANONICAL else 0)


def test_init_upgrades_an_older_block_without_duplicating_its_lines(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    older = "\n".join(line for line in CANONICAL.splitlines() if "keys" not in line) + "\n"
    _write(home / ".gitignore", older + "private-notes/\n")

    outcome = sync.init(home)

    assert outcome.receipt is not None and outcome.receipt.action == "updated"
    assert (home / ".gitignore").read_text(encoding="utf-8") == CANONICAL + "private-notes/\n"


#: The block 0.1.0 wrote: the root entries unanchored, so git re-admitted a file of either
#: name at any depth and an excluded tree's own ignore file read as an untracked change.
OLD_BLOCK = CANONICAL.replace(f"!/{layout.GITIGNORE_FILE}\n", f"!{layout.GITIGNORE_FILE}\n").replace(
    f"!/{MARKER}\n", f"!{MARKER}\n"
)
SUPERSEDED = layout.SUPERSEDED_GITIGNORE_LINES
NESTED_IGNORE = "projects/demo/evidence/tree/.gitignore"


def test_the_old_block_differs_from_canonical_by_the_superseded_pair() -> None:
    assert OLD_BLOCK != CANONICAL
    assert [line for line in OLD_BLOCK.splitlines() if line not in CANONICAL.splitlines()] == list(SUPERSEDED)


def test_init_retires_the_unanchored_root_entries_of_the_old_block(tmp_path: Path) -> None:
    # A home carrying the 0.1.0 block ends with the anchored lines and no unanchored survivor,
    # and the nested ignore file that read as an untracked change is ignored again.
    home = _local_home(tmp_path)
    _write(home / ".gitignore", OLD_BLOCK)
    _write(home / NESTED_IGNORE, "build/\n")
    assert f"?? {NESTED_IGNORE}" in _git("status", "--porcelain", "--untracked-files=all", cwd=home)

    outcome = sync.init(home)

    receipt = outcome.receipt
    assert outcome.ok and receipt is not None and receipt.action == "updated"
    assert receipt.retired == SUPERSEDED
    after = (home / ".gitignore").read_text(encoding="utf-8")
    assert after == CANONICAL
    assert not any(line in SUPERSEDED for line in after.splitlines())
    assert f".gitignore: 2 superseded line(s) retired: {', '.join(SUPERSEDED)}" in outcome.lines
    assert _git("status", "--porcelain", "--untracked-files=all", cwd=home) == ""


def test_init_keeps_a_genuine_custom_negation_rule_while_retiring_the_old_pair(tmp_path: Path) -> None:
    # Retirement is by exact line, so a user's own negation rule survives the migration.
    home = _local_home(tmp_path)
    custom = "# mine\n!notes/**\n"
    _write(home / ".gitignore", OLD_BLOCK + custom)

    outcome = sync.init(home)

    assert outcome.receipt is not None and outcome.receipt.retired == SUPERSEDED
    assert (home / ".gitignore").read_text(encoding="utf-8") == CANONICAL + custom


def test_init_retires_a_stale_pair_left_after_a_current_block(tmp_path: Path) -> None:
    # The shape a block-only fix would have left behind: the current block with the old pair
    # surviving after it as "custom rules", still re-admitting nested files last-match-wins.
    home = _local_home(tmp_path)
    _write(home / ".gitignore", CANONICAL + "\n".join(SUPERSEDED) + "\n")

    outcome = sync.init(home)

    assert outcome.receipt is not None and outcome.receipt.action == "updated"
    assert outcome.receipt.retired == SUPERSEDED
    assert (home / ".gitignore").read_text(encoding="utf-8") == CANONICAL


def test_init_keeps_the_bytes_of_an_existing_marker(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    _write(home / MARKER, "legacy marker text\n")
    assert sync.init(home).ok
    assert (home / MARKER).read_text(encoding="utf-8") == "legacy marker text\n"


# --- the publication boundary ----------------------------------------------


def test_prestaged_runtime_file_is_preserved_and_never_committed(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    _write(home / RUNTIME_FILE, "status: busy\n")
    _git("add", "-f", RUNTIME_FILE, cwd=home)
    _write(home / "org-memory" / "recent.md", "# recent\n")

    outcome = sync.push(home)

    assert outcome.ok and outcome.status == "local_only"
    assert outcome.committed == ("org-memory/recent.md",)
    assert outcome.preserved == (RUNTIME_FILE,)
    assert any("left staged and uncommitted" in line and RUNTIME_FILE in line for line in outcome.lines)
    assert _head_paths(home) == ["org-memory/recent.md"]
    assert _staged(home) == [RUNTIME_FILE]
    assert RUNTIME_FILE not in _git("ls-tree", "-r", "--name-only", "HEAD", cwd=home).splitlines()
    assert (home / RUNTIME_FILE).read_text(encoding="utf-8") == "status: busy\n"


def test_prestaged_runtime_file_survives_init_on_an_unborn_branch(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _git("init", "--quiet", cwd=home)
    _write(home / RUNTIME_FILE, "status: busy\n")
    _git("add", "-f", RUNTIME_FILE, cwd=home)
    _write(home / "org-memory" / "recent.md", "# recent\n")

    outcome = sync.init(home)

    assert outcome.ok
    assert set(outcome.committed) == {".gitignore", MARKER, "org-memory/recent.md"}
    assert outcome.preserved == (RUNTIME_FILE,)
    assert _head_paths(home) == [".gitignore", MARKER, "org-memory/recent.md"]
    assert _staged(home) == [RUNTIME_FILE]


def test_staged_change_to_a_tracked_foreign_file_is_preserved(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    _write(home / RUNTIME_FILE, "status: idle\n")
    _git("add", "-f", RUNTIME_FILE, cwd=home)
    _git("commit", "--quiet", "-m", "hand-tracked runtime file", cwd=home)
    _write(home / RUNTIME_FILE, "status: busy\n")
    _git("add", RUNTIME_FILE, cwd=home)
    _write(home / "org-memory" / "recent.md", "# recent\n")

    outcome = sync.push(home)

    assert outcome.ok
    assert _head_paths(home) == ["org-memory/recent.md"]
    assert _staged(home) == [RUNTIME_FILE]
    assert _git("show", f"HEAD:{RUNTIME_FILE}", cwd=home) == "status: idle"


ALLOWED = (
    "org-memory/recent.md",
    "org-memory/debriefs/demo/2026/09/20260905-alice-1f3a9c2b.md",
    "projects/demo/memory/project_facts.md",
    "projects/demo/memory/archive/20260101T000000Z_open_threads.md",
    "projects/demo/memory/keys.md",
)
NEVER = (
    "keys/k.json",
    "keys/.trust_domain",
    "projects/demo/memory/keys/k.json",
    "projects/demo/memory/.cache/index.json",
    "projects/demo/agents/claude/inbox/msg.yaml",
    "projects/demo/status.yaml",
    "README.md",
    "state/watch/cursor",
)


def test_every_committed_path_is_inside_the_allowlist(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    for path in ALLOWED + NEVER:
        _write(home / path, f"{path}\n")

    outcome = sync.push(home)

    assert outcome.ok
    assert set(outcome.committed) == set(ALLOWED)
    assert _head_paths(home) == sorted(ALLOWED)
    assert sorted(_git("ls-files", cwd=home).splitlines()) == sorted([".gitignore", MARKER, *ALLOWED])
    assert all(layout.is_allowed_memory_path(path) for path in _head_paths(home))
    for path in NEVER:
        assert (home / path).is_file(), path


def test_a_widened_ignore_file_cannot_publish_an_unsynced_subdirectory(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    with (home / ".gitignore").open("a", encoding="utf-8") as handle:
        handle.write("!projects/*/memory/.cache/\n")
    _write(home / "projects" / "demo" / "memory" / ".cache" / "index.json", "{}\n")
    _write(home / "projects" / "demo" / "memory" / "project_facts.md", "# facts\n")
    before = _commit_count(home)

    outcome = sync.push(home)

    assert outcome.status == "outside_allowlist"
    assert not outcome.ok
    assert "projects/demo/memory/.cache/index.json" in outcome.lines[0]
    assert _commit_count(home) == before
    assert _staged(home) == []
    assert (home / "projects" / "demo" / "memory" / "project_facts.md").is_file()


WIDEN_KEYS = "!keys/\n!**/keys/\n!**/keys/**\n"
NESTED_KEYS = (
    "projects/demo/memory/keys/k.json",
    "org-memory/keys/k.json",
    "projects/demo/memory/archive/keys/k.json",
    "org-memory/debriefs/keys/k.json",
)


@pytest.mark.parametrize("verb", ["push", "init"])
@pytest.mark.parametrize("denied", NESTED_KEYS)
def test_a_widened_ignore_file_cannot_publish_a_never_synced_directory(tmp_path: Path, verb: str, denied: str) -> None:
    home = _local_home(tmp_path)
    with (home / ".gitignore").open("a", encoding="utf-8") as handle:
        handle.write(WIDEN_KEYS)
    _write(home / denied, "synthetic-key-fixture\n")
    _write(home / "keys" / "root.json", "synthetic-key-fixture\n")
    _write(home / "projects" / "demo" / "memory" / "keys.md", "# about keys\n")
    _write(home / "org-memory" / "recent.md", "# recent\n")
    head = _git("rev-parse", "HEAD", cwd=home)

    outcome = getattr(sync, verb)(home)

    assert outcome.status == "outside_allowlist" and not outcome.ok
    assert denied in outcome.lines[-1] and "keys/" in outcome.lines[-1]
    assert "root.json" not in outcome.lines[-1]
    assert _git("rev-parse", "HEAD", cwd=home) == head
    assert _staged(home) == []
    for path in (denied, "keys/root.json", "projects/demo/memory/keys.md", "org-memory/recent.md"):
        assert (home / path).is_file(), path
    assert "keys" not in _git("ls-files", cwd=home)


def test_a_never_synced_path_is_refused_before_anything_reaches_the_remote(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    with (home / ".gitignore").open("a", encoding="utf-8") as handle:
        handle.write(WIDEN_KEYS)
    _write(home / "projects" / "demo" / "memory" / "keys" / "k.json", "synthetic-key-fixture\n")
    _write(home / "org-memory" / "local.md", "local update\n")
    head = _git("rev-parse", "HEAD", cwd=home)

    outcome = sync.push(home)

    assert outcome.status == "outside_allowlist" and not outcome.ok
    assert _git("rev-parse", "HEAD", cwd=home) == head
    assert not _remote_has(remote, "projects/demo/memory/keys/k.json")
    assert not _remote_has(remote, "org-memory/local.md")
    assert _git("--git-dir", str(remote), "rev-parse", "main", cwd=tmp_path) == head


def test_an_already_staged_never_synced_path_is_refused_not_committed(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    denied = "projects/demo/memory/keys/k.json"
    _write(home / denied, "synthetic-key-fixture\n")
    _git("add", "-f", denied, cwd=home)
    _write(home / "org-memory" / "recent.md", "# recent\n")
    head = _git("rev-parse", "HEAD", cwd=home)

    outcome = sync.push(home)

    assert outcome.status == "outside_allowlist" and not outcome.ok
    assert _git("rev-parse", "HEAD", cwd=home) == head
    assert _staged(home) == [denied]
    assert "org-memory/recent.md" not in _git("ls-files", cwd=home).splitlines()


def test_keys_named_files_stay_allowed_while_keys_directories_never_are(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    _write(home / "projects" / "demo" / "memory" / "keys.md", "# about keys\n")
    _write(home / "org-memory" / "keys-rotation.md", "# rotation\n")
    outcome = sync.push(home)
    assert outcome.ok
    assert set(outcome.committed) == {"projects/demo/memory/keys.md", "org-memory/keys-rotation.md"}


# --- selected names are literal, never patterns ---------------------------


LITERAL_NAMES = ("*.md", "x?.md", "[x].md", ":x.md", "x*y.md", "a-b_c.md")


@pytest.mark.parametrize("name", LITERAL_NAMES)
def test_a_selected_name_with_pattern_characters_is_committed_as_itself(tmp_path: Path, name: str) -> None:
    home = _local_home(tmp_path)
    memory = "projects/demo/memory"
    foreign = f"{memory}/.cache/x.md"
    _write(home / foreign, "old-fixture\n")
    _git("add", "-f", foreign, cwd=home)
    _git("commit", "--quiet", "-m", "hand-tracked denied file, left clean", cwd=home)
    _write(home / memory / name, "memory-fixture\n")
    _write(home / memory / "x.md", "sibling\n")
    if name == "*.md":
        # The pattern hazard is real: read non-literally, the name reaches the hand-tracked denied file.
        assert foreign in _git("ls-files", "--", f"{memory}/{name}", cwd=home).splitlines()
    assert sync.select_paths(home) == (sorted([f"{memory}/{name}", f"{memory}/x.md"]), [])

    outcome = sync.push(home)

    assert outcome.ok
    assert set(outcome.committed) == {f"{memory}/{name}", f"{memory}/x.md"}
    assert _head_paths(home) == sorted([f"{memory}/{name}", f"{memory}/x.md"])
    assert _git("show", f"HEAD:{memory}/{name}", cwd=home) == "memory-fixture"
    assert _git("show", f"HEAD:{foreign}", cwd=home) == "old-fixture"
    assert _git("status", "--porcelain", cwd=home) == ""


def test_a_project_name_with_pattern_characters_never_matches_a_foreign_path(tmp_path: Path) -> None:
    # The kernel's project-name grammar accepts "a*"; as a git pathspec it would also match
    # projects/a/agents/memory/x.md. Every selected name must reach git literally.
    home = _local_home(tmp_path)
    foreign = "projects/a/agents/memory/x.md"
    _write(home / foreign, "old-fixture\n")
    _git("add", "-f", foreign, cwd=home)
    _git("commit", "--quiet", "-m", "seed unrelated file", cwd=home)
    _write(home / foreign, "staged-fixture\n")
    _git("add", foreign, cwd=home)
    _write(home / foreign, "unstaged-fixture\n")
    memory = "projects/a*/memory/x.md"
    _write(home / memory, "memory-fixture\n")
    assert foreign in _git("ls-files", "--", memory, cwd=home).splitlines()  # the pattern hazard is real
    assert sync.select_paths(home) == ([memory], [])
    assert sync.staged_paths(home) == [foreign]
    head = _git("rev-parse", "HEAD", cwd=home)

    outcome = sync.push(home)

    assert outcome.ok and outcome.committed == (memory,)
    assert outcome.preserved == (foreign,)
    assert _git("rev-parse", "HEAD", cwd=home) != head
    assert _head_paths(home) == [memory]
    assert _git("show", f"HEAD:{foreign}", cwd=home) == "old-fixture"
    assert _git("show", f":{foreign}", cwd=home) == "staged-fixture"
    assert (home / foreign).read_text(encoding="utf-8") == "unstaged-fixture\n"
    assert sync.staged_paths(home) == [foreign]
    assert _git("show", f"HEAD:{memory}", cwd=home) == "memory-fixture"


def test_push_is_silent_when_not_configured(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    assert sync.push(home) == sync.Outcome("not_configured", True)
    assert sync.pull(home) == sync.Outcome("not_configured", True)


# --- the commit identity ---------------------------------------------------


def test_commit_identity_carries_the_agent_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _local_home(tmp_path)

    def publish(content: str, **kwargs: object) -> str:
        _write(home / "org-memory" / "recent.md", content)
        assert sync.push(home, **kwargs).ok  # type: ignore[arg-type]
        return _git("log", "-1", "--format=%s", cwd=home)

    assert publish("explicit\n", agent="claude").startswith("memory: claude@")
    assert publish("env\n", env={sync.ENV_AGENT: "codex"}).startswith("memory: codex@")
    assert publish("fallback\n", env={"AGENT_NAME": "iris", "USER": "osuser"}).startswith("memory: iris@")
    assert publish("user\n", env={"USER": "osuser"}).startswith("memory: osuser@")
    assert publish("none\n", env={}).startswith(f"memory: {sync.UNKNOWN_AGENT}@")
    monkeypatch.setenv(sync.ENV_AGENT, "gemini")
    assert publish("process env\n").startswith("memory: gemini@")
    assert publish("count\n", agent="claude").endswith("(1 files)")


# --- push against a remote -------------------------------------------------


def test_push_commits_dirty_memory_and_delivers_it(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "local.md", "local update\n")

    outcome = sync.push(home)

    assert outcome.status == "pushed" and outcome.ok
    assert outcome.committed == ("org-memory/local.md",)
    assert "delivered" in outcome.lines[-1]
    assert _git("status", "--porcelain", cwd=home) == ""
    assert _git("--git-dir", str(remote), "show", "main:org-memory/local.md", cwd=tmp_path) == "local update"


def test_push_without_a_remote_is_reported_as_local_only(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    _write(home / "org-memory" / "local.md", "local update\n")
    outcome = sync.push(home)
    assert outcome.status == "local_only" and outcome.ok
    assert "remains local" in outcome.lines[-1]


def test_push_with_nothing_new_is_up_to_date(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    outcome = sync.push(home)
    assert outcome.status == "up_to_date" and outcome.ok
    assert outcome.committed == ()


def test_push_resolves_a_repository_behind_its_upstream(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/remote.md", "remote update\n")
    _write(home / "org-memory" / "local.md", "local update\n")
    before = _commit_count(home)

    outcome = sync.push(home)

    assert outcome.status == "pushed" and outcome.ok
    assert _commit_count(home) == before + 2
    assert _remote_has(remote, "org-memory/local.md")
    assert (home / "org-memory" / "local.md").read_text(encoding="utf-8") == "local update\n"


def test_push_rebases_existing_and_new_commits(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "local.md", "local update\n")
    _git("add", "org-memory/local.md", cwd=home)
    _git("commit", "--quiet", "-m", "local update", cwd=home)
    _commit_and_push(seed, "org-memory/remote.md", "remote update\n")
    _write(home / "org-memory" / "uncommitted.md", "# uncommitted\n")
    before = _commit_count(home)

    outcome = sync.push(home)

    assert outcome.status == "pushed" and outcome.ok
    assert _commit_count(home) == before + 2
    assert _remote_has(remote, "org-memory/uncommitted.md")
    assert (home / "org-memory" / "uncommitted.md").is_file()


def test_rejected_push_leaves_the_local_commit_in_place_and_says_so(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'memory remote refuses pushes' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    _write(home / "org-memory" / "local.md", "local update\n")

    outcome = sync.push(home)

    assert outcome.status == "push_failed" and not outcome.ok
    assert outcome.committed == ("org-memory/local.md",)
    assert "remains local" in outcome.lines[-1]
    assert _head_paths(home) == ["org-memory/local.md"]
    assert not _remote_has(remote, "org-memory/local.md")


# --- pull ------------------------------------------------------------------


def test_pull_fast_forwards_a_clean_repository_behind_its_upstream(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/new.md", "remote update\n")

    outcome = sync.pull(home)

    assert outcome.status == "synced" and outcome.ok
    assert outcome.lines == ("memory pull: synced 1 commit(s).",)
    assert (home / "org-memory" / "new.md").read_text(encoding="utf-8") == "remote update\n"


def test_pull_refuses_a_dirty_tree(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/new.md", "remote update\n")
    _write(home / "org-memory" / "recent.md", "edited locally\n")

    outcome = sync.pull(home)

    assert outcome.status == "dirty" and not outcome.ok
    assert not (home / "org-memory" / "new.md").exists()
    assert (home / "org-memory" / "recent.md").read_text(encoding="utf-8") == "edited locally\n"


def test_pull_rebases_a_diverged_repository_and_reports_ahead(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "local.md", "local\n")
    _git("add", "org-memory/local.md", cwd=home)
    _git("commit", "--quiet", "-m", "local", cwd=home)
    _commit_and_push(seed, "org-memory/remote.md", "remote\n")

    outcome = sync.pull(home)

    assert outcome.status == "ahead" and outcome.ok
    assert outcome.lines == (
        "memory pull: rebased local commits onto upstream.",
        "memory pull: 1 unpushed commit(s); use push to deliver.",
    )
    assert (home / "org-memory" / "remote.md").exists()


def test_pull_with_unpushed_commits_is_not_an_error(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "local.md", "local\n")
    _git("add", "org-memory/local.md", cwd=home)
    _git("commit", "--quiet", "-m", "local", cwd=home)

    outcome = sync.pull(home)

    assert outcome.status == "ahead" and outcome.ok
    # Nothing came down, so no "already synced" ahead of the unpushed count.
    assert outcome.lines == ("memory pull: 1 unpushed commit(s); use push to deliver.",)


def test_pull_when_already_synced(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    outcome = sync.pull(home)
    assert outcome.status == "up_to_date" and outcome.ok


def test_pull_without_a_remote_or_upstream_is_a_skip(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    assert sync.pull(home).status == "local_only"
    _git("remote", "add", "origin", str(tmp_path / "nowhere.git"), cwd=home)
    _git("init", "--bare", "--quiet", str(tmp_path / "nowhere.git"), cwd=tmp_path)
    outcome = sync.pull(home)
    assert outcome.status == "no_upstream" and outcome.ok


# --- clone -----------------------------------------------------------------


def test_clone_refuses_a_non_empty_home_without_force(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / "local-only.txt", "keep me\n")
    with pytest.raises(sync.SyncError, match="non-empty home"):
        sync.clone(home, str(tmp_path / "missing.git"))
    assert (home / "local-only.txt").is_file()


def test_force_clone_preserves_the_existing_home_as_a_backup(tmp_path: Path) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    _write(home / "local-only.txt", "keep me\n")

    outcome = sync.clone(home, str(remote), force=True)

    backups = list(tmp_path.glob("home.backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "local-only.txt").read_text(encoding="utf-8") == "keep me\n"
    assert (home / "org-memory" / "recent.md").read_text(encoding="utf-8") == "seed\n"
    assert outcome.status == "cloned"
    assert any("Moved the existing home aside" in line for line in outcome.lines)


def _memory_on(tmp_path: Path, branch: str, default: str) -> Path:
    """A bare remote whose memory is on ``branch`` while its HEAD names ``default``."""
    remote, _ = _create_remote(tmp_path)
    if branch != "main":
        _git("--git-dir", str(remote), "branch", "-m", "main", branch, cwd=tmp_path)
    _git("--git-dir", str(remote), "symbolic-ref", "HEAD", f"refs/heads/{default}", cwd=tmp_path)
    return remote


@pytest.mark.parametrize("protocol", ["0", "2"])
@pytest.mark.parametrize("force", [False, True])
def test_clone_checks_out_main_when_the_default_branch_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool, protocol: str
) -> None:
    remote = _memory_on(tmp_path, "main", "trunk")
    # Protocol 0 does not say which branch is missing, so git falls back to its own default.
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "master")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "protocol.version")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", protocol)
    home = tmp_path / "home"
    if force:
        _write(home / "old.txt", "keep\n")

    outcome = sync.clone(home, str(remote), force=force)

    assert outcome.ok and outcome.status == "cloned"
    assert "checked out main" in outcome.lines[-1]
    assert sync.is_configured(home)
    assert (home / "org-memory" / "recent.md").read_text(encoding="utf-8") == "seed\n"
    _write(home / "org-memory" / "new.md", "from the clone\n")
    assert sync.push(home).status == "pushed"
    assert _remote_has(remote, "org-memory/new.md")


@pytest.mark.parametrize("marker", [True, False])
def test_clone_leaves_a_default_branch_with_files_alone(tmp_path: Path, marker: bool) -> None:
    remote, seed = _create_remote(tmp_path)
    _git("checkout", "--quiet", "-b", "notes", cwd=seed)
    if not marker:
        _git("rm", "--quiet", MARKER, cwd=seed)
    _write(seed / "org-memory" / "new.md", "newer\n")
    _git("add", "org-memory/new.md", cwd=seed)
    _git("commit", "--quiet", "-m", "notes", cwd=seed)
    _git("push", "--quiet", "origin", "notes", cwd=seed)
    _git("--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/notes", cwd=tmp_path)
    home = tmp_path / "home"

    assert sync.clone(home, str(remote)).lines == (f"Cloned the memory repository into {home}.",)

    assert _git("branch", "--show-current", cwd=home) == "notes"
    assert (home / "org-memory" / "new.md").is_file()


def test_clone_repair_touches_only_the_clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither another repository's exported variables nor a remote from the user's configuration misleads it."""
    remote, other = _create_remote(tmp_path)
    _git("--git-dir", str(remote), "symbolic-ref", "HEAD", "refs/heads/trunk", cwd=tmp_path)
    _write(other / "org-memory" / "unpushed.md", "unpushed\n")
    _git("add", "org-memory/unpushed.md", cwd=other)
    _git("commit", "--quiet", "-m", "unpushed", cwd=other)
    _write(other / "org-memory" / "staged.md", "staged\n")
    _git("add", "org-memory/staged.md", cwd=other)
    before = _git("rev-parse", "main", cwd=other)
    index = (other / ".git" / "index").read_bytes()
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "remote.backup.url")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "example.invalid/backup.git")
    home = tmp_path / "home"

    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", str(other / ".git"))
        patch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
        assert sync.clone(home, str(remote)).ok

    assert sync.is_configured(home)
    assert _git("rev-parse", "--abbrev-ref", "main@{u}", cwd=home) == "origin/main"
    assert _git("status", "--porcelain", cwd=home) == ""
    assert _git("rev-parse", "main", cwd=other) == before
    assert (other / ".git" / "index").read_bytes() == index


@pytest.mark.parametrize("before", ["absent", "empty", "linked", "forced"])
def test_clone_that_checks_nothing_out_fails_and_leaves_the_home_as_it_was(tmp_path: Path, before: str) -> None:
    remote = _memory_on(tmp_path, "notes", "trunk")
    home = tmp_path / "home"
    if before == "empty":
        home.mkdir()
    elif before == "linked":
        (tmp_path / "target").mkdir()
        home.symlink_to(tmp_path / "target")
    elif before == "forced":
        _write(home / "old.txt", "keep\n")

    with pytest.raises(sync.SyncError, match=r"default branch, trunk, does not exist; .*it has: notes\)"):
        sync.clone(home, str(remote), force=before == "forced")

    assert home.is_symlink() == (before == "linked")
    assert home.exists() == (before != "absent")
    left = sorted(path.name for path in home.iterdir()) if home.exists() else []
    assert left == (["old.txt"] if before == "forced" else [])
    assert not list(tmp_path.glob("home.backup-*"))


def test_clone_of_an_empty_remote_fails(tmp_path: Path) -> None:
    remote = tmp_path / "empty.git"
    _git("init", "--bare", "--quiet", str(remote), cwd=tmp_path)

    with pytest.raises(sync.SyncError, match="the remote has no branches"):
        sync.clone(tmp_path / "home", str(remote))


@pytest.mark.parametrize("arrives", [True, False])
def test_force_clone_never_reuses_an_older_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arrives: bool
) -> None:
    class Clock(sync.dt.datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def,override]
            return cls(2026, 1, 2, 3, 4, 5, tzinfo=tz)

    monkeypatch.setattr(sync.dt, "datetime", Clock)
    remote, _ = _create_remote(tmp_path)
    if not arrives:
        remote = tmp_path / "empty.git"
        _git("init", "--bare", "--quiet", str(remote), cwd=tmp_path)
    home, older = tmp_path / "home", tmp_path / "home.backup-20260102030405"
    _write(home / "active.txt", "active\n")
    _write(older / "older.txt", "older\n")

    if arrives:
        assert sync.clone(home, str(remote), force=True).ok
        active = tmp_path / "home.backup-20260102030405-2"
    else:
        with pytest.raises(sync.SyncError, match="no branches"):
            sync.clone(home, str(remote), force=True)
        active = home

    assert [path.name for path in active.iterdir()] == ["active.txt"]
    assert [path.name for path in older.iterdir()] == ["older.txt"]


def test_force_clone_failure_restores_the_existing_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write(home / "local-only.txt", "keep me\n")
    with pytest.raises(sync.SyncError, match="git clone failed"):
        sync.clone(home, str(tmp_path / "missing.git"), force=True)
    assert (home / "local-only.txt").read_text(encoding="utf-8") == "keep me\n"
    assert not list(tmp_path.glob("home.backup-*"))


# --- init and the round trip ------------------------------------------------


def test_bare_remote_round_trip(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "--quiet", str(remote), cwd=tmp_path)
    first = tmp_path / "first"
    _write(first / "org-memory" / "recent.md", "# recent\n")

    initialized = sync.init(first, remote=str(remote), agent="claude")
    assert initialized.status == "pushed" and initialized.ok
    assert set(initialized.committed) == {".gitignore", MARKER, "org-memory/recent.md"}

    second = tmp_path / "second"
    assert sync.clone(second, str(remote)).ok
    assert (second / "org-memory" / "recent.md").read_text(encoding="utf-8") == "# recent\n"
    assert (second / ".gitignore").read_bytes() == GOLDEN.read_bytes()
    assert sync.is_configured(second)

    _write(first / "projects" / "demo" / "memory" / "decision_log.md", "- decided\n")
    pushed = sync.push(first, agent="claude")
    assert pushed.status == "pushed" and pushed.committed == ("projects/demo/memory/decision_log.md",)

    pulled = sync.pull(second)
    assert pulled.status == "synced"
    assert (second / "projects" / "demo" / "memory" / "decision_log.md").read_text(encoding="utf-8") == "- decided\n"
    assert _git("log", "-1", "--format=%s", cwd=second).startswith("memory: claude@")


def test_init_is_idempotent(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    before = {path: path.read_bytes() for path in home.rglob("*") if path.is_file() and ".git" not in path.parts}
    count = _commit_count(home)

    outcome = sync.init(home)

    assert outcome.ok and outcome.status == "local_only"
    assert "no memory changes to commit" in " ".join(outcome.lines)
    assert _commit_count(home) == count
    assert {path: path.read_bytes() for path in home.rglob("*") if path.is_file() and ".git" not in path.parts} == before


@pytest.mark.parametrize("local_default", ["master", "main"])
def test_init_starts_a_new_repository_on_main_whatever_the_local_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_default: str
) -> None:
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", local_default)
    home = _local_home(tmp_path)
    assert _git("symbolic-ref", "--short", "HEAD", cwd=home) == "main"
    assert _git("branch", "--format=%(refname:short)", cwd=home) == "main"


def test_init_keeps_the_branch_of_an_existing_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "master")
    home = tmp_path / "home"
    home.mkdir()
    _git("init", "--quiet", cwd=home)

    assert sync.init(home).ok
    assert sync.init(home).ok

    assert _git("branch", "--format=%(refname:short)", cwd=home) == "master"
    assert _head_paths(home) == [".gitignore", MARKER]


def test_init_adds_origin_when_another_remote_exists(tmp_path: Path) -> None:
    remote = tmp_path / "memory.git"
    other = tmp_path / "other.git"
    _git("init", "--bare", "--quiet", str(remote), cwd=tmp_path)
    _git("init", "--bare", "--quiet", str(other), cwd=tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    _git("init", "--quiet", cwd=home)
    _git("remote", "add", "upstream", str(other), cwd=home)

    outcome = sync.init(home, remote=str(remote))

    assert outcome.ok and outcome.status == "pushed"
    assert _git("remote", "get-url", "origin", cwd=home) == str(remote)
    assert _remote_has(remote, MARKER)


def test_init_updates_an_existing_origin(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    _git("remote", "add", "origin", str(tmp_path / "old.git"), cwd=home)
    remote = tmp_path / "new.git"
    _git("init", "--bare", "--quiet", str(remote), cwd=tmp_path)
    outcome = sync.init(home, remote=str(remote))
    assert outcome.ok
    assert _git("remote", "get-url", "origin", cwd=home) == str(remote)


def test_disable_removes_the_marker_and_keeps_the_repository(tmp_path: Path) -> None:
    home = _local_home(tmp_path)
    outcome = sync.disable(home)
    assert outcome.status == "disabled" and outcome.ok
    assert not (home / MARKER).exists()
    assert (home / ".git").is_dir()
    assert sync.disable(home).status == "already_disabled"
    assert sync.push(home).status == "not_configured"


# --- the status parser ------------------------------------------------------


def test_status_parser_takes_both_paths_of_a_rename() -> None:
    data = "R  new.md\0old.md\0 M other.md\0?? fresh.md\0"
    assert sync._parse_status_z(data) == ["new.md", "old.md", "other.md", "fresh.md"]
    assert sync._parse_status_z("") == []


@pytest.mark.parametrize("xy", ["R ", " R", "RM", "C ", " C"])
def test_status_parser_reads_the_rename_marker_in_either_column(xy: str) -> None:
    # Staged moves carry R/C in the index column; a move git detects in the tree (intent-to-add)
    # carries it in the worktree column. Both records are followed by the source path.
    assert sync._parse_status_z(f"{xy} new.md\0old.md\0 M other.md\0") == ["new.md", "old.md", "other.md"]


def test_push_commits_a_rename_git_detects_in_the_working_tree(tmp_path: Path) -> None:
    # The source of an intent-to-add move once came back sliced ("-memory/a.md") and push
    # refused it as a path outside the allowlist.
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory" / "a.md", "a\n")
    assert sync.push(home).ok
    (home / "org-memory" / "a.md").rename(home / "org-memory" / "b.md")
    _git("add", "-N", "-f", "org-memory/b.md", cwd=home)
    status = _git("status", "--porcelain=v2", cwd=home)  # ".R": index untouched, rename in the worktree column
    assert status.startswith("2 .R ") and status.endswith("R100 org-memory/b.md\torg-memory/a.md")

    assert sync.select_paths(home) == (["org-memory/a.md", "org-memory/b.md"], [])
    outcome = sync.push(home)

    assert outcome.status == "pushed" and outcome.ok, outcome.lines
    assert outcome.committed == ("org-memory/b.md",)  # HEAD reports a rename by its destination
    assert _git("status", "--porcelain", cwd=home) == ""
    assert _git("show", "--name-status", "--format=", "HEAD", cwd=home) == "R100\torg-memory/a.md\torg-memory/b.md"


# Real git shapes; all repository names, identities and contents are synthetic.
@pytest.mark.parametrize("verb", [sync.pull, sync.push])
@pytest.mark.parametrize("duplicate", [False, True])
def test_dirty_behind_commits_rebases_delivers(tmp_path: Path, verb, duplicate: bool) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/peer.md", "peer content\n")
    if duplicate:
        _write(home / "org-memory/peer.md", "peer content\n")
    _write(home / "org-memory/local.md", "local content\n")
    outcome = verb(home, agent="test-agent")
    assert outcome.ok and outcome.status == "pushed"
    assert _git("status", "--porcelain", cwd=home) == ""
    assert _git("rev-parse", "HEAD", cwd=home) == _git("rev-parse", "origin/main", cwd=home)
    assert _remote_has(remote, "org-memory/local.md")
    assert (home / "org-memory/peer.md").read_text() == "peer content\n"
    assert _git("log", "-1", "--format=%s", cwd=home).startswith("memory: test-agent@")


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
def test_only_identical_untracked_add_becomes_up_to_date(tmp_path: Path, verb) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/peer.md", "same\n")
    _write(home / "org-memory/peer.md", "same\n")
    outcome = verb(home, agent="test-agent")
    assert outcome.status == "up_to_date" and outcome.ok
    assert outcome.committed == ("org-memory/peer.md",)
    assert _git("rev-parse", "HEAD", cwd=home) == _git("rev-parse", "HEAD", cwd=seed)
    assert _git("status", "--porcelain", cwd=home) == ""


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
# What the note merge leaves alone: immutable records, the archive, and anything but Markdown.
@pytest.mark.parametrize(
    "path", ["org-memory/events/same path.md", "projects/demo/memory/archive/old.md", "org-memory/table.csv"]
)
def test_conflict_aborts_and_retains_local_commit(tmp_path: Path, verb, path: str) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, path, "upstream\n")
    _write(home / path, "local\n")
    before = _git("rev-parse", "HEAD", cwd=home)
    outcome = verb(home, agent="test-agent")
    assert outcome.status == "diverged" and not outcome.ok
    assert path in outcome.lines[-1]
    assert _git("rev-parse", "HEAD^", cwd=home) == before
    assert (home / path).read_text() == "local\n"
    assert _git("status", "--porcelain", cwd=home) == ""
    assert not (home / ".git/rebase-merge").exists()
    assert not (home / ".git/rebase-apply").exists()
    assert _git("--git-dir", str(remote), "show", f"main:{path}", cwd=tmp_path) == "upstream"


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
def test_behind_preserves_foreign_index_and_worktree(tmp_path: Path, verb) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/peer.md", "peer\n")
    _write(home / RUNTIME_FILE, "staged\n")
    _git("add", "-f", RUNTIME_FILE, cwd=home)
    _write(home / RUNTIME_FILE, "unstaged\n")
    _write(home / "org-memory/local.md", "memory\n")
    _git("config", "rebase.autoStash", "true", cwd=home)
    outcome = verb(home, agent="test-agent")
    assert outcome.status == "dirty" and not outcome.ok
    assert outcome.preserved == (RUNTIME_FILE,)
    assert _git("show", f":{RUNTIME_FILE}", cwd=home) == "staged"
    assert (home / RUNTIME_FILE).read_text() == "unstaged\n"
    assert not _remote_has(remote, "org-memory/local.md")
    assert not (home / ".git/rebase-merge").exists()


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
def test_existing_rebase_is_never_published_or_aborted(tmp_path: Path, verb) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/recent.md", "remote\n")
    _write(home / "org-memory/recent.md", "local\n")
    _git("add", "org-memory/recent.md", cwd=home)
    _git("commit", "-qm", "local", cwd=home)
    _git("fetch", cwd=home)
    result = run_git(["rebase", "origin/main"], cwd=home)
    assert not result.ok
    before = _git("status", "--porcelain", cwd=home)
    outcome = verb(home, agent="test-agent")
    assert outcome.status == "operation_in_progress" and not outcome.ok
    assert _git("status", "--porcelain", cwd=home) == before
    assert (home / ".git/rebase-merge").exists()


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
def test_a_rebase_begun_after_the_precheck_is_never_aborted(tmp_path: Path, verb) -> None:
    # The in-progress precheck runs before the fetch. A rebase somebody else starts
    # once the upstream has been read, just before ours, is theirs and must survive.
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory/local.md", "local\n")
    _git("add", "org-memory/local.md", cwd=home)
    _git("commit", "-qm", "local", cwd=home)
    _commit_and_push(seed, "org-memory/remote.md", "remote\n")

    def runner(args, *, cwd, timeout=None):
        result = run_git(args, cwd=cwd, timeout=timeout)
        if tuple(args[:2]) == ("rev-list", "--merges"):
            # Stops at the failing exec with a clean tree and its state directory in place.
            assert not run_git(["rebase", "--exec", "false", "HEAD~1"], cwd=cwd).ok
            assert (home / ".git/rebase-merge").exists()
        return result

    outcome = verb(home, agent="test-agent", runner=runner)
    assert outcome.status == "operation_in_progress" and not outcome.ok
    assert (home / ".git/rebase-merge").exists()
    assert not _remote_has(remote, "org-memory/local.md")


@contextmanager
def _held_sync_lock(home: Path) -> Iterator[None]:
    """Hold the home's sync lock the way a concurrent agent-memory process would."""
    fcntl = pytest.importorskip("fcntl")
    with open(home / ".git" / sync.LOCK_FILE, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
def test_a_sync_held_elsewhere_past_the_wait_changes_nothing(
    tmp_path: Path, verb, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/remote.md", "remote\n")
    _write(home / "org-memory/local.md", "local\n")
    monkeypatch.setattr(sync, "LOCK_WAIT_SECONDS", 0.2)
    runner = FetchTimesOut()

    with _held_sync_lock(home):
        outcome = verb(home, agent="test-agent", runner=runner)

    assert outcome.status == "sync_in_progress" and not outcome.ok
    assert "another agent-memory sync" in outcome.lines[-1]
    assert not any(call[0] in {"fetch", "add", "commit", "rebase"} for call in runner.calls)
    assert not (home / "org-memory/remote.md").exists()
    assert _git("status", "--porcelain", cwd=home) == "?? org-memory/local.md"


def test_a_second_sync_waits_for_the_first_to_finish(tmp_path: Path) -> None:
    pytest.importorskip("fcntl")
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/remote.md", "remote\n")
    held = threading.Event()

    def first_sync() -> None:
        with _held_sync_lock(home):
            held.set()
            time.sleep(0.3)

    holder = threading.Thread(target=first_sync)
    holder.start()
    assert held.wait(timeout=10), "the first sync never took the lock"
    started = time.monotonic()
    outcome = sync.pull(home)
    holder.join()

    assert outcome.status == "synced" and outcome.ok
    assert time.monotonic() - started >= 0.2, "the second sync ran alongside the first"


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
def test_dirty_fetch_timeout_keeps_commit_and_identity(tmp_path: Path, verb) -> None:
    remote, _ = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _write(home / "org-memory/local.md", "local\n")
    outcome = verb(home, agent="test-agent", runner=FetchTimesOut())
    assert outcome.status == "fetch_timed_out" and not outcome.ok
    assert outcome.committed == ("org-memory/local.md",)
    assert _git("status", "--porcelain", cwd=home) == ""
    assert _git("log", "-1", "--format=%s", cwd=home).startswith("memory: test-agent@")
    assert not _remote_has(remote, "org-memory/local.md")


def test_pull_cli_requires_agent_for_dirty_publication(tmp_path: Path, capsys) -> None:
    from agent_memory.cli import main
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/peer.md", "peer\n")
    _write(home / "org-memory/local.md", "local\n")
    assert main(["pull", "--home", str(home)]) == 1
    assert "--agent" in capsys.readouterr().err
    assert main(["pull", "--home", str(home), "--agent", "test-agent"]) == 0
    assert _remote_has(remote, "org-memory/local.md")


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
@pytest.mark.parametrize("abort_fails", [False, True])
def test_rebase_timeout_aborts_or_names_recovery_failure(tmp_path: Path, verb, abort_fails: bool) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/table.csv", "upstream\n")
    _write(home / "org-memory/table.csv", "local\n")
    before = _git("rev-parse", "HEAD", cwd=home)

    def runner(args, *, cwd, timeout=None):
        if "rebase" in args and "--no-autostash" in args:
            assert timeout == sync.NETWORK_TIMEOUT_SECONDS
            # A real conflict leaves the same in-progress state a timeout can.
            assert not run_git(args, cwd=cwd, timeout=timeout).ok
            return GitResult(EXIT_TIMEOUT, "", "synthetic rebase timeout")
        if list(args) == ["rebase", "--abort"] and abort_fails:
            return GitResult(1, "", "synthetic abort failure")
        return run_git(args, cwd=cwd, timeout=timeout)

    outcome = verb(home, agent="test-agent", runner=runner)
    assert not outcome.ok
    if abort_fails:
        assert outcome.status == "rebase_abort_failed"
        assert "manual recovery" in outcome.lines[-1]
        assert (home / ".git/rebase-merge").exists()
    else:
        assert outcome.status == "pull_timed_out"
        assert "org-memory/table.csv" in outcome.lines[-1]
        assert _git("rev-parse", "HEAD^", cwd=home) == before
        assert (home / "org-memory/table.csv").read_text() == "local\n"
        assert _git("status", "--porcelain", cwd=home) == ""
        assert not (home / ".git/rebase-merge").exists()
    assert _git("--git-dir", str(remote), "show", "main:org-memory/table.csv", cwd=tmp_path) == "upstream"


@pytest.mark.parametrize("verb", [sync.pull, sync.push])
def test_local_merge_content_is_not_dropped_by_rebase(tmp_path: Path, verb) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _git("checkout", "-qb", "side", cwd=home)
    _write(home / "org-memory/side.md", "side\n")
    _git("add", "org-memory/side.md", cwd=home)
    _git("commit", "-qm", "side", cwd=home)
    _git("checkout", "main", cwd=home)
    _write(home / "org-memory/main.md", "main\n")
    _git("add", "org-memory/main.md", cwd=home)
    _git("commit", "-qm", "main", cwd=home)
    _git("merge", "--no-commit", "side", cwd=home)
    _write(home / "org-memory/merge-only.md", "merge resolution\n")
    _git("add", "org-memory/merge-only.md", cwd=home)
    _git("commit", "-qm", "merge", cwd=home)
    before = _git("rev-parse", "HEAD", cwd=home)
    _commit_and_push(seed, "org-memory/upstream.md", "upstream\n")
    outcome = verb(home, agent="test-agent")
    assert outcome.status == "diverged" and not outcome.ok
    assert "merge commits" in outcome.lines[-1]
    assert _git("rev-parse", "HEAD", cwd=home) == before
    assert (home / "org-memory/merge-only.md").read_text() == "merge resolution\n"


# Real git shapes; all repository names, identities and contents are synthetic.
def test_pull_holds_paths_the_predicate_names_and_updates_past_them(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/peer.md", "peer content\n")
    _write(home / "org-memory/held.md", "someone else's\n")
    _write(home / "org-memory/local.md", "local content\n")
    outcome = sync.pull(home, agent="test-agent", hold=lambda path: path == "org-memory/held.md")
    assert outcome.ok and outcome.status == "pushed", outcome.lines
    assert outcome.held == ("org-memory/held.md",)
    assert outcome.committed == ("org-memory/local.md",)
    assert _git("status", "--porcelain", cwd=home) == "?? org-memory/held.md"
    assert _remote_has(remote, "org-memory/local.md") and not _remote_has(remote, "org-memory/held.md")
    assert (home / "org-memory/peer.md").read_text() == "peer content\n"
    assert any("1 untracked path(s) left in place: org-memory/held.md" in line for line in outcome.lines)


@pytest.mark.parametrize(
    ("held", "incoming"),
    [("org-memory/held.md", "org-memory/held.md"), ("org-memory/held/inner.md", "org-memory/held")],
)
def test_an_untracked_path_the_upstream_touches_still_blocks_the_update(tmp_path: Path, held: str, incoming: str) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, incoming, "upstream\n")
    _write(home / held, "local\n")
    before = _git("rev-parse", "HEAD", cwd=home)
    outcome = sync.pull(home, agent="test-agent", hold=lambda path: path == held)
    assert outcome.status == "dirty" and not outcome.ok
    assert outcome.lines[-1].endswith(f"left untouched: {held}")
    assert _git("rev-parse", "HEAD", cwd=home) == before
    assert (home / held).read_text() == "local\n"


def test_a_tracked_change_left_behind_still_blocks_the_update(tmp_path: Path) -> None:
    remote, seed = _create_remote(tmp_path)
    home = tmp_path / "home"
    sync.clone(home, str(remote))
    _commit_and_push(seed, "org-memory/recent.md", "base\n")
    assert sync.pull(home).ok
    _commit_and_push(seed, "org-memory/peer.md", "peer content\n")
    _write(home / "org-memory/recent.md", "edited by someone else\n")
    outcome = sync.pull(home, agent="test-agent", hold=lambda path: path == "org-memory/recent.md")
    assert outcome.status == "dirty" and not outcome.ok
    assert "org-memory/recent.md" in outcome.lines[-1]
    assert not (home / "org-memory/peer.md").exists()

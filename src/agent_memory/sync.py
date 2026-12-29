# SPDX-FileCopyrightText: 2026 Kiloloop
# SPDX-License-Identifier: Apache-2.0
"""Sync a memory home through plain git.

The engine owns the sync marker, the managed block of the home's
``.gitignore``, the git state readout and the verbs ``init``, ``clone``,
``pull``, ``push`` and ``disable``. It never reads memory content directly and never touches ``keys/``.

The publication boundary
------------------------
A memory commit holds the selected paths and nothing else. The selection is
``git status`` limited to the layout's sync allowlist, and every candidate
must pass the layout's path predicate, which denies a never-synced name such
as ``keys/`` at any depth whatever the ignore file says; if anything selected
fails it the publish is refused. Otherwise exactly that selection is staged
and committed as a partial commit, every name taken literally (a project
called ``a*`` is a name, not a pattern), so whatever else the index holds --
a runtime file somebody staged by hand -- stays staged, uncommitted and
reported. The home must be the root of its own git worktree; a home nested
inside another repository is refused before anything is written.

``.gitignore`` is never replaced wholesale. The canonical allowlist is a
managed block that ``init`` puts at the head of the file when it is missing
or out of date and leaves alone when it is current, keeping every other line
except the ones an earlier block carried and the current one retired, and
every write comes back with a before/after receipt that names them.

The network verbs (fetch, pull, push, clone) run under a 30 s timeout.
``push`` and ``pull --agent`` commit allowlisted changes before fetching,
rebase when behind, then deliver; a push another machine beat to the remote
is updated and tried again. A clean ``pull`` without an agent updates
and reports unpushed commits. A Markdown note both sides changed is merged by
:mod:`agent_memory.merge_notes`, which git runs as a merge driver and which
keeps every line either side added; the immutable records (events, debriefs,
the archive) and any other file are never merged. A conflict there aborts the
rebase and keeps local commits; rejected delivery also leaves them local. ``pull`` takes a hold
predicate from its caller: a selected path it holds is left uncommitted for
whoever wrote it, which keeps the engine content-blind when the predicate
has to read a file to name its author. An update never moves a tracked
change, but an untracked path the incoming commits do not touch rides
through the fast-forward or rebase in place.

``pull`` and ``push`` hold an exclusive lock under the git directory, so one
of them syncs a home at a time and a second waits for the first. A rebase
found in progress is never this verb's to abort: one is refused before
anything is written, and checked for again just before the verb's own rebase.
The step that moves the working tree also holds the home's writer lock
(:mod:`agent_memory.locking`), so no ``capture`` reads a file on one side of
an update and replaces it on the other.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import shlex
import shutil
import socket
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from . import layout, locking, merge_notes
from .git_runner import GitResult, GitRunner, run_git

MARKER_FILE = layout.MARKER_FILE
GITIGNORE_FILE = layout.GITIGNORE_FILE
MARKER_TEXT = "agent-memory sync repository. Remove this file to disable syncing locally.\n"
NETWORK_TIMEOUT_SECONDS = 30
DEFAULT_REMOTE = "origin"
#: The branch a new memory repository starts on, whatever git's local ``init.defaultBranch`` says.
DEFAULT_BRANCH = "main"

#: The sync lock, a file under the git directory that ``pull`` and ``push`` hold with flock.
LOCK_FILE = "agent-memory-sync.lock"
#: How long a verb waits for another sync of the same home: the longest a holder can
#: run is its four network-bounded steps (fetch, rebase, abort, push) and the push retries.
LOCK_WAIT_SECONDS: float = 5 * NETWORK_TIMEOUT_SECONDS
_LOCK_POLL_SECONDS = 0.1
#: How long a verb keeps starting another update-and-push after other machines push first. Short,
#: because the session-start hooks stop the verb at 30 s; the next session start tries again.
PUSH_RETRY_SECONDS: float = 15

#: What git exports to a hook or an alias to say which repository, index and objects it works on.
_REPOSITORY_ENV = frozenset((
    "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SHALLOW_FILE", "GIT_GRAFT_FILE",
))

_IS_REPO = ("rev-parse", "--is-inside-work-tree")
_TOPLEVEL = ("rev-parse", "--show-toplevel")

#: The name ``capture`` stages its write under, beside the file it replaces.
_STAGING_FILE = re.compile(r"(?:^|/)\.[^/]+\.[0-9a-f]{8}\.tmp$")

_MERGE_DRIVER = "agent-memory-notes"
#: Which files the note merge applies to, as git attributes; the last matching line wins.
_MERGE_ATTRIBUTES = "".join(
    f"{pattern} {value}\n"
    for pattern, value in (
        (f"/{layout.ORG.pattern}/*.md", f"merge={_MERGE_DRIVER}"),
        (f"/{layout.PROJECT.pattern}/**/*.md", f"merge={_MERGE_DRIVER}"),
        (f"/{layout.PROJECT.pattern}/archive/**", "!merge"),
    )
)

#: The agent name a commit is published under, when the caller does not pass one.
ENV_AGENT = "AGENT_MEMORY_AGENT"
_AGENT_FALLBACK_ENV = ("AGENT_NAME", "USER")
UNKNOWN_AGENT = "unknown"

#: git's own words when no credential helper produced credentials and it fell back
#: to prompting. On its own this is also what an unconfigured remote looks like.
_CREDENTIAL_PROMPT_FAILURES = ("could not read username for", "could not read password for")
#: What the helper itself left behind when a sandbox blocked its `op` call. Every
#: entry must be helper-origin: paired with a prompt failure above, this is the
#: signature -- and not a rejected push. Text git emits on its own never belongs
#: here, however sandbox-flavoured it reads. "Device not configured" is the trap:
#: it is macOS's errno for git's own terminal fallback, so it accompanies *every*
#: prompt failure on the platform and identifies nothing.
_SANDBOXED_HELPER_TELLS = ("1password document", "osstatus")
_HELPER_BLOCKED_LINE = (
    "memory push: the git credential helper could not run under the sandbox; its `op` call was "
    "blocked, so git was left without credentials for the remote. Rerun with the sandbox off. "
    "The commit remains local."
)


class SyncError(Exception):
    """A precondition failed; nothing was changed."""


@dataclass(frozen=True)
class GitState:
    """Where the repository stands against its upstream, after a fetch."""

    has_remote: bool
    has_upstream: bool
    upstream: str = ""
    ahead: int = 0
    behind: int = 0
    dirty: bool = False
    fetch_failed: bool = False
    fetch_timed_out: bool = False
    fetch_output: str = ""

    @property
    def diverged(self) -> bool:
        return self.ahead > 0 and self.behind > 0


@dataclass(frozen=True)
class GitignoreReceipt:
    """What :func:`ensure_gitignore` found and what it left behind."""

    path: Path
    #: ``created``, ``unchanged`` or ``updated``.
    action: str
    before: Optional[str]
    after: str
    #: Lines of an earlier managed block that the update dropped, in file order.
    retired: Tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return self.before != self.after

    def lines(self) -> List[str]:
        if not self.changed:
            return [f"{GITIGNORE_FILE}: managed block present; left unchanged."]
        if self.before is None:
            return [f"{GITIGNORE_FILE}: created with the managed block."]
        kept = self.after[len(layout.gitignore_text()) :]
        out = [
            f"{GITIGNORE_FILE}: managed block added at the top; "
            f"{len(kept.splitlines())} existing line(s) kept after it.",
        ]
        if self.retired:
            out.append(
                f"{GITIGNORE_FILE}: {len(self.retired)} superseded line(s) retired: {', '.join(self.retired)}"
            )
        out += [
            f"{GITIGNORE_FILE} before:",
            *_indent(self.before.splitlines() or ["(empty)"]),
            f"{GITIGNORE_FILE} after:",
            *_indent(self.after.splitlines()),
        ]
        return out


@dataclass(frozen=True)
class Outcome:
    """The result of a verb: a distinct status, whether it counts as success, and what to say."""

    status: str
    ok: bool
    lines: Tuple[str, ...] = ()
    #: Paths the verb committed, home-relative.
    committed: Tuple[str, ...] = ()
    #: Paths that were staged outside the selection and were left exactly as found.
    preserved: Tuple[str, ...] = ()
    receipt: Optional[GitignoreReceipt] = None
    #: Selected paths the caller's hold predicate kept out of the commit, home-relative.
    held: Tuple[str, ...] = ()


# --- marker and ignore file -------------------------------------------------


def marker_path(home: Path) -> Path:
    return home / MARKER_FILE


def is_configured(home: Path) -> bool:
    return marker_path(home).is_file()


def write_marker(home: Path) -> bool:
    """Create the marker if it is missing; an existing marker keeps its bytes."""
    path = marker_path(home)
    if path.is_file():
        return False
    path.write_text(MARKER_TEXT, encoding="utf-8")
    return True


def ensure_gitignore(home: Path) -> GitignoreReceipt:
    """Put the managed block at the head of ``.gitignore`` unless it is already current.

    The block is the canonical allowlist from :func:`layout.gitignore_text`.
    A missing file is created with the block alone, so a fresh home's file is
    byte-identical to the canonical text. A file that already contains the
    block, contiguous and on line boundaries, and none of the lines an earlier
    block carried (:data:`layout.SUPERSEDED_GITIGNORE_LINES`) is left untouched
    wherever the block sits. Otherwise the block goes first and every line of
    the existing file that is neither a block line nor a superseded one follows
    it verbatim: custom rules survive, a file carrying an older version of the
    block is brought up to date without duplicating its lines, and the lines
    that version retired go with it -- git reads an ignore file last-match-wins,
    so a retired rule left after the block would keep its old effect. The
    receipt names what was retired.
    """
    path = home / GITIGNORE_FILE
    block = layout.gitignore_text()
    superseded = set(layout.SUPERSEDED_GITIGNORE_LINES)
    try:
        before: Optional[str] = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        before = None
    retired: Tuple[str, ...] = ()
    if before is None:
        after, action = block, "created"
    else:
        lines = before.replace("\r\n", "\n").splitlines()
        retired = tuple(dict.fromkeys(line for line in lines if line in superseded))
        if _contains_block(before, block) and not retired:
            after, action = before, "unchanged"
        else:
            managed = set(block.splitlines())
            kept = [line for line in lines if line not in managed and line not in superseded]
            after = block + ("\n".join(kept) + "\n" if kept else "")
            action = "updated"
    if after != before:
        path.write_text(after, encoding="utf-8")
    return GitignoreReceipt(path, action, before, after, retired)


def _contains_block(text: str, block: str) -> bool:
    normalized = text.replace("\r\n", "\n")
    return normalized.startswith(block) or f"\n{block}" in normalized


def gitignore_has_managed_block(text: str) -> bool:
    """Whether ``text`` carries the managed allowlist block, contiguous and on line boundaries."""
    return _contains_block(text, layout.gitignore_text())


# --- git readout ------------------------------------------------------------


def is_git_repo(home: Path, runner: Optional[GitRunner] = None) -> bool:
    return _git(home, _IS_REPO, runner).ok


def worktree_root(home: Path, runner: Optional[GitRunner] = None) -> Optional[Path]:
    """The root of the worktree ``home`` sits in, or ``None`` outside any repository."""
    return _root(_git(home, _TOPLEVEL, runner))


def _root(result: GitResult) -> Optional[Path]:
    if not result.ok or not result.stdout.strip():
        return None
    return Path(result.stdout.strip())


def git_state(home: Path, *, runner: Optional[GitRunner] = None, fetch: bool = True) -> GitState:
    dirty = bool(_status_porcelain(home, runner))
    remote = _has_remote(home, runner)
    fetch_failed = fetch_timed_out = False
    fetch_output = ""
    if fetch and remote:
        fetched = _git(home, ["fetch", "--quiet"], runner, timeout=NETWORK_TIMEOUT_SECONDS)
        fetch_failed = not fetched.ok
        fetch_timed_out = fetched.timed_out
        fetch_output = fetched.output
    upstream = _upstream(home, runner)
    ahead = behind = 0
    if upstream:
        counted = _git(home, ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], runner)
        parts = counted.stdout.split()
        if counted.ok and len(parts) >= 2:
            ahead, behind = int(parts[0]), int(parts[1])
        else:
            fetch_failed, fetch_output = True, counted.output
    return GitState(
        has_remote=remote,
        has_upstream=bool(upstream),
        upstream=upstream,
        ahead=ahead,
        behind=behind,
        dirty=dirty,
        fetch_failed=fetch_failed,
        fetch_timed_out=fetch_timed_out,
        fetch_output=fetch_output,
    )


# --- the verbs --------------------------------------------------------------


def init(
    home: Path,
    *,
    remote: Optional[str] = None,
    agent: Optional[str] = None,
    runner: Optional[GitRunner] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Outcome:
    """Make ``home`` a memory repository: git, the managed ignore block, the marker, one commit.

    Rerunning on an initialized home changes nothing it does not have to:
    the ignore block is only added when missing, the marker keeps its bytes,
    and the commit covers only what the allowlist selects.
    """
    home = _home(home)
    home.mkdir(parents=True, exist_ok=True)
    if _ask(home, _IS_REPO, runner).ok:
        _require_root(home, runner)
    else:
        result = _git(home, ["init", "--quiet"], runner)
        if not result.ok:
            raise SyncError(f"git init failed: {result.output}")
        # Name the unborn branch here rather than with --initial-branch, which needs git 2.28.
        result = _git(home, ["symbolic-ref", "HEAD", f"refs/heads/{DEFAULT_BRANCH}"], runner)
        if not result.ok:
            raise SyncError(f"git symbolic-ref failed: {result.output}")
    receipt = ensure_gitignore(home)
    lines = receipt.lines()
    if write_marker(home):
        lines.append(f"{MARKER_FILE}: created.")
    if remote:
        verb = "set-url" if _ask(home, ["remote", "get-url", DEFAULT_REMOTE], runner).ok else "add"
        result = _git(home, ["remote", verb, DEFAULT_REMOTE, remote], runner)
        if not result.ok:
            raise SyncError(f"git remote {verb} failed: {result.output}")
        lines.append(f"remote {DEFAULT_REMOTE}: {remote}")

    published = _publish(home, agent=agent, runner=runner, env=env)
    lines.extend(published.lines)
    if not published.ok:
        return _with(published, lines=lines, receipt=receipt)
    if not remote:
        return Outcome("local_only", True, tuple(lines), published.committed, published.preserved, receipt)
    return _deliver(home, published, git_state(home, runner=runner, fetch=False), lines, runner, receipt)


def clone(home: Path, url: str, *, force: bool = False, runner: Optional[GitRunner] = None) -> Outcome:
    """Clone a memory repository into ``home``; a non-empty ``home`` is refused unless ``force``.

    With ``force`` the existing directory is moved aside to a timestamped
    sibling first and moved back if the clone fails. A clone that brings no
    files is a failure: git exits 0 when the remote is empty or its default
    branch does not exist.
    """
    home = _home(home)
    runner = runner or _run_git_apart
    if not _is_non_empty(home):
        home.parent.mkdir(parents=True, exist_ok=True)
        return Outcome("cloned", True, _clone_into(home, url, runner))
    if not force:
        raise SyncError(f"refusing to clone into a non-empty home: {home}; pass --force to move it aside first")
    backup = _move_aside(home)
    try:
        lines = _clone_into(home, url, runner)
    except Exception:
        # The old home was moved away, so whatever is here came from the failed clone.
        if home.exists():
            shutil.rmtree(home)
        shutil.move(str(backup), str(home))
        raise
    return Outcome("cloned", True, (f"Moved the existing home aside to {backup}.", *lines))


def _run_git_apart(args: Sequence[str], *, cwd: Path, timeout: Optional[float] = None) -> GitResult:
    """:func:`run_git` without the variables that tie git to another repository, as git sets them for a hook."""
    env = {name: value for name, value in os.environ.items() if name not in _REPOSITORY_ENV}
    return run_git(args, cwd=cwd, timeout=timeout, env=env)


def _move_aside(home: Path) -> Path:
    """Rename ``home`` to a timestamped sibling that does not exist yet."""
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
    first = backup = home.with_name(f"{home.name}.backup-{stamp}")
    number = 1
    while os.path.lexists(backup):
        number += 1
        backup = first.with_name(f"{first.name}-{number}")
    try:
        # Not shutil.move, which would put the home inside a directory that appeared since.
        os.rename(home, backup)
    except OSError as exc:
        raise SyncError(f"cannot move the existing home aside to {backup}: {exc.strerror or exc}") from exc
    return backup


def _clone_into(home: Path, url: str, runner: Optional[GitRunner]) -> Tuple[str, ...]:
    """Clone into an absent or empty ``home`` and make sure files arrived; what to say about it."""
    existed = os.path.lexists(home)
    result = _git(home.parent, ["clone", url, str(home)], runner, timeout=NETWORK_TIMEOUT_SECONDS)
    if not result.ok:
        raise SyncError(f"git clone failed: {result.output}")
    done = f"Cloned the memory repository into {home}."
    if not _only_git_arrived(home):
        return (done,)
    # Name the repository outright: git refuses to discover one in a directory another user owns.
    here = [f"--git-dir={home / '.git'}", f"--work-tree={home}"]
    # Its own configuration, because the user's may define further remotes.
    urls = _git(home, ["config", "--file", str(home / ".git" / "config"), "--get-regexp", r"^remote\..*\.url$"], runner)
    remote = urls.stdout.split(".url ", 1)[0][len("remote.") :]
    prefix = f"refs/remotes/{remote}/"
    listed = _git(home, [*here, "for-each-ref", "--format=%(refname)", prefix], runner)
    branches = [ref[len(prefix) :] for ref in listed.stdout.split() if ref != f"{prefix}HEAD"]
    default = _git(home, [*here, "symbolic-ref", "--short", "-q", "HEAD"], runner).stdout.strip() or "a detached HEAD"
    if not (urls.ok and listed.ok):
        problem = f"git cannot read the clone: {urls.output or listed.output}"
    elif not branches:
        problem = "the remote has no branches; run `agent-memory enable --remote URL` where the notes are first"
    elif _git(home, [*here, "cat-file", "-e", f"{prefix}{DEFAULT_BRANCH}:{MARKER_FILE}"], runner).ok:
        # ``enable`` publishes to DEFAULT_BRANCH, whatever the remote's HEAD names.
        switched = _git(
            home, [*here, "checkout", "--quiet", "-B", DEFAULT_BRANCH, "--track", f"{remote}/{DEFAULT_BRANCH}"], runner
        )
        if switched.ok:
            return (done, f"The remote's default branch has no files; checked out {DEFAULT_BRANCH}, which has the memory.")
        problem = f"cannot check out {DEFAULT_BRANCH}: {switched.output}"
    else:
        problem = (
            f"the remote's default branch, {default}, {'is empty' if default in branches else 'does not exist'}; "
            f"set it to the branch that holds the memory (it has: {', '.join(branches)})"
        )
    _empty_directory(home)
    if not existed:
        home.rmdir()
    raise SyncError(f"git clone brought no files: {problem}")


def _only_git_arrived(home: Path) -> bool:
    return home.is_dir() and [child.name for child in home.iterdir()] == [".git"]


def _empty_directory(path: Path) -> None:
    """Remove what a failed clone left, not the directory: it may have been there before, or be a symlink."""
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def pull(
    home: Path,
    *,
    agent: Optional[str] = None,
    runner: Optional[GitRunner] = None,
    env: Optional[Mapping[str, str]] = None,
    hold: Optional[Callable[[str], bool]] = None,
) -> Outcome:
    """Update the home, publishing dirty memory only with an explicit identity.

    Clean pulls keep their read-mostly behavior: fast-forward, or rebase local
    commits and report ahead. An explicit agent permits dirty publication/delivery;
    SessionStart supplies its runtime name through this same entry point, with a
    ``hold`` predicate that keeps another agent's pending paths out of the commit.
    """
    home = _home(home)
    if not is_configured(home):
        return Outcome("not_configured", True)
    _require_repo(home, runner)
    with _sync_lock(home, runner, "memory pull") as busy:
        if busy:
            return busy
        if operation_in_progress(home, runner):
            return Outcome("operation_in_progress", False, ("memory pull: a git operation is in progress; finish it first.",))
        if changed_paths(home, runner):
            if agent:
                return _sync_changes(home, agent=agent, runner=runner, env=env, hold=hold, automatic=True)
            return Outcome("dirty", False, ("memory pull: uncommitted changes present; pass --agent NAME to commit and sync.",))
        state = git_state(home, runner=runner, fetch=True)
        if not state.has_remote:
            return Outcome("local_only", True, ("memory pull: local-only repository; no remote to pull from.",))
        if state.fetch_failed:
            return _fetch_failure(state, "memory pull")
        if not state.has_upstream:
            return Outcome("no_upstream", True, ("memory pull: no upstream branch configured; skipping.",))
        updated = _update(home, state, runner)
        if not updated.ok:
            return updated
        current = git_state(home, runner=runner, fetch=False) if state.behind else state
        if current.ahead and agent:
            # Commits an earlier sync could not deliver; nothing is left to commit.
            return _sync_changes(home, agent=agent, runner=runner, env=env, hold=hold, automatic=True,
                                 earlier=updated.lines if state.behind else ())
        if current.ahead:
            # Nothing came down unless it was behind; "already synced" would contradict the count.
            pulled = updated.lines if state.behind else ()
            return Outcome("ahead", True, (*pulled, f"memory pull: {current.ahead} unpushed commit(s); use push to deliver."))
        return updated


def push(
    home: Path,
    *,
    agent: Optional[str] = None,
    runner: Optional[GitRunner] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Outcome:
    """Commit allowlisted changes, update from upstream, and deliver to the remote."""
    home = _home(home)
    if not is_configured(home):
        return Outcome("not_configured", True)
    _require_repo(home, runner)
    with _sync_lock(home, runner, "memory push") as busy:
        if busy:
            return busy
        if operation_in_progress(home, runner):
            return Outcome("operation_in_progress", False, ("memory push: a git operation is in progress; finish it first.",))
        return _sync_changes(home, agent=agent, runner=runner, env=env)


@contextmanager
def _sync_lock(home: Path, runner: Optional[GitRunner], verb: str) -> Iterator[Optional[Outcome]]:
    """Hold the home's sync lock; yield ``None``, or the outcome to return when another sync kept it.

    flock belongs to the open file, so the kernel releases it when the holder exits,
    however it exits: a crashed sync never leaves the home locked. The file stays.
    """
    if locking.fcntl is None:  # pragma: no cover - the in-progress checks still apply
        yield None
        return
    result = _git(home, ["rev-parse", "--git-path", LOCK_FILE], runner)
    if not result.ok or not result.stdout.strip():
        raise SyncError(f"cannot locate the git directory for the sync lock: {result.output}")
    fd = os.open(home / result.stdout.strip(), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if locking.flock_within(fd, LOCK_WAIT_SECONDS, poll=_LOCK_POLL_SECONDS):
            yield None
        else:
            yield Outcome("sync_in_progress", False, (
                f"{verb}: another agent-memory sync held this home for {LOCK_WAIT_SECONDS:g}s; nothing was changed.",
            ))
    finally:
        os.close(fd)


def operation_in_progress(home: Path, runner: Optional[GitRunner] = None) -> bool:
    """Whether a rebase, merge, cherry-pick or revert is unfinished: never ours to abort or publish into."""
    for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        result = _git(home, ["rev-parse", "--git-path", name], runner)
        if not result.ok:
            raise SyncError(f"cannot inspect git operation state: {result.output}")
        path = result.stdout.strip()
        if path and (home / path).exists():
            return True
    return False


def _sync_changes(
    home: Path,
    *,
    agent: Optional[str],
    runner: Optional[GitRunner],
    env: Optional[Mapping[str, str]],
    hold: Optional[Callable[[str], bool]] = None,
    automatic: bool = False,
    earlier: Sequence[str] = (),
) -> Outcome:
    """Commit, update and deliver. ``automatic`` is a delivery nobody asked for by name: it checks what the
    outgoing commits carry first. ``earlier`` is what an update before this call had to say."""
    try:
        # Under the writer lock, so a capture's staging file is never there to be selected.
        with locking.home_lock(home):
            published = _publish(home, agent=agent, runner=runner, env=env, hold=hold)
    except locking.LockBusy as exc:
        return Outcome("write_in_progress", False, (*earlier, f"memory publish: {exc}; nothing was committed."))
    lines = [*earlier, *published.lines]
    if not published.ok:
        return replace(published, lines=tuple(lines))
    # Commit before fetch: even a network failure leaves a recoverable local commit.
    state = git_state(home, runner=runner, fetch=True)
    if not state.has_remote:
        lines.append("memory push: no remote configured; the commit remains local.")
        return Outcome("local_only", True, tuple(lines), published.committed, published.preserved,
                       held=published.held)

    def commit_late_saves() -> Optional[Outcome]:
        """Commit what was saved since the publish above, so it rides along instead of blocking the update.
        The failure, when that commit fails."""
        nonlocal published
        late = _publish(home, agent=agent, runner=runner, env=env, hold=hold)
        if late.committed:
            lines.append(f"memory publish: committed {len(late.committed)} more file(s) saved during the sync.")
            published = replace(published, committed=tuple(dict.fromkeys((*published.committed, *late.committed))))
        return None if late.ok else late

    deadline = time.monotonic() + PUSH_RETRY_SECONDS
    pause = 0.1
    refused = 0
    while True:
        if not state.fetch_failed and state.has_upstream and state.behind:
            updated = _update(home, state, runner, before=commit_late_saves)
            lines.extend(line for line in updated.lines if line not in lines)
            if not updated.ok:
                return Outcome(updated.status, False, tuple(lines), published.committed, published.preserved,
                               held=published.held)
            state = git_state(home, runner=runner, fetch=False)
        destination: Optional[_Destination] = None
        if automatic and not state.fetch_failed and (state.ahead or not state.has_upstream):
            destination = _destination(home, state, runner)
            if destination is None:
                lines.append(
                    "memory push: git is not set to push this branch to the upstream it follows; the commits "
                    "remain local. Use `agent-memory push` to push them the way git is configured."
                )
                return Outcome("no_destination", False, tuple(lines), published.committed, published.preserved,
                               held=published.held)
            excluded = outgoing_excluded(home, state, runner, destination)
            if excluded is None or excluded:
                lines.append(
                    "memory push: the unpushed commits could not be inspected; they remain local." if excluded is None
                    else f"memory push: unpushed commits carry {len(excluded)} path(s) outside the memory allowlist; "
                    f"they remain local until those are out of the history: {', '.join(excluded)}"
                )
                return Outcome("outside_allowlist", False, tuple(lines), published.committed, published.preserved,
                               held=published.held)
        delivered = _deliver(home, published, state, list(lines), runner, destination=destination)
        if delivered.status != "push_failed" or not state.has_upstream or time.monotonic() >= deadline:
            return delivered
        # Another machine pushed first, or the remote refuses the push. git's words for the two are
        # localized, so ask the upstream; the other push may still be landing, so ask twice.
        time.sleep(pause * random.uniform(0.5, 1.5))
        pause = min(pause * 1.5, 1.0)
        state = git_state(home, runner=runner, fetch=True)
        refused = 0 if state.behind else refused + 1
        if state.fetch_failed or refused > 1:
            return delivered


def _update(
    home: Path, state: GitState, runner: Optional[GitRunner], *,
    before: Optional[Callable[[], Optional[Outcome]]] = None,
) -> Outcome:
    """Bring the fetched upstream in under the home's writer lock; ``before`` runs first, inside it,
    and an outcome it returns ends the update there."""
    if not state.behind:
        return Outcome("up_to_date", True, ("memory pull: already synced.",))
    try:
        with locking.home_lock(home):
            if before is not None:
                failed = before()
                if failed is not None:
                    return failed
                state = git_state(home, runner=runner, fetch=False)
            return _update_locked(home, state, runner)
    except locking.LockBusy as exc:
        return Outcome("write_in_progress", False, (f"memory pull: {exc}; local commits retained.",))


def _update_locked(home: Path, state: GitState, runner: Optional[GitRunner]) -> Outcome:
    remaining = changed_paths(home, runner)
    blocking = _blocking_paths(home, state, remaining, runner)
    if blocking:
        return Outcome("dirty", False, (
            "memory pull: cannot update with remaining uncommitted paths; left untouched: " + ", ".join(blocking),
        ))
    if not state.ahead:
        result = _git(home, ["pull", "--ff-only", "--quiet"], runner, timeout=NETWORK_TIMEOUT_SECONDS)
        if result.timed_out:
            return Outcome("pull_timed_out", False, (f"memory pull: {result.output}",))
        if not result.ok:
            return Outcome("pull_failed", False, (f"memory pull: fast-forward failed: {result.output}",))
        return Outcome("synced", True, (f"memory pull: synced {state.behind} commit(s).", *_kept_lines(remaining)))
    merges = _git(home, ["rev-list", "--merges", f"{state.upstream}..HEAD"], runner)
    if not merges.ok or merges.stdout.strip():
        return Outcome("diverged", False, (
            "memory pull: local merge commits cannot be safely rebased automatically; resolve manually."
            if merges.ok else f"memory pull: cannot inspect local history: {merges.output}",
        ))
    # The sync lock keeps every other agent-memory verb out; this catches a rebase another
    # tool began after the precheck, which a failed rebase of ours would otherwise abort.
    if operation_in_progress(home, runner):
        return Outcome("operation_in_progress", False, ("memory pull: a git operation began during the sync; finish it first.",))
    # Rebase exactly the fetched upstream. Do not stash unrelated edits or reuse
    # a recorded conflict resolution: a conflicting same-path record must surface.
    with _merge_driver_config() as driver:
        result = _git(home, [*driver, "-c", "rerere.enabled=false", "-c", "rebase.updateRefs=false",
                            "rebase", "--merge", "--no-autostash", state.upstream],
                      runner, timeout=NETWORK_TIMEOUT_SECONDS)
    if result.ok:
        return Outcome("synced", True, (
            "memory pull: rebased local commits onto upstream.", *_merged_lines(result.output), *_kept_lines(remaining),
        ))
    conflicts = _git(home, ["diff", "--name-only", "--diff-filter=U", "-z"], runner)
    paths = [path for path in conflicts.stdout.split("\0") if path] if conflicts.ok else []
    if operation_in_progress(home, runner):
        aborted = _git(home, ["rebase", "--abort"], runner, timeout=NETWORK_TIMEOUT_SECONDS)
        if not aborted.ok or operation_in_progress(home, runner):
            return Outcome("rebase_abort_failed", False, (
                f"memory pull: rebase failed and could not be aborted; manual recovery required. {aborted.output}",
            ))
    detail = ", ".join(paths) if paths else result.output
    status = "pull_timed_out" if result.timed_out else "diverged"
    return Outcome(status, False, (
        f"memory pull: {'rebase timed out' if result.timed_out else 'rebase failed'}; "
        f"local commits retained. Conflicting paths or git error: {detail}",
    ))


@contextmanager
def _merge_driver_config() -> Iterator[List[str]]:
    """The ``git -c`` options that merge notes with :mod:`agent_memory.merge_notes`, for one command.

    Nothing is written to the home or its configuration; a driver that cannot run is an ordinary conflict.
    """
    command = " ".join(shlex.quote(part) for part in (sys.executable, "-I", os.path.abspath(merge_notes.__file__)))
    driver = command.replace("%", "%%") + " %O %A %B %P"
    with tempfile.TemporaryDirectory(prefix="agent-memory-attributes-") as directory:
        attributes = Path(directory) / "attributes"
        attributes.write_text(_MERGE_ATTRIBUTES, encoding="utf-8")
        yield ["-c", f"core.attributesFile={attributes}", "-c", f"merge.{_MERGE_DRIVER}.driver={driver}"]


def _merged_lines(output: str) -> List[str]:
    merged: Dict[str, bool] = {}
    for line in output.splitlines():
        _, found, report = line.partition(merge_notes.REPORT_PREFIX)
        if found:
            row = json.loads(report)
            merged[row["path"]] = merged.get(row["path"], False) or row["contested"]
    lines = []
    if merged:
        lines.append(f"memory pull: merged notes both sides changed: {', '.join(merged)}")
    contested = [path for path, both in merged.items() if both]
    if contested:
        lines.append(
            "memory pull: both sides changed the same or neighbouring lines; what each added was kept "
            f"for the coordinator to consolidate: {', '.join(contested)}"
        )
    return lines


def _blocking_paths(home: Path, state: GitState, remaining: Sequence[str], runner: Optional[GitRunner]) -> List[str]:
    """The uncommitted paths an update cannot carry: every tracked change, and any untracked
    path that an incoming commit adds, changes or removes, itself or as a parent directory."""
    if not remaining:
        return []
    untracked = set(_untracked_paths(home, runner))
    if not untracked:
        return list(remaining)
    incoming = _git(home, ["diff", "--name-only", "-z", f"HEAD...{state.upstream}"], runner)
    if not incoming.ok:
        return list(remaining)
    touched = [path for path in incoming.stdout.split("\0") if path]
    return [path for path in remaining if path not in untracked or any(_overlaps(path, other) for other in touched)]


def update_blockers(home: Path, state: GitState, runner: Optional[GitRunner] = None) -> List[str]:
    """What would still stop an update after the memory changes are committed: changes the allowlist leaves out."""
    remaining = [path for path in changed_paths(home, runner) if not layout.is_allowed_memory_path(path)]
    return _blocking_paths(home, state, remaining, runner)


@dataclass(frozen=True)
class _Destination:
    """One commit and the one remote branch it goes to: what an automatic delivery inspects, then pushes."""

    commit: str
    remote: str
    ref: str


def _destination(home: Path, state: GitState, runner: Optional[GitRunner]) -> Optional[_Destination]:
    """Where HEAD goes when nobody named a place; ``None`` when git's configuration points somewhere else."""

    def read(*args: str) -> str:
        result = _ask(home, args, runner)
        return result.stdout.strip() if result.ok else ""

    commit, branch = read("rev-parse", "--verify", "HEAD"), read("symbolic-ref", "--short", "-q", "HEAD")
    if not commit or not branch:
        return None
    if state.has_upstream:
        remote, ref = read("config", f"branch.{branch}.remote"), read("config", f"branch.{branch}.merge")
    else:
        remote, ref = _default_remote(home, runner), f"refs/heads/{branch}"
    elsewhere = read("config", f"branch.{branch}.pushRemote") or read("config", "remote.pushDefault")
    if remote in ("", ".") or not ref.startswith("refs/heads/") or elsewhere not in ("", remote):
        return None
    return _Destination(commit, remote, ref)


def outgoing_excluded(
    home: Path, state: GitState, runner: Optional[GitRunner] = None, destination: Optional[_Destination] = None
) -> Optional[List[str]]:
    """The paths outside the allowlist that any unpushed commit adds or changes; ``None`` when git cannot say.

    Every commit is read, not the end state: a file added and removed again still reaches the remote's
    history. A removal alone publishes nothing. A merge counts only for what it changed itself.
    """
    tip = destination.commit if destination else "HEAD"
    published = f"--remotes={destination.remote}" if destination else "--remotes"
    scope = [tip, "--not", state.upstream] if state.has_upstream else [tip, "--not", published]
    result = _git(
        home, ["log", "-c", "--root", "--format=", "--name-only", "--no-renames", "--diff-filter=d", "-z", *scope], runner
    )
    if not result.ok:
        return None
    paths = {path.lstrip("\n") for path in result.stdout.split("\0")} - {""}
    return sorted(path for path in paths if not layout.is_allowed_memory_path(path))


def _overlaps(path: str, other: str) -> bool:
    return path == other or path.startswith(f"{other}/") or other.startswith(f"{path}/")


def _untracked_paths(home: Path, runner: Optional[GitRunner]) -> List[str]:
    result = _git(home, ["ls-files", "--others", "--exclude-standard", "-z"], runner)
    if not result.ok:
        raise SyncError(f"git ls-files failed: {result.output}")
    return [path for path in result.stdout.split("\0") if path]


def _kept_lines(remaining: Sequence[str]) -> Tuple[str, ...]:
    if not remaining:
        return ()
    return (f"memory pull: {len(remaining)} untracked path(s) left in place: {', '.join(remaining)}",)


def disable(home: Path) -> Outcome:
    """Remove the marker; the repository and its history stay in place."""
    home = _home(home)
    path = marker_path(home)
    if path.exists():
        path.unlink()
        return Outcome("disabled", True, (f"Removed {path}; syncing is disabled for this home.",))
    return Outcome("already_disabled", True, ("Syncing is already disabled for this home.",))


# --- the publication boundary -----------------------------------------------


def select_paths(home: Path, runner: Optional[GitRunner] = None) -> Tuple[List[str], List[str]]:
    """Split what ``git status`` reports inside the allowlisted tiers into (selected, outside).

    The query is limited to the layout's tier patterns plus the ignore file
    and the marker, so nothing elsewhere in the tree is ever a candidate; and
    every candidate is checked against :func:`layout.is_allowed_memory_path`,
    so a widened ignore file cannot smuggle a tier's unsynced subdirectory in.
    """
    pathspecs = [GITIGNORE_FILE, MARKER_FILE, *(f":(glob){tier.pattern}/**" for tier in layout.TIERS)]
    # A capture that was killed can leave its staging file behind; it is nobody's memory.
    paths = [path for path in _status_paths(home, runner, pathspecs) if not _STAGING_FILE.search(path)]
    selected = sorted(path for path in paths if layout.is_allowed_memory_path(path))
    outside = sorted(path for path in paths if not layout.is_allowed_memory_path(path))
    return selected, outside


def changed_paths(home: Path, runner: Optional[GitRunner] = None) -> List[str]:
    """Every path ``git status`` reports anywhere in the tree, untracked files one by one.

    The whole-tree readout behind :attr:`GitState.dirty`, as paths: what ``pull``
    refuses to fast-forward over, whether or not the allowlist selects it.
    """
    return _status_paths(home, runner)


def staged_paths(home: Path, runner: Optional[GitRunner] = None) -> List[str]:
    """Every path the index differs in from HEAD (or from the empty tree before the first commit)."""
    result = _git(home, ["diff", "--cached", "--name-only", "-z"], runner)
    if not result.ok:
        raise SyncError(f"git diff --cached failed: {result.output}")
    return [path for path in result.stdout.split("\0") if path]


def committed_paths(home: Path, runner: Optional[GitRunner] = None) -> List[str]:
    """The paths HEAD's commit touched."""
    result = _git(home, ["show", "--format=", "--name-only", "-z", "HEAD"], runner)
    if not result.ok:
        raise SyncError(f"git show failed: {result.output}")
    return [path for path in result.stdout.split("\0") if path]


def resolve_agent(explicit: Optional[str] = None, env: Optional[Mapping[str, str]] = None) -> str:
    """The name a commit is published under: the caller's, else the environment's, else ``unknown``."""
    if explicit:
        return explicit
    source: Mapping[str, str] = os.environ if env is None else env
    for name in (ENV_AGENT, *_AGENT_FALLBACK_ENV):
        value = source.get(name)
        if value:
            return value
    return UNKNOWN_AGENT


def commit_message(file_count: int, agent: str, *, now: Optional[dt.datetime] = None) -> str:
    host = socket.gethostname().split(".")[0] or "host"
    today = (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%d")
    return f"memory: {agent}@{host} {today} ({file_count} files)"


def _publish(
    home: Path,
    *,
    agent: Optional[str],
    runner: Optional[GitRunner],
    env: Optional[Mapping[str, str]],
    hold: Optional[Callable[[str], bool]] = None,
) -> Outcome:
    selected, outside = select_paths(home, runner)
    if outside:
        return Outcome(
            "outside_allowlist",
            False,
            (
                f"memory publish: refusing to commit; {len(outside)} path(s) inside a memory tier fall outside "
                f"the sync allowlist (a never-synced name such as keys/, or a widened {GITIGNORE_FILE}): "
                f"{', '.join(outside)}",
            ),
        )
    held = tuple(path for path in selected if hold is not None and hold(path))
    selected = [path for path in selected if path not in held]
    preserved = tuple(sorted(set(staged_paths(home, runner)) - set(selected) - set(held)))
    lines: List[str] = []
    if held:
        lines.append(
            f"memory publish: {len(held)} path(s) another agent wrote left for it to publish: {', '.join(held)}"
        )
    if preserved:
        lines.append(
            f"memory publish: {len(preserved)} staged path(s) outside the allowlist left staged and "
            f"uncommitted: {', '.join(preserved)}"
        )
    if not selected:
        lines.append("memory publish: no memory changes to commit.")
        return Outcome("nothing_to_commit", True, tuple(lines), (), preserved, held=held)

    message = commit_message(len(selected), resolve_agent(agent, env))
    with _pathspec_file(selected) as pathspec:
        added = _git(home, ["--literal-pathspecs", "add", *_from_file(pathspec)], runner)
        if not added.ok:
            return Outcome("commit_failed", False, (*lines, f"memory publish: git add failed: {added.output}"), held=held)
        committed = _git(home, ["--literal-pathspecs", "commit", "--quiet", "-m", message, *_from_file(pathspec)], runner)
    if not committed.ok:
        return Outcome("commit_failed", False, (*lines, f"memory publish: git commit failed: {committed.output}"), held=held)
    published = committed_paths(home, runner)
    stray = sorted(path for path in published if not layout.is_allowed_memory_path(path))
    if stray:
        raise SyncError(f"memory publish: HEAD commits paths outside the allowlist: {', '.join(stray)}")
    lines.append(f"memory publish: committed {len(published)} file(s).")
    return Outcome("committed", True, tuple(lines), tuple(published), preserved, held=held)


def _deliver(
    home: Path,
    published: Outcome,
    state: GitState,
    lines: List[str],
    runner: Optional[GitRunner],
    receipt: Optional[GitignoreReceipt] = None,
    destination: Optional[_Destination] = None,
) -> Outcome:
    if state.fetch_failed:
        if credential_helper_blocked(state.fetch_output):
            return _helper_blocked(lines, published, receipt)
        failure = _fetch_failure(state, "memory push")
        lines.append(f"{failure.lines[0]} The commit remains local.")
        return Outcome(failure.status, False, tuple(lines), published.committed, published.preserved, receipt,
                       held=published.held)
    if state.has_upstream and not state.ahead:
        lines.append("memory push: remote already up to date.")
        return Outcome("up_to_date", True, tuple(lines), published.committed, published.preserved, receipt,
                       held=published.held)
    result = _push_exactly(home, state, destination, runner) if destination else _push_remote(home, state, runner)
    if not result.ok:
        if credential_helper_blocked(result.output):
            return _helper_blocked(lines, published, receipt)
        what = "timed out" if result.timed_out else "was rejected"
        lines.append(f"memory push: the push {what}; the commit remains local. {result.output}".rstrip())
        status = "push_timed_out" if result.timed_out else "push_failed"
        return Outcome(status, False, tuple(lines), published.committed, published.preserved, receipt,
                       held=published.held)
    lines.append("memory push: delivered to the remote.")
    return Outcome("pushed", True, tuple(lines), published.committed, published.preserved, receipt,
                       held=published.held)


def _push_exactly(
    home: Path, state: GitState, destination: _Destination, runner: Optional[GitRunner]
) -> GitResult:
    """Push the inspected commit to its one branch, whatever else the configuration would send along."""
    result = _git(
        home,
        ["push", "--quiet", "--no-follow-tags", "--recurse-submodules=no", destination.remote,
         f"{destination.commit}:{destination.ref}"],
        runner,
        timeout=NETWORK_TIMEOUT_SECONDS,
    )
    if result.ok and not state.has_upstream:
        upstream = f"{destination.remote}/{destination.ref[len('refs/heads/'):]}"
        _git(home, ["branch", "--quiet", f"--set-upstream-to={upstream}"], runner)
    return result


def _push_remote(home: Path, state: GitState, runner: Optional[GitRunner]) -> GitResult:
    if state.has_upstream:
        return _git(home, ["push", "--quiet"], runner, timeout=NETWORK_TIMEOUT_SECONDS)
    remote = _default_remote(home, runner)
    branch = _current_branch(home, runner)
    return _git(home, ["push", "--quiet", "-u", remote, branch], runner, timeout=NETWORK_TIMEOUT_SECONDS)


def credential_helper_blocked(output: str) -> bool:
    """Does this git failure carry the blocked-credential-helper signature?

    The one detector: ``doctor`` and ``status`` read fetch output through it too.
    git falls back to prompting when a helper hands it nothing, and under a
    sandbox that prompt has no terminal to read from either. Both halves are
    required, and the second must come from the helper: a prompt failure on
    its own is what any host without usable credentials looks like, down to
    the errno text macOS appends to it.
    """
    lowered = output.lower()
    if not any(prompt in lowered for prompt in _CREDENTIAL_PROMPT_FAILURES):
        return False
    return any(tell in lowered for tell in _SANDBOXED_HELPER_TELLS)


def _helper_blocked(
    lines: List[str], published: Outcome, receipt: Optional[GitignoreReceipt]
) -> Outcome:
    lines.append(_HELPER_BLOCKED_LINE)
    return Outcome(
        "credential_helper_blocked", False, tuple(lines), published.committed, published.preserved, receipt,
        held=published.held,
    )


def _fetch_failure(state: GitState, verb: str) -> Outcome:
    if state.fetch_timed_out:
        return Outcome("fetch_timed_out", False, (f"{verb}: the fetch timed out; {state.fetch_output}".rstrip(),))
    return Outcome("fetch_failed", False, (f"{verb}: the fetch failed; {state.fetch_output}".rstrip(),))


# --- helpers ----------------------------------------------------------------


def _git(
    cwd: Path, args: Sequence[str], runner: Optional[GitRunner], *, timeout: Optional[float] = None
) -> GitResult:
    return (runner or run_git)(args, cwd=cwd, timeout=timeout)


def _ask(home: Path, args: Sequence[str], runner: Optional[GitRunner]) -> GitResult:
    """Run git where a failure is itself an answer, such as no upstream; a git that did not start gives none.

    Every step that picks a branch or a remote, or decides to create one, asks this way: a guess in place
    of the answer publishes to the wrong place.
    """
    result = _git(home, args, runner)
    if not result.started:
        raise SyncError(result.output)
    return result


def _home(value: Path) -> Path:
    return Path(value).expanduser().absolute()


def _require_repo(home: Path, runner: Optional[GitRunner]) -> None:
    if not _ask(home, _IS_REPO, runner).ok:
        raise SyncError(f"{MARKER_FILE} is present, but {home} is not a git repository")
    _require_root(home, runner)


def _require_root(home: Path, runner: Optional[GitRunner]) -> None:
    root = _root(_ask(home, _TOPLEVEL, runner))
    if root is None:
        raise SyncError(f"{home} is not inside a git worktree")
    if root.resolve() != home.resolve():
        raise SyncError(
            f"root mismatch: {home} is inside the git worktree {root}; "
            "a memory home must be the root of its own repository"
        )


def _status_paths(home: Path, runner: Optional[GitRunner], pathspecs: Sequence[str] = ()) -> List[str]:
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all"]
    if pathspecs:
        args += ["--", *pathspecs]
    result = _git(home, args, runner)
    if not result.ok:
        raise SyncError(f"git status failed: {result.output}")
    return _parse_status_z(result.stdout)


def _status_porcelain(home: Path, runner: Optional[GitRunner]) -> str:
    result = _git(home, ["status", "--porcelain"], runner)
    if not result.ok:
        raise SyncError(f"git status failed: {result.output}")
    return result.stdout.strip()


def _has_remote(home: Path, runner: Optional[GitRunner]) -> bool:
    result = _ask(home, ["remote"], runner)
    return result.ok and bool(result.stdout.strip())


def _default_remote(home: Path, runner: Optional[GitRunner]) -> str:
    result = _ask(home, ["remote"], runner)
    remotes = [line.strip() for line in result.stdout.splitlines() if line.strip()] if result.ok else []
    return remotes[0] if remotes else DEFAULT_REMOTE


def _upstream(home: Path, runner: Optional[GitRunner]) -> str:
    result = _ask(home, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], runner)
    return result.stdout.strip() if result.ok else ""


def _current_branch(home: Path, runner: Optional[GitRunner]) -> str:
    result = _ask(home, ["branch", "--show-current"], runner)
    return result.stdout.strip() if result.ok and result.stdout.strip() else "HEAD"


def _is_non_empty(path: Path) -> bool:
    return path.exists() and any(path.iterdir())


def _parse_status_z(data: str) -> List[str]:
    """Paths from ``git status --porcelain=v1 -z``; a rename or copy contributes both of its paths.

    The ``R``/``C`` marker sits in the index column for a staged move and in the
    worktree column for one git detects in the tree (an intent-to-add move); either
    way the record carries the source path as the next NUL-separated field.
    """
    paths: List[str] = []
    fields = data.split("\0")
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if (entry[0] in "RC" or entry[1] in "RC") and index < len(fields) and fields[index]:
            paths.append(fields[index])
            index += 1
    return paths


def _from_file(pathspec: Path) -> List[str]:
    return [f"--pathspec-from-file={pathspec}", "--pathspec-file-nul"]


class _pathspec_file:
    """A NUL-separated pathspec file for ``--pathspec-from-file``, removed on exit."""

    def __init__(self, paths: Iterable[str]) -> None:
        self._paths = list(paths)
        self._path: Optional[Path] = None

    def __enter__(self) -> Path:
        handle = tempfile.NamedTemporaryFile("wb", prefix="agent-memory-pathspec-", delete=False)
        with handle:
            handle.write("\0".join(self._paths).encode("utf-8", "surrogateescape"))
        self._path = Path(handle.name)
        return self._path

    def __exit__(self, *_: object) -> None:
        if self._path is not None:
            try:
                self._path.unlink()
            except OSError:
                pass


def _with(outcome: Outcome, *, lines: Sequence[str], receipt: Optional[GitignoreReceipt]) -> Outcome:
    return Outcome(outcome.status, outcome.ok, tuple(lines), outcome.committed, outcome.preserved, receipt)


def _indent(lines: Iterable[str]) -> List[str]:
    return [f"    {line}" for line in lines]

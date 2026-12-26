# SPDX-FileCopyrightText: 2026 Kiloloop
# SPDX-License-Identifier: Apache-2.0
"""File locks: one per memory home for writers, and the polling flock the sync lock shares.

The home lock serializes whoever rewrites a tracked memory file in place:
``capture``, which reads the decision log and replaces it, and the moments a
sync moves the working tree. It is held for that step only, never across a
whole sync. flock belongs to the open file, so the kernel releases it when
the holder exits, however it exits; the lock file itself stays in the home,
outside the sync allowlist.
"""

from __future__ import annotations

import os
import random
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import layout

try:
    import fcntl
except ImportError:  # pragma: no cover - no flock here; writers are not serialized
    fcntl = None  # type: ignore[assignment]

#: The longest a sync can hold the home lock is a rebase and its abort, 30 s each; wait past that.
HOME_LOCK_WAIT_SECONDS: float = 90


class LockBusy(Exception):
    """Another process kept the lock for the whole wait."""


@contextmanager
def home_lock(home: Path) -> Iterator[None]:
    """Hold ``home``'s writer lock. :class:`LockBusy` when it stays taken, ``OSError`` when it cannot be locked."""
    if fcntl is None:  # pragma: no cover
        yield
        return
    fd = _open(home / layout.LOCK_FILE)
    try:
        if not flock_within(fd, HOME_LOCK_WAIT_SECONDS, poll=0.02):
            raise LockBusy(f"another agent-memory process held {home} for {HOME_LOCK_WAIT_SECONDS:g}s")
        yield
    finally:
        os.close(fd)


def flock_within(fd: int, seconds: float, *, poll: float) -> bool:
    """Take an exclusive flock on ``fd``, retrying about every ``poll`` seconds; False once ``seconds`` have passed."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
        time.sleep(poll * random.uniform(0.5, 1.5))


def _open(path: Path) -> int:
    flags = os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        return os.open(path, flags | os.O_RDWR, 0o666)
    except PermissionError:
        # Another user of a shared home created it; flock needs no write access.
        return os.open(path, (flags & ~os.O_CREAT) | os.O_RDONLY)

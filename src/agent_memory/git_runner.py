# SPDX-FileCopyrightText: 2026 Kiloloop
# SPDX-License-Identifier: Apache-2.0
"""Run git for the sync engine.

Every git invocation goes through one :class:`GitRunner`, so tests can record
calls or script answers without a repository, and the network verbs can carry
a timeout the default runner enforces. The runner never interprets git's
output; that is the engine's job.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Protocol, Sequence

#: Exit codes the default runner synthesizes when git did not finish or did not start.
EXIT_TIMEOUT = 124
EXIT_NOT_STARTED = 126
EXIT_NOT_FOUND = 127


@dataclass(frozen=True)
class GitResult:
    """What one git invocation returned."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    #: False when git did not run at all; ``stderr`` then says why. The exit code alone cannot
    #: tell, because git passes on a hook's own 126 or 127.
    started: bool = True

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def timed_out(self) -> bool:
        return self.returncode == EXIT_TIMEOUT

    @property
    def output(self) -> str:
        """stdout and stderr together, stripped: the text for a message."""
        return "\n".join(part for part in (self.stdout, self.stderr) if part).strip()


class GitRunner(Protocol):
    """Run ``git`` with ``args`` in ``cwd``; ``timeout`` is seconds or ``None``."""

    def __call__(self, args: Sequence[str], *, cwd: Path, timeout: Optional[float] = None) -> GitResult: ...


def run_git(
    args: Sequence[str], *, cwd: Path, timeout: Optional[float] = None, env: Optional[Mapping[str, str]] = None
) -> GitResult:
    """The default runner: a subprocess, output captured, timeouts enforced; ``env`` replaces the environment.

    A git that cannot be started is a result too, never an exception.
    """
    command = ["git", *args]
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            timeout=timeout,
            env=env,
        )
    except OSError as exc:
        # subprocess names the working directory in the error when that, not git, is what failed.
        if exc.filename == str(cwd):
            return GitResult(EXIT_NOT_STARTED, "", f"git: cannot run in {cwd}: {exc.strerror}", started=False)
        if isinstance(exc, FileNotFoundError):
            return GitResult(EXIT_NOT_FOUND, "", "git: command not found", started=False)
        return GitResult(EXIT_NOT_STARTED, "", f"git: could not be started: {exc.strerror or exc}", started=False)
    except subprocess.TimeoutExpired:
        return GitResult(EXIT_TIMEOUT, "", f"git {' '.join(args)}: timed out after {timeout:g}s")
    return GitResult(completed.returncode, completed.stdout, completed.stderr)

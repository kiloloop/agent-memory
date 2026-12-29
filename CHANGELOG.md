# Changelog

All notable changes to agent-memory are documented in this file. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 0.1.7 - 2026-12-29

### Fixed

- `enable` stops when an environment variable names another home than the repository's binding ([sync](docs/commands.md#sync)).
- `enable` names the home it used in its report ([sync](docs/commands.md#sync)).
- `clone` checks out `main`, or fails, when the remote's default branch is missing ([sync](docs/commands.md#sync)).
- `push` and `pull` say why git could not be started, instead of ending in a traceback ([sync](docs/commands.md#sync)).

## 0.1.6 - 2026-12-26

### Fixed

- `capture` keeps every decision it reports as saved, however many agents save at once or while a sync runs ([capture](docs/commands.md#capture-and-recall)).
- `pull` and `push` merge Markdown notes two machines both changed, so machines that each saved no longer block each other ([sync](docs/commands.md#sync)).
- `push` updates and retries when another machine pushes first ([sync](docs/commands.md#sync)).
- `startup --pull` and `pull --agent` deliver commits an earlier sync could not push ([sync](docs/commands.md#sync)).
- `doctor` reports a diverged home, an unfinished git operation and changes that block the sync as errors, not "No issues found" ([doctor](docs/commands.md#doctor)).

## 0.1.5 - 2026-11-02

### Added

- An `agent-memory` skill teaches agents when to recall, capture, archive and sync, matched to its release ([skill](skills/agent-memory/README.md)).
- Python 3.14 is declared in the package classifiers; CI has tested it since 0.1.4 ([pyproject](pyproject.toml)).

### Changed

- `setup` no longer writes a workflow skill into the repository and leaves an existing copy as it is ([setup](docs/commands.md#setup)).

## 0.1.4 - 2026-10-26

### Fixed

- `pull` and `push` sync one at a time per home and never abort a rebase they did not start ([sync](docs/commands.md#sync)).
- `pull` with only unpushed commits no longer also reports "already synced" ([sync](docs/commands.md#sync)).
- `startup --pull` no longer publishes a debrief or event another agent wrote ([startup](docs/commands.md#startup)).
- `pull` and `push` update past untracked files the incoming commits do not touch, so SessionStart keeps pulling ([sync](docs/commands.md#sync)).
- `doctor` on Python 3.14 reports a debrief record it cannot inspect as unreadable, not as an irregular file ([doctor](docs/commands.md#doctor)).
- `enable` starts a new memory repository on `main` even where git's `init.defaultBranch` is `master` ([sync](docs/commands.md#sync)).

## 0.1.3 - 2026-09-29

### Fixed

- `pull`, `push`, and SessionStart sync can resolve homes with local memory changes behind upstream ([sync](docs/commands.md#sync)).

## 0.1.2 - 2026-09-17

### Added

- `status --json` prints the readout as one object, with an `ok` flag and a `prerequisites` block ([status](docs/commands.md#status)).

### Fixed

- `status` and `doctor` exit non-zero with a reason code when a prerequisite such as git fails ([prerequisites](docs/commands.md#prerequisites)).
- `doctor` and `status --fetch` name a sandbox-blocked credential helper, not an unreachable remote ([doctor](docs/commands.md#doctor)).

## 0.1.1 - 2026-09-12

### Added

- `event write` publishes one org-memory event under `org-memory/events/`, never replacing a published record ([event](docs/commands.md#event-write)).
- A `v*` tag attaches the built sdist and wheel to the GitHub Release ([releases](https://github.com/kiloloop/agent-memory/releases)).

### Fixed

- A nested `.gitignore` or `.oacp-memory-repo` no longer blocks `pull`; the allowlist anchors both names to the home root ([sync](docs/commands.md#sync)).
- `enable` retires superseded lines when it updates a home's `.gitignore`, and the receipt names them ([sync](docs/commands.md#sync)).
- `doctor` scopes its working-tree row to the allowlist: memory changes read DIRTY, and changes elsewhere are named as outside it ([doctor](docs/commands.md#doctor)).
- `push` and `doctor` keep both paths of a rename git detects in the working tree; the source path was previously misread ([sync](docs/commands.md#sync)).
- `push` names a credential helper a sandbox blocked as its own failure, with the remedy, instead of reporting it as a rejected push ([sync](docs/commands.md#sync)).

## 0.1.0 - 2026-09-06

### Added

- The `agent-memory-cli` distribution installs the `agent-memory` command, with no runtime dependencies ([Quick Start](README.md#quick-start)).
- `agent-memory init` builds the two-tier memory home from bundled templates and binds a repository ([init](docs/commands.md#init)).
- Home resolution follows a fixed precedence; an ancestor it cannot inspect is an error, not a fall-through ([status](docs/commands.md#status)).
- `agent-memory setup claude|codex` installs the runtime's session-start hook and memory workflow file ([setup](docs/commands.md#setup)).
- `agent-memory startup` prints the session-start read manifest: the memory files in order, never their content ([startup](docs/commands.md#startup)).
- `capture` records one decision; `recall` prints the manifest's files, cut at a character budget ([recall](docs/commands.md#capture-and-recall)).
- `debrief write` publishes a session debrief atomically, never replacing a published record ([debrief](docs/commands.md#debrief-write)).
- `archive` and `restore` move a memory file in and out of `memory/archive/`, following no symlink ([archive](docs/commands.md#archive-and-restore)).
- `enable`, `clone`, `pull`, `push` and `disable` operate a memory home as its own git repository ([sync](docs/commands.md#sync)).
- A memory commit carries only the paths the sync allowlist selects; `keys/` is refused at any depth ([sync](docs/commands.md#sync)).
- `status` reports which home resolved, whether its layout is in place and where sync stands ([status](docs/commands.md#status)).
- `doctor` checks the debrief store and the sync repository; it reads no memory content and repairs nothing ([doctor](docs/commands.md#doctor)).
- A `v*` tag publishes the distribution to PyPI with build attestations ([PyPI](https://pypi.org/project/agent-memory-cli/)).

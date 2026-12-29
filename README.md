# agent-memory

Shared memory for Claude Code and Codex, across sessions, projects and machines.

Claude Code and Codex don't read each other's notes. agent-memory gives them one
folder of Markdown files, outside your repositories, that both read when a
session starts and add to as you decide things. You own the folder. There is no
database, server or account.

![One note reaching three groups of readers. Between agents: Codex and Claude Code. Between projects: api, web and docs. Between machines: a laptop, a desktop and a cloud VM, through your private git repository.](https://raw.githubusercontent.com/kiloloop/agent-memory/main/docs/images/one-folder-three-ways.gif)

- **Between agents.** What Codex saves today, Claude Code reads in its next
  session. It works the other way too.
- **Between projects.** Both agents read the rules in `org-memory/` in every
  project.
- **Between machines.** Turn on git sync, and each new session sends the notes
  waiting on its machine and fetches the rest. Run `agent-memory push` before you
  switch machines.

[Website](https://kiloloop.com/agent-memory/) ·
[Guide: share memory between Claude Code and Codex](https://kiloloop.com/agent-memory/claude-code-and-codex/) ·
[Command reference](https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md) ·
[Changelog](https://github.com/kiloloop/agent-memory/blob/main/CHANGELOG.md)

## Is this the right tool for you?

| You want | Use |
| --- | --- |
| Notes for one repository that all its readers may see | `AGENTS.md` or `CLAUDE.md`; no tool needed |
| Your own rules in every project, with Claude Code only, on one machine | `~/.claude/CLAUDE.md`; no tool needed |
| The same decisions in Claude Code **and** Codex, across projects or machines, as files you can review | **agent-memory** |
| Private notes about a public or shared repository, kept out of its history | **agent-memory** |
| Whole sessions recorded for you, or search over past work | A tool with a database or server; agent-memory does neither |

## Quick Start

You need Python 3.10 or newer. Sync needs git 2.25 or newer, and the
session-start hooks use Bash.

### With your coding agent

Paste this into Claude Code or Codex from your repository:

```text
Set up cross-session memory with agent-memory-cli from
https://pypi.org/project/agent-memory-cli/ and its source,
https://github.com/kiloloop/agent-memory.

Install with Python 3.10+. Unless I name others, use ~/agent-memory as the
home and this repository's folder name as the project.

If that home already exists, check it before you initialize:
- Run `agent-memory status --home <home>`. If it says `marker: present`, sync
  is on and this project's notes would be published to that remote. Stop and
  ask me first.
- If `projects/` in it already has that project name and this repository isn't
  bound to it, use an unused name such as owner-repo, so projects don't mix.

Initialize and bind this repository, and git-ignore the binding. Set up my
runtime's hook and install the source's skills/agent-memory skill. Report
conflicts; don't overwrite.

Show status and doctor, and tell me the home and project name you used. If I
have given you a decision, capture it with its reason and runtime; otherwise
skip that. Next session here, recall context and report any truncation or
sync warning.

Leave sync off until I give you an empty private remote. Before you enable it,
tell me that each session start then tries to commit and push uncommitted notes.
```

### Manually

1. **Once per machine**, install the command and the skill. The package is
   `agent-memory-cli`; the command is `agent-memory`. The skill tells your agent
   when to read and when to save.

   ```bash
   uv tool install agent-memory-cli
   git clone https://github.com/kiloloop/agent-memory.git agent-memory-source
   mkdir -p ~/.claude/skills ~/.agents/skills
   cp -R agent-memory-source/skills/agent-memory ~/.claude/skills/
   cp -R agent-memory-source/skills/agent-memory ~/.agents/skills/
   ```

   Without uv, run `python -m pip install agent-memory-cli` instead of the first
   line. The first `cp` is for Claude Code and the second is for Codex.

2. **Once per repository**, bind it to the folder and install the session-start
   hook for each agent you use. Replace `my-app` with a name that no other project
   in the folder has, and use the same name for this project on every machine. Run
   this from the repository root:

   ```bash
   agent-memory init --home "$HOME/agent-memory" --project my-app --repo .
   git check-ignore -q .agent-memory.json || printf '\n/.agent-memory.json\n' >> .gitignore
   agent-memory setup claude
   agent-memory setup codex
   agent-memory status
   ```

   Trust the project when your agent asks. Codex also skips the hook until you
   approve it in `/hooks`. If `AGENT_MEMORY_HOME` or `OACP_HOME` is set, unset it
   or point it at this folder, because it overrides the binding.

3. **Try it.** Save a decision, then read it back:

   ```bash
   agent-memory capture "Use SQLite for the cache." --why "no daemon" --agent codex
   agent-memory recall
   ```

4. **Sync, if you want it.** Create an empty private repository. `enable` pushes
   your notes to it right away:

   ```bash
   agent-memory enable --remote git@github.com:YOUR_ORG/agent-memory-store.git
   ```

   On each other machine, do step 1, clone the folder, then do step 2 in each
   repository:

   ```bash
   agent-memory clone git@github.com:YOUR_ORG/agent-memory-store.git --home "$HOME/agent-memory"
   ```

   From then on, **starting a session commits and pushes the notes that are
   waiting**, so keep secrets out of the folder. It leaves out events and debriefs
   that another agent wrote. Run `agent-memory push` before you switch machines to
   send everything.

## How It Works

### The files

```text
~/agent-memory/
├── projects/
│   └── my-app/memory/         read only in this project
│       ├── project_facts.md   what stays true about the project
│       ├── decision_log.md    what was decided, and why
│       ├── open_threads.md    unfinished work, and who has it
│       ├── known_debt.md      problems left for later
│       └── archive/           retired files
└── org-memory/                read in every project
    ├── recent.md              what is going on across your projects
    ├── decisions.md           decisions that cover every project
    ├── rules.md               rules every agent should follow
    ├── events/                dated records of a decision, event or rule
    └── debriefs/              session summaries
```

`recall` prints the seven `.md` files in this order. It never prints `archive/`,
`events/` or `debriefs/`; an agent opens one of those files by name when the work
needs it.

`capture` writes to `decision_log.md`. You and your agent edit the other files
directly. To change a decision, capture a new one and leave the old entry as it
is.

The layout comes from [OACP](https://github.com/kiloloop/oacp). You don't need
OACP to use it.

### A session

![Codex runs agent-memory capture to save "Use SQLite for the cache", the decision lands in the decision log, and Claude Code finds it with agent-memory recall in its next session.](https://raw.githubusercontent.com/kiloloop/agent-memory/main/docs/images/follow-one-decision.gif)

| When | What happens |
| --- | --- |
| It starts | The hook syncs the folder if you've set a remote, then lists the seven files without their contents. Your agent runs `recall` to read them. |
| You work | Your agent runs `capture` when you decide something a later session should know. |
| Before you stop | Your agent updates the open threads and known debt, and runs `push` if you sync. |

Nothing is recorded in the background. A note exists because you or your agent
wrote it down.

### Sync

- `push` and `pull --agent NAME` commit only memory files. The `keys/` folder and
  the receipts from `setup` stay on each machine.
- When two machines change the same Markdown note, sync merges it and keeps what
  each one added. If both rewrote the same line, it keeps both versions and names
  the file so you can tidy it.
- A conflict in any other file stops the sync, names the file and keeps your
  commit.
- If a push fails, the commit stays on your machine. The next session start tries
  again, or you can run `agent-memory push`.

The [sync reference][sync] has the details.

### Which folder is used

The first match wins: `--home`, `AGENT_MEMORY_HOME`, `OACP_HOME`, the nearest
`.agent-memory.json` at or above the working directory, an OACP workspace marker,
then `~/agent-memory`. `agent-memory status` prints the folder and the rule that
chose it.

## Commands

| To | Run |
| --- | --- |
| Create the folder and bind a repository | [`init`][init], [`org init`][init] |
| Install the session-start hook | [`setup claude`][setup], [`setup codex`][setup] |
| List the files, or print them | [`startup`][startup], [`recall`][capture-and-recall] |
| Save a decision | [`capture`][capture-and-recall] |
| Publish a session summary or an event | [`debrief write`][debrief-write], [`event write`][event-write] |
| Retire a file, or bring it back | [`archive`][archive-and-restore], [`restore`][archive-and-restore] (not on Windows) |
| Sync | [`enable`][sync], [`clone`][sync], [`pull`][sync], [`push`][sync], [`disable`][sync] |
| Check the folder and its sync | [`status`][status], [`doctor`][doctor] |

## Limits

- It is pre-alpha. The first release was in September 2026.
- Notes help only if they're written and read. The skill tells your agent when,
  but nothing forces it.
- There is no search, and there are no embeddings. `recall` prints the same files
  every time.
- `recall` stops at 8,000 characters and says so. Raise the limit with
  `--max-chars`.

If you stop using it, you still have a folder of Markdown files.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
make test
make preflight
```

`test` runs the suite against the source. `preflight` is what CI runs: it lints,
builds, installs the wheel in a throwaway venv and runs the suite against it.

## License

Apache-2.0. See [LICENSE](https://github.com/kiloloop/agent-memory/blob/main/LICENSE).

[status]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#status
[doctor]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#doctor
[init]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#init
[sync]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#sync
[archive-and-restore]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#archive-and-restore
[setup]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#setup
[startup]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#startup
[capture-and-recall]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#capture-and-recall
[debrief-write]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#debrief-write
[event-write]: https://github.com/kiloloop/agent-memory/blob/main/docs/commands.md#event-write

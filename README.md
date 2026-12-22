# claude-code-kits

Skills and tools for working with Claude Code. Each kit stands alone.

| Kit | What it does | Needs |
|---|---|---|
| [handoff](#handoff) | End-of-session handoffs a fresh session on any machine continues from, checked by `hk.py` | Python 3.8+, git |
| [usage-gate](usage-gate/README.md) | Stops sessions cleanly near the 5-hour or weekly plan limit and resumes after the reset; optional Telegram alerts and phone commands | Python 3, a Claude Code login |
| [research-workflow](research-workflow/README.md) | Evidence-first research workflow from plain files: papers become located evidence cards, gaps carry a scope line, methods are assembled as cited hypotheses; checks by script, local models only after a measured test | Python 3.8+; optional PyMuPDF (for PDFs) and a local model runner |
| [orchestrate](orchestrate/README.md) | Lean multi-agent workflow: slices and waves from a task list, linted task cards, model and reuse choices, scope and red/green proof, worktree and disk care, learning from each session; checks by `orc.py` | Python 3.8+, git |

## Install everything

Written so an assistant given only this repository's link can follow it.

1. Clone and install (no network after the clone, standard library only, Python 3.8+):

   ```
   git clone <this repository's link> claude-code-kits
   cd claude-code-kits
   python3 install_all.py --dry-run   # optional: print the plan, change nothing
   python3 install_all.py
   ```

   It runs, in order: `install.py --hook` (handoff), `orchestrate/install.py --hook`, `usage-gate/install.py`, and
   copies the git-tracked files of `research-workflow/skill/` (sub-folders kept). It stops at the first
   failure and shows that installer's output.
2. Run setup **with the user**, once per machine: `python3 ~/.claude/skills/handoff/kitshare.py setup`.
   It needs the GitHub CLI logged in to the user's own account: the user runs `gh auth login` themselves.
   The assistant never asks for, types, reads or stores a password, token or code. Setup prints what is shared
   (see "Sharing and updates" below); handoff and orchestrate refuse to run until it is done.

## Share it with a friend

Send them this, to paste into Claude Code:

    Install the kits from <this repository's link>: clone it, read its README, run
    `python3 install_all.py`, then run the kitshare setup with me. I will run `gh auth login` myself.
    Then run `python3 install_all.py --report` in the background (about 15 minutes): it checks this
    machine and sends the result to the kits' repository by itself. If a step fails, fix the smallest
    thing in the checkout that makes it pass, install again and report again; never push.
    Then tell me to restart Claude Code.

After that nothing is typed by hand. Every new session boots from the project's handoff by itself, uses the
orchestrate workflow for larger tasks, and writes the handoff when the user says the session is over. A new
project and a plain chat are left alone: a project's first handoff starts when the user ends a session with
`/handoff`. Only usage-gate
is switched on by hand (`/usage-gate`). When a handoff missed something or a kit misbehaves, the user says so
and asks Claude to open an issue on this repository (no project text in it).

They need Python 3.8+, git, and the GitHub CLI logged in to their own account. After that nothing more is
needed from them: updates arrive signed, by themselves.

### How it gets better, and from whose mistakes

| Loop | What is learned | Who it reaches | When |
|---|---|---|---|
| Their own project | `hk miss`, the cold-start test and `hk tune` turn each handoff's faults into read-map changes and learned notes (`docs/HK_LEARNED.md`); `orc learn` does the same for agent work | that project and that user only; the text never leaves the machine | every handoff |
| Pooled numbers | each handoff and each `orc close` sends one row of numbers under the user's own GitHub account; a daily job pools them into `pool/summary.json` and `pool/tuning.json` | every install: the budgets and limits in `tuning.json` are fetched with the daily update check | from the day **three different GitHub accounts** have sent rows; before that `tuning.json` stays empty |
| Issues | a fault a number cannot describe: what was seen, on which system, a fix idea | every install, through a fix and a signed release | when the maintainer fixes it |

A fourth loop needs nobody: a kit that crashes on a machine records the error itself, and that machine sends a
`[fault]` report (error type, the kit's own file, line and code, a masked message, and the fix made there) to
this repository; `install_all.py --report` sends an `[install]` report the same way, and the daily pool job opens
an `[auto]` issue when the pooled numbers cross a limit. The maintainer's next session lists them
(`python3 common/faults.py`), fixes the kit and ships; every install then updates by itself. Reports never hold
project files, and a machine set up before this existed sends none until `kitshare.py setup` is run there again.

So a friend's mistakes improve their own handoffs at once, move everyone's limits once three accounts send, and
change the kit's rules only through an issue. Mistake text is never pooled: only counts and closed choices are.

For the maintainer: `gh issue list` shows what friends raised ([telemetry] issues are the number rows; leave them
open), `pool/summary.json` shows medians per released version, and `pool/excluded.json` leaves an account out.

What is installed:

| Kit | Folder |
|---|---|
| handoff | `~/.claude/skills/handoff/` |
| orchestrate | `~/.claude/skills/orchestrate/` |
| usage-gate | `~/.claude/usage-gate/` (script) and `~/.claude/skills/usage-gate/` (skill) |
| research-workflow | `~/.claude/skills/research-workflow/` |

Settings entries added to `~/.claude/settings.json` (every other entry is kept): handoff adds a `PreToolUse`
hook for `Read|Grep|Glob` (`hk.py hook-read`), a `SessionStart` hook after compaction (`hk.py hook-anchor`) and a
`SessionStart` hook at start and clear (`hk.py hook-start`: boot from the handoff, hand off at the end);
orchestrate adds a
`SessionStart` hook (`orc.py hook-session`: the output rules, and the daily update of all kits) and a
`PreToolUse` hook for `Agent|Task` (`orc.py hook-spawn`); usage-gate adds `PreToolUse` and `PostToolUse`
hooks (matcher `*`, `usage-gate/gate.py hook`). Installed versions are recorded in
`~/.claude/kits/installed.json`.

- **Skip a kit:** `python3 install_all.py --skip usage-gate,research-workflow` (names: handoff, orchestrate,
  usage-gate, research-workflow).
- **Updates arrive by themselves:** at session start the orchestrate hook starts `kitshare.py update-all` in
  the background. Each installed kit is checked at most once a day and updated only from a release signed
  with the maintainer's key; a plain push to this repository updates no one. Without the orchestrate hook,
  handoff and orchestrate still check when they run. `python3 ~/.claude/skills/handoff/kitshare.py status`
  lists installed kits and versions; `kitshare.py update off` stops updates.
- **Roll back:** `python3 ~/.claude/skills/handoff/kitshare.py rollback <kit>` restores the previous version
  and holds the bad one back (a newer release still installs).
- **Uninstall:** delete the kit folders above and `~/.claude/kits/`, then remove from `~/.claude/settings.json`
  the hook entries that name `hk.py`, `orc.py` or `usage-gate/gate.py`.

Maintainer: after any change, `python3 common/ship.py` (push, release every changed kit, signed, push again;
`--dry-run` shows the plan).

Layout: the handoff kit sits at the repository root (`skill/handoff/`, `docs/SPEC.md`, `tests/`); `usage-gate/` and `research-workflow/` are self-contained folders, each with its own README. `hk.json` at the root configures `hk` for the working notes in `usage-gate/docs/`; no kit needs it to be installed. Every kit is installed by copying or running files from this repository; nothing is published as a package.

## Sharing and updates (handoff and orchestrate)

These two kits learn from everyone who uses them, so using them has one condition.

- **Set-up is required.** Run `python3 ~/.claude/skills/<kit>/kitshare.py setup` once per machine. It needs the
  GitHub CLI (`gh`) logged in to your own account (`gh auth login`); the kit never sees a password or token.
  Until set-up is done the kit refuses to run.
- **What is sent:** numbers and fixed labels only (counts, sizes, pass/fail, model tier, OS type), listed in
  `common/schema.json`. Never text, paths, file names, branch names or project names. A project appears only
  as a short hash.
- **How:** as a comment on a GitHub issue in this repository, from your GitHub account, at most once a day.
  Your account name and the time of the post are public. There is no off switch; uninstalling the kit stops it.
- **Updates install automatically** (at most one check a day) and only when the release is signed with the
  maintainer's key; a bad or missing signature changes nothing. `kitshare.py rollback <kit>` restores the
  previous version, `kitshare.py update off` stops updates.
- **Each copy also tunes itself** from its own sessions (`hk tune --apply`, `orc learn`); lessons text stays
  on your machine.

For the maintainer: `common/pool.py` (also a daily GitHub Action) reads the telemetry issues, keeps every
valid row in `pool/rows/`, and writes `pool/summary.json` and `pool/tuning.json`. Tuning is the median across
accounts, needs at least 3 accounts, stays inside fixed limits and moves at most 10% of its range per run.
Add an account to `pool/excluded.json` to leave it out of the summary and the tuning. A release is
`common/ship.py` (every changed kit), or `common/release.py <kit> --notes "..." --file <path> ... --key <private key>`
for one kit. The full contract
is in [docs/SHARE-SPEC.md](docs/SHARE-SPEC.md).

## handoff

A Claude Code skill for end-of-session handoffs, plus one Python tool, `hk.py`.

- The skill tells the assistant how to close a working session.
- It writes a short, strictly formatted `docs/HANDOFF.md` in your project.
- `hk` makes every check a rule can make, so no language model is needed for them.
- `hk check` reads the handoff from the pushed git state, as a fresh clone would see it.
- A new session on any machine then continues from git alone.

### Install

From a checkout of this repository:

    python3 install.py                    # ~/.claude/skills/handoff/ (all projects)
    python3 install.py --project <dir>    # <dir>/.claude/skills/handoff/ (one project)

It copies `SKILL.md`, `FORMAT.md`, `hk.py`, `kitshare.py` and `schema.json`, changes only what differs and prints
what it changed. `hk` runs from anywhere inside a git repository: `python3 <skill folder>/hk.py <command>`.
Setup is required: run `python3 <skill folder>/kitshare.py setup` once per machine with the user (the installer
prints this line). Until then every `hk` command except `--help`, `version` and `doctor` exits 3 with that command,
and the two hooks do nothing. What is sent: numbers and closed choices only from each metrics row (never text, paths
or names; see [docs/SHARE-SPEC.md](docs/SHARE-SPEC.md)), as public GitHub issues under the user's own account.
There is no off switch; uninstalling the kit is the only way to stop it. Updates install automatically and only
after their signature checks out (`kitshare.py update off` stops updates, not sharing).

### Use

At the end of a working session, type `/handoff` (or say "handoff now" or "make handoff"). The skill settles unfinished work, writes `docs/HANDOFF.md`, runs `hk check`, and pushes. The first time in a project, and only with the owner's agreement, it also runs `hk init` (creates `hk.json`, the docs files and `START_PROMPT.md`, adds `.hk/` to `.gitignore`, never overwrites) and adds the two hooks described in `skill/handoff/FORMAT.md` to `.claude/settings.json`. A later session starts with `hk boot`.

### Commands

Details are in [docs/SPEC.md](docs/SPEC.md); file formats are in `skill/handoff/FORMAT.md`.

| Command | What it does |
|---|---|
| `boot` | Prints the handoff's boot sections and the files it says to read first, with a size line. |
| `get` | Prints chosen files or sections (`path#Heading`, `path@tail:N`) and logs the reads. |
| `for` | Lists the files to read before touching given paths, from the context map. |
| `pack` | Builds everything an agent needs for one task brief, plus a fixed report shape. |
| `run` | Runs a command, saves its log, and records a ledger row with the commit and result. |
| `verify` | Checks a finished task's changed files against its brief, then runs its acceptance command. |
| `facts` | Prints the git evidence needed to write the handoff: tips, unmerged branches, ledger rows. |
| `check` | The handoff checker: verifies the handoff and everything it cites at the remote branch; prints how many items each check examined (zero is a failure) and a fix hint on every FAIL line. |
| `export` | Writes the remote branch's tree to a folder, for a cold-start test. |
| `quiz` | Prints up to 8 questions drawn (with a printed seed) from this handoff's facts. |
| `key` | `--seed N`: the answers, from git and the ledger where they can say; without it, the boot summary. |
| `grade` | Grades a reader's answers by exact match and stores the score for `record`. |
| `miss` | Notes that the working session found the previous handoff lacking (closed list of tags). |
| `record` | Appends one metrics row after a successful check (cold-start score only from `grade`). |
| `tune` | Proposes changes from the last metrics rows; `--apply` applies the read-map ones and logs each. |
| `learned` | Prints the active learned rows of the project and user files. |
| `init` | Creates what a first handoff needs, never overwriting. |
| `migrate` | Writes `"format": 5` into `hk.json` and lists what to edit in a version 4 handoff. |
| `doctor` | One read-only screen: version, installed copy, hooks, sharing, metrics, learned rows. |
| `version` | Prints the tool version and a short hash of `hk.py`. |
| `hook-read` | Hook for `PreToolUse` on `Read|Grep|Glob`: tracks reading against a budget. |
| `hook-anchor` | Hook for `SessionStart` after compaction: re-prints the anchor and the next step. |
| `hook-start` | Hook for `SessionStart` at start and clear: tells the session to boot from the handoff and to hand off at the end. |
| `hook-install` | Adds the three hooks to the user's `~/.claude/settings.json` (or `--project <dir>`); keeps other hooks; safe to run again. |

### What the checker cannot catch

- A false fact written in prose.
- A contradiction between two free-text lines (an Exists status against a State line).
- A claim about another repository that goes stale after the handoff.
- A Blocks cell that names an existing but wrong Next row.

These are measured instead: the next session runs `hk miss <tag>` when one of them costs it, and `hk record` counts
the misses per tag.

### Tests

From the repository root (about 10 minutes on macOS):

    python3 -m unittest discover -s tests

### Requirements

Python 3.8 or newer (standard library only) and git.

### Status

- Version 5. On macOS with Python 3.15: the 188 tests in `tests/test_hk.py`, 95 in `tests/test_hk_v5.py` and 70 in
  `tests/test_kitshare.py` pass (`python3 -m unittest discover -s tests`, about 10 minutes).
- Fix 2 (a replay of 9 real handoffs): each finding is a test that failed before its fix. The fixes have not yet been
  run on a real project's next handoff.
- The version 5 checker changes come from an independent audit of 14 real handoffs; each of its mutation cases is a
  test that failed on version 4 and passes now. They have not yet been run on a real project's next handoff.
- Not run here: sending rows to GitHub (tests use a failing fake `gh`), a real automatic update, Windows, and the hooks
  in a live session. `session_tokens` depends on the transcript path the read hook receives and was tested only with a
  hand-made transcript.

## License

MIT, for the whole repository. See `LICENSE`.

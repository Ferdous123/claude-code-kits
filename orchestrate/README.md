# orchestrate

A Claude Code skill plus one Python tool, `orc.py`, for multi-agent work that stays lean and provable.
The skill (`skill/SKILL.md`) holds the rules: one lead plans, briefs and merges; cheaper agents build
from task cards; scripts prove. `orc.py` makes every check a rule can make, so the rules are enforced
by code, not by memory: it groups tasks into slices and waves, picks the model and review per slice,
writes and lints cards, keeps an agent registry (reuse a warm agent or start fresh), counts review
rounds and escalates, checks scope and red/green tests, manages worktrees and disk, and learns local
settings from each session's numbers.

Standard library only, Python 3.8+. State lives in `.orc/` of the project (it ignores itself).

## Install

```
python3 orchestrate/install.py --dry-run          # print the plan, change nothing
python3 orchestrate/install.py                    # copy to ~/.claude/skills/orchestrate/
python3 orchestrate/install.py --project <dir>    # or to <dir>/.claude/skills/orchestrate/
python3 orchestrate/install.py --hook             # also add the PreToolUse spawn hook (idempotent)
```

The installer copies `SKILL.md`, `orc.py`, `common/kitshare.py` and `common/schema.json`. With
`--hook` it merges one `PreToolUse` entry for the `Agent|Task` tools into `settings.json`, keeping
every other hook. Then, in a project: `python3 ~/.claude/skills/orchestrate/orc.py doctor`.

## Commands

| Command | What it does |
|---|---|
| `plan` | Groups `.orc/tasks.json` into slices (overlapping Touch globs or same area; text similarity only suggests), waves by dependency, model and review per slice, parallel limit; writes `plan.json`. |
| `card <task\|slice>` | Writes a task card with every field pre-filled from the plan. |
| `lint <card>` | One line per problem: missing field, prose in Touch, whole large file in Read, Done-when without a command, no Stop conditions or Report shape, model not allowed. |
| `agent start\|done\|hold\|list\|pick` | Agent registry; `pick --card X` says `reuse <name>` or `fresh` with the reason. |
| `round <card> pass\|fail` | Counts rounds per card and model; second fail escalates, third on one model refuses. |
| `fable-ok <card>` | Records the owner's yes for Fable on one card (30 minutes). |
| `spawn-check --card X --model M` | Refuses a spawn: no plan, card not linted since its edit, Fable without a token, model below the card. |
| `decide`, `backlog add\|list` | Numbered, dated owner decisions and backlog items. |
| `verify <card>` | Changed files against Touch, then the Done-when commands; zero examined = `NOT RUN`. |
| `redgreen <card>` | Changed tests pass at head and fail with the code change undone (temporary worktree). |
| `wt new\|list\|clean`, `disk` | Worktrees under a disk floor; `clean` removes only merged and clean ones. |
| `merge-check` | Conflict markers in tracked files, then the merge checks from `orc.json`. |
| `report-check <file>` | Line and character limits of an agent report. |
| `doctor` | Disk, stale worktrees, running agents, usage-gate state, sharing, learned rows. |
| `close` | One metrics row per session; queues the numbers for the shared pool if sharing is set up. |
| `learn [--dry-run]` | Adjusts local settings inside hard limits and writes LEARNED rows with evidence. |
| `hook-spawn` | PreToolUse hook: blocks an Agent/Task spawn without a linted card or with a model the card does not allow; fails open. |

Settings: `orc.json` in the project root (all keys optional) > learned `.orc/settings.json` > pooled
tuning > default, always clamped to hard limits in code.

## Worked example

```
$ cat .orc/tasks.json   # [{"id":"parse","title":"csv parser","touch":["src/parse.py"],"kind":"build"}, ...]
$ orc plan              # table: slices, waves, model, review, parallel now; plan.json written
$ orc card parse        # docs/cards/parse.md, fields pre-filled
$ orc lint parse        # fill Read and Done-when until it passes
$ orc wt new S1 && orc agent start b1 --card parse --model sonnet
  ... spawn: "Read docs/cards/parse.md, do it, reply in its report shape." ...
$ orc agent done b1 --tokens 48000
$ orc verify parse && orc redgreen parse
$ orc merge-check       # then merge; orc wt clean
$ orc close && orc learn
```

## Status

Run here: the unit tests (`python3 -m unittest discover -s orchestrate/tests`, temporary git repos,
isolated `KITS_HOME`) on macOS, `orc.py --help`, and `install.py --dry-run`. The hook was tested by
feeding hook JSON on stdin, not live inside a Claude Code session. Not run: Windows, a real send of
shared rows, the self-update path of an installed copy.

## Limits

- Text similarity between tasks only suggests grouping; file overlap decides.
- Token counts come from what the lead records (`agent done --tokens`); unknown shows as `-`.
- `learn` changes only `max_parallel` locally (down by one, floor 1); other lessons are LEARNED rows.
- Lessons text stays on the machine; only numbers listed in `common/schema.json` are pooled.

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
python3 orchestrate/install.py --hook             # also add the spawn and session hooks (idempotent)
```

The installer copies `SKILL.md`, `OUTPUT_RULES.md`, `orc.py`, `common/kitshare.py` and
`common/schema.json`. With `--hook` it merges a `PreToolUse` entry for the `Agent|Task` tools and a
`SessionStart` entry (matcher `startup|resume|clear|compact`, timeout 10 s) into `settings.json`,
updating ours in place and keeping every other hook. Then, in a project: `python3 ~/.claude/skills/orchestrate/orc.py doctor`.

## Setup is required

Before first use, with the user: `python3 ~/.claude/skills/orchestrate/kitshare.py setup` (needs `gh`
logged in). Until it has finished once, every `orc` command except `--help`, `version`, `doctor`,
`hook-install` and `hook-session` prints how to set up and exits with code 3; a missing `kitshare.py`
or `schema.json` gives the same refusal and asks to reinstall the kit.

What is sent: one row per `orc close`, holding only the numbers listed for this kit in
`common/schema.json` (counts of cards, agents per model, fix rounds, checks, disk, settings) plus a
hashed repository id. Never text, paths, names or code. Rows go as public GitHub issues under the
user's own account, so the account name and post time are public. Updates install automatically.

There is no off switch. To stop sharing and updates, uninstall the kit (delete its skill folder and
the hook entry).

## Commands

| Command | What it does |
|---|---|
| `plan` | Groups `.orc/tasks.json` into slices (overlapping Touch globs or same area; text similarity only suggests), waves by dependency, model and review per slice, parallel limit (disk; 0 while the usage-gate soft limit is reached); writes `plan.json`. |
| `card <task\|slice>` | Writes a task card with every field pre-filled from the plan. |
| `lint <card>` | One line per problem: missing field, prose, braces, `..`, absolute path or a lone `**` in Touch, a large file named whole anywhere in Read, Done-when without a command or with a no-op (`echo`, `true`, `:`, a bare file name), empty Stop conditions, no Report shape, model not allowed, Effort missing or not low\|medium\|high or `high` on a mechanical card, no Output rules. |
| Card fields | `Effort` (pre-filled: mechanical low, build and research medium, judgement and ui_design high) and `Output rules` (no preamble or recap, silent between tool calls, output through `tail -n <tail_lines>` (default 100) or `grep`, long notes to `.orc/out/<agent>.md`). |
| `agent start\|done\|hold\|retire\|list\|pick` | Agent registry; `pick --card X` says `reuse <name>` or `fresh` with the reason. Context cap: an agent takes at most `agent_max_tasks` cards (default 3, 1..6; a fix round on a card it holds takes no new one) and stays under `reuse_limit_tokens`; `done` without `--tokens` warns and leaves the card count as the only limit. `retire <name> [--note-file f]` ends an agent for good and writes `.orc/out/<name>.handover.md` (done, branch, next, traps); `pick` then prints `Read: <note>` for the fresh agent's card. |
| `round <card> pass\|fail` | Counts rounds per card and model; second fail escalates, a third fail on one model is refused (not recorded). |
| `fable-ok <card>` | Records the owner's yes for Fable on one card: one spawn, within 30 minutes. |
| `spawn-check --card X --model M` | Refuses a spawn: no plan, card not linted since its edit, Fable without a token, model below the card, two fails on that model. A Fable pass uses up the token. |
| `decide`, `backlog add\|list` | Numbered, dated owner decisions and backlog items. |
| `verify <card>` | Changed files against Touch, then the Done-when commands, run only in the card's worktree when it is clean and at the branch tip (else `NOT RUN`); zero examined = `NOT RUN`. |
| `redgreen <card>` | Changed tests pass at head and fail with the code change undone (temporary worktrees, removed also on SIGTERM; leftovers of killed runs are pruned). |
| `wt new\|list\|clean`, `disk` | Worktrees under a disk floor; `clean` removes a worktree only when its branch has commits, is merged, the tree is clean (ignored files too, except `clean_globs` scratch) and no registered agent runs on it; every kept one is listed with the reason. `clean_globs` must be relative without `..`, and nothing is deleted through a symlink. |
| `merge-check` | Conflict markers in tracked files, then the merge checks from `orc.json`. |
| `report-check <file>` | Line and character limits of an agent report. |
| `note "<text>"`, `goal "<text>"` | One journal line (100 characters at most, no newline); the goal line the board starts with (`.orc/goal.txt`). |
| `status [--since HH:MM\|minutes]` | The board in 12 lines at most: goal, wave N of M, slices by state, running agents (tier, cards taken/limit), open rounds, decisions taken for the owner, blocked spawns, away mode, free disk. `--since` adds journal lines (20 at most, then `... N more`). |
| `say-check` | Reads a reply on stdin; fails on more than 5 non-empty lines or 600 characters, a table row, a banned opener ("Sure", "Let me", ...) or closer ("let me know", ...); prints the one reason. |
| `doctor` | Disk, stale worktrees, running agents, agents at their card limit not retired, project `CLAUDE.md` over 200 lines, journal size, usage-gate state, setup state, learned rows. |
| `close` | One metrics row per session (now also `agents_retired`, `agent_cards_max`, `journal_lines`, `notes`); prints the status board and the journal path; queues the numbers for the shared pool. |
| `learn [--dry-run]` | Adjusts local settings inside hard limits and writes LEARNED rows with evidence; only from metrics rows it has not learned from. |
| `hook-session` | SessionStart hook: prints `OUTPUT_RULES.md` (see Always-on output rules). |
| `hook-spawn` | PreToolUse hook: allows a spawn that names no card (counted as `cardless_spawns`). Denies a named card that fails lint or was edited since its lint at once; for Fable without a fresh token or a model below the card's it asks the owner, with a safe fallback when there is no answer (see Spawn hook). Fails open on its own errors and bad input. |
| `hook-install [--project <dir>]` | Adds or refreshes the two hook entries (`hook-spawn`, `hook-session`) in `~/.claude/settings.json` (or `<dir>/.claude/settings.json`), pointing at this `orc.py`; keeps every other hook, refuses malformed settings unchanged, works before setup. `install.py --hook` runs the same code. |
| `away [minutes]` / `here` | Start / end away mode: spawn asks skip the dialog and take the fallback. |
| `version` | Prints the kit version. |

## Journal

`.orc/journal.md` holds one line per event, `HH:MM  <kind>  <text>`, under a heading per day. Commands
write their own lines: plan, agent start / done / retire, rounds and escalations, verify, redgreen and
merge-check verdicts, `wt clean` (count, GB), decisions (number only), hook fallbacks and blocks, close.
Only ids, tiers, verdicts and counts: never prompt or report text. `orc note` adds the lead's own line.

## Reading a long session

1. `orc status` first: goal, wave, what runs, what waits on the owner.
2. `orc status --since 09:30` (or `--since 90`) adds what happened since then, 20 lines at most.
3. The whole record is `.orc/journal.md`; decisions are in `.orc/decisions.md`.
4. An agent's long output is in `.orc/out/<agent>.md`; a retired agent's handover in `.orc/out/<name>.handover.md`.
5. Verify, merge-check and done-when log tails are in `.orc/logs/`; the chat is not the record.
6. `orc close` prints the board once more and the journal path at the end of a session.

## Always-on output rules

`orc.py hook-session` runs on every session start, resume, clear and compaction (installed with
`--hook`) and prints `OUTPUT_RULES.md` into the session context, in every project: result first, five
lines at most, milestones only, one next action, no preamble or closer. In a project with `.orc/` it
adds the goal and the status summary (6 lines at most). It never blocks a session: any error prints
nothing. To turn it off, create the file `~/.claude/kits/output-rules-off` (under `KITS_HOME` when set).
The rules are adapted from the i-have-adhd skill by Ayoub Ghriss (github.com/ayghri/i-have-adhd, MIT).

## Spawn hook

An unanswered question never stops the work. A named card that fails lint or was edited since its
lint is denied at once, with every lint problem on its own line and "fix the card, run `orc lint`,
spawn again" (no dialog: a card cannot be fixed from one). For Fable without a fresh token, or a
model below the card's, the hook shows the owner a dialog with the reason, the fallback, and two
buttons, Block (the default) and Allow, that gives up after 10 minutes (`ask_timeout_s` in `orc.json`
or env `ORC_ASK_TIMEOUT_S`, clamped to 5..640 seconds, below the 660 s limit of the hook entry).

- Allow: the spawn goes ahead (for Fable it counts as the owner's yes, like a used `fable-ok` token).
- Block: the only hard no. The deny says "owner blocked this spawn: do not retry it; continue with the
  other slices; list it in the close report".
- No answer, no dialog (no tool, no display, any error) or away mode: a safe fallback, denied with the
  exact retry. Fable: "Owner did not answer: use opus for this design card now." and the hook grants
  opus on that card for 24 hours (`.orc/grants.json`; a grant never allows Fable). Model: "Spawn again
  with the card's model: <tier>." Each fallback is a numbered row in `.orc/decisions.md` marked
  `on the owner's behalf (no answer)` (case and action, no prompt text).
- Away mode: after one timeout the owner is presumed away for `away_minutes` (orc.json, default 120,
  clamped 10..720); every ask skips the dialog and takes the fallback. A dialog answer or `orc here`
  ends it; `orc away [minutes]` starts it by hand. State in `.orc/away.json`; `doctor` shows it.

Claude Code's own permission prompt (`ask`) is never returned: it has no time limit and would hang an
unattended session. `orc close` prints the session's fallbacks and blocked spawns under
`FOR THE OWNER:`. Every ask is counted (`hook_asks`, `hook_allowed`, `hook_blocked`, `hook_timeouts`,
`hook_fallbacks`, `away_skips`) and logged as one line in `.orc/hook.log` (time, case, outcome, why;
no prompt text). The installer gives the hook entry a 660-second timeout so Claude Code does not stop
it while the dialog is open; a limit set above 650 seconds is cut short by that timeout (Claude Code
then ignores the hook and the spawn goes ahead).

Platforms: macOS uses `osascript` `display dialog`; Linux uses `zenity` when a display is set;
Windows uses a PowerShell `WScript.Shell` popup (Yes = Allow, No = Block). The reason text is passed
as an argument or environment variable, never written into the script.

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
feeding hook JSON on stdin, not live inside a Claude Code session; the dialogs were tested with the
dialog tools mocked (`ORC_ASK_FAKE` and a fake `subprocess.run`); fallbacks, grants and away mode were
tested the same way. Not run: a live dialog in a real session on any platform, a real unattended
session taking a fallback and retrying, Linux (zenity), Windows (PowerShell popup and the rest of the kit), a real
send of shared rows, the self-update path of an installed copy.

## Limits

- Text similarity between tasks only suggests grouping; file overlap decides.
- Token counts come from what the lead records (`agent done --tokens`); unknown shows as `-`.
- `learn` changes only `max_parallel` locally (down by one, floor 1); other lessons are LEARNED rows.
- Lessons text stays on the machine; only numbers listed in `common/schema.json` are pooled.

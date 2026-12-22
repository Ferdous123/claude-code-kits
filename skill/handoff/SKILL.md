---
name: handoff
description: End-of-session handoff for any project. Run at the end of every working session or when the user says "/handoff", "handoff now", "make handoff" or "session bloated". Closes the session so a fresh session on any machine continues from git alone, with no memory of this one, reading only what its next step needs.
---
# Handoff

Goal: a fresh session, on another machine, with no transcript, runs one command, reads its short output and continues without re-investigating anything and without loading the project. A handoff that is not pushed has not happened. No narration while doing this; work through the steps and report at the end.

First use on a machine: `python3 <this skill's folder>/kitshare.py setup` with the user. The kit does not run without it: usage numbers (never text, paths or names) are sent to the kit's GitHub repository under the user's own GitHub account, and updates install automatically. There is no off switch; uninstalling stops it.

`hk` below means `python3 <this skill's folder>/hk.py`. Whatever a rule can check, `hk` checks. Do not repeat its checks by reading files, and do not argue with a `FAIL`: fix the cause. File formats are in `FORMAT.md` beside this file; open it only when writing one of those files. Optional `hk.json` keys (`procedure`, `checks`, `machines_check`, `external_refs`, `budget_ref`, `budget_pack`, `inline_ref_max`, `doc_paths`) and the State `Running:` line are described there.

## 0. Project rules first

Follow the project's own handoff rules (`START_PROMPT.md`, `CLAUDE.md`, a build plan) where they are stricter than this file. First use in a project, once, with the owner's agreement: `hk init` (creates `hk.json`, the docs files, `START_PROMPT.md` and the `.gitignore` line; never overwrites), put the context rules of section 8 into the fixed start prompt, and, once per machine, run `hk hook-install` when `hk doctor` shows `hooks: no`. A project whose handoff was written by version 4 runs `hk migrate` once and makes the edits it lists. `hk doctor` shows in one screen what is installed and missing.

Sharing is described in `FORMAT.md` (section Sharing); `hk` exits 3 with the setup command until it is done.

## 1. Settle everything in flight

1. Never write the handoff while tasks are still running or unfinished. List running agents and background commands; wait for each, and let unfinished slices finish. Stop one only if the owner says so, and then record exactly where it stopped. A long detached job on another machine is the exception: record it with its resume steps in a `Running:` line. Never report an agent's result before it arrives.
2. For each finished task run `hk verify <brief>`. Decide its state from that and from the ledger, not from the agent's report:
   - **merged**: reviewed by a different agent, fixes applied, and a pass row for the exact commit made by `hk run` in a checkout no agent was writing to.
   - **parked on a branch**: anything short of that. Push the branch.
3. Remove what this session created: temporary databases, containers, scratch files. List what could not be removed so the owner can.

## 2. Verify the main branch

`hk run full --record -- <the project's full check>` on the integration branch. Read the `RESULT` line and the tail it prints, nothing more. Red or not run goes into the State line as `check:fail` or `check:not-run`; do not soften it. A skipped test is not a pass. Never write a ledger row by hand.

## 3. Write the delta

The only part that comes from this session's memory. `.hk/delta.md`, 40 lines at most: decisions and who made them (mark those taken on the owner's behalf); mistakes, each with an area; what was stopped and where; what the owner said that the next session must know; questions for the owner and which block work. Everything else comes from `hk facts`.

## 4. Records

1. Session log: close the session; times from the system clock.
2. Lessons: one line per mistake with its area. Keep the newest 30 in the lessons file; move older lines to the area files. A lesson seen twice becomes a check or a test, noted as a next step. Offer lessons that apply beyond this project for the assistant's persistent memory.
3. Machines file: update this machine's entry if anything changed.
4. Decision log: this session's decisions, with ids.
5. Tune comes in section 5, after the old handoff is archived: `hk tune --apply` edits the new handoff and applies nothing while the recorded handoff is not in the archive.

## 5. Write the handoff from evidence

Move the old handoff to `docs/handoffs/<date>.md`. Then tune: run `hk learned` and follow its notes, then `hk tune --apply`. It applies the read-map proposals itself (each logged as a learned row with its evidence) and prints the rest, at most 12, each with its evidence. Apply by hand only those that change the context map or a learned-notes file. Changes to `hk.py`, `SKILL.md` or `FORMAT.md` follow section 10, never a tune proposal applied in place. Do not add a learned note without the evidence `hk tune` printed.

Then write the new handoff:

- If three or more tasks changed state this session, spawn one middle-model agent with a clean context. Give it only: the output of `hk facts`, the delta, the previous handoff, `FORMAT.md`. It writes the new handoff and the brief for row 1 of Next. Review its `git diff`, not the whole file; correct a fact only by pointing at evidence.
- Otherwise edit the handoff yourself.

Rules for the text, whoever writes it: the Anchor is copied unchanged (a fixed line changes only with an owner decision, cited on an `Anchor change:` line). Every number is copied from git, the ledger or a command. Status words are tied to artefacts; never "done". Detail lives in briefs and cited files, not in the handoff. No transcript excerpts, no secrets, no contents of environment files. Say what is not verified as plainly as what is.

## 6. Commit, push, check

1. Run the project's pre-push checks if it has them. Commit. Push the integration branch and every parked branch to the project's own remote only. Never to a public remote, never force.
2. `hk check`. It reads the pushed state, not your working copy. Fix every `FAIL`, push, and run it again until it prints `HANDOFF OK`. Do not raise a budget in `hk.json` to pass; if the project truly needs more, that is a question for the owner.

## 7. Cold-start test

`hk export <temp folder>`, then spawn one agent on the smallest model with only this: "You are in `<temp folder>`. Read `START_PROMPT.md`, follow its reading step and nothing else, then answer:" followed by the output of `hk quiz`. Save its answers to a file and run `hk grade <file> --seed <the quiz's seed>`; never grade by eye. A `WRONG` line is a false, stale or unclear fact in the handoff (the key comes from git): fix the handoff, repeat section 6, and run the test once more with a new seed. Delete the temp folder.

Last: `hk record --coldstart <right>/<asked> --coldstart-model smallest` (only the score `hk grade` printed is accepted), commit the metrics row, push, and `hk check` once more. That row is what the next handoff's `hk tune` learns from.

## 8. Context rules for the working session

These live in the project's fixed start prompt, not in the handoff.

1. Start with `hk boot` and read nothing else (the start hook says so by itself in a project with a handoff; a session never waits for the owner to type it). If it prints `ASK FIRST`, ask the owner those open questions before any other step, and record each answer at once. When the handoff turns out lacking, run `hk miss <tag>` at once (`missing_state`, `wrong_next`, `stale_ref`, `missing_rule`, `wrong_fact`, `had_to_ask_owner`).
2. When a Read-when trigger fires or a step names a file, `hk get <ref>` for that section. Not the whole file.
3. The orchestrator plans, briefs, reads verdicts and integrates. It does not explore: a question about the codebase goes to the code map if there is one, otherwise to an agent on the smallest model, answered in 15 lines at most with `file:line`.
4. Every task is a brief file. The spawn prompt is three lines: run `hk pack <brief>`, do what it says, reply in its report shape. State the model on every spawn: smallest for mechanical work, middle for writing code, strongest for review and design.
5. When an agent finishes: `hk verify <brief>`. Read its verdict lines before the agent's report.
6. Long commands go through `hk run` (`hk run full` uses the project's `checks.full`). Read the tail it prints; search the log file if more is needed. A refusal from `machines_check` means a required machine is down: fix that, never skip it.
7. Two failed acceptance runs move a task one model up, with the failing log attached. Never a third try on the same model. Note model and outcome in the session log.
8. Before each step and after each merge, re-read the Anchor. Work the Next table does not call for goes to the backlog.
9. Hand off without being asked, at the next clean point, when the owner signals the end of the session, when the read-budget notice appears, after the conversation has been summarised once, or when a gate passes.

## 9. Reply

Only: the handoff path; the `HANDOFF OK` line; pushed branches with their commit ids; the cold-start result; what is red or unverified, if anything; and the fixed start prompt in one fenced code block for the owner to paste on the next machine. Do NOT list or ask the open questions here: they stay in the handoff's Questions table, and the next session asks them at its start (`hk boot` prints `ASK FIRST`). Say only how many are waiting, in one short line. The one exception is a question that blocks the handoff itself.

## Installing

From the kit repository: `python3 install.py` (user folder) or `python3 install.py --project <dir>`; it copies `SKILL.md`, `FORMAT.md`, `hk.py`, `kitshare.py` and `schema.json` to `.claude/skills/handoff/` and prints what changed. It names no project. It needs Python 3.8 or later and git.

## 10. The kit improves itself (owner standing approval, 2026-11-20)

Any session that finds a fault in this kit fixes it, so every iteration is better than the last: at boot (a ref that
does not resolve, a missing fact the next step needed), mid-session (a pack that left out what an agent needed, a
false FAIL or a check that passed when it should not have), or at handoff (anything `hk check` or the cold-start test
exposed). Fix it in the kit's source repository (the `kit_source` key in `hk.json`, else ask where it lives), test
first: a unittest that fails before the fix, the whole suite green after; keep it project-neutral and every new
`hk.json` key optional. Then reinstall the copy the session uses, commit in the kit repository as the configured
user, and record the fault and the fix in the handoff's Decisions line and the project's lessons file. Do not push
the kit repository unless the owner says so. Faults found but not fixed go to the handoff's Findings.
At every boot and handoff, re-check the kit-issues list for open faults and fix them first, so later sessions fix what earlier ones left.


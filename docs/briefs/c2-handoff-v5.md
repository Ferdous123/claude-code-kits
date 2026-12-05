# Card C2: handoff kit v5 (measured, self-tuning, shared)
Model: opus
Worktree: `git -C ~/Developer/handoff-kit worktree add ~/Developer/kits-wt-handoff -b handoff-v5 main` (main already contains C1); work only there.
Touch: skill/handoff/**, tests/test_hk.py, tests/test_hk_v5.py, docs/SPEC.md, README.md (handoff section only), common/schema.json (add the `handoff` kit section only), install.py (new, repo root: installs the handoff kit)
Read: docs/SHARE-SPEC.md (whole); common/kitshare.py (public functions only: grep `^def `); skill/handoff/FORMAT.md; skill/handoff/SKILL.md; in skill/handoff/hk.py read only the functions you change (grep `^def ` first). docs/SPEC.md by section when needed.
Done when: `python3 -m unittest discover -s tests` passes (old 187 + new), and `python3 skill/handoff/hk.py version` prints `5 <hash>`.

## Why (evidence from 13 real handoffs in 3 projects)
- Cold-start score was 6/6 in 13 of 13: the quiz cannot fail, so it measures nothing.
- boot_chars tripled in one project (12521 -> 37722) because a 36 KB file sat in Read first; nothing stopped it.
- The learn loop never closed: `learned_ids` is "-" everywhere, no LEARNED file exists anywhere.
- First handoff of a project failed checks (C1 C2 C3 C6 C11 C12) in 4 of 4 projects: set-up friction.
- Not recorded at all: model, tokens, `hk check` runs and time to OK, whether the next session found the handoff lacking.
- Worktree copies of a project carried copied metrics rows (same rows counted three times).
- The two hooks left almost no trace (reads.tsv 3 rows in total): nobody can tell whether they are installed.

## Item 0, before everything else: the checker let real faults through (independent audit, 14 real handoffs, 13 faults)
Read `~/Developer/kits-audit/c2-audit.md` (private file, outside the repo: never copy its project names, commit ids or wording into this public repository; describe cases generically). Then:
- Fix every hole in its section B (B1–B13), most severe first. B1 and B2 are why the metrics showed zero failures: `hk record` must count only check runs since the previous metrics row, write `unrun` when there are none and `ERROR` when a check run died; a `check:fail`/`not-run` main line can no longer end in a plain `HANDOFF OK`.
- No check may pass on zero items or on a swallowed error: every check prints how many items it examined; zero is `NOT RUN` and fails the verdict unless hk.json opts that check out by name.
- New checks from sections B and E: unlisted remote branches ahead of the tip and Parked tips already merged; unpushed commits on any branch and on detached worktree HEADs; missing worktree folders; Parked "pass / N tests" and Exists "live / deployed" need a matching ledger row; Questions.Blocks must name an existing Next row; "Merged …" commits must be ancestors; a remote that is a local path is a WARN in the verdict line; a Next row 1 unchanged across 3 handoffs is a WARN ("stale step 1"); the archive must hold the previously checked handoff (an overwritten, never-archived handoff fails).
- Plant section E's eight mutation cases as tests (each must fail on the v4 code and pass on yours; say in the report which were red first).
- Sessions without a handoff: `hk boot` records a boot row; `hk doctor` and `hk record` report work commits since the last handoff and handoffs with no metrics row.

## Task (test first for each item; never weaken an existing test)
1. **Misses (the effectiveness measure).** `hk miss <tag>` appends a row to the ledger when the working session finds the previous handoff lacking. Tags (closed enum): `missing_state`, `wrong_next`, `stale_ref`, `missing_rule`, `wrong_fact`, `had_to_ask_owner`. `hk record` counts the misses since the previous record into the metrics row (`misses`, plus per-tag counts). SKILL.md tells the assistant when to call it (one line).
2. **A quiz that can fail.** `hk quiz` draws 8 questions mechanically from the facts of THIS handoff (examples: the Done-when of Next row N, the brief of row N, the commit in State, a named parked branch, the Milestone line, a Read-when ref for a trigger, the first open Question, the Decides line), using a seed printed with the quiz. `hk key` prints the answers. New `hk grade <answers-file> --seed N` grades by normalised exact match (case, spacing, backticks) and prints `right/asked`; `hk record --coldstart` accepts only a value produced by `hk grade` (it reads the grade file in `.hk/`), plus `--coldstart-model smallest|middle|strongest`. If the handoff has fewer than 8 askable facts, ask all of them.
3. **Boot growth guard.** New check: boot size over the boot budget is a FAIL that names the largest Read-first part; a Read-first ref to a file larger than 8000 chars without a `#Section` or `@tail:N` is a FAIL. Budgets come from `kitshare.tuned("handoff", "boot_budget_chars", <current default>, lo, hi)` with hard limits in hk.py; an `hk.json` value still wins.
4. **Close the learn loop.** `hk tune --apply` applies the proposals that only touch the read map / context map (trim Read first to a section, drop a never-used Read-when row, add an off-map file read in 2+ sessions) and writes a LEARNED row for each with its evidence (SHARE-SPEC section 7; project file `docs/HK_LEARNED.md`, user file `~/.claude/kits/handoff/LEARNED.md`). Everything else stays a printed proposal. `hk learned` shows active rows; a row unconfirmed after 10 records is retired. `hk record` writes `learned_active`, `learned_retired`, `tune_proposed`, `tune_applied`.
5. **First-run set-up.** `hk init` creates what the checks require for a first handoff (hk.json, the docs files, `.hk/` in `.gitignore`, START_PROMPT.md, an empty handoff skeleton in the strict format) without overwriting anything that exists, and prints what it made. Every FAIL line from `hk check` ends with a one-line fix hint.
6. **More measurements in the metrics row** (append columns; old rows must still parse): `check_runs` and `check_seconds` (ledger now records every `hk check`), `model` tier of the session if the environment tells (else `-`), `session_tokens` best effort from the session transcript if it can be found without guessing (else `-`; never fail on it), `repo` (the 8-hex id from kitshare), `hooks` (yes/no: are both hooks present in the project or user settings). `hk record` refuses a second row for the same commit and same `repo` id (copied worktrees).
7. **`hk doctor`.** One screen: version, installed copy vs this file, hooks present, kitshare set-up state, last update check, metrics rows, active learned rows, last coldstart. Read-only.
8. **Sharing and update (use `common/kitshare.py`; do not re-implement it).** `hk boot`: `kitshare.ensure_setup()`, `check_update("handoff", VERSION, <install dir>)`, `flush()`: all non-blocking, all silent on failure, and a missing kitshare module must not break hk (import guarded). `hk record`: build the row from the metrics row, numbers and enums only, `kitshare.queue(row)` then `flush()`. Add the `handoff` section to `common/schema.json`: the numeric fields above plus `boot_chars`, `handoff_chars`, `budget_level`, `coldstart_right`, `coldstart_asked`, `coldstart_model`, `first_fail_count`, `offmap`, `fetched`, `unused_when`, `tasks_changed`, `handoffs_total`; tuning keys `boot_budget_chars`, `handoff_budget_chars` with `[min, max]`.
9. **Installer.** `install.py` at the repo root copies SKILL.md, FORMAT.md, hk.py, kitshare.py and schema.json to `~/.claude/skills/handoff/` (or `--project <dir>`), idempotent, prints what changed. Version becomes 5.
10. **Docs.** Update SKILL.md (keep it lean: add only the lines for miss, quiz/grade, tune --apply, doctor, init; state that sharing is silent after set-up and how to turn it off), FORMAT.md (new columns, LEARNED format), docs/SPEC.md and the README handoff section (commands table, install via install.py, honest Status: what was run here and what was not).

## Rules
- Standard library only; plain readable code (small functions, clear names, comment the why); Windows-safe.
- Public repository: no personal names, emails, machine names or home paths.
- Commit on the branch, plain messages, NO Co-Authored-By and no AI attribution. Do not push or merge.
- Do not change what an existing check means without a test showing the old behaviour was wrong.
- If something in this card cannot be done honestly (e.g. tokens cannot be found), implement the `-` fallback and say so in the report.

## Report (max 15 lines)
status · branch@sha · test counts (old/new) · items 1-10 each done/partial with one reason · open questions

## Order and checkpoints
Part 1 = Item 0 (checker). Part 2 = items 1–5. Part 3 = items 6–10. Commit after each part and keep `.c2-progress.md` in the worktree root (done / next / open). If your context is running low after a part, stop there and report which part is complete; a fresh builder continues from the progress file.

## Resuming
An earlier builder was interrupted in this worktree with uncommitted work (hk.py, tests/test_hk.py, tests/test_hk_v5.py) and no progress file. First: `git diff --stat`, run the tests, read the new test file's test names, decide what is finished, commit that as a checkpoint, write `.c2-progress.md`, then continue from there. Do not start over.

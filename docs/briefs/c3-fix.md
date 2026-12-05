# Card C3-fix: orchestrate fixes (13 confirmed defects from a run-it review) + mandatory sharing gate
Model: opus
Worktree: ~/Developer/kits-wt-orc (branch `orchestrate`) ALREADY EXISTS. First `git merge main` there (main now has the final kitshare with `require_setup`; expect no conflicts outside common/schema.json: keep both kit sections).
Touch: orchestrate/**, common/schema.json (the `orchestrate` section only)
Read: ~/Developer/kits-audit/c3-review.md (the review: every defect has an exact reproduction); in orc.py only the functions it names (grep `^def `); orchestrate/skill/SKILL.md sections 2, 5, 6, 7.
Done when: `python3 -m unittest discover -s orchestrate/tests` passes with one new test per defect that was red before its fix, and `python3 -m unittest tests.test_kitshare` still passes.

## Fixes (test first; reproduce each defect as a failing test, then fix)
1. Defects 1–13 of the review, High first. For the destructive ones (1, 2, 5, 6): `wt clean` deletes only inside a removed worktree or `.orc/tmp`, by real path, never through a symlink, never with `..` or absolute patterns (rejected when `orc.json` is loaded, with a clear message, no traceback); a worktree is removable only if its branch has commits beyond its fork point AND is merged AND is clean including ignored files AND no registered agent is running on it; anything kept is listed with the reason.
2. `verify` (defects 3, 4): Done-when commands run only in the card's worktree, and only when that worktree exists, is clean and its HEAD is the branch tip; otherwise the verdict is `NOT RUN` with the reason and a non-zero exit. A Done-when that is a trivial no-op (`echo`, `true`, `:`, a bare file name) fails lint (defect 11).
3. Unconfirmed suspicions: check each; fix the real ones (generated cards must include the configured `tests_glob` in Touch; a refused third fail is not a fix round; same-named cards in two folders must not share state; `cards` in metrics counts cards that were spawned, not merely linted).
4. SKILL.md mismatches, decided by the lead:
   - Hook: a spawn that names NO card is allowed (lookups and read-only agents need no card) and counted in the metrics as `cardless_spawns`; the hook blocks only (a) model fable without a fresh token, (b) a named card that fails lint or was edited since its lint, (c) a model below the card's model.
   - Fable token is single use: a successful `spawn-check`/hook pass for a fable spawn consumes it ("ask each time").
   - `plan` also reads the usage-gate session state when `~/.claude/usage-gate/` exists (read-only; soft-limited → "start nothing new", parallel 0, with the reason line; absent or unreadable → ignored).
   - merge-check: no code change; the lead rewords SKILL.md section 7.
5. Mandatory sharing (owner rule 2026-12-06: no off switch, a kit does not run without a finished setup): every `orc` command except `--help`, `version` and `doctor` first calls `kitshare.require_setup()`; when it is not ok, print its message and exit 3. A missing kitshare module or schema is the same refusal ("reinstall the kit"). Tests get a `KITS_HOME` fixture with a finished setup; add tests for the refusal. Remove "guarded import: a missing kitshare never breaks orc" behaviour. Update orchestrate/README.md (setup is required; what is sent; no off switch; uninstall to stop).

## Rules
Standard library only; plain readable code; no personal names, emails or home paths; never copy text from the review file into the repo beyond generic test names; commit on the branch after items 1–2 and again at the end, plain messages, NO Co-Authored-By or AI attribution; do not push; do not merge into main.

## Report (max 14 lines)
status · branch@sha · test count (old/new) · defects 1–13 fixed/not (reason) · items 3–5 · open questions

# Card C2-fix2: handoff v5 fixes from the real-project replay (one round)
Model: opus
Worktree: ~/Developer/kits-wt-handoff (branch `handoff-v5`, tip 3455399 or later) ALREADY EXISTS.
Touch: skill/handoff/**, tests/test_hk.py, tests/test_hk_v5.py, docs/SPEC.md, README.md (handoff section)
Read: ~/Developer/kits-audit/c2-replay.md (private review with reproductions: never copy its text into the repo); in hk.py only the functions it names (grep `^def `).
Done when: `python3 -m unittest discover -s tests` passes with one new test per item that was red before its fix.

## Fix (test first, most severe first; commit after items 1–4 and at the end)
1. HIGH `tune --apply` deleted every Read-when row for lack of evidence. A "drop" is applied only when the last 6 metrics rows all have hooks=yes and a numeric `fetched`; hook reads count as fetches; rows written by v4 or with `-` never count as evidence of non-use. Otherwise it stays a printed proposal.
2. `tune --apply` "add": never add ignored, untracked, `.hk/`, environment or secret-looking files.
3. Order clash with the archive check: applying tune must not make the archived handoff differ from the recorded one (apply tune changes to the NEW handoff after archiving; update SKILL.md step order to match).
4. `hk init` skeleton: TODO placeholders are never a baseline for the Anchor-change check; any remaining TODO in a handoff is a FAIL; a fresh init must not fail on empty-ledger checks before the first real handoff (those are NOT RUN with the fix hint, allowed only while the handoff is the untouched skeleton); `hk init` on a project that already has briefs adds no sample brief.
5. Open hole (ledger): a pass row counts only if its log file exists and names the commit; the same test (label included) is applied wherever a pass row is used as evidence (main line, Exists evidence, Parked Verified), whatever machine name the row carries.
6. Open hole (merged brief branch): a Next row-1 brief whose branch is gone from the remote or was merged (merge commit or ancestor) fails; the quiz uses the same test.
7. False alarms: (a) "not run live", "never deployed", "no live check" do not demand a deploy row (negation before live/deployed); also treat "shipped", "in production", "released" as deploy claims; (b) Findings.File may be a glob (matched against the tree) or `path (branch)` (read on that branch); (c) Blocks accepts "Next rows 3-4" and lists; (d) new hk.json setting `permanent_branches` (list of globs) exempts long-lived data branches from the unlisted-branch check, and the FAIL line's hint names the setting.
8. Quiz integrity: `hk quiz` stores the seed, the asked count and the handoff hash in `.hk/`; `hk grade` accepts only answers for a stored quiz and writes the grade with those values; printing `hk key --seed N` marks that quiz "key shown", after which its grade is recorded as `self` and `record --coldstart` refuses it; a grade whose asked count or handoff hash does not match the stored quiz is refused. (This stops accidents and laziness, not a determined cheat: say so in SPEC.)
9. Stale step 1: WARN when Next row 1 has the same Brief ref or the same Done-when for 3 handoffs, even if the Step text was reworded.
10. Low: `first_fails`/`last_verdict` must agree with `check_runs`; remove the floors that stop NOT RUN from firing in C16–C18; secret scan also catches bare token formats (`ghp_`, `github_pat_`, `sk-`, `xox[bap]-`, AWS key ids) and email addresses in a Machines line.
11. Migration from v4 (no grace exists today: every old handoff fails on format-only rules): hk.json gets `"format": 5`, written by `hk init` and by new `hk migrate` (which lists exactly what to edit in the current handoff). Without it, the NEW format-only rules (Brief in rows 2+, Model must be a tier, Blocks syntax) are WARN lines ending "run hk migrate"; every truth check still fails. Metrics rows written before the first v5 row show `first_fails` as `unknown`, never as clean, in `tune`, `doctor` and the shared row.
12. Docs: README + SPEC get a short "What the checker cannot catch" list (false prose facts, a contradiction between two free-text lines, claims about other repositories going stale later, a Blocks that names the wrong existing row) and say that `hk miss` is how those are measured.

## Rules
Never weaken a test; standard library only; plain readable code; no personal names, emails, machine names or home paths; commit on the branch, plain messages, NO Co-Authored-By or AI attribution; do not push; do not merge into main. If context runs low, stop after a committed item and report which items are done.

## Report (max 14 lines)
status · branch@sha · test count · items 1–12 done/partial (reason) · open questions

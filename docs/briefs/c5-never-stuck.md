# Card C5: the spawn hook must never leave work stuck (owner is often away for hours)
Model: opus
Worktree: `git -C ~/Developer/handoff-kit worktree add ~/Developer/kits-wt-away -b never-stuck main`; work only there.
Touch: orchestrate/**, common/kitshare.py, common/release.py, common/schema.json (orchestrate section only), tests/test_kitshare.py, docs/SHARE-SPEC.md
Read: orchestrate/skill/SKILL.md sections 3, 5, 9; in orchestrate/skill/orc.py only the hook, ask_owner, spawn-check, fable and close functions (grep `^def `); for Part B: in common/kitshare.py the update functions (grep `def .*update\|def _fetch\|manifest`), common/release.py whole (small), docs/SHARE-SPEC.md section 6.
Done when: `python3 -m unittest discover -s orchestrate/tests` and `python3 -m unittest discover -s tests -p "test_kitshare.py"` pass with every new test red first; `orc.py version` prints 3.

## Owner rule (2026-12-06)
"I assign tasks and go to the office. A task stuck for a long time is not acceptable." So: an unanswered question never stops the work. No answer → the hook applies a safe automatic fallback, records it as a decision taken on the owner's behalf, and the session continues at once.

## Part A: orchestrate (test first)
1. Outcomes of an ask are now: allow, block (owner clicked Block), `fallback` (timeout, or dialog unavailable, or away mode). Only an explicit Block is a hard no. The Claude Code `ask` permission decision is no longer returned anywhere (it has no time limit and would hang an unattended session).
2. Fallback per case; the hook's deny reason is an exact instruction the session can act on immediately, and the hook records what makes the retry pass:
   - **fable not approved** → "Owner did not answer: use opus for this design card now." The hook writes a fallback grant (card, allowed model `opus`, expiry 24 h) so the retry with opus passes the model check although the card names fable. Never fall back INTO fable.
   - **model below the card's model** → "Spawn again with the card's model: <tier>." Nothing to grant (the card's own model always passes).
   - **card fails lint / edited since lint** → no dialog at all for this case (the owner cannot fix a card from a dialog): deny at once with the lint problems, one per line, and "fix the card, run `orc lint`, spawn again". An owner who wants to override uses the existing manual path.
3. **Away mode.** After one timeout the owner is presumed away: for `away_minutes` (default 120, orc.json key, clamp 10..720) every ask skips the dialog and goes straight to the fallback. Any dialog answer, or `orc here`, clears it; `orc away [minutes]` sets it by hand (for "I am leaving"). State in `.orc/away.json`; `doctor` shows it.
4. A hard Block still must not stall other work: the deny reason says "owner blocked this spawn: do not retry it; continue with the other slices; list it in the close report". 
5. Every fallback is appended to `.orc/decisions.md` as a numbered row marked `on the owner's behalf (no answer)` with the case and what was done (no prompt text), and `orc close` prints the list of such decisions and blocked spawns of the session under a line `FOR THE OWNER:` so the lead's final reply and the handoff carry them. New numeric metrics columns: `hook_fallbacks`, `away_skips` (add to the orchestrate section of common/schema.json).
6. Docs: SKILL.md: replace the lines saying "no answer means blocked / do not retry until the owner answers" with the fallback rules above in at most 4 lines, and add to section 8 one line: "Never wait on the owner for more than one ask: take the safe fallback, record it, continue; collect open questions for the end." README hook section likewise; say what was not run live.
7. Version 3.

## Part B: releases must not force every kit to re-release when a shared file changes (test first)
Today a kit's manifest entry names files fetched from the `main` branch, so changing `common/schema.json` for one kit breaks the hashes of every other kit until all are re-released. Fix:
- `release.py` records in each kit's entry `"ref": "<40-hex commit>"` = the HEAD commit, and refuses to release when any listed file has uncommitted changes or HEAD is not on the remote branch it can see (`git branch -r --contains HEAD` empty → refuse with "push first"); `--check` verifies each kit's files at that kit's own ref (`git show <ref>:<path>`), not the working tree.
- Client: files are downloaded from `<raw base>/<ref>/<path>` when the entry has a valid 40-hex `ref` (strictly validated; anything else → refuse the update); the manifest and its signature still come from `main`. Entries without `ref` keep working as today (old manifests).
- With `KITS_RAW_BASE` pointing at a local folder (tests), a ref is resolved with `git show` in that folder when it is a git repository, else the ref segment is ignored.
- Update docs/SHARE-SPEC.md section 6. Do not change any public function's name or meaning.

## Rules
Standard library only; plain readable code; never show a real dialog in tests; no personal names, emails or home paths; commit after Part A and after Part B, plain messages, NO Co-Authored-By or AI attribution; do not push or merge. Stop and report `blocked` rather than guess.

## Report (max 12 lines)
status · branch@sha · test counts · Part A items 1–7 · Part B · not verifiable here · open questions

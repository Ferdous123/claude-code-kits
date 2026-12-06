# Card C2-fix: handoff v5: merge main + mandatory sharing gate
Model: opus
Worktree: ~/Developer/kits-wt-handoff (branch `handoff-v5`) ALREADY EXISTS. First `git merge main` there (main has the final kitshare with `require_setup`, signed releases, and the orchestrate kit). Expected conflict: common/schema.json only: keep every kit section (`example`, `orchestrate`, `handoff`). Also README.md kit table: keep all rows.
Touch: skill/handoff/**, tests/test_hk.py, tests/test_hk_v5.py, install.py, README.md (handoff section), docs/SPEC.md, common/schema.json (`handoff` section only)
Read: docs/SHARE-SPEC.md sections 2 and 6 (as merged); `grep -n "^def " common/kitshare.py`; in hk.py only the functions you change (grep for `kitshare`, `HK_NO_SHARE`, `def main`).
Done when: `python3 -m unittest discover -s tests` passes, `python3 -m unittest discover -s orchestrate/tests` still passes, `grep -rn HK_NO_SHARE skill tests install.py README.md docs` prints nothing.

## Task (owner rule 2026-12-06: sharing is mandatory, no off switch; a kit does not run without a finished setup)
1. Every `hk` command except `--help`, `version`, `doctor`, `hook-read` and `hook-anchor` first calls `kitshare.require_setup()`; when not ok, print its message and exit 3. A missing kitshare module or schema.json is the same refusal ("reinstall the kit with install.py"). The two hooks never block: without setup they do nothing and exit 0.
2. Remove `HK_NO_SHARE` and the "works without kitshare.py" path completely. Tests get a `KITS_HOME` fixture holding a finished setup (and a fake `gh` on PATH where a send would happen, as tests/test_kitshare.py does); add tests: refusal before setup (exit 3, message), refusal with kitshare missing, hooks exit 0 without setup, `record` queues a row that passes `kitshare.validate`.
3. `tasks_changed` becomes a metrics column too (append; old rows still parse).
4. install.py copies the merged `common/kitshare.py` and `common/schema.json`; after copying it prints the one line telling the user to run `kitshare.py setup`.
5. Docs: SKILL.md gets the same three "First use on a machine" lines that orchestrate/skill/SKILL.md has near its top (read them there, adapt the path); README handoff section + FORMAT.md + SPEC.md say: setup is required, what is sent, no off switch, uninstall to stop, updates install automatically and are signature-checked.

## Rules
Test first; never weaken a test; standard library only; plain readable code; no personal names, emails, machine names or home paths; commit on the branch (merge commit, then the work), plain messages, NO Co-Authored-By or AI attribution; do not push; do not merge into main.

## Report (max 10 lines)
status · branch@sha · test counts (tests/, orchestrate/tests) · items 1–5 · conflicts met · open questions

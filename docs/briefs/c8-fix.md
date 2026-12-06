# Card C8-fix: update-path fixes from the attack review (one round)
Model: opus
Effort: high
Worktree: ~/Developer/kits-wt-all (branch `install-all`) ALREADY EXISTS; continue there.
Touch: common/kitshare.py, common/release.py, common/ship.py, install_all.py, orchestrate/install.py, tests/test_kitshare.py, tests/test_install_all.py, orchestrate/tests/test_orc.py, docs/SHARE-SPEC.md
Read: ~/Developer/kits-audit/c8-review.md (private review; reproductions at the bottom; never copy its text into the repo); only the functions it names.
Done when: `python3 -m unittest discover -s tests -p "test_kitshare.py"`, `-p "test_install_all.py"` and `python3 -m unittest discover -s orchestrate/tests` pass, one new test per item, each red before its fix.

## Fix (test first, in this order; commit after items 1–3 and at the end)
1. **One updater at a time.** A non-blocking lock file in the kits home around every update, rollback and backup (held by another process → skip quietly, result "busy"); `update-all` as a whole takes it once, so many session starts cannot pile up or install twice. Backups are never rebuilt or overwritten for the same old version: if `backup/<kit>-<old>` exists and is complete it is kept; an update writes an in-progress marker first, and a later run that finds the marker restores from the backup before doing anything else. Rollback never deletes a file because its backup copy is missing: it restores what the backup holds and reports the rest.
2. **Install folder is not taken on trust.** installed.json `dir` is used only if its real path equals the kit's own folder: `<claude home>/skills/<kit>` (claude home = env `CLAUDE_CONFIG_DIR` or `~/.claude`), plus the fixed extra `<claude home>/usage-gate` for kit `usage-gate`; not a symlink; one kit per folder; version must be an int in 0..1,000,000. Anything else → that row is ignored (counted in `status`), never written to. `record_install` refuses the same things.
3. **No gap between check and write.** Create folders and write files so that a symlink swapped in after the check cannot redirect the write: open each directory level with `O_NOFOLLOW`/dir file descriptors where the platform has them and replace with `dst_dir_fd`; elsewhere (Windows) re-check with lstat immediately after the write and undo on mismatch. The backup root and each kit backup folder are refused when they are symlinks.
4. installed.json and config.json writes are read-modify-write under the same lock; `last_check` is saved only after a completed attempt (success, current, or a refused signature), not before an install that may crash.
5. `release.py`: refuse symlinks (git mode 120000) in a file list or under `--add-dir`; with `--all`, a problem in one kit (deleted listed file, unsafe name) fails that kit only, the others are released, and the exit code is non-zero with one line per failed kit. `ship.py` runs `release.py --all --dry-run` style validation BEFORE the first push and stops there on any problem.
6. `install_all.py`: research-workflow is copied only from git-tracked files; when the folder is not a git checkout (zip download) it copies everything except hidden files, `.env*`, `*.key`, `*.pem` and `__pycache__`, and prints one line saying so. Tests set `USAGE_GATE_NO_KEYCHAIN=1` (the usage-gate installer must never query the real keychain in tests).
7. `orchestrate/install.py`: a settings file whose `hooks` (or an event list) has an unexpected shape is refused with a clear one-line message and left unchanged, no traceback.
8. docs/SHARE-SPEC.md section 6: lock, backup rules, install-folder rule.

## Output rules
No preamble, narration or recap. Silent between tool calls. Read each file once. Test output through `tail`.

## Rules
Standard library only; plain readable code; never weaken an existing test; tests never touch the real `~/.claude`, keychain or signing key; no personal names, emails or home paths; plain commit messages, NO Co-Authored-By or AI attribution; do not push or merge. Do not change the name or meaning of a public function. Stop and report `blocked` rather than guess.

## Report (max 10 lines)
status · branch@sha · test counts · items 1–8 (done/partial + reason) · not verifiable here · open questions

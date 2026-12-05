# Card C1-fix: kitshare security fixes (from an attack review; all 12 confirmed by running)
Model: opus
Worktree: `git -C ~/Developer/handoff-kit worktree add ~/Developer/kits-wt-sharefix -b share-fix main`; work only there.
Touch: common/kitshare.py, common/pool.py, common/release.py, common/trusted.json (new), .github/workflows/pool.yml, tests/test_kitshare.py, docs/SHARE-SPEC.md
Do NOT touch common/schema.json (two other builders are adding sections to it) and do NOT change the name or meaning of any public function (other kits call queue, flush, ensure_setup, check_update, tuned, validate).
Read: docs/SHARE-SPEC.md; the three common/*.py files; test names only (`grep "def test"`).
Done when: `python3 -m unittest tests.test_kitshare` passes with a new test per fix that was red before the fix.

## Fixes (test first; each test must fail on the current code)
1. Update over http via redirect: refuse every redirect (custom opener) for manifest, files and tuning.
2. Total deadline: each fetch has a wall-clock deadline (chunked read + `time.monotonic`), and `check_update` as a whole has a budget of 8 s; over budget = no change, silent.
3. Pool can be stopped by a stranger: filter to the issue author's comments and cap body size in the `gh api --jq` query itself; a failing or oversized issue is skipped and counted, never aborts the run; stream, do not hold all bodies.
4. Sock-puppet accounts set tuning: tuning counts ONLY authors listed in `common/trusted.json` (`{"authors": []}`, maintained by the owner); still at least 3 trusted authors and the clamp; a value moves at most 10% of its [min,max] range per pool run from the previous `pool/tuning.json`. `summary.json` reports trusted and untrusted separately, one vote per author, and only kit versions that appear in `releases/manifest.json` history (cap 5 versions per kit).
5. "Off" choice lost after a failed setup: keep a separate `consented` flag and never reset `share`/`auto_update` that the user changed.
6. Posting time leaks activity: `flush` sends at most once per 20 h per kit, after a random delay inside the detached child (0–6 h, skipped under tests via env); the setup text says plainly that each post shows the account name and the time it was posted.
7. (covered by 4) one account inflating the summary.
8. `run_capped` timeout defeated by a child holding stdout: read with a deadline loop, then kill the process group and close the pipe.
9. `ensure_setup` must never raise (unusable KITS_HOME → False).
10. Name checks: `re.fullmatch`; refuse names ending in "." or space, and reserved Windows names.
11. `tuned()` returns the type of the default (int stays int, rounded), and clamps with both the caller's limits and the schema's.
12. Lock not acquired within 1 s: do not write the outbox unlocked; drop the row and count it in `sent.log`.
13. Create `~/.claude/kits` and `backup/` with mode 0700 (guarded on Windows).
14. Signed releases (the important one, updates are fully automatic): `release.py` writes `releases/manifest.json.sig` with `ssh-keygen -Y sign -n kits-release -f <key path from --key or env KITS_RELEASE_KEY>`; the client verifies with `ssh-keygen -Y verify` against the public key(s) embedded in `kitshare.py` as a constant `RELEASE_SIGNERS` (list; EMPTY in this card: the owner's real key is added at release time). Fail closed: no signers configured, `ssh-keygen` missing, or a bad signature → no update, one quiet line in `sent.log`. Tests generate a temporary ed25519 key with `ssh-keygen` (skip those tests, visibly, if `ssh-keygen` is absent) and inject signers through an env var honoured only when `KITS_TEST=1`. Tuning needs no signature (numbers, clamped).
15. `pool.yml`: pin `actions/checkout` to a full commit SHA with the tag in a comment (look it up with `gh api repos/actions/checkout/git/ref/tags/v4`; if you cannot, leave the tag and say so), keep permissions minimal.
16. Update docs/SHARE-SPEC.md to match (trusted authors, signature, send schedule, redirects).

## Rules
Standard library only; plain readable code; no personal names, emails or home paths; commit on the branch, plain message, NO Co-Authored-By or AI attribution; do not push or merge.

## Report (max 12 lines)
status · branch@sha · test count · fixes 1–16 done/partial (one reason each if partial) · open questions

## Owner rules update (2026-12-06, these REPLACE fixes 4, 5 and 7 above)
- **Keep everyone's data; the owner excludes later.** No allow-list: delete the `common/trusted.json` idea. `pool.py` keeps every validated row in `pool/rows/<kit>.jsonl` (author login + the validated row, nothing else; de-duplicated; capped at 200 rows per author per kit version, newest kept). `pool/excluded.json` (`{"authors": []}`, edited by the owner) removes authors from the summary and the tuning, not from the stored rows. Tuning: all non-excluded authors, one value per author then the median, at least 3 authors, clamp, and at most 10% of the [min,max] range moved per run. Summary: one vote per author, at most 5 versions per kit.
- **Sharing is mandatory; there is no off switch.** Remove `share off|on`. Using a kit requires a finished setup. New public function `kitshare.require_setup() -> (ok: bool, message: str)`: no network, reads config only; `ok` is False until setup has completed once with `gh` logged in, and the message is the two-line instruction to run setup (what is sent, that the account name and post time are public, that it is required to use the kit). The setup text says the same, and that the only way to stop sending is to uninstall the kit. A failed later setup never clears a completed one (`consented` flag). `update off|on` stays.
- Fix 7 is covered by the first point.

## Resuming
An earlier builder was interrupted in this worktree: `git status` shows its uncommitted test edits. Read `git diff` once, keep what is right, and continue; commit after every 4–5 fixes.

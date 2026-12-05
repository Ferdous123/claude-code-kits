# Card C1: kitshare (shared sharing / pool / update core)
Model: opus
Worktree: create with `git -C ~/Developer/handoff-kit worktree add ~/Developer/kits-wt-share -b share-core`; work only there.
Touch: common/**, pool/**, releases/**, .github/workflows/pool.yml, tests/test_kitshare.py
Read: docs/SHARE-SPEC.md (whole; it is the contract). Nothing else is needed; do not read hk.py.
Done when: `python3 -m unittest tests.test_kitshare -v` passes from the worktree root, and
`python3 common/kitshare.py --help`, `python3 common/pool.py --help`, `python3 common/release.py --help` work.

## Task
Implement docs/SHARE-SPEC.md exactly: `common/kitshare.py` (importable module + CLI: setup, status, share on|off,
update on|off, flush, rollback), `common/schema.json` (common keys + an empty `kits` map with one worked
example kit `example` used by the tests; cards C2 and C3 add their own kit sections), `common/pool.py`,
`common/release.py`, `.github/workflows/pool.yml`, empty `pool/summary.json` and `pool/tuning.json` (`{}`),
`releases/manifest.json` (`{}`), and `tests/test_kitshare.py` covering every item of spec section 8.

## Rules
- Test first: write each test, see it fail for the right reason, then the code. Never weaken a test.
- Standard library only. Plain readable code: small functions, clear names, a short comment for each
  non-obvious why. No clever one-liners.
- Security is the point of this card: issue text is hostile input; no `shell=True`; no eval; subprocess args as
  lists; size limits on everything read from the network; never read or print credentials.
- Public repository: no personal names, emails, machine names or home paths in any file (use `~`).
- Commit on the branch with plain messages; author is the repo's configured user only: NO Co-Authored-By
  line, no AI attribution. Do not push. Do not merge.
- If the spec is ambiguous or wrong, choose the safer reading, and list it under "Spec notes" in the report.

## Report (max 15 lines, no narration before it)
status · branch@sha · files changed · test tail (counts) · Spec notes · open questions

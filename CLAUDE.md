# Working in this repository (claude-code-kits)

Read this first, on any machine and any account. It is short on purpose.

## The one rule that is easy to forget
A plain `git push` updates nobody. Installed copies only accept a **signed release**.
After ANY change to a kit that should reach users:

1. Run the tests of what you touched (see below).
2. Run `python3 common/ship.py` (it pushes, signs a release for the kits that changed, pushes the signed list, and checks it). `--dry-run` shows the plan.
3. Tell the owner in one line which kits were released and at which version.

`ship.py` needs the release signing key (`~/.claude/kits/release_key`, or `--key`, or env `KITS_RELEASE_KEY`). The key lives only on the owner's machine(s) and is never committed, pasted or printed. **If the key is not on this machine:** push the work, do NOT try to make a key, and tell the owner: "release pending: run `python3 common/ship.py` on the machine that has the key".

Never push, release, merge to `main` or delete a branch without the owner's word.

## Start and end of a session
- Start: `python3 skill/handoff/hk.py boot` and read nothing else. If it prints `ASK FIRST`, ask the owner those questions before any other step.
- End: finish what is running, then run the handoff skill. Open questions stay in the handoff; do not list them in the closing reply.

## How work is done here
- Follow the orchestrate skill (`orchestrate/skill/SKILL.md`): plan before spawning, one task card per piece of work (`docs/briefs/`), builders test first, an independent reviewer that proves by running for anything risky, the lead reads short verdicts only.
- Replies follow `orchestrate/skill/OUTPUT_RULES.md`: result first, five lines at most, milestones only.
- Code: Python standard library only, plain and readable, works on macOS, Linux and Windows.
- This repository is public: no personal names, emails, machine names, home paths or private project names in any file or commit. Commits carry the owner's name only: no Co-Authored-By line, no AI attribution.

## Tests
| Changed | Run |
|---|---|
| `skill/handoff/**` | `python3 -m unittest discover -s tests -p "test_hk*.py"` (about 10 minutes) |
| `common/**` | `python3 -m unittest discover -s tests -p "test_kitshare.py"` and `-p "test_install_all.py"` |
| `orchestrate/**` | `python3 -m unittest discover -s orchestrate/tests` |
| `usage-gate/**` | `cd usage-gate && ./check.sh` |

## Where things are
Kits: `skill/handoff/` (hk.py), `orchestrate/`, `usage-gate/`, `research-workflow/`. Shared sharing, pooling and update code: `common/` (contract: `docs/SHARE-SPEC.md`). Signed release list: `releases/`. Pooled numbers: `pool/`. One installer: `install_all.py`.

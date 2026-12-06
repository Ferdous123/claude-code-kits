# Handoff

## Anchor
Goal: Armed Claude Code sessions stop cleanly near the 5-hour or weekly plan limit and resume by themselves after the reset, at no token cost.
Milestone: M3 Linux and Windows
Ends when: arm, status, a Telegram alert and /continue work in VS Code on the DGX Spark (Linux ARM64) and on Windows, and `usage-gate/check.sh` is green on main.
Workflow: change usage-gate/gate.py test first in usage-gate/tests/test_gate.py, `usage-gate/check.sh`, `usage-gate/install.sh`, verify live in a session.
Out of scope: gating sessions that never ran /usage-gate; any token-costing usage source.
Decides: owner

## State
Main: main @ d63760b check:pass
This session worked on the whole repository, not only usage-gate: all merged and pushed (local and remote at d63760b); remote has no unmerged branches.
Kits in releases/manifest.json: handoff 10, orchestrate 5, usage-gate 1, research-workflow 1 (signed manifest); shared code in common/, one installer install_all.py, common/ship.py.
Installed on this machine only; the usage-gate suite passed in the full check, the kit suites were run by hand.
usage-gate: gate.py, skill, install.py and tests unchanged since the earlier handoff; D22 (expired CLI login waits) is merged.
Not run anywhere: Linux and Windows for the new code; the SessionStart and spawn hooks in a real new session; a real telemetry send; the pool GitHub Action on real data; a fresh install from the repository link.
usage-gate's SKILL.md is not in its signed release (only gate.py updates itself); `checks.full` covers usage-gate only.
The release signing key exists on one machine only; without it, push and say "release pending".

## Next
| # | Step | Brief | Model | Done when |
|---|---|---|---|---|
| 1 | Live check on DGX Spark and Windows (port brief item 7): owner installs from claude-code-kits per README; lead reads outputs and fixes | usage-gate/docs/briefs/port-linux-windows.md | strongest | arm, status, Telegram alert and /continue work on both |
| 2 | Stop rewriting gate commands: session id from env (probe CLAUDE_CODE_SESSION_ID in Bash calls) | - | smallest | probe result recorded, then a middle brief if yes |
| 3 | Refresh check: gate.log "refreshed login" lines after 8 h+ | - | smallest | a refresh row exists and status still reads |
| 4 | Fresh install from the repository link on a second machine, Windows or Linux, using install_all.py | - | smallest | install_all.py ran there, `python3 install_all.py` output and installed.json versions pasted into the notes, and every failure listed |
| 5 | See the SessionStart output-rules hook and the orchestrate spawn hook work in a real new session | - | smallest | a new session shows the output rules at start and a spawn asks the dialog; both results recorded |
| 6 | Add the kit test suites (CLAUDE.md table) to `checks.full` in hk.json so the pass row covers them | - | middle | `hk run full --record` passes and its log shows the handoff, kitshare, install_all and orchestrate suites ran |
| 7 | Put usage-gate's SKILL.md under signed update (release file list, installer, tests) | - | middle | a signed release lists usage-gate/skill/SKILL.md and a test shows an installed copy takes the new file |
| 8 | First real telemetry send, and one run of the pool workflow on real data | - | smallest | one issue comment posted by a real `hk record` and one pool run output saved, both described in the notes |

## Questions
| # | Question | Blocks |
|---|---|---|
| 1 | Should this repository get its own handoff and Anchor covering all kits (today hk.json points at usage-gate's notes and the Anchor is the usage-gate milestone)? | - |
| 2 | Releases only from the machine that holds the signing key, or will the owner copy the key to other machines? | - |
| 3 | Delete the eight merged local branches (handoff-v5 hook-ask install-all lean never-stuck orchestrate share-core share-fix)? | - |

## How to work
- Source of truth is this repo; `python3 usage-gate/install.py` copies usage-gate/gate.py and the skill into ~/.claude and merges the hooks (idempotent).
- Tests use an isolated HOME and `USAGE_GATE_FAKE="<5h>,<weekly>"`; `USAGE_GATE_QUIET=1` silences notifications.
- Run each gate command in a response of its own, never batched with another call (four misfires so far; the hook rewrites them to add `--session`); arm, spawn and re-arm in separate responses.
- A paused session refuses its own edits; live tests that change the session file need the owner to run the command in a terminal.
- Never refresh the default login `Claude Code-credentials` (the CLI owns it); never print tokens.
- Telegram (D8/D9): `~/.claude/usage-gate/telegram.json` (mode 600: token, chat_id, optional machine); `usage-gate/gate.py telegram setup` (token on stdin) / `test`. Tests use `USAGE_GATE_TELEGRAM_API` (fake server), `USAGE_GATE_NO_OSASCRIPT=1`, `USAGE_GATE_FAKE_AGE=<s>`.
- Telegram commands: `usage-gate/gate.py telegram poll` (rate limit `USAGE_GATE_POLL_INTERVAL`, default 15 s; tests also use `USAGE_GATE_TICK` for loop sleeps), `usage-gate/gate.py listen`; state in `telegram-last.json`, `telegram-msgs.json` and `telegram-polled`. Owner `/stop` and `/pause` set `manual` in the session file and hold until `/resume`/`/continue`.
- Debug: `~/.claude/usage-gate/gate.log`, session state in `~/.claude/usage-gate/sessions/<id>.json`.
- Work happens in ~/Developer/handoff-kit (claude-code-kits); the old private repo ~/Developer/usage-gate is kept read-only for history.
- Briefs must ask for tests that are red on behaviour, not through a helper error (builder's first 429 tests were red via a KeyError).
- Before a live Telegram test, check `ps` for gate loops started before the last install; never stop another session's process (D19).
- Work follows root `CLAUDE.md`.
- After any kit change run `python3 common/ship.py` (a plain push updates nobody; the signing key lives on one machine: without it push and say "release pending").
- Kit tests per the table in `CLAUDE.md`.

## Read first
| Ref |
|---|
| usage-gate/docs/briefs/port-linux-windows.md |

## Read when
| Trigger | Ref |
|---|---|
| changing gate behaviour | usage-gate/gate.py |
| changing what Claude is told to do | usage-gate/skill/SKILL.md |
| a test fails | usage-gate/tests/test_gate.py |
| a past choice is questioned | usage-gate/docs/DECISIONS.md |
| changing sharing, pool or update code | docs/SHARE-SPEC.md#6. Automatic update |
| changing orchestrate | orchestrate/skill/SKILL.md |
| releasing | CLAUDE.md |

## Never read
| Path |
|---|
| .hk/ |

## Exists
| Piece | Status | Evidence | Paths |
|---|---|---|---|
| Gate hook + commands | tested (172 tests); used by hand in sessions on the Mac (no ledger row for that); not run on Linux or Windows | check:d63760b | usage-gate/gate.py |
| /usage-gate skill | installed; used by hand in both apps on the Mac (no ledger row for that) | check:d63760b | usage-gate/skill/** |
| Installer (shell) | ran on the Mac earlier, copy matched | check:d63760b | usage-gate/install.sh |
| Installer (python) | tested (atomic copy); ran on the Mac with absolute hook paths; not run on Linux or Windows | check:d63760b | usage-gate/install.py |
| 429 handling | tested; arm read real usage by hand on the Mac; back-off not seen against a real 429 | check:d63760b | usage-gate/gate.py |
| Telegram alerts + commands | tested with fake server; real alerts seen by hand on the Mac (no ledger row) | check:d63760b | usage-gate/gate.py, usage-gate/tests/** |
| Telegram buttons + menu | tested with fake server; menu and Continue button tried by hand 2026-11-21 (no ledger row) | check:d63760b | usage-gate/gate.py |
| reexec-on-update | tested (172 tests); never run outside tests | check:d63760b | usage-gate/gate.py, usage-gate/install.py |
| Soft tells (D21) + blocked.md | tested; soft tell seen by hand on the Mac (no ledger row) | check:d63760b | usage-gate/gate.py, usage-gate/skill/** |
| Handoff kit v5+ | tested (suite passed in this session, run by hand); installed on one machine; not run on Linux or Windows | c6673ee | skill/handoff/** |
| Orchestrate kit | tested (suite passed in this session, run by hand); installed on one machine; not run on Linux or Windows | fb490ca | orchestrate/** |
| Kitshare, pool, release | tested (suite passed in this session, run by hand); installed on one machine; not run on Linux or Windows | fb490ca | common/** |
| Installer (all kits) | tested (suite passed in this session, run by hand); installed on one machine; not run on Linux or Windows | fb490ca | install_all.py |

## Parked
| Branch | Tip | Verified | Not verified | Next |
|---|---|---|---|---|

## Findings
| Sev | Finding | File |
|---|---|---|
| med | hk record wrote first_fails `-` although the first `hk check` of this handoff printed 7 FAIL lines (the failing run is not counted once the handoff text is fixed) | skill/handoff/hk.py |
| low | A pass row made today by the current hk is reported as "pre-v5 pass row" until the project has a v5 metrics row | skill/handoff/hk.py |
| low | The start prompt's reading step includes `git pull`; a cold-start reader in an exported folder cannot run it (the quiz was answered from the boot output of the export) | usage-gate/START_PROMPT.md |
| low | `claude` NEW_WORK regex misses leading space/newline, nohup/env/timeout, $( and full paths; catches '; claude' inside quoted text | usage-gate/gate.py |
| low | blocked.md archive: 1 s name resolution; when listen, wait and timer all handle one /continue, later messages say none were refused | usage-gate/gate.py |
| low | blocked.md trim past 200 lines rewrites in place (concurrent deny can be lost); post_tell not cleared on phase change | usage-gate/gate.py |
| low | Soft tell arrives twice (PreToolUse and PostToolUse both delivered live); the PostToolUse repeat can go | usage-gate/gate.py |
| low | Background `wait` dies if the app restarts or the Mac sleeps long; the session then resumes on the next message only | usage-gate/gate.py |
| low | Side sessions must be armed on their own (skill tells the lead to add it to briefs) | usage-gate/skill/SKILL.md |
| low | Hook adds ~50 ms per tool call in every session (fast exit when not armed) | usage-gate/gate.py |
| low | `usage-gate/gate.py off` is not a command (skill maps `/usage-gate off` to `disarm`) | usage-gate/gate.py |
| low | Bare /help is answered by every machine with armed sessions | usage-gate/gate.py |
| low | Child send has no overall deadline (DNS) | usage-gate/gate.py |
| low | Two-tick reexec untested on a half-written file | usage-gate/gate.py |
| low | Kit suites are not in `checks.full`; no ledger row proves them (Next row 6) | hk.json |
| low | Pool workflow and telemetry send never ran on real data (Next row 8) | common/** |

## Decisions
D1–D34 in usage-gate/docs/DECISIONS.md; D11–D13, D15, D16, D18, D20 and D31–D34 taken on the owner's behalf. Kit fix (section 10): hk C4 failed on a reverted Anchor typo; now compares with one baseline (kit 7f7b57f, pushed).

## Machines
the Mac: the app account (keychain `Claude Code-credentials-<hash>`, gate-refreshed); the CLI account (keychain `Claude Code-credentials`). Remote: origin (claude-code-kits). Mac app now signed in to the CLI account (owner, 2026-11-21).
the Mac: Telegram configured (~/.claude/usage-gate/telegram.json, mode 600); kits installed with install_all.py.
Windows PC: VS Code extension; not set up.
DGX Spark (lab, Linux ARM64): VS Code extension; not set up.

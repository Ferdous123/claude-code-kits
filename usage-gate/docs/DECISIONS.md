# Decisions

| Id | Date | Decision | By |
|---|---|---|---|
| D1 | 2026-11-21 | Gate only sessions that ran /usage-gate; owner opens new sessions freely | owner |
| D2 | 2026-11-21 | Soft (default 80): ask continue/pause with timeout (default 10 min), then pack up; hard (default 95): agents checkpoint and stop | owner |
| D3 | 2026-11-21 | Resume by itself when both limits < soft, or when the owner says resume | owner |
| D4 | 2026-11-21 | Usage from each account's own Claude Code login, no token-costing fallback; notify on login failure | owner |
| D5 | 2026-11-21 | App account read via second CLI login `CLAUDE_CONFIG_DIR=~/.claude-appacct`; gate refreshes only that login | owner / Claude |
| D6 | 2026-11-21 | "continue" lasts until hard; "resume" at hard turns gating off until below soft | Claude (owner's behalf) |
| D7 | 2026-11-21 | Remote is the local bare repo ~/Developer/remotes/usage-gate.git | Claude (owner's behalf) |
| D8 | 2026-11-21 | Telegram notifications in addition to macOS notifications (both kept) | owner |
| D9 | 2026-11-21 | One Telegram bot shared by all machines; messages name machine and account; commands pick the machine by replying to its message or naming it | owner |
| D10 | 2026-11-21 | Targets: macOS, Windows, Linux (DGX Spark ARM64); VS Code extension first, Mac app too | owner |
| D11 | 2026-11-21 | Commands reach a session through a background `gate.py listen` that exits to wake it; no tmux, no token-costing Channels | Claude (owner's behalf) |
| D12 | 2026-11-21 | On Linux and Windows read ~/.claude/.credentials.json read-only and never refresh it | Claude (owner's behalf) |
| D13 | 2026-11-21 | A phone /stop or /pause is lifted only by the owner (phone or terminal); the hook denies the model's continue/resume/disarm/arm meanwhile | Claude (owner's behalf) |
| D14 | 2026-11-21 | Public repo Ferdous123/claude-code-kits (renamed from handoff-kit); usage-gate copied in by publish.sh, scrubbed; docs stay private | owner |
| D15 | 2026-11-21 | Telegram prefix `[machine · email · project #sid4]` | Claude (owner's behalf) |
| D16 | 2026-11-21 | A bare phone command goes to every armed session on every machine; reply or machine name narrows it | Claude (owner's behalf) |
| D17 | 2026-11-21 | Windows and DGX Spark install from the public repo claude-code-kits (clone + installer); no private remote; development stays on the Mac | owner |
| D18 | 2026-11-21 | Port details: no keychain means read the login file; `USAGE_GATE_NO_KEYCHAIN` forces that. Fallback lock file counts as stale after the wait timeout (not 30 s). `save_sess` raises "session file is busy" instead of writing without the lock. Session files are mode 600 on POSIX. Installer writes `"<sys.executable>" -I "<gate.py>" hook` (forward slashes on Windows) | Claude (owner's behalf) |
| D19 | 2026-11-21 | Live tests never stop or message other sessions' processes; buttons act only on their own session | owner |
| D20 | 2026-11-21 | Only a lone gate command is auto-allowed by the hook; the installed copy ignores USAGE_GATE_* test overrides | Claude (owner's behalf) |
| D21 | 2026-11-21 | Soft phases (asked, packing, paused_soft) tell, not block: only NEW_WORK is denied; hard, paused_hard and phone stop/pause still block | owner |
| D22 | 2026-11-21 | A CLI-owned login past its expiresAt is not sent to the API: up to 30 min it is "waiting for Claude Code to refresh its login" (stale reading gates, 15-min notice); after 30 min it is "log in again" | owner (fix approved), 30 min by Claude |
| D23 | 2026-12-05 | Sharing is mandatory for handoff and orchestrate (no off switch; a kit refuses to run until `kitshare.py setup`); numbers and fixed labels only, sent as GitHub issue comments | owner |
| D24 | 2026-12-05 | Keep every sender's data; the owner excludes accounts later in `pool/excluded.json` (no allow-list) | owner |
| D25 | 2026-12-05 | Updates are fully automatic but only from a signed manifest (owner agreed to the signing key) | owner |
| D26 | 2026-12-05 | Handoff: open questions are asked at the next session's start (`hk boot` prints ASK FIRST), never listed in the closing reply | owner |
| D27 | 2026-12-05 | Orchestrate spawn hook never leaves work stuck: asks in a dialog (10 minutes), then takes a safe fallback and records it; away mode; only an explicit Block is a hard no | owner |
| D28 | 2026-12-05 | No separate ADHD kit: its rules (i-have-adhd, MIT) merge into `orchestrate/skill/OUTPUT_RULES.md`, always on through a SessionStart hook; keep the why-section and bad/good examples | owner |
| D29 | 2026-12-05 | Chat stays very short (5 lines, milestones only); agents take at most 3 cards then retire; journal and status board are the record | owner |
| D30 | 2026-12-05 | One installer and auto-update for every kit; after any change run `python3 common/ship.py` (rule in root CLAUDE.md) | owner |
| D31 | 2026-12-05 | Pooled tuning needs 3 accounts, clamps, 10% move per run | Claude (owner's behalf) |
| D32 | 2026-12-05 | Spawn-hook ask timeout capped at 640 s | Claude (owner's behalf) |
| D33 | 2026-12-05 | A pass row from another machine or before v5 is a WARN (unverifiable), not a FAIL | Claude (owner's behalf) |
| D34 | 2026-12-05 | Per-kit release refs so one kit can be released alone | Claude (owner's behalf) |

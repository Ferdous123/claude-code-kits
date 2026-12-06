# Card C4: spawn hook asks the owner instead of blocking; no answer in 10 minutes = block
Model: opus
Worktree: `git -C ~/Developer/handoff-kit worktree add ~/Developer/kits-wt-hook -b hook-ask main`; work only there.
Touch: orchestrate/**, common/schema.json (orchestrate section only)
Read: orchestrate/skill/SKILL.md sections 3 and 5; in orchestrate/skill/orc.py only the hook and spawn-check functions (grep `^def ` then `hook`, `spawn_check`, `fable`); orchestrate/install.py; the hook tests in orchestrate/tests/test_orc.py (grep `hook`).
Done when: `python3 -m unittest discover -s orchestrate/tests` passes with the new tests red first; `python3 orchestrate/skill/orc.py version` prints version 2.

## Owner rule (2026-12-06)
The spawn hook must never block outright. In each of the three cases where it blocks today (model fable without a token; a named card that fails lint or was edited since its lint; a model below the card's model) it ASKS the owner. Allow → the spawn goes ahead. Block → denied. No answer within 10 minutes → denied.

## Task (test first)
1. New function `ask_owner(question, timeout_s) -> "allow" | "block" | "timeout" | "unavailable"`:
   - macOS: `osascript` `display dialog` with the one-line reason, buttons Block / Allow, default Block, `giving up after <timeout_s>`, title "orchestrate"; argv as a list, the text passed as an argument to the script (never interpolated into AppleScript source), so a card path or prompt text cannot inject script.
   - Linux: `zenity --question --timeout` if present; Windows: PowerShell `WScript.Shell` Popup with a timeout, same no-interpolation rule. No tool / no display / any error → "unavailable".
   - Env `ORC_ASK_FAKE=allow|block|timeout|unavailable` replaces the dialog (tests only); `ORC_ASK_TIMEOUT_S` overrides the default 600 (clamped 5..1800); config key `ask_timeout_s` in orc.json likewise.
2. `hook-spawn`: for the three cases call `ask_owner`. "allow" → allow the spawn (for fable this counts as the owner's yes: same effect as a used `fable-ok` token; count `fable_asks`/`fable_approved`). "block" or "timeout" → deny, with the reason line saying which ("owner blocked" / "no answer in 10 minutes"). "unavailable" → return the PreToolUse decision `ask` with the reason (Claude Code then shows its own permission prompt; say in the README that this fallback has no time limit). Every outcome is counted in the metrics (new numeric columns `hook_asks`, `hook_allowed`, `hook_blocked`, `hook_timeouts`; add them to the orchestrate section of common/schema.json: that file is in Touch for this one section only) and logged as one line in `.orc/hook.log` (time, case, outcome; no prompt text).
   The hook still fails OPEN on its own errors and when the project has no `.orc/`, and still allows card-less spawns.
3. `spawn-check` (the manual command) keeps refusing as today, but its message says the hook would ask.
4. `install.py --hook`: the hook entry gets `"timeout": 660` (seconds) so Claude Code does not kill the hook while the dialog is open; re-running the installer updates an existing entry in place (idempotent, other hooks kept). Test both.
5. Docs: SKILL.md section 3 (Fable line) and section 5 or Never: one line each: the hook asks the owner with a 10-minute limit; no answer means blocked, carry on with other work and do not retry the same spawn until the owner answers. README: the hook section, platform notes, the fallback, what was not run (live dialog in a real session, Linux, Windows).
6. Version becomes 2.

## Rules
Standard library only; plain readable code; no personal names, emails or home paths; never show a real dialog in tests; commit on the branch, plain message, NO Co-Authored-By or AI attribution; do not push or merge. Stop and report `blocked` rather than guess if something here cannot work.

## Report (max 10 lines)
status · branch@sha · test count · items 1–6 · anything not verifiable here · open questions

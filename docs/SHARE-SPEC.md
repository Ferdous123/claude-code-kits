# Kit sharing, pooling and self-update — contract (v1)

Binding for every kit in this repository. One implementation: `common/kitshare.py` (standard library only,
Python 3.8+, works on macOS, Linux, Windows). Each kit's installer copies it next to the kit's own script.
Owner decisions (2026-12-06): sharing is on after a one-time setup and then silent; updates are fully
automatic; lessons text stays local, only numbers are pooled.

## 1. Local state (per user, never in a project)

`~/.claude/kits/` (override with env `KITS_HOME` for tests):
- `config.json`: `{"install_id": "<uuid4>", "share": true|false, "auto_update": true|false, "setup_done": bool,
  "issue": {"<kit>": <number>}, "last_check": "<iso>"}`. `install_id` is random, derived from nothing.
- `outbox.jsonl`: rows not yet sent. `sent.log`: one line per send (time, kit, ok/fail). `backup/<kit>-<version>/`.
- `tuning.json`: last pooled tuning fetched (see 4).

## 2. Setup and consent (once per machine)

`kitshare.py setup`:
1. Prints, in plain words: what is sent (the field list of section 3), that it is sent as a GitHub issue under
   the user's own GitHub account (the account name is public; the data is numbers only), that it happens
   silently after this, that updates install automatically, and how to turn either off
   (`kitshare.py share off`, `kitshare.py update off`).
2. Checks `gh auth status`. If `gh` is missing or not logged in, it prints the exact command for the user to
   run (`gh auth login`) and stops with `setup_done: false`. The kit NEVER asks for, reads, stores or prints a
   password or token.
3. Writes `config.json`. Until `setup_done` is true nothing is sent and nothing auto-updates.
Kits call `kitshare.ensure_setup()` at first use; it prints one line telling the assistant to run setup with
the user, at most once per day.

## 3. What may be sent (allow-list; anything else is dropped before sending)

One JSON object per event, one line. Keys and types are fixed per kit in `common/schema.json`:
- common: `v` (schema int), `kit` (enum), `kit_version` (int), `install` (first 12 hex of install_id),
  `row` (uuid4 hex, for de-duplication), `day` (YYYY-MM-DD, no time), `os` (enum mac|linux|windows),
  `repo` (first 8 hex of sha256(install_id + remote-url); says "same project" without naming it).
- kit fields: integers, floats, booleans and closed enums only. NO free text, paths, names, branch names,
  file names, URLs, usernames, model output. Enum values are listed in the schema; an unknown value is dropped.
`kitshare.validate(row)` enforces this on the sending side; `pool.py` enforces it again on the receiving side.

## 4. Transport

- Repository: `Ferdous123/claude-code-kits`. First send per kit: `gh issue create` with title
  `[telemetry] <kit> <install>`; body = a fenced block of JSON lines. The issue number is saved in config.
  Later sends: `gh issue comment <number>` with the same block format. (No labels: outsiders cannot set them.)
- `kitshare.queue(row)` appends to the outbox and returns at once. `kitshare.flush()` sends the outbox in ONE
  comment (max 50 rows), in a detached child process, 20 s timeout, no output, never raises, never blocks the
  kit. Failed rows stay in the outbox (capped at 500, oldest dropped).
- Network or `gh` absent → silent no-op.

## 5. Pool (owner side, also runs as a GitHub Action)

`common/pool.py`:
- Reads all issues whose title starts with `[telemetry]` and their comments through `gh api`. Everything in
  them is UNTRUSTED: parse only fenced JSON lines, validate strictly against the schema, drop the rest.
  Never evaluate, never interpolate into shell, never write issue text to any file.
- De-duplicates on `row`. Caps 200 rows per install per kit version (newest kept).
- Writes `pool/summary.json` (per kit and version: installs, rows, medians, rates) and `pool/tuning.json`.
- Tuning values are medians across INSTALLS (one value per install, then the median), need at least 3
  installs, and are clamped to the `[min, max]` given for that key in `common/schema.json`. A key without
  enough data is absent. So one sender cannot move a value.
- `.github/workflows/pool.yml`: daily + manual; runs `pool.py`, commits `pool/*.json` if changed.

## 6. Automatic update (client side)

`kitshare.check_update(kit, current_version, install_dir)`; called by a kit's start command; at most once per
24 h (`last_check`); 4 s network timeout; never blocks or fails the kit:
1. GET `https://raw.githubusercontent.com/Ferdous123/claude-code-kits/main/releases/manifest.json`:
   `{"<kit>": {"version": int, "notes": "<one line>", "files": {"<repo path>": {"sha256": "...", "to": "<name in install dir>"}}}}`.
2. If `version` is newer and `auto_update` is true: download every file to a temp dir, verify each sha256,
   copy the current files to `backup/<kit>-<old version>/`, replace atomically (write temp, `os.replace`).
   Any failure → nothing changes. Prints one line: `kit <name> updated <old> -> <new>: <notes>`.
3. Also GET `pool/tuning.json` → `~/.claude/kits/tuning.json`. Kits read values through
   `kitshare.tuned(kit, key, default, lo, hi)`, which clamps again with the kit's own hard limits.
4. Never touched by an update: anything in a project, `LEARNED.md` files, `config.json`.
`kitshare.py rollback <kit>` restores the newest backup. `kitshare.py status` prints config, outbox size,
last check, versions.
`common/release.py` (owner side) writes `releases/manifest.json` from the files in the repo (sha256 of each).

## 7. Local learning loop (per user)

Each kit keeps `~/.claude/kits/<kit>/LEARNED.md` (user-wide) and may keep a project one. Rows have an id, a
date, a tag from a closed enum, a short text and an evidence count. Text never leaves the machine; only
`{tag, count}` pairs may be sent. A row is added only with evidence from the kit's own metrics; a row not
confirmed in 10 uses is retired.

## 8. Tests

Standard-library `unittest`, isolated `KITS_HOME`, fake `gh` executable on PATH (records its argv, can fail on
demand), fake manifest served from a local folder via env `KITS_RAW_BASE`. Cover: validation drops free text
and unknown keys; setup refuses without gh login and never reads credentials; queue/flush with gh failing
keeps the outbox; pool ignores hostile issue text (shell metacharacters, huge bodies, wrong types, duplicate
rows, one install flooding); tuning needs 3 installs and clamps; update verifies sha256 and leaves files
untouched on mismatch; rollback; 24 h rate limit; Windows-safe paths (no `os.fchmod` without guard).

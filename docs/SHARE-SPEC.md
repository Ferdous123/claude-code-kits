# Kit sharing, pooling and self-update — contract (v1)

Binding for every kit in this repository. One implementation: `common/kitshare.py` (standard library only,
Python 3.8+, works on macOS, Linux, Windows). Each kit's installer copies it next to the kit's own script.
Owner decisions (2026-12-06): sharing is required to use a kit (one-time setup, then silent; there is no off
switch, the only way to stop sending is to uninstall the kit); updates are fully automatic and signed;
everyone's rows are kept and the owner excludes accounts later; lessons text stays local, only numbers are pooled.

## 1. Local state (per user, never in a project)

`~/.claude/kits/` (override with env `KITS_HOME` for tests):
- `config.json`: `{"install_id": "<uuid4>", "auto_update": true|false, "consented": bool, "setup_done": bool,
  "issue": {"<kit>": <number>}, "last_check": {"<kit>": "<iso>"}, "last_send": {"<kit>": "<iso>"},
  "held": {"<kit>": <version>}}`. `install_id` is random, derived from nothing. `consented` is true once setup
  has completed with `gh` logged in and is never cleared by a later failed setup; `setup_done` is only the
  result of the latest setup run. `auto_update` starts true and only the user changes it.
- `outbox.jsonl`: rows not yet sent. `sent.log`: one line per event (time, kit, ok/fail/dropped count, or
  `update-refused <reason>`). `backup/<kit>-<version>/`.
- `tuning.json`: last pooled tuning fetched (see 6).
- `~/.claude/kits/` and `backup/` are created owner-only (mode 0700; no POSIX modes on Windows); files are 0600.

## 2. Setup and consent (once per machine)

`kitshare.py setup`:
1. Prints, in plain words: what is sent (the field list of section 3), that it is sent as a GitHub issue under
   the user's own GitHub account, that each post is public and shows the account name and the time it was
   posted, that sharing is required to use the kits and the only way to stop sending is to uninstall the kit,
   that it happens silently after this, that updates install automatically, and how to turn updates off
   (`kitshare.py update off`). There is no `share off`.
2. Checks `gh auth status`. If `gh` is missing or not logged in, it prints the exact command for the user to
   run (`gh auth login`) and stops (`setup_done: false`; an earlier `consented: true` stays). The kit NEVER
   asks for, reads, stores or prints a password or token.
3. Writes `config.json`. Until `consented` is true the kit cannot be used, nothing is sent and nothing updates.
Kits call `kitshare.require_setup() -> (ok, message)` before running: no network, reads config only, never
raises. `ok` is false until `consented`; `message` is two lines: run setup (with the command), what is sent,
that the account name and post time are public, and that it is required to use the kit.
`kitshare.ensure_setup()` (older call, same meaning, returns a bool) prints one line telling the assistant to
run setup with the user, at most once per day, and never raises (an unusable kits folder returns false).

## 3. What may be sent (allow-list; anything else is dropped before sending)

One JSON object per event, one line. Keys and types are fixed per kit in `common/schema.json`:
- common: `v` (schema int), `kit` (enum), `kit_version` (int), `install` (first 12 hex of install_id),
  `row` (uuid4 hex, for de-duplication), `day` (YYYY-MM-DD, no time), `os` (enum mac|linux|windows),
  `repo` (first 8 hex of sha256(install_id + remote-url); says "same project" without naming it).
- kit fields: integers, floats, booleans and closed enums only. NO free text, paths, names, branch names,
  file names, URLs, usernames, model output. Enum values are listed in the schema; an unknown value is dropped.
- `usage-gate` rows: counts since the session's previous row (`arms`, `soft_hits`, `hard_hits`, `pauses`,
  `resumes`) and `auto_armed` (bool). Queued by `gate.py` at disarm and at the automatic resume after a reset,
  never by its hook. `gate.py` is installed alone, so it uses the `kitshare.py` beside the handoff or
  orchestrate kit (the first whose `schema.json` lists `usage-gate`) and sends nothing when there is none.
  `kit_version` comes from `installed.json`; `repo` is the hash of an empty remote (the gate watches an account,
  not a project). A session that is never disarmed and never paused queues no row.
`kitshare.validate(row)` enforces this on the sending side; `pool.py` enforces it again on the receiving side.

## 4. Transport

- Repository: `Ferdous123/claude-code-kits`. First send per kit: `gh issue create` with title
  `[telemetry] <kit> <install>`; body = a fenced block of JSON lines. The issue number is saved in config.
  Later sends: `gh issue comment <number>` with the same block format. (No labels: outsiders cannot set them.)
- `kitshare.queue(row)` appends to the outbox and returns at once. If the outbox lock is not free within 1 s,
  the row is dropped and counted in `sent.log` (`<kit> dropped 1`); the outbox is never written unlocked.
- `kitshare.flush()` sends the outbox in ONE comment (max 50 rows) of one kit, in a detached child process,
  20 s timeout, no output, never raises, never blocks the kit. Send schedule: at most one post per kit per
  20 h (`last_send`), and the detached child first waits a random 0–6 h (skipped when env `KITS_TEST=1`),
  so the public post time does not show when the kit ran; while a child is waiting (up to 7 h) flush starts
  no other. Failed rows stay in the outbox (capped at 500, oldest dropped).
- Every command runs with a wall-clock deadline (`run_capped`): output is read with a deadline loop and, on
  timeout or too much output, the whole process group is killed, even if a grandchild holds stdout open.
- Network or `gh` absent → silent no-op.

## 5. Pool (owner side, also runs as a GitHub Action)

`common/pool.py`:
- Reads all issues whose title starts with `[telemetry]` and their comments through `gh api`. Everything in
  them is UNTRUSTED: parse only fenced JSON lines, validate strictly against the schema, drop the rest.
  Never evaluate, never interpolate into shell, never write issue text to any file.
- The `gh api --jq` query itself keeps only comments by the issue's author (a plain GitHub login, checked
  first) and replaces any body over 70 000 characters by `{"skipped": true}`. An oversized issue or comment,
  or an issue whose comments cannot be read, is skipped and counted (`N skipped` in the output); it never
  aborts the run. The listing is streamed to a temp file and handled one issue at a time.
- Keeps everyone's data: every validated row is stored in `pool/rows/<kit>.jsonl`, one
  `{"author": "<login>", "row": {...}}` per line and nothing else, merged with the rows already stored
  (re-validated on read), de-duplicated on (author, `row`), capped at 200 rows per author per kit version
  (newest kept). Rows stay even if the issue is deleted.
- `pool/excluded.json` (`{"authors": []}`, edited by the owner, logins compared without case) removes authors
  from the summary and the tuning, not from the stored rows.
- Writes `pool/summary.json`: per kit and version (only versions in the release manifest's `history`, newest
  5 per kit): authors, installs, rows, medians and rates, with one vote per author (each author's own median
  or rate first, then the median or mean of those).
- Writes `pool/tuning.json`: for each tuning key, one value per non-excluded author (their median), then the
  median of those; at least 3 authors; clamped to the `[min, max]` given for that key in `common/schema.json`;
  and moved at most 10% of that range per pool run from the previous `pool/tuning.json` value. A key without
  enough data is absent.
- `.github/workflows/pool.yml`: daily + manual; runs `pool.py`, commits `pool/rows/` and `pool/*.json` if
  changed. `actions/checkout` is pinned to a full commit SHA (tag in a comment); permissions are only
  `contents: write` (to commit) and `issues: read`.

## 6. Automatic update (client side)

`kitshare.check_update(kit, current_version, install_dir)`; called by a kit's start command; at most once per
24 h (`last_check`); never blocks or fails the kit. Every download refuses all redirects (so https can never
be turned into http or another host), uses only https (or file:// in tests), has a 4 s network timeout and a
wall-clock deadline (chunked read checked against `time.monotonic`), and the whole check has a budget of
8 s: over budget means no change, silently.
1. GET `https://raw.githubusercontent.com/Ferdous123/claude-code-kits/main/releases/manifest.json`:
   `{"<kit>": {"version": int, "notes": "<one line>", "history": [int, ...], "ref": "<40-hex commit>", "files": {"<repo path>": {"sha256": "...", "to": "<path in install dir>"}}, "dirs": {"<repo dir>": "<sub-folder or .>"}}}`
   (`dirs` is optional and only read by `release.py`).
   `ref` pins the kit's files to the commit it was released from, so changing a shared file (for example
   `common/schema.json`) for one kit never breaks the hashes of another kit. It must be exactly 40 lower-case
   hex characters; anything else makes the entry invalid and the update is refused. An entry without `ref`
   (an old manifest) still downloads its files from `main`. The manifest and its signature always come from `main`.
2. GET `releases/manifest.json.sig` and verify it with `ssh-keygen -Y verify -n kits-release` against the
   public key(s) in the constant `RELEASE_SIGNERS` in `kitshare.py` (empty in the source; the owner's key is
   added at release time). Fail closed: no signers, `ssh-keygen` missing, no signature or a bad one → no
   update and one quiet line in `sent.log` (`<kit> update-refused <reason>`). Tests inject signers through
   env `KITS_TEST_SIGNERS`, honoured only when `KITS_TEST=1`.
3. If `version` is newer and `auto_update` is true: download every file to a temp dir (from
   `https://raw.githubusercontent.com/Ferdous123/claude-code-kits/<ref>/<repo path>` when the entry has a
   `ref`, else from `main`), verify each sha256,
   copy the current files to `backup/<kit>-<old version>/`, replace atomically (write temp, `os.replace`).
   Any failure → nothing changes. Prints one line: `kit <name> updated <old> -> <new>: <notes>`.
4. Also GET `pool/tuning.json` → `~/.claude/kits/tuning.json` (no signature needed: numbers, clamped). Kits read
   values through `kitshare.tuned(kit, key, default, lo, hi)`, which clamps with the kit's own limits and the
   schema's tuning limits and returns the type of `default` (an int default gives a rounded int).
5. Names: every pattern is checked with `re.fullmatch`; install names ending in "." or a space and Windows
   reserved names (CON, PRN, AUX, NUL, COM0–9, LPT0–9, with any extension) are refused.
   Sub-folders: `to` may be a relative POSIX path (`scripts/agree.py`). Every segment must pass the bare-name
   rule above (same character set, so no backslash or drive letter; no empty segment, `.` or `..`; protected
   names refused in any segment position), at most 6 segments and 200 characters. Two targets that differ
   only in case, or a target that is also another target's folder, make the entry invalid. At install time
   the resolved real path must stay inside the install folder, and the update is refused if any existing
   parent inside the install folder (or the file itself) is a symlink, so nothing is written through a
   symlink. At most 300 files and 20 MB per kit (4 MB per file). Backups and rollback keep the sub-folders.
   A file that was in the old version's list but not in the new one is NOT deleted: it stays in the install
   folder until the user removes it.
6. Never touched by an update: anything in a project, `LEARNED.md` files, `config.json`.
`kitshare.py rollback <kit>` restores the newest backup. `kitshare.py status` prints config, outbox size,
last check, and each installed kit with its version.

One updater at a time: every update, rollback and backup runs under a lock file, `~/.claude/kits/update.lock`
(created with O_EXCL; older than 120 s counts as stale; refreshed between kits). It is never waited for: a
`check_update` or `update-all` that finds it held returns `busy` at once (every kit `busy`), and rollback
prints `busy` and exits 1. `update-all` takes it once for all kits, so many session starts cannot pile up or
install twice. `last_check` is saved only after a completed attempt (installed, current, held, off, a refused
signature, a refused file, or the network failing), never before an install that may still crash.
`config.json` and `installed.json` are changed read-modify-write under the same lock (a writer outside an
update waits up to 30 s, then gives up with "another kit update is running" and changes nothing).

Backups: `backup/<kit>-<old version>/` holds the old copies plus `meta.json` (files backed up, files the
update adds, install folder, the version that replaced it). A new backup is built in a temporary folder and
renamed into place. A complete backup for the same old version and folder is never rebuilt or overwritten
(targets it does not mention yet are only added). Before the first file is replaced, the update writes
`backup/<kit>-<old version>.in-progress`; it is removed once installed.json records the new version. A later
run that finds such a marker first restores that backup (under the lock, before anything else). Restoring,
whether after a failed write, an interrupted update or a rollback, puts back what the backup holds and
deletes only files the update added; a file whose backup copy is missing is left as it is and reported,
never deleted. The backup root and each kit backup folder are refused when they are symlinks.

Writes into an install folder: where the platform has folder descriptors, every folder level is opened with
`O_NOFOLLOW` and the file is replaced relative to its folder (`os.replace(..., dst_dir_fd=...)`), so a folder
swapped for a symlink after the check cannot redirect the write; afterwards the written file must still be
the one at its path, or the update fails. Elsewhere (Windows) the path is checked again with lstat right after
the write and the write is undone on a mismatch.

Installed versions: `~/.claude/kits/installed.json` is
`{"<kit>": {"version": int, "dir": "<absolute install dir>", "ref": "<40-hex or empty>"}}`, written atomically
by the installers (`kitshare.record_install(kit, version, install_dir, ref="")`; a `--project` install or a
dry run records nothing) and by every successful update and rollback.
Install-folder rule: a row is used only when its `dir` is the kit's own folder, `<claude home>/skills/<kit>`
(claude home = env `CLAUDE_CONFIG_DIR`, else `~/.claude`), or for `usage-gate` also `<claude home>/usage-gate`:
same real path, the folder itself not a symlink, so one kit per folder; and `version` is a whole number from
0 to 1,000,000. Any other row is ignored (counted in `status` as "ignored installed.json rows") and its folder
is never written to. `record_install` refuses the same things with ValueError; `check_update` called by a
kit for its own folder still installs elsewhere (a `--project` copy) but records nothing. `check_update` uses
`max(current_version, installed.json version)` as the current version when installed.json records the same
folder, so a release whose script constant did not change is not downloaded again every day.

All kits: `kitshare.update_all()` / `kitshare.py update-all` runs the same signed `check_update` for every kit
in installed.json whose folder still exists (a missing folder is skipped), each with its own daily rate limit
and 8 s budget; one kit failing (bad signature, bad hash, an error) never stops the others, and it never
raises. `orc.py hook-session` (orchestrate's SessionStart hook) starts `kitshare.py update-all` as a detached
background process after printing the rules: no wait, no output, any error ignored, and only from an
installed copy (kitshare.py beside orc.py). `hk boot` and `orc doctor` keep their own check. So any new
session updates all kits at most once a day.

`install_all.py` (repo root, `--dry-run`, `--skip <kits>`) runs the handoff installer, the orchestrate
installer with `--hook`, `usage-gate/install.py`, and copies the git-tracked files of
`research-workflow/skill/` to `~/.claude/skills/research-workflow/` (when the folder is not a git checkout,
for example a zip download, every file except hidden files, `.env*`, `*.key`, `*.pem` and `__pycache__`, with
one line saying so); after each it records the kit's version
and ref from the clone's `releases/manifest.json` (0 and empty when the kit is not in it). It stops at the
first failure and uses no network.
`common/release.py` (owner side) writes `releases/manifest.json` from the files at the HEAD commit (sha256 of
each, `git show <ref>:<path>`), records that commit as the kit's `ref`, keeps each kit's `history` of released
versions, and signs it into `releases/manifest.json.sig` with `ssh-keygen -Y sign -n kits-release -f <key>`
(key from `--key` or env `KITS_RELEASE_KEY`; without a key it writes nothing). `--version` defaults to the
released version + 1. `--add-dir <repo dir>=<install sub-folder or .>` adds every file git tracks under that
folder at HEAD (sub-folders kept) and records the folder in the entry's `dirs`. The file list stays in the
manifest: without `--file`/`--add-dir` the kit's list is reused. `release.py --all [--notes] [--dry-run]`
compares, for every kit in the manifest, each listed file (and the recorded folders, listed again) at HEAD
with the kit's release, and releases only the kits that changed (version + 1, notes default "update"),
signing once and printing one line per kit (`released N` / `unchanged`). Untracked files never block a
release. A symlink (git mode 120000) is never released, as a `--file` or under an `--add-dir` folder. With
`--all` a problem in one kit (a deleted listed file, an unsafe name, a symlink) fails that kit only: the
others are released and the exit code is non-zero with one line per failed kit.
`common/ship.py` is the owner's one command after any change: it refuses a dirty tree (untracked files
included) and any kit `release.py --all` would fail on (checked before the first push; nothing is pushed
then), runs `git push`, `release.py --all` with the key from `--key`, env `KITS_RELEASE_KEY` or the default
`~/.claude/kits/release_key`, commits `releases/` if it changed ("Release: <kit> <n>, ...", no other lines),
pushes again, runs `release.py --check` and prints what was released. `--dry-run` prints the plan and changes
nothing. The signature stays mandatory: a push without a signed release updates no one. It refuses while a listed file
has uncommitted changes, or while HEAD is on no remote branch (`git branch -r --contains HEAD` empty: push
first), since clients could not fetch that commit. `release.py --check` verifies each kit's files at that kit's
own `ref` (`git show <ref>:<path>`), not the working tree; an old entry without `ref` is checked against the
working tree. Tests: with `KITS_RAW_BASE` set to a local folder, a `ref` is resolved with `git show` in that
folder when it is a git repository, and ignored when it is a plain folder.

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
rows, one install flooding); tuning needs 3 authors, clamps and moves at most 10% per run; update verifies
the release signature and sha256 and leaves files untouched on mismatch; rollback; 24 h rate limit;
Windows-safe paths (no `os.fchmod` without guard). `AttackFixTests` holds one test per fix of the attack
review (card C1-fix). Signature tests generate a temporary ed25519 key with `ssh-keygen` and are skipped,
visibly, when it is not installed.

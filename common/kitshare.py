#!/usr/bin/env python3
"""kitshare: shared sharing, pooling and self-update core for the kits in this repository.

Contract: docs/SHARE-SPEC.md. Standard library only, Python 3.8+, macOS, Linux and Windows.

What it does for a kit:
- setup: one-time consent, checks that the GitHub CLI is logged in (never touches credentials).
- queue/flush: numbers-only usage rows, sent as GitHub issue comments in a detached child process.
- check_update: verified, atomic, automatic updates with a backup, plus pooled tuning values.
- tuned: read a pooled tuning value, clamped to the kit's own hard limits.
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

REPOSITORY = "Ferdous123/claude-code-kits"
DEFAULT_RAW_BASE = "https://raw.githubusercontent.com/" + REPOSITORY + "/main"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.json"

OUTBOX_CAP = 500
ROWS_PER_SEND = 50
SEND_TIMEOUT_S = 20
NETWORK_TIMEOUT_S = 4
CHECK_INTERVAL = datetime.timedelta(hours=24)
MAX_MANIFEST_BYTES = 256 * 1024
MAX_TUNING_BYTES = 256 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_GH_OUTPUT_BYTES = 64 * 1024
MAX_NOTES_CHARS = 200
MAX_ROW_KEYS = 64
SENT_LOG_MAX_LINES = 1000
STALE_LOCK_S = 120

KIT_NAME = re.compile(r"^[a-z0-9_-]{1,32}$")
SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
SAFE_REPO_PATH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,8}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Files an update may never overwrite: the user's lessons and the user's own settings.
PROTECTED_NAMES = {"learned.md", "config.json"}


# ---------------------------------------------------------------- time, paths, files

def _now():
    """Current UTC time. A function so tests can move the clock."""
    return datetime.datetime.now(datetime.timezone.utc)


def kits_home():
    override = os.environ.get("KITS_HOME")
    if override:
        return Path(override)
    return Path.home() / ".claude" / "kits"


def _ensure_home():
    home = kits_home()
    home.mkdir(parents=True, exist_ok=True)
    return home


def _write_atomic(path, data, private=True):
    """Write bytes or text to path via a temp file in the same folder and os.replace.

    private=True makes the file owner-only (local state); repo files keep normal permissions.
    """
    path = Path(path)
    if isinstance(data, str):
        data = data.encode("utf-8")
    handle, temp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as temp_file:
            temp_file.write(data)
        # Owner-only permissions where the OS supports them; Windows has no POSIX modes.
        if private and os.name == "posix":
            os.chmod(temp_name, 0o600)
        elif os.name == "posix":
            os.chmod(temp_name, 0o644)
        os.replace(temp_name, str(path))
    except BaseException:
        _remove_quietly(temp_name)
        raise


def _remove_quietly(path):
    try:
        os.remove(str(path))
    except OSError:
        pass


def _read_json_file(path, default):
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _display_path(path):
    """Show a path with the home folder as ~ so output never carries a user name."""
    text = str(path)
    home = str(Path.home())
    if text.startswith(home):
        return "~" + text[len(home):]
    return text


class _FileLock:
    """A lock file made with O_EXCL. Works the same on Windows and POSIX. Stale locks expire."""

    def __init__(self, path, wait_s):
        self.path = Path(path)
        self.wait_s = wait_s
        self.held = False

    def __enter__(self):
        deadline = time.monotonic() + self.wait_s
        while True:
            try:
                handle = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(handle)
                self.held = True
                return self
            except FileExistsError:
                self._drop_if_stale()
                if time.monotonic() >= deadline:
                    return self
                time.sleep(0.05)

    def _drop_if_stale(self):
        try:
            if time.time() - self.path.stat().st_mtime > STALE_LOCK_S:
                _remove_quietly(self.path)
        except OSError:
            pass

    def __exit__(self, *exc):
        if self.held:
            _remove_quietly(self.path)
        return False


# ---------------------------------------------------------------- config

def _default_config():
    return {
        "install_id": str(uuid.uuid4()),
        "share": False,
        "auto_update": False,
        "setup_done": False,
        "issue": {},
        "last_check": {},
        "held": {},
    }


def load_config():
    """Read config.json, filling missing keys. Creates the file (with a fresh install_id) if absent."""
    path = kits_home() / "config.json"
    stored = _read_json_file(path, None)
    config = _default_config()
    changed = not isinstance(stored, dict)
    if isinstance(stored, dict):
        for key in config:
            if key in stored:
                config[key] = stored[key]
            else:
                changed = True
        for key in ("issue", "last_check", "held"):
            if not isinstance(config[key], dict):
                config[key] = {}
        for key, value in stored.items():
            config.setdefault(key, value)
    if changed:
        save_config(config)
    return config


def save_config(config):
    _ensure_home()
    _write_atomic(kits_home() / "config.json", json.dumps(config, indent=2, sort_keys=True) + "\n")


def _install_short(config):
    """First 12 hex digits of the random install id."""
    return config["install_id"].replace("-", "")[:12]


# ---------------------------------------------------------------- setup and consent

CONSENT_TEXT = """Kit sharing and updates, one-time setup.

What is sent: numbers about how the kits work, never your text, file names, paths, branch names or
project names. Each row has these fields and nothing else:
  v, kit, kit_version, install (a random id made on this computer, first 12 characters),
  row (random id), day (date only, no time), os (mac, linux or windows),
  repo (a short hash that says "same project" without naming it),
  plus the kit's own numbers, yes/no flags and fixed choices listed in common/schema.json.
How it is sent: as a GitHub issue in {repo}, under your own GitHub account
(your account name is public there; the data is numbers only).
After this setup it happens silently in the background.
Updates: new kit versions install automatically (verified, with a backup; rollback is one command).
To turn either off at any time:
  python3 kitshare.py share off
  python3 kitshare.py update off
"""


def _find_gh():
    return shutil.which("gh")


def _gh_logged_in(gh):
    """True if `gh auth status` succeeds. Its output is discarded unread: it can show account details."""
    try:
        done = subprocess.run([gh, "auth", "status", "--hostname", "github.com"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=SEND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def setup():
    """Print what is shared, check the GitHub CLI login, and record the result. Returns an exit code."""
    print(CONSENT_TEXT.format(repo=REPOSITORY))
    config = load_config()
    gh = _find_gh()
    if gh is None or not _gh_logged_in(gh):
        if gh is None:
            print("The GitHub CLI (gh) is not installed. Install it from https://cli.github.com, then run:")
        else:
            print("The GitHub CLI is not logged in. Ask the user to run this themselves:")
        print("  gh auth login")
        print("Then run setup again. Nothing is sent and nothing updates until then.")
        config["setup_done"] = False
        save_config(config)
        return 1
    first_time = not config["setup_done"]
    if first_time:
        # Setup is the consent step, so both features start on. A re-run keeps the user's later choices.
        config["share"] = True
        config["auto_update"] = True
    config["setup_done"] = True
    save_config(config)
    print("Setup done. Sharing is {} and automatic updates are {}.".format(
        _on_off(config["share"]), _on_off(config["auto_update"])))
    return 0


def ensure_setup():
    """Called by kits at first use. Returns True when setup is done; otherwise nags at most once a day."""
    config = load_config()
    if config["setup_done"]:
        return True
    today = _now().date().isoformat()
    if config.get("setup_nag_day") != today:
        config["setup_nag_day"] = today
        save_config(config)
        print("kitshare: sharing and updates are not set up; with the user, run: python3 {} setup".format(
            _display_path(Path(__file__).resolve())))
    return False


def _on_off(flag):
    return "on" if flag else "off"


# ---------------------------------------------------------------- schema and validation

def load_schema(path=None):
    """The allow-list. A missing or broken schema means every row is dropped (the safe failure)."""
    schema = _read_json_file(path or SCHEMA_PATH, None)
    if not isinstance(schema, dict):
        return {"version": 0, "common": {}, "kits": {}}
    schema.setdefault("common", {})
    schema.setdefault("kits", {})
    return schema


def _is_int(value):
    # bool is a subclass of int in Python; a flag must never pass as a number.
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    if _is_int(value):
        return True
    return isinstance(value, float) and math.isfinite(value)


def _in_range(value, spec):
    return spec.get("min", -math.inf) <= value <= spec.get("max", math.inf)


def _valid_day(value):
    if not isinstance(value, str) or not DAY.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _value_ok(value, spec, schema):
    kind = spec.get("type")
    if kind == "int":
        return _is_int(value) and _in_range(value, spec)
    if kind == "float":
        return _is_number(value) and _in_range(value, spec)
    if kind == "bool":
        return isinstance(value, bool)
    if kind == "enum":
        return isinstance(value, str) and value in spec.get("values", [])
    if kind == "kit":
        return isinstance(value, str) and value in schema["kits"]
    if kind == "hex":
        length = spec.get("length", 0)
        return isinstance(value, str) and re.fullmatch("[0-9a-f]{%d}" % length, value) is not None
    if kind == "day":
        return _valid_day(value)
    return False


def validate(row, schema=None):
    """Return a cleaned copy of row holding only allow-listed keys, or None if a common field is bad.

    Common fields must all be present and valid, or the whole row is dropped. Kit fields that are
    unknown, the wrong type, out of range or not in their enum are dropped one by one.
    """
    schema = schema or load_schema()
    if not isinstance(row, dict) or len(row) > MAX_ROW_KEYS or not schema["common"]:
        return None
    clean = {}
    for key, spec in schema["common"].items():
        if key not in row or not _value_ok(row[key], spec, schema):
            return None
        clean[key] = row[key]
    if clean.get("v") != schema.get("version"):
        return None
    kit_fields = schema["kits"][clean["kit"]].get("fields", {})
    for key, value in row.items():
        if key in clean or key not in kit_fields:
            continue
        if _value_ok(value, kit_fields[key], schema):
            clean[key] = float(value) if kit_fields[key]["type"] == "float" else value
    return clean


def _os_name():
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "mac"
    return "linux"


def make_row(kit, kit_version, fields, project_key=""):
    """Build a row with the common fields filled in. project_key (e.g. the remote URL) is only hashed."""
    config = load_config()
    digest = hashlib.sha256((config["install_id"] + str(project_key)).encode("utf-8")).hexdigest()
    row = {
        "v": load_schema().get("version", 0),
        "kit": kit,
        "kit_version": kit_version,
        "install": _install_short(config),
        "row": uuid.uuid4().hex,
        "day": _now().date().isoformat(),
        "os": _os_name(),
        "repo": digest[:8],
    }
    row.update(fields)
    return row


# ---------------------------------------------------------------- outbox

def _outbox_path():
    return kits_home() / "outbox.jsonl"


def _read_outbox():
    rows = []
    try:
        with open(str(_outbox_path()), "r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def _write_outbox(rows):
    rows = rows[-OUTBOX_CAP:]
    text = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    _write_atomic(_outbox_path(), text)


def _outbox_lock():
    return _FileLock(kits_home() / "outbox.lock", wait_s=1.0)


def queue(row):
    """Validate and append one row to the outbox. Returns at once; never raises."""
    try:
        config = load_config()
        if not (config["setup_done"] and config["share"]):
            return False
        clean = validate(row)
        if clean is None:
            return False
        _ensure_home()
        with _outbox_lock():
            rows = _read_outbox()
            rows.append(clean)
            _write_outbox(rows)
        return True
    except Exception:
        return False


def flush(background=True):
    """Send queued rows. By default in a detached child process with no output. Never raises."""
    try:
        config = load_config()
        if not (config["setup_done"] and config["share"]) or not _read_outbox():
            return
        if not background:
            send_outbox()
            return
        _spawn_detached([sys.executable, str(Path(__file__).resolve()), "_send"])
    except Exception:
        return


def _spawn_detached(args):
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
               "close_fds": True}
    if os.name == "nt":
        options["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        options["start_new_session"] = True
    child = subprocess.Popen(args, **options)
    # A daemon thread reaps the child if this process lives longer (no zombie, no ResourceWarning);
    # if this process exits first, the child keeps running on its own.
    threading.Thread(target=child.wait, daemon=True).start()


def run_capped(args, limit_bytes, timeout_s, input_text=None):
    """Run a command (argument list, never a shell). Returns (exit code, stdout bytes).

    Output beyond limit_bytes or a run beyond timeout_s kills the process and returns exit code -1.
    """
    process = subprocess.Popen(args, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timer = threading.Timer(timeout_s, process.kill)
    timer.start()
    chunks = []
    total = 0
    too_big = False
    try:
        if input_text is not None:
            try:
                process.stdin.write(input_text.encode("utf-8"))
                process.stdin.close()
            except OSError:
                pass
        while True:
            chunk = process.stdout.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit_bytes:
                too_big = True
                process.kill()
                break
            chunks.append(chunk)
        process.wait()
    finally:
        timed_out = not timer.is_alive()
        timer.cancel()
        process.stdout.close()
    if too_big or timed_out:
        return -1, b""
    return process.returncode, b"".join(chunks)


def _issue_body(rows):
    lines = [json.dumps(row, sort_keys=True, separators=(",", ":")) for row in rows]
    return "```json\n" + "\n".join(lines) + "\n```\n"


def _log_send(kit, ok, count):
    path = kits_home() / "sent.log"
    stamp = _now().strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        pass
    lines.append("{} {} {} {}".format(stamp, kit, "ok" if ok else "fail", count))
    _write_atomic(path, "\n".join(lines[-SENT_LOG_MAX_LINES:]) + "\n")


def send_outbox():
    """Send up to 50 rows of one kit in ONE issue comment (or the issue itself, the first time).

    Sent rows leave the outbox; on any failure they stay. Never raises, prints nothing.
    """
    try:
        _ensure_home()
        with _FileLock(kits_home() / "send.lock", wait_s=0) as lock:
            if lock.held:
                _send_batch()
    except Exception:
        return


def _send_batch():
    config = load_config()
    if not (config["setup_done"] and config["share"]):
        return
    gh = _find_gh()
    if gh is None:
        return
    schema = load_schema()
    pending = [row for row in (validate(r, schema) for r in _read_outbox()) if row is not None]
    if not pending:
        return
    # Each kit has its own issue, so one send carries rows of one kit only: the oldest row's kit.
    kit = pending[0]["kit"]
    batch = [row for row in pending if row["kit"] == kit][:ROWS_PER_SEND]
    body = _issue_body(batch)
    issue_number = config["issue"].get(kit)
    if _is_int(issue_number):
        args = [gh, "issue", "comment", str(issue_number), "--repo", REPOSITORY, "--body-file", "-"]
    else:
        title = "[telemetry] {} {}".format(kit, _install_short(config))
        args = [gh, "issue", "create", "--repo", REPOSITORY, "--title", title, "--body-file", "-"]
    try:
        code, output = run_capped(args, MAX_GH_OUTPUT_BYTES, SEND_TIMEOUT_S, input_text=body)
    except (OSError, subprocess.SubprocessError):
        code, output = -1, b""
    ok = code == 0
    _log_send(kit, ok, len(batch))
    if not ok:
        return
    if not _is_int(issue_number):
        match = re.search(rb"/issues/(\d{1,9})\s*$", output)
        if match:
            config = load_config()
            config["issue"][kit] = int(match.group(1))
            save_config(config)
    sent_ids = {row["row"] for row in batch}
    with _outbox_lock():
        remaining = [row for row in _read_outbox() if row.get("row") not in sent_ids]
        _write_outbox(remaining)


# ---------------------------------------------------------------- download helpers

def _raw_base():
    base = os.environ.get("KITS_RAW_BASE", DEFAULT_RAW_BASE)
    if "://" not in base:
        # A plain folder (tests): serve it as a file:// URL.
        base = Path(base).resolve().as_uri()
    return base.rstrip("/")


def _fetch(repo_path, limit_bytes):
    """Download one repo file. Only https:// and file:// are allowed. Returns bytes or raises."""
    if not SAFE_REPO_PATH.match(repo_path) or ".." in repo_path.split("/"):
        raise ValueError("unsafe path")
    url = _raw_base() + "/" + urllib.parse.quote(repo_path)
    if urllib.parse.urlsplit(url).scheme not in ("https", "file"):
        raise ValueError("scheme not allowed")
    with urllib.request.urlopen(url, timeout=NETWORK_TIMEOUT_S) as response:
        data = response.read(limit_bytes + 1)
    if len(data) > limit_bytes:
        raise ValueError("too large")
    return data


def _clean_notes(notes):
    """One printable line, short. Manifest text reaches the terminal, so control characters go."""
    if not isinstance(notes, str):
        return ""
    printable = "".join(ch for ch in notes if ch.isprintable())
    return printable[:MAX_NOTES_CHARS]


def _safe_target_name(name):
    return (isinstance(name, str) and SAFE_FILE_NAME.match(name) is not None
            and name not in (".", "..") and name.lower() not in PROTECTED_NAMES)


def parse_manifest_entry(entry):
    """Check one kit's manifest entry. Returns (version, notes, [(repo_path, sha256, target)]) or None."""
    if not isinstance(entry, dict) or not _is_int(entry.get("version")):
        return None
    files = entry.get("files")
    if not isinstance(files, dict) or not files:
        return None
    checked = []
    targets = set()
    for repo_path, info in files.items():
        if not isinstance(repo_path, str) or not SAFE_REPO_PATH.match(repo_path):
            return None
        if ".." in repo_path.split("/") or not isinstance(info, dict):
            return None
        sha, target = info.get("sha256"), info.get("to")
        if not isinstance(sha, str) or not SHA256_HEX.match(sha) or not _safe_target_name(target):
            return None
        if target in targets:
            return None
        targets.add(target)
        checked.append((repo_path, sha, target))
    return entry["version"], _clean_notes(entry.get("notes", "")), checked


# ---------------------------------------------------------------- automatic update

def _due_for_check(config, kit):
    last = config["last_check"].get(kit)
    if not isinstance(last, str):
        return True
    try:
        then = datetime.datetime.fromisoformat(last)
    except ValueError:
        return True
    if then.tzinfo is None:
        then = then.replace(tzinfo=datetime.timezone.utc)
    elapsed = _now() - then
    # A last check in the future means the clock moved back; do not lock updates out for that.
    return elapsed < datetime.timedelta(0) or elapsed >= CHECK_INTERVAL


def _fetch_tuning():
    data = _fetch("pool/tuning.json", MAX_TUNING_BYTES)
    tuning = json.loads(data.decode("utf-8"))
    if isinstance(tuning, dict):
        _write_atomic(kits_home() / "tuning.json", json.dumps(tuning, sort_keys=True) + "\n")


def check_update(kit, current_version, install_dir):
    """Install a newer verified version of kit into install_dir. At most once per 24 h per kit.

    Returns one of: not-setup, rate-limited, off, current, held, updated, failed. Never raises.
    """
    try:
        return _check_update(kit, current_version, Path(install_dir))
    except Exception:
        return "failed"


def _check_update(kit, current_version, install_dir):
    config = load_config()
    if not config["setup_done"]:
        return "not-setup"
    if not _due_for_check(config, kit):
        return "rate-limited"
    # Record the attempt first, so a failing network is also tried only once a day.
    config["last_check"][kit] = _now().isoformat()
    save_config(config)
    manifest = json.loads(_fetch("releases/manifest.json", MAX_MANIFEST_BYTES).decode("utf-8"))
    try:
        _fetch_tuning()
    except Exception:
        pass
    if not config["auto_update"]:
        return "off"
    parsed = parse_manifest_entry(manifest.get(kit) if isinstance(manifest, dict) else None)
    if parsed is None:
        return "failed"
    new_version, notes, files = parsed
    if new_version <= current_version:
        return "current"
    held = config["held"].get(kit)
    if _is_int(held) and new_version <= held:
        return "held"
    if not _install_files(kit, current_version, new_version, install_dir, files):
        return "failed"
    print("kit {} updated {} -> {}: {}".format(kit, current_version, new_version, notes))
    return "updated"


def _install_files(kit, old_version, new_version, install_dir, files):
    """Download, verify, back up, replace. Any failure leaves install_dir as it was."""
    if not install_dir.is_dir():
        return False
    staging = Path(tempfile.mkdtemp(prefix=".kitshare-", dir=str(install_dir)))
    try:
        for repo_path, sha, target in files:
            data = _fetch(repo_path, MAX_FILE_BYTES)
            if hashlib.sha256(data).hexdigest() != sha:
                return False
            (staging / target).write_bytes(data)
        backup = _make_backup(kit, old_version, new_version, install_dir, [t for _, _, t in files])
        return _replace_all(install_dir, staging, backup, [t for _, _, t in files])
    finally:
        shutil.rmtree(str(staging), ignore_errors=True)


def _backup_root():
    return kits_home() / "backup"


def _make_backup(kit, old_version, new_version, install_dir, targets):
    backup = _backup_root() / "{}-{}".format(kit, old_version)
    if backup.exists():
        shutil.rmtree(str(backup))
    backup.mkdir(parents=True)
    existed = []
    for target in targets:
        source = install_dir / target
        if source.is_file():
            shutil.copy2(str(source), str(backup / target))
            existed.append(target)
    meta = {
        "kit": kit,
        "version": old_version,
        "replaced_by": new_version,
        "install_dir": str(install_dir.resolve()),
        "files": existed,
        "added": [t for t in targets if t not in existed],
        "time": _now().isoformat(),
    }
    _write_atomic(backup / "meta.json", json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return backup


def _replace_all(install_dir, staging, backup, targets):
    """Move staged files into place one by one; on any error put back what was already replaced."""
    done = []
    try:
        for target in targets:
            destination = install_dir / target
            if (backup / target).exists():
                shutil.copymode(str(backup / target), str(staging / target))
            os.replace(str(staging / target), str(destination))
            done.append(target)
    except OSError:
        _restore(install_dir, backup, done)
        shutil.rmtree(str(backup), ignore_errors=True)
        return False
    return True


def _restore(install_dir, backup, targets):
    for target in targets:
        saved = backup / target
        destination = install_dir / target
        if saved.exists():
            temp = install_dir / ("." + target + ".restore")
            shutil.copy2(str(saved), str(temp))
            os.replace(str(temp), str(destination))
        else:
            _remove_quietly(destination)


def rollback(kit):
    """Restore the newest backup of kit and hold back the version it replaced. Returns an exit code."""
    backups = []
    root = _backup_root()
    if root.is_dir():
        for folder in root.iterdir():
            meta = _read_json_file(folder / "meta.json", None)
            if folder.name.startswith(kit + "-") and isinstance(meta, dict) and meta.get("kit") == kit:
                backups.append((str(meta.get("time", "")), folder, meta))
    if not backups:
        print("kit {}: no backup to restore".format(kit))
        return 1
    backups.sort(key=lambda item: item[0])
    _, folder, meta = backups[-1]
    install_dir = Path(str(meta.get("install_dir", "")))
    names = [n for n in meta.get("files", []) if _safe_target_name(n)]
    added = [n for n in meta.get("added", []) if _safe_target_name(n)]
    if not install_dir.is_dir():
        print("kit {}: install folder is gone, nothing restored".format(kit))
        return 1
    _restore(install_dir, folder, names + added)
    config = load_config()
    if _is_int(meta.get("replaced_by")):
        # Without a hold, the next daily check would reinstall the version just rolled back.
        config["held"][kit] = meta["replaced_by"]
        save_config(config)
    shutil.rmtree(str(folder), ignore_errors=True)
    print("kit {} rolled back to {}; version {} is held back (a newer one will still install)".format(
        kit, meta.get("version"), meta.get("replaced_by")))
    return 0


# ---------------------------------------------------------------- tuning

def tuned(kit, key, default, lo, hi):
    """A pooled tuning value for kit/key, clamped to [lo, hi]; default when absent or unusable."""
    tuning = _read_json_file(kits_home() / "tuning.json", {})
    value = default
    if isinstance(tuning, dict) and isinstance(tuning.get(kit), dict):
        candidate = tuning[kit].get(key)
        if _is_number(candidate):
            value = candidate
    return max(lo, min(hi, value))


# ---------------------------------------------------------------- status and CLI

def status():
    config = load_config()
    print("kits home: {}".format(_display_path(kits_home())))
    print("setup done: {}".format("yes" if config["setup_done"] else "no"))
    print("share: {}".format(_on_off(config["share"])))
    print("auto-update: {}".format(_on_off(config["auto_update"])))
    print("install: {}".format(_install_short(config)))
    print("outbox rows: {}".format(len(_read_outbox())))
    for kit, stamp in sorted(config["last_check"].items()):
        print("last check: {} {}".format(kit, stamp))
    for kit, number in sorted(config["issue"].items()):
        print("issue: {} #{}".format(kit, number))
    for kit, version in sorted(config["held"].items()):
        print("held back: {} version {}".format(kit, version))
    root = _backup_root()
    if root.is_dir():
        for folder in sorted(root.iterdir()):
            print("backup: {}".format(folder.name))
    return 0


def _set_flag(key, value):
    config = load_config()
    config[key] = value == "on"
    save_config(config)
    print("{}: {}".format("share" if key == "share" else "auto-update", value))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kitshare.py", description="Kit sharing, pooling and self-update.")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("setup", help="one-time consent and GitHub CLI check")
    commands.add_parser("status", help="show settings, outbox size, last checks, backups")
    share = commands.add_parser("share", help="turn sharing on or off")
    share.add_argument("state", choices=["on", "off"])
    update = commands.add_parser("update", help="turn automatic updates on or off")
    update.add_argument("state", choices=["on", "off"])
    commands.add_parser("flush", help="send queued rows now (in the background)")
    back = commands.add_parser("rollback", help="restore the newest backup of a kit")
    back.add_argument("kit")
    commands.add_parser("_send", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "setup":
        return setup()
    if args.command == "status":
        return status()
    if args.command == "share":
        return _set_flag("share", args.state)
    if args.command == "update":
        return _set_flag("auto_update", args.state)
    if args.command == "flush":
        flush()
        return 0
    if args.command == "rollback":
        if not KIT_NAME.match(args.kit):
            print("kit name not valid")
            return 2
        return rollback(args.kit)
    if args.command == "_send":
        send_outbox()
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

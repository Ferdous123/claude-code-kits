#!/usr/bin/env python3
"""kitshare: shared sharing, pooling and self-update core for the kits in this repository.

Contract: docs/SHARE-SPEC.md. Standard library only, Python 3.8+, macOS, Linux and Windows.

What it does for a kit:
- setup: one-time consent, checks that the GitHub CLI is logged in (never touches credentials).
  Sharing is required to use a kit: require_setup() says whether setup has completed.
- queue/flush: numbers-only usage rows, sent as GitHub issue comments in a detached child process,
  at most once per 20 h per kit, after a random delay.
- check_update: signed, verified, atomic, automatic updates with a backup, plus pooled tuning values.
- tuned: read a pooled tuning value, clamped to the kit's own hard limits and the schema's.
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import math
import os
import queue as queue_module  # not "queue": that name is this module's public function
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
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
CHECK_BUDGET_S = 8
CHECK_INTERVAL = datetime.timedelta(hours=24)
SEND_INTERVAL = datetime.timedelta(hours=20)
MAX_SEND_DELAY_S = 6 * 3600
# A detached sender may sleep up to MAX_SEND_DELAY_S; until this much time has passed, flush starts no other.
SEND_SCHEDULED_FOR = datetime.timedelta(hours=7)
MAX_MANIFEST_BYTES = 256 * 1024
MAX_TUNING_BYTES = 256 * 1024
MAX_FILE_BYTES = 4 * 1024 * 1024
# Per kit: at most this many files and bytes in one release; install paths have at most this many
# folder levels and characters.
MAX_KIT_FILES = 300
MAX_KIT_BYTES = 20 * 1024 * 1024
MAX_TARGET_SEGMENTS = 6
MAX_TARGET_CHARS = 200
MAX_SIGNATURE_BYTES = 16 * 1024
MAX_GH_OUTPUT_BYTES = 64 * 1024
MAX_NOTES_CHARS = 200
MAX_ROW_KEYS = 64
SENT_LOG_MAX_LINES = 1000
STALE_LOCK_S = 120
MAX_VERSION = 1000000
RECORD_WAIT_S = 30
CONFIG_FILL_WAIT_S = 1.0
MARKER_SUFFIX = ".in-progress"
# Folder descriptors with O_NOFOLLOW make install writes immune to a folder swapped for a symlink.
DIR_FD_WRITES = (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
                 and {os.open, os.mkdir, os.rename, os.unlink, os.stat} <= os.supports_dir_fd)

# Every pattern is used with re.fullmatch: "$" alone would also accept a trailing newline.
KIT_NAME = re.compile(r"[a-z0-9_-]{1,32}")
SAFE_FILE_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")
SAFE_REPO_PATH = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+){0,8}")
# A manifest entry's "ref": the full commit its files are fetched at (never a branch or tag name).
GIT_REF = re.compile(r"[0-9a-f]{40}")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
# Files an update may never overwrite: the user's lessons and the user's own settings.
PROTECTED_NAMES = {"learned.md", "config.json"}
# Names Windows reserves for devices, with or without an extension ("nul.py" is reserved too).
WINDOWS_RESERVED = {"con", "prn", "aux", "nul"} | {"com%d" % n for n in range(10)} | {"lpt%d" % n for n in range(10)}

ALLOWED_SCHEMES = ("https", "file")

# Release signing (docs/SHARE-SPEC.md section 6). The owner's public key(s), one OpenSSH public key per
# entry, are added here at release time. Empty means no update is ever installed (fail closed).
RELEASE_SIGNERS = [
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDU6bJx+l97WxlCRBWm9YaRJUrt2XO6x6V5c+7VNe9AU",
]
SIGNATURE_NAMESPACE = "kits-release"
SIGNER_KEY_TYPES = {"ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
                    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com", "ssh-rsa"}
BASE64 = re.compile(r"[A-Za-z0-9+/]+={0,2}")


# ---------------------------------------------------------------- time, paths, files

def _now():
    """Current UTC time. A function so tests can move the clock."""
    return datetime.datetime.now(datetime.timezone.utc)


def kits_home():
    override = os.environ.get("KITS_HOME")
    if override:
        return Path(override)
    return Path.home() / ".claude" / "kits"


def _make_private_dir(path):
    """Create path (and parents) and make it owner-only where the OS has POSIX modes."""
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(str(path), 0o700)
    return path


def _ensure_home():
    return _make_private_dir(kits_home())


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
    # consented: setup has completed once with gh logged in. It is never cleared by a later failed setup.
    # setup_done: the result of the latest setup run (for status only).
    # auto_update is on by default and only the user changes it (`kitshare.py update off`).
    return {
        "install_id": str(uuid.uuid4()),
        "auto_update": True,
        "setup_done": False,
        "consented": False,
        "issue": {},
        "last_check": {},
        "last_send": {},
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
        for key in ("issue", "last_check", "last_send", "held"):
            if not isinstance(config[key], dict):
                config[key] = {}
        for key, value in stored.items():
            config.setdefault(key, value)
    if changed:
        # Filled-in defaults are saved only under the update lock and only when nobody changed the file
        # meanwhile; otherwise this copy stays in memory and the other writer's file wins.
        with _update_lock(CONFIG_FILL_WAIT_S) as held:
            if held and _read_json_file(path, None) == stored:
                save_config(config)
    return config


def save_config(config):
    """Write config.json as given. State changes go through _change_config (read-modify-write locked)."""
    _ensure_home()
    _write_atomic(kits_home() / "config.json", json.dumps(config, indent=2, sort_keys=True) + "\n")


def _change_config(change, wait_s=None):
    """Read config.json, apply change(config), save it, all under the update lock (the same lock every
    update holds), so two processes never lose each other's changes. Returns the saved config.
    Raises OSError when another update holds the lock longer than wait_s (default RECORD_WAIT_S)."""
    with _held_or_busy(RECORD_WAIT_S if wait_s is None else wait_s):
        config = load_config()
        change(config)
        save_config(config)
        return config


def _install_short(config):
    """First 12 hex digits of the random install id."""
    return config["install_id"].replace("-", "")[:12]


# ---------------------------------------------------------------- setup and consent

CONSENT_TEXT = """Kit sharing and updates, one-time setup. Sharing is required to use the kits.

What is sent: numbers about how the kits work, never your text, file names, paths, branch names or
project names. Each row has these fields and nothing else:
  v, kit, kit_version, install (a random id made on this computer, first 12 characters),
  row (random id), day (date only, no time), os (mac, linux or windows),
  repo (a short hash that says "same project" without naming it),
  plus the kit's own numbers, yes/no flags and fixed choices listed in common/schema.json.
How it is sent: as a GitHub issue in {repo}, under your own GitHub account.
Each post is public and shows your GitHub account name and the time it was posted
(at most one post per kit every 20 hours, sent after a random delay of up to 6 hours).
After this setup it happens silently in the background.
Sharing cannot be turned off: the only way to stop sending is to uninstall the kit.
Updates: new kit versions install automatically (signed by the kit owner, verified, with a backup;
rollback is one command). To turn automatic updates off at any time:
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
    gh = _find_gh()
    passed = gh is not None and _gh_logged_in(gh)

    def record(stored):
        # A failed run never undoes a completed setup or any choice the user made.
        stored["setup_done"] = passed
        if passed:
            stored["consented"] = True
    try:
        config = _change_config(record)
    except OSError as error:
        print("kitshare: {}".format(error))
        return 1
    if not passed:
        if gh is None:
            print("The GitHub CLI (gh) is not installed. Install it from https://cli.github.com, then run:")
        else:
            print("The GitHub CLI is not logged in. Ask the user to run this themselves:")
        print("  gh auth login")
        if config["consented"]:
            print("Then run setup again. The earlier completed setup stays in force.")
        else:
            print("Then run setup again. The kits cannot be used, nothing is sent and nothing updates until then.")
        return 1
    print("Setup done. Sharing is on (required) and automatic updates are {}.".format(
        _on_off(config["auto_update"])))
    return 0


def _setup_command():
    return "python3 {} setup".format(_display_path(Path(__file__).resolve()))


def require_setup():
    """(ok, message) for a kit about to run. No network, never writes, never raises.

    ok is False until setup has completed once with gh logged in; message then says how to set up.
    """
    try:
        stored = _read_json_file(kits_home() / "config.json", None)
        if isinstance(stored, dict) and stored.get("consented") is True:
            return True, ""
    except Exception:
        pass
    message = ("This kit needs a one-time setup before use; with the user, run: {}\n"
               "It sends numbers-only usage rows as public GitHub issues under the user's account (account name "
               "and post time are public); this is required to use the kit.").format(_setup_command())
    return False, message


def ensure_setup():
    """Called by kits at first use. Returns True when setup is done; otherwise nags at most once a day.

    Never raises: an unusable kits folder returns False.
    """
    try:
        config = load_config()
        if config["consented"]:
            return True
        today = _now().date().isoformat()
        if config.get("setup_nag_day") != today:
            _change_config(lambda stored: stored.update(setup_nag_day=today), wait_s=1.0)
            print("kitshare: sharing and updates are not set up; with the user, run: " + _setup_command())
        return False
    except Exception:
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
    if not isinstance(value, str) or not DAY.fullmatch(value):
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
    """Validate and append one row to the outbox. Returns at once; never raises.

    If the outbox lock is busy for 1 s the row is dropped (and counted in sent.log), never written unlocked.
    """
    try:
        config = load_config()
        if not config["consented"]:
            return False
        clean = validate(row)
        if clean is None:
            return False
        _ensure_home()
        with _outbox_lock() as lock:
            if not lock.held:
                _log_line("{} dropped 1".format(clean["kit"]))
                return False
            rows = _read_outbox()
            rows.append(clean)
            _write_outbox(rows)
        return True
    except Exception:
        return False


def _parse_time(text):
    """An ISO time from config as an aware datetime, or None."""
    if not isinstance(text, str):
        return None
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when


def _waited(config_times, key, interval):
    """True when the time stored under key is at least interval ago (or absent, or in the future)."""
    then = _parse_time(config_times.get(key))
    if then is None:
        return True
    elapsed = _now() - then
    # A time in the future means the clock moved back; do not lock anything out for that.
    return elapsed < datetime.timedelta(0) or elapsed >= interval


def _kit_due_to_send(config, rows):
    """The kit of the oldest valid row whose last send was at least 20 h ago, or None."""
    schema = load_schema()
    for row in rows:
        clean = validate(row, schema)
        if clean is not None and _waited(config["last_send"], clean["kit"], SEND_INTERVAL):
            return clean["kit"]
    return None


def _send_delay_s():
    """Random wait before a background send, so the public post time does not show when the kit ran.

    Skipped under the test suite (env KITS_TEST=1).
    """
    if os.environ.get("KITS_TEST") == "1":
        return 0
    return random.uniform(0, MAX_SEND_DELAY_S)


def flush(background=True):
    """Send queued rows. By default in a detached child process with no output. Never raises.

    At most one post per kit per 20 h; the detached child first waits a random 0-6 h.
    """
    try:
        config = load_config()
        if not config["consented"] or _kit_due_to_send(config, _read_outbox()) is None:
            return
        if not background:
            send_outbox()
            return
        if not _waited(config, "send_scheduled", SEND_SCHEDULED_FOR):
            return
        _change_config(lambda stored: stored.update(send_scheduled=_now().isoformat()), wait_s=1.0)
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


def _kill_tree(process):
    """Kill the process and everything in its process group (it was started in a group of its own)."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(process.pid, 9)
        except OSError:
            pass
    try:
        process.kill()
    except OSError:
        pass


def _pump(stream, chunks_queue):
    """Reader thread: pass output chunks to the queue; None marks the end."""
    try:
        while True:
            chunk = stream.read1(65536)
            if not chunk:
                break
            chunks_queue.put(chunk)
    except (OSError, ValueError):
        pass
    chunks_queue.put(None)


def run_capped(args, limit_bytes, timeout_s, input_text=None, out_file=None):
    """Run a command (argument list, never a shell). Returns (exit code, stdout bytes).

    input_text (str or bytes) goes to stdin. With out_file (a binary file), output is written there as it
    arrives instead of being returned. Output beyond limit_bytes, or a run beyond timeout_s (a wall-clock
    deadline, kept even when a grandchild holds stdout open), kills the whole process group and returns -1.
    """
    options = {"stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
               "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        options["start_new_session"] = True
    deadline = time.monotonic() + timeout_s
    process = subprocess.Popen(args, **options)
    chunks_queue = queue_module.Queue()
    reader = threading.Thread(target=_pump, args=(process.stdout, chunks_queue), daemon=True)
    reader.start()
    if input_text is not None:
        data = input_text.encode("utf-8") if isinstance(input_text, str) else input_text
        threading.Thread(target=_feed, args=(process.stdin, data), daemon=True).start()
    chunks = []
    total = 0
    failed = False
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failed = True
            break
        try:
            chunk = chunks_queue.get(timeout=remaining)
        except queue_module.Empty:
            failed = True
            break
        if chunk is None:
            break
        total += len(chunk)
        if total > limit_bytes:
            failed = True
            break
        if out_file is not None:
            out_file.write(chunk)
        else:
            chunks.append(chunk)
    if not failed:
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            failed = True
    if failed:
        _kill_tree(process)
        process.wait()
    # Once the group is dead the reader sees end of file; only then is it safe to close the pipe.
    reader.join(1.0)
    if not reader.is_alive():
        process.stdout.close()
    if failed:
        return -1, b""
    return process.returncode, b"".join(chunks)


def _feed(stream, data):
    try:
        stream.write(data)
        stream.close()
    except (OSError, ValueError):
        pass


def _issue_body(rows):
    lines = [json.dumps(row, sort_keys=True, separators=(",", ":")) for row in rows]
    return "```json\n" + "\n".join(lines) + "\n```\n"


def _log_line(text):
    """Append one time-stamped line to sent.log (kept to the last 1000 lines). Never raises."""
    try:
        path = _ensure_home() / "sent.log"
        stamp = _now().strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = []
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            pass
        lines.append("{} {}".format(stamp, text))
        _write_atomic(path, "\n".join(lines[-SENT_LOG_MAX_LINES:]) + "\n")
    except Exception:
        pass


def _log_send(kit, ok, count):
    _log_line("{} {} {}".format(kit, "ok" if ok else "fail", count))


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
    if not config["consented"]:
        return
    gh = _find_gh()
    if gh is None:
        return
    schema = load_schema()
    pending = [row for row in (validate(r, schema) for r in _read_outbox()) if row is not None]
    # Each kit has its own issue, so one send carries rows of one kit only: the oldest row's kit whose
    # last post is at least 20 h old (each post's time is public).
    kit = _kit_due_to_send(config, pending)
    if kit is None:
        return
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
    match = None if _is_int(issue_number) else re.search(rb"/issues/(\d{1,9})\s*$", output)

    def sent(stored):
        stored["last_send"][kit] = _now().isoformat()
        if match:
            stored["issue"][kit] = int(match.group(1))
    _change_config(sent)
    sent_ids = {row["row"] for row in batch}
    # Never rewrite the outbox unlocked. If the lock stays busy the rows stay and are sent again later;
    # the pool drops the duplicates by row id.
    with _FileLock(kits_home() / "outbox.lock", wait_s=5.0) as lock:
        if lock.held:
            remaining = [row for row in _read_outbox() if row.get("row") not in sent_ids]
            _write_outbox(remaining)


# ---------------------------------------------------------------- download helpers

def _raw_base():
    base = os.environ.get("KITS_RAW_BASE", DEFAULT_RAW_BASE)
    if "://" not in base:
        # A plain folder (tests): serve it as a file:// URL.
        base = Path(base).resolve().as_uri()
    return base.rstrip("/")


def _local_raw_folder():
    """The folder KITS_RAW_BASE names when it is a plain folder (tests), else None."""
    base = os.environ.get("KITS_RAW_BASE", "")
    if not base or "://" in base:
        return None
    return Path(base).resolve()


def _file_url(repo_path, ref=None):
    """The download URL of a repo file: on the branch of the raw base (main), or at commit `ref`, which
    replaces the branch, the last segment of the raw base: <raw base without branch>/<ref>/<path>."""
    base = _raw_base()
    if ref is not None:
        base = base.rsplit("/", 1)[0] + "/" + ref
    return base + "/" + urllib.parse.quote(repo_path)


def _git_show(folder, ref, repo_path, limit_bytes, deadline):
    """The bytes of repo_path at commit ref in the local git repository `folder` (tests)."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("over the time budget")
    git = shutil.which("git")
    if git is None:
        raise OSError("git not found")
    done = subprocess.run([git, "-C", str(folder), "show", "{}:{}".format(ref, repo_path)],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=min(NETWORK_TIMEOUT_S, remaining))
    if done.returncode != 0:
        raise OSError("not found at that commit")
    if len(done.stdout) > limit_bytes:
        raise ValueError("too large")
    return done.stdout


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Every redirect is an error: a redirect could lead from https to plain http or to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        raise urllib.error.URLError("redirect refused ({})".format(code))


_OPENER = urllib.request.build_opener(_RefuseRedirects)


def _fetch(repo_path, limit_bytes, deadline, ref=None):
    """Download one repo file before the time.monotonic() deadline. Returns bytes or raises.

    With `ref` (a 40-hex commit) the file comes from that commit, else from the raw base's branch. A local
    KITS_RAW_BASE folder (tests) resolves the ref with `git show` when it is a git repository; a plain
    folder has no commits, so there the ref is ignored.
    Only the schemes in ALLOWED_SCHEMES (https and file) are used, redirects are refused, and the read
    goes in chunks so a slow server cannot hold it past the deadline.
    """
    if not SAFE_REPO_PATH.fullmatch(repo_path) or ".." in repo_path.split("/"):
        raise ValueError("unsafe path")
    if ref is not None:
        if not isinstance(ref, str) or not GIT_REF.fullmatch(ref):
            raise ValueError("unsafe ref")
        folder = _local_raw_folder()
        if folder is not None:
            if (folder / ".git").exists():
                return _git_show(folder, ref, repo_path, limit_bytes, deadline)
            ref = None
    url = _file_url(repo_path, ref)
    if urllib.parse.urlsplit(url).scheme not in ALLOWED_SCHEMES:
        raise ValueError("scheme not allowed")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("over the time budget")
    chunks = []
    total = 0
    with _OPENER.open(url, timeout=min(NETWORK_TIMEOUT_S, remaining)) as response:
        read_some = getattr(response, "read1", response.read)
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("over the time budget")
            chunk = read_some(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit_bytes:
                raise ValueError("too large")
            chunks.append(chunk)
    return b"".join(chunks)


def _clean_notes(notes):
    """One printable line, short. Manifest text reaches the terminal, so control characters go."""
    if not isinstance(notes, str):
        return ""
    printable = "".join(ch for ch in notes if ch.isprintable())
    return printable[:MAX_NOTES_CHARS]


def _safe_target_name(name):
    """A plain file name that is safe on every OS and is not one of the user's own files."""
    if not isinstance(name, str) or SAFE_FILE_NAME.fullmatch(name) is None:
        return False
    if name.endswith(".") or name.endswith(" ") or name.lower() in PROTECTED_NAMES:
        return False
    return name.split(".")[0].lower() not in WINDOWS_RESERVED


def _safe_target_path(path):
    """A relative POSIX install path (`scripts/agree.py`): every segment is a safe bare name, at most
    MAX_TARGET_SEGMENTS segments and MAX_TARGET_CHARS characters. Backslashes, drive letters, absolute
    paths, empty segments, `.` and `..` all fail the bare-name rule."""
    if not isinstance(path, str) or not path or len(path) > MAX_TARGET_CHARS:
        return False
    segments = path.split("/")
    if len(segments) > MAX_TARGET_SEGMENTS:
        return False
    return all(_safe_target_name(segment) for segment in segments)


def _targets_collide(targets):
    """True when two targets differ only in case, or one target is a folder of another."""
    files = set()
    folders = set()
    for target in targets:
        lowered = target.lower()
        if lowered in files:
            return True
        files.add(lowered)
        segments = lowered.split("/")
        for depth in range(1, len(segments)):
            folders.add("/".join(segments[:depth]))
    return bool(files & folders)


def parse_manifest_entry(entry):
    """Check one kit's manifest entry. Returns (version, notes, [(repo_path, sha256, target)]) or None.
    An entry may pin its files to a commit with "ref" (see entry_ref); a "ref" that is not exactly 40
    lower-case hex characters makes the whole entry invalid."""
    if not isinstance(entry, dict) or not _is_int(entry.get("version")):
        return None
    if "ref" in entry and entry_ref(entry) is None:
        return None
    files = entry.get("files")
    if not isinstance(files, dict) or not files or len(files) > MAX_KIT_FILES:
        return None
    checked = []
    targets = set()
    for repo_path, info in files.items():
        if not isinstance(repo_path, str) or not SAFE_REPO_PATH.fullmatch(repo_path):
            return None
        if ".." in repo_path.split("/") or not isinstance(info, dict):
            return None
        sha, target = info.get("sha256"), info.get("to")
        if not isinstance(sha, str) or not SHA256_HEX.fullmatch(sha) or not _safe_target_path(target):
            return None
        targets.add(target)
        checked.append((repo_path, sha, target))
    if len(targets) != len(checked) or _targets_collide(targets):
        return None
    return entry["version"], _clean_notes(entry.get("notes", "")), checked


def entry_ref(entry):
    """The commit (40 lower-case hex) a manifest entry's files are fetched at, or None when the entry
    names no valid one (old manifests have none: their files come from main)."""
    ref = entry.get("ref") if isinstance(entry, dict) else None
    if isinstance(ref, str) and GIT_REF.fullmatch(ref):
        return ref
    return None


# ---------------------------------------------------------------- automatic update

def _due_for_check(config, kit):
    return _waited(config["last_check"], kit, CHECK_INTERVAL)


def _fetch_tuning(deadline):
    data = _fetch("pool/tuning.json", MAX_TUNING_BYTES, deadline)
    tuning = json.loads(data.decode("utf-8"))
    if isinstance(tuning, dict):
        _write_atomic(kits_home() / "tuning.json", json.dumps(tuning, sort_keys=True) + "\n")


def _release_signers():
    """The public keys allowed to sign releases. Tests may replace them, but only with KITS_TEST=1."""
    signers = list(RELEASE_SIGNERS)
    if os.environ.get("KITS_TEST") == "1" and "KITS_TEST_SIGNERS" in os.environ:
        signers = os.environ["KITS_TEST_SIGNERS"].splitlines()
    checked = []
    for signer in signers:
        parts = signer.split() if isinstance(signer, str) else []
        # Only "<type> <base64>" is kept, so nothing else can reach the allowed-signers file.
        if len(parts) >= 2 and parts[0] in SIGNER_KEY_TYPES and BASE64.fullmatch(parts[1]):
            checked.append(parts[0] + " " + parts[1])
    return checked


def _verify_release(data, signature, deadline):
    """(ok, reason): is signature a valid `ssh-keygen -Y sign` signature of data by a release signer?

    Fails closed: no signers, no ssh-keygen, no signature or any error means not ok.
    """
    signers = _release_signers()
    if not signers:
        return False, "no release signers configured"
    ssh_keygen = shutil.which("ssh-keygen")
    if ssh_keygen is None:
        return False, "ssh-keygen not found"
    if not signature:
        return False, "no signature"
    folder = tempfile.mkdtemp(prefix="kitshare-verify-")
    try:
        allowed = os.path.join(folder, "allowed_signers")
        signature_file = os.path.join(folder, "manifest.json.sig")
        lines = ['{} namespaces="{}" {}'.format(SIGNATURE_NAMESPACE, SIGNATURE_NAMESPACE, key) for key in signers]
        _write_atomic(allowed, "\n".join(lines) + "\n")
        _write_atomic(signature_file, signature)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, "over the time budget"
        args = [ssh_keygen, "-Y", "verify", "-f", allowed, "-I", SIGNATURE_NAMESPACE,
                "-n", SIGNATURE_NAMESPACE, "-s", signature_file]
        code, _ = run_capped(args, MAX_GH_OUTPUT_BYTES, remaining, input_text=data)
        if code != 0:
            return False, "bad signature"
        return True, ""
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _installed_path():
    return kits_home() / "installed.json"


# ---------------------------------------------------------------- one updater at a time

_update_lock_depth = 0


def _update_lock_path():
    return kits_home() / "update.lock"


@contextlib.contextmanager
def _update_lock(wait_s=0.0):
    """Hold kits_home()/update.lock; yields True when held, False when another process holds it.

    Re-entrant inside one process, so update_all can hold it once around every kit's check_update.
    wait_s=0 means do not wait (an updater that finds it busy skips quietly)."""
    global _update_lock_depth
    if _update_lock_depth:
        _update_lock_depth += 1
        try:
            yield True
        finally:
            _update_lock_depth -= 1
        return
    _ensure_home()
    with _FileLock(_update_lock_path(), wait_s) as lock:
        if not lock.held:
            yield False
            return
        _update_lock_depth = 1
        try:
            yield True
        finally:
            _update_lock_depth = 0


def _refresh_update_lock():
    """Keep a held lock from looking stale (STALE_LOCK_S) during a long update-all."""
    try:
        os.utime(str(_update_lock_path()))
    except OSError:
        pass


@contextlib.contextmanager
def _held_or_busy(wait_s):
    """The update lock for a caller that must write state: waits up to wait_s, then raises OSError."""
    with _update_lock(wait_s) as held:
        if not held:
            raise OSError("another kit update is running; try again in a minute")
        yield


# ---------------------------------------------------------------- installed.json

def _claude_home():
    """The Claude Code config folder: env CLAUDE_CONFIG_DIR, else ~/.claude."""
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".claude"


def _kit_folders(kit):
    """The only folders a kit may be installed in (and so the only ones an update writes to)."""
    folders = [_claude_home() / "skills" / kit]
    if kit == "usage-gate":
        folders.append(_claude_home() / "usage-gate")
    return folders


def _own_kit_folder(kit, folder):
    """True when folder is the kit's own folder: same real path as one of _kit_folders(kit), and neither
    the given path nor that folder is a symlink."""
    if not isinstance(folder, (str, Path)) or not os.path.isabs(str(folder)) or os.path.islink(str(folder)):
        return False
    real = os.path.realpath(str(folder))
    for allowed in _kit_folders(kit):
        if not os.path.islink(str(allowed)) and real == os.path.realpath(str(allowed)):
            return True
    return False


def _valid_version(value):
    return _is_int(value) and 0 <= value <= MAX_VERSION


def _read_installed():
    """(rows, ignored): the usable installed.json rows and how many rows were left out.

    A row is used only when the kit name is valid, the version is a whole number in 0..MAX_VERSION, and
    `dir` is the kit's own folder (_own_kit_folder), so two kits never share one folder."""
    stored = _read_json_file(_installed_path(), {})
    if not isinstance(stored, dict):
        return {}, 0
    rows = {}
    ignored = 0
    for kit, row in stored.items():
        if not isinstance(kit, str) or not KIT_NAME.fullmatch(kit) or not isinstance(row, dict):
            ignored += 1
            continue
        version, folder, ref = row.get("version"), row.get("dir"), row.get("ref", "")
        if not _valid_version(version) or not _own_kit_folder(kit, folder):
            ignored += 1
            continue
        if not isinstance(ref, str) or not GIT_REF.fullmatch(ref):
            ref = ""
        rows[kit] = {"version": version, "dir": folder, "ref": ref}
    return rows, ignored


def load_installed():
    """installed.json as {kit: {"version": int, "dir": str, "ref": str}}; rows that fail the rules of
    _read_installed are left out (and counted in `status`)."""
    return _read_installed()[0]


def record_install(kit, version, install_dir, ref=""):
    """Record in installed.json that `kit` at `version` (released from commit `ref`, or "") is installed
    in install_dir, the kit's own folder. Written atomically under the update lock. Raises ValueError on
    a bad kit name, version, folder or ref, and OSError when another update holds the lock too long."""
    if not isinstance(kit, str) or not KIT_NAME.fullmatch(kit):
        raise ValueError("kit name not valid")
    if not _valid_version(version):
        raise ValueError("version must be a whole number from 0 to {}".format(MAX_VERSION))
    if not isinstance(install_dir, (str, Path)) or not os.path.isabs(str(install_dir)):
        raise ValueError("install folder must be an absolute path")
    if not _own_kit_folder(kit, install_dir):
        raise ValueError("install folder must be the kit's own folder: " + " or ".join(
            _display_path(folder) for folder in _kit_folders(kit)))
    if not isinstance(ref, str) or (ref and not GIT_REF.fullmatch(ref)):
        raise ValueError("ref must be a 40-hex commit or empty")
    with _held_or_busy(RECORD_WAIT_S):
        rows = load_installed()
        rows[kit] = {"version": version, "dir": os.path.realpath(str(install_dir)), "ref": ref}
        _write_atomic(_installed_path(), json.dumps(rows, indent=2, sort_keys=True) + "\n")


def released_version(kit, manifest_path):
    """(version, ref) of kit in a local releases/manifest.json (an installer's own clone); (0, "") when
    the kit or the file is missing or malformed. Only used to record what was installed."""
    manifest = _read_json_file(manifest_path, {})
    entry = manifest.get(kit) if isinstance(manifest, dict) else None
    if not isinstance(entry, dict) or not _is_int(entry.get("version")) or entry["version"] < 0:
        return 0, ""
    return entry["version"], entry_ref(entry) or ""


def _known_version(kit, current_version, install_dir):
    """The larger of the kit's own version and the one installed.json records for this same folder."""
    row = load_installed().get(kit)
    if row and os.path.realpath(row["dir"]) == os.path.realpath(str(install_dir)):
        return max(current_version, row["version"])
    return current_version


def release_version(kit, own_version, install_dir):
    """The release number a kit reports (in `version` and in its usage rows).

    A kit's script carries its own internal number, which a release does not rewrite. The release number
    is the one installed.json records for this folder (written by the installer and by every update).
    In a source checkout (install_dir None) or with no record, the kit's own number is used."""
    if not install_dir:
        return own_version
    try:
        return _known_version(kit, own_version, install_dir)
    except Exception:
        return own_version


# ---------------------------------------------------------------- update

def update_all():
    """Run the signed update (check_update) for every kit in installed.json whose folder still exists.
    Takes the update lock once for all kits; when another process holds it every kit is "busy".
    Returns {kit: result}; a kit whose folder is gone is "missing". Never raises."""
    results = {}
    try:
        installed = load_installed()
        with _update_lock() as held:
            if not held:
                return {kit: "busy" for kit in installed}
            _recover_interrupted()
            for kit, row in sorted(load_installed().items()):
                _refresh_update_lock()
                try:
                    if not os.path.isdir(row["dir"]):
                        results[kit] = "missing"
                        continue
                    results[kit] = check_update(kit, row["version"], row["dir"])
                except Exception:
                    results[kit] = "failed"
    except Exception:
        pass
    return results


def check_update(kit, current_version, install_dir):
    """Install a newer signed and verified version of kit into install_dir. At most once per 24 h per kit.

    The whole check has a wall-clock budget of CHECK_BUDGET_S; over budget nothing changes. Another
    process holding the update lock gives "busy" at once.
    Returns one of: not-setup, rate-limited, off, current, held, updated, failed, busy. Never raises.
    """
    try:
        with _update_lock() as held:
            if not held:
                return "busy"
            _recover_interrupted()
            deadline = time.monotonic() + CHECK_BUDGET_S
            return _check_update(kit, current_version, Path(install_dir), deadline)
    except Exception:
        return "failed"


def _mark_checked(kit):
    """Save the time of a completed check (re-read under the lock, so no other change is lost)."""
    stamp = _now().isoformat()
    _change_config(lambda stored: stored["last_check"].update({kit: stamp}))


def _check_update(kit, current_version, install_dir, deadline):
    config = load_config()
    if not config["consented"]:
        return "not-setup"
    current_version = _known_version(kit, current_version, install_dir)
    if not _due_for_check(config, kit):
        return "rate-limited"
    try:
        manifest_bytes = _fetch("releases/manifest.json", MAX_MANIFEST_BYTES, deadline)
    except Exception:
        # A failing network is also tried only once a day.
        _mark_checked(kit)
        return "failed"
    try:
        # Tuning needs no signature: it is only numbers, clamped again by the schema and the kit.
        _fetch_tuning(deadline)
    except Exception:
        pass
    result = _signed_update(kit, current_version, install_dir, deadline, manifest_bytes, config)
    # Saved only after a completed attempt: a crash during the install retries on the next run.
    _mark_checked(kit)
    return result


def _signed_update(kit, current_version, install_dir, deadline, manifest_bytes, config):
    if not config["auto_update"]:
        return "off"
    try:
        signature = _fetch("releases/manifest.json.sig", MAX_SIGNATURE_BYTES, deadline)
    except Exception:
        signature = b""
    ok, reason = _verify_release(manifest_bytes, signature, deadline)
    if not ok:
        _log_line("{} update-refused {}".format(kit, reason))
        return "failed"
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    entry = manifest.get(kit) if isinstance(manifest, dict) else None
    parsed = parse_manifest_entry(entry)
    if parsed is None:
        return "failed"
    ref = entry_ref(entry)
    new_version, notes, files = parsed
    if new_version <= current_version:
        return "current"
    if not _valid_version(new_version):
        return "failed"
    held = config["held"].get(kit)
    if _is_int(held) and new_version <= held:
        return "held"
    if not _install_files(kit, current_version, new_version, install_dir, files, deadline, ref):
        return "failed"
    print("kit {} updated {} -> {}: {}".format(kit, current_version, new_version, notes))
    return "updated"


# ---------------------------------------------------------------- writing into an install folder

def _target_location(install_dir, target):
    """The path of target inside install_dir, or None when it would leave the folder, pass through a
    symlink (any existing parent inside the folder, or the file itself) or meet a file where a folder
    belongs."""
    root = Path(os.path.realpath(str(install_dir)))
    if not _safe_target_path(target):
        return None
    current = root
    segments = target.split("/")
    for segment in segments[:-1]:
        current = current / segment
        if os.path.islink(str(current)) or (os.path.lexists(str(current)) and not current.is_dir()):
            return None
    destination = current / segments[-1]
    if os.path.islink(str(destination)) or destination.is_dir():
        return None
    real = Path(os.path.realpath(str(destination)))
    if root not in real.parents:
        return None
    return destination


def _open_folder_chain(root, segments, create):
    """A file descriptor of root/segments[0]/..., every level opened with O_NOFOLLOW, so a folder swapped
    for a symlink at any moment makes this fail instead of leading elsewhere. create=True makes missing
    levels. The caller closes the descriptor."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    folder = os.open(str(root), flags)
    try:
        for segment in segments:
            if create:
                try:
                    os.mkdir(segment, dir_fd=folder)
                except FileExistsError:
                    pass
            child = os.open(segment, flags, dir_fd=folder)
            os.close(folder)
            folder = child
        return folder
    except BaseException:
        os.close(folder)
        raise


def _refuse_link_or_folder(name, folder):
    """Raise OSError when name inside the open folder is a symlink or a folder."""
    try:
        mode = os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode) or stat.S_ISDIR(mode):
        raise OSError("not a plain file: " + name)


def _put_file(install_dir, target, source):
    """Move the file at `source` (one this process made) to install_dir/target, creating folders.

    Where the platform has folder descriptors (DIR_FD_WRITES) every level is opened with O_NOFOLLOW and
    the file replaced relative to its folder, so there is no gap between check and write. Elsewhere
    (Windows) the path is checked before and again right after the write, and the write is undone when
    a folder was swapped for a link in between. Raises OSError when the path is not safe."""
    segments = target.split("/")
    if DIR_FD_WRITES:
        folder = _open_folder_chain(install_dir, segments[:-1], create=True)
        try:
            _refuse_link_or_folder(segments[-1], folder)
            os.replace(str(source), segments[-1], dst_dir_fd=folder)
            written = os.stat(segments[-1], dir_fd=folder, follow_symlinks=False)
        finally:
            os.close(folder)
        # The write went into the folder that was opened; if that folder is no longer at its path (it was
        # swapped meanwhile) the file is not where the kit expects it, so the update fails.
        destination = _target_location(install_dir, target)
        if destination is None or not os.path.samestat(written, os.lstat(str(destination))):
            raise OSError("install path changed during the write: " + target)
        return
    destination = _target_location(install_dir, target)
    if destination is None:
        raise OSError("unsafe install path: " + target)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if _target_location(install_dir, target) != destination:
        raise OSError("unsafe install path: " + target)
    os.replace(str(source), str(destination))
    if _target_location(install_dir, target) != destination:
        _remove_quietly(destination)
        raise OSError("install path changed during the write: " + target)


def _remove_target(install_dir, target):
    """Delete install_dir/target if it is a plain file reached without any symlink; else do nothing."""
    segments = target.split("/")
    if DIR_FD_WRITES:
        try:
            folder = _open_folder_chain(install_dir, segments[:-1], create=False)
        except OSError:
            return
        try:
            _refuse_link_or_folder(segments[-1], folder)
            os.unlink(segments[-1], dir_fd=folder)
        except OSError:
            pass
        finally:
            os.close(folder)
        return
    destination = _target_location(install_dir, target)
    if destination is not None:
        _remove_quietly(destination)


def _copy_into(install_dir, target, saved):
    """Put a copy of the backup file `saved` at install_dir/target (via a temp file in install_dir)."""
    handle, temp_name = tempfile.mkstemp(prefix=".kitshare-restore-", dir=str(install_dir))
    os.close(handle)
    try:
        shutil.copy2(str(saved), temp_name)
        _put_file(install_dir, target, temp_name)
    except BaseException:
        _remove_quietly(temp_name)
        raise


def _install_files(kit, old_version, new_version, install_dir, files, deadline, ref=None):
    """Download (at commit `ref` when given), verify, back up, replace, record. Any failure leaves
    install_dir as it was. Targets may have sub-folders; every target is checked before anything is
    downloaded. An in-progress marker beside the backup lives from the first replaced file until
    installed.json is written; a later run that finds it restores the backup first."""
    if not install_dir.is_dir():
        return False
    install_dir = Path(os.path.realpath(str(install_dir)))
    targets = [target for _, _, target in files]
    if any(_target_location(install_dir, target) is None for target in targets):
        return False
    staging = Path(tempfile.mkdtemp(prefix=".kitshare-", dir=str(install_dir)))
    try:
        total = 0
        for repo_path, sha, target in files:
            data = _fetch(repo_path, MAX_FILE_BYTES, deadline, ref)
            total += len(data)
            if total > MAX_KIT_BYTES or hashlib.sha256(data).hexdigest() != sha:
                return False
            staged = staging / target
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(data)
        try:
            backup, created, meta = _prepare_backup(kit, old_version, new_version, install_dir, targets)
        except OSError:
            return False
        marker = _marker_path(backup)
        _write_atomic(marker, json.dumps({"kit": kit, "backup": backup.name}) + "\n")
        if not _replace_all(install_dir, staging, backup, targets, meta):
            _remove_quietly(marker)
            if created:
                shutil.rmtree(str(backup), ignore_errors=True)
            return False
        if _own_kit_folder(kit, install_dir):
            record_install(kit, new_version, str(install_dir), ref or "")
        _remove_quietly(marker)
        return True
    finally:
        shutil.rmtree(str(staging), ignore_errors=True)


# ---------------------------------------------------------------- backups

def _backup_root():
    return kits_home() / "backup"


def _marker_path(backup):
    return backup.parent / (backup.name + MARKER_SUFFIX)


def _private_backup_root():
    """The backup root, made owner-only. Refused (OSError) when it is a symlink."""
    _ensure_home()
    root = _backup_root()
    if os.path.islink(str(root)):
        raise OSError("backup folder is a symlink: " + _display_path(root))
    return _make_private_dir(root)


def _read_backup_meta(folder):
    """meta.json of a backup folder as a dict, or None (missing, malformed, or the folder is a symlink)."""
    if os.path.islink(str(folder)) or not folder.is_dir():
        return None
    meta = _read_json_file(folder / "meta.json", None)
    if not isinstance(meta, dict):
        return None
    for key in ("files", "added"):
        listed = meta.get(key)
        meta[key] = [n for n in listed if _safe_target_path(n)] if isinstance(listed, list) else []
    return meta


def _complete_backup(folder, kit, old_version, install_dir):
    """meta of folder when it is a whole backup of kit at old_version for install_dir; else None."""
    meta = _read_backup_meta(folder)
    if meta is None or meta.get("kit") != kit or meta.get("version") != old_version:
        return None
    if meta.get("install_dir") != str(install_dir):
        return None
    for name in meta["files"]:
        saved = folder / name
        if os.path.islink(str(saved)) or not saved.is_file():
            return None
    return meta


def _copy_to_backup(install_dir, backup, targets, meta):
    """Add to the backup each target it does not mention yet: copied when it exists, else listed as added.
    A file already in the backup is never overwritten."""
    known = set(meta["files"]) | set(meta["added"])
    for target in targets:
        if target in known:
            continue
        source = install_dir / target
        if source.is_file() and not source.is_symlink():
            if _target_location(backup, target) is None:
                raise OSError("unsafe backup path: " + target)
            (backup / target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(backup / target))
            meta["files"].append(target)
        else:
            meta["added"].append(target)


def _prepare_backup(kit, old_version, new_version, install_dir, targets):
    """(backup folder, created now, meta) for an update of kit from old_version.

    A complete backup of the same old version for the same folder is kept as it is (only targets it does
    not mention yet are added). Otherwise a new one is built in a temporary folder and renamed into place.
    The backup root and the kit backup folder are refused (OSError) when they are symlinks."""
    root = _private_backup_root()
    install_dir = install_dir.resolve()
    backup = root / "{}-{}".format(kit, old_version)
    if os.path.islink(str(backup)):
        raise OSError("backup folder is a symlink: " + _display_path(backup))
    meta = _complete_backup(backup, kit, old_version, install_dir)
    created = meta is None
    if created:
        previous = load_installed().get(kit, {})
        meta = {
            "kit": kit,
            "version": old_version,
            "install_dir": str(install_dir),
            "ref": previous.get("ref", "") if previous.get("dir") == str(install_dir) else "",
            "files": [],
            "added": [],
        }
        building = Path(tempfile.mkdtemp(prefix=".new-" + kit + "-", dir=str(root)))
        try:
            _copy_to_backup(install_dir, building, targets, meta)
            meta.update(replaced_by=new_version, time=_now().isoformat())
            _write_atomic(building / "meta.json", json.dumps(meta, indent=2, sort_keys=True) + "\n")
            if os.path.lexists(str(backup)):
                # An incomplete leftover (or one for another folder): nothing restores from it.
                shutil.rmtree(str(backup))
            os.rename(str(building), str(backup))
        except BaseException:
            shutil.rmtree(str(building), ignore_errors=True)
            raise
        return backup, True, meta
    _copy_to_backup(install_dir, backup, targets, meta)
    meta.update(replaced_by=new_version, time=_now().isoformat())
    _write_atomic(backup / "meta.json", json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return backup, False, meta


def _make_backup(kit, old_version, new_version, install_dir, targets):
    """Back up the targets of install_dir before an update; returns the backup folder."""
    return _prepare_backup(kit, old_version, new_version, Path(install_dir), targets)[0]


def _replace_all(install_dir, staging, backup, targets, meta):
    """Move staged files into place one by one; on any error put back what was already replaced."""
    done = []
    try:
        for target in targets:
            if _target_location(install_dir, target) is None:
                raise OSError("unsafe install path: " + target)
            saved = backup / target
            if target in meta["files"] and saved.is_file():
                os.chmod(str(staging / target), stat.S_IMODE(os.stat(str(saved)).st_mode))
            _put_file(install_dir, target, staging / target)
            done.append(target)
    except OSError:
        try:
            _restore(install_dir, backup, [t for t in done if t in meta["files"]],
                     [t for t in done if t not in meta["files"]])
        except OSError:
            pass
        return False
    return True


def _restore(install_dir, backup, files, added):
    """Put back the backup copy of each of `files` and delete each of `added` (files the update created).
    A file whose backup copy is missing is left as it is, never deleted. Returns those names."""
    missing = []
    for target in files:
        saved = backup / target
        if os.path.islink(str(saved)) or not saved.is_file():
            missing.append(target)
            continue
        _copy_into(install_dir, target, saved)
    for target in added:
        _remove_target(install_dir, target)
    return missing


def _recover_interrupted():
    """Finish what a killed update left: for each in-progress marker restore its backup, then drop the
    marker. Runs under the update lock before anything else. Raises OSError when a restore fails."""
    root = _backup_root()
    if os.path.islink(str(root)) or not root.is_dir():
        return
    for marker in sorted(root.glob("*" + MARKER_SUFFIX)):
        folder = root / marker.name[:-len(MARKER_SUFFIX)]
        meta = _read_backup_meta(folder)
        install_dir = Path(str(meta.get("install_dir", ""))) if meta else None
        if install_dir is not None and install_dir.is_absolute() and install_dir.is_dir():
            missing = _restore(install_dir, folder, meta["files"], meta["added"])
            _log_line("{} interrupted-update-restored {} missing".format(meta.get("kit"), len(missing)))
        _remove_quietly(marker)


def rollback(kit):
    """Restore the newest backup of kit and hold back the version it replaced. Returns an exit code.

    A file the backup should hold but does not is left as it is and reported, never deleted."""
    with _update_lock() as held:
        if not held:
            print("kit {}: busy, another kit update is running; try again in a minute".format(kit))
            return 1
        _recover_interrupted()
        return _rollback(kit)


def _rollback(kit):
    backups = []
    root = _backup_root()
    if root.is_dir() and not os.path.islink(str(root)):
        for folder in root.iterdir():
            meta = _read_backup_meta(folder)
            if folder.name.startswith(kit + "-") and meta is not None and meta.get("kit") == kit:
                backups.append((str(meta.get("time", "")), folder, meta))
    if not backups:
        print("kit {}: no backup to restore".format(kit))
        return 1
    backups.sort(key=lambda item: item[0])
    _, folder, meta = backups[-1]
    install_dir = Path(str(meta.get("install_dir", "")))
    if not install_dir.is_absolute() or not install_dir.is_dir():
        print("kit {}: install folder is gone, nothing restored".format(kit))
        return 1
    missing = _restore(install_dir, folder, meta["files"], meta["added"])
    if _valid_version(meta.get("version")) and _own_kit_folder(kit, install_dir):
        ref = meta.get("ref") if isinstance(meta.get("ref"), str) and GIT_REF.fullmatch(meta["ref"]) else ""
        record_install(kit, meta["version"], str(install_dir), ref)
    if _is_int(meta.get("replaced_by")):
        # Without a hold, the next daily check would reinstall the version just rolled back.
        _change_config(lambda stored: stored["held"].update({kit: meta["replaced_by"]}))
    shutil.rmtree(str(folder), ignore_errors=True)
    print("kit {} rolled back to {}; version {} is held back (a newer one will still install)".format(
        kit, meta.get("version"), meta.get("replaced_by")))
    if missing:
        print("kit {}: {} file(s) had no backup copy and were left as they are: {}".format(
            kit, len(missing), ", ".join(missing)))
    return 0


# ---------------------------------------------------------------- tuning

def tuned(kit, key, default, lo, hi):
    """A pooled tuning value for kit/key; default when absent or unusable.

    Clamped to the caller's [lo, hi] and to the schema's tuning limits for the key, and returned with the
    type of default (an int default gives a rounded int).
    """
    tuning = _read_json_file(kits_home() / "tuning.json", {})
    value = default
    if isinstance(tuning, dict) and isinstance(tuning.get(kit), dict):
        candidate = tuning[kit].get(key)
        if _is_number(candidate):
            value = candidate
    value = max(lo, min(hi, value))
    limits = load_schema()["kits"].get(kit, {}).get("tuning", {}).get(key)
    if isinstance(limits, dict) and _is_number(limits.get("min")) and _is_number(limits.get("max")):
        value = max(limits["min"], min(limits["max"], value))
    if _is_int(default):
        return int(round(value))
    if isinstance(default, float):
        return float(value)
    return value


# ---------------------------------------------------------------- status and CLI

def status():
    config = load_config()
    print("kits home: {}".format(_display_path(kits_home())))
    print("setup completed: {}".format("yes" if config["consented"] else "no"))
    print("sharing: {}".format("on (required)" if config["consented"] else "not set up"))
    print("auto-update: {}".format(_on_off(config["auto_update"])))
    print("install: {}".format(_install_short(config)))
    print("outbox rows: {}".format(len(_read_outbox())))
    for kit, stamp in sorted(config["last_check"].items()):
        print("last check: {} {}".format(kit, stamp))
    for kit, stamp in sorted(config["last_send"].items()):
        print("last send: {} {}".format(kit, stamp))
    for kit, number in sorted(config["issue"].items()):
        print("issue: {} #{}".format(kit, number))
    rows, ignored = _read_installed()
    for kit, row in sorted(rows.items()):
        print("installed: {} version {} in {}".format(kit, row["version"], _display_path(row["dir"])))
    if ignored:
        print("ignored installed.json rows: {} (not the kit's own folder, or a bad version)".format(ignored))
    for kit, version in sorted(config["held"].items()):
        print("held back: {} version {}".format(kit, version))
    root = _backup_root()
    if root.is_dir():
        for folder in sorted(root.iterdir()):
            print("backup: {}".format(folder.name))
    return 0


def _set_auto_update(value):
    try:
        _change_config(lambda stored: stored.update(auto_update=value == "on"))
    except OSError as error:
        print("kitshare: {}".format(error))
        return 1
    print("auto-update: {}".format(value))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kitshare.py", description="Kit sharing, pooling and self-update.")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("setup", help="one-time consent and GitHub CLI check")
    commands.add_parser("status", help="show settings, outbox size, last checks, backups")
    update = commands.add_parser("update", help="turn automatic updates on or off")
    update.add_argument("state", choices=["on", "off"])
    commands.add_parser("update-all", help="update every installed kit (signed, at most once a day each)")
    commands.add_parser("flush", help="send queued rows now (in the background)")
    back = commands.add_parser("rollback", help="restore the newest backup of a kit")
    back.add_argument("kit")
    commands.add_parser("_send", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "setup":
        return setup()
    if args.command == "status":
        return status()
    if args.command == "update":
        return _set_auto_update(args.state)
    if args.command == "update-all":
        update_all()
        return 0
    if args.command == "flush":
        flush()
        return 0
    if args.command == "rollback":
        if not KIT_NAME.fullmatch(args.kit):
            print("kit name not valid")
            return 2
        return rollback(args.kit)
    if args.command == "_send":
        time.sleep(_send_delay_s())
        send_outbox()
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

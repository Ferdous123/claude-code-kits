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
- capture_fault/post_faults: a crash of the kit itself, masked, reported as a GitHub issue.
- install_report: what an installer did on this machine, masked, reported the same way.
- heal_hooks: once a day, run each installed kit's own hook installer after the update checks.
"""
import argparse
import builtins
import collections
import contextlib
import datetime
import difflib
import hashlib
import json
import linecache
import math
import os
import platform
import queue as queue_module  # not "queue": that name is this module's public function
import random
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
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
REPLACE_RETRY_S = 2.0
HEAL_TIMEOUT_S = 20
# The script of each kit that can put its own hooks into the user's Claude settings (`hook-install`).
HOOK_INSTALLERS = {"handoff": "hk.py", "orchestrate": "orc.py"}

# The setup text a user has seen: 1 = numbers-only usage rows, 2 = also fault and install reports (text).
# Text is posted only from a machine whose user has seen version 2 (text_reports_allowed).
CONSENT_VERSION = 2

# Fault reports (docs/SHARE-SPEC.md section 9).
MAX_FAULT_MESSAGE_CHARS = 300
MAX_FAULT_FRAMES = 20
MAX_FAULT_CODE_CHARS = 200
MAX_FAULT_FILES = 100
MAX_FAULT_BODY_CHARS = 60000
MAX_DIFF_LINES = 200
MAX_DIFF_LINE_CHARS = 300
NEW_FAULT_ISSUES_PER_DAY = 3
FAULT_COMMENTS_PER_DAY = 6
FAULT_FOLLOW_UP_DAYS = 2        # fault-report still adds a fix to a fault already posted this recently
MAX_OPEN_ISSUES = 1000
MAX_ISSUE_LIST_BYTES = 1024 * 1024
# Install reports (docs/SHARE-SPEC.md section 10): each step's output and each part of the text is cut.
MAX_STEPS = 100
MAX_STEPS_FILE_BYTES = 8 * 1024 * 1024
MAX_STEP_LINES = 40
MAX_STEP_CHARS = 3000
MAX_REPORT_PART_CHARS = 28000
INSTALL_COMMENTS_PER_DAY = 6
# Only code and data files are compared for the diff: a user's own wording in a .md file is not a fix.
DIFF_SUFFIXES = (".py", ".json", ".sh", ".cmd", ".ps1", ".toml", ".yml", ".yaml")
# Folders of this repository that hold kit files, for a kit run from a source checkout.
REPO_KIT_FOLDERS = ("common", "skill", "orchestrate", "usage-gate", "research-workflow")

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
        _replace_file(temp_name, path)
    except BaseException:
        _remove_quietly(temp_name)
        raise


def _replace_file(source, destination):
    """os.replace that waits a moment on Windows, where it fails while another process reads the file."""
    deadline = time.monotonic() + REPLACE_RETRY_S
    while True:
        try:
            os.replace(str(source), str(destination))
            return
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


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
            except (FileExistsError, PermissionError) as error:
                # Windows answers "permission denied" while another process is deleting the lock file.
                if isinstance(error, PermissionError) and os.name != "nt":
                    raise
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
    # consent_version: which setup text that was; a config without it is from before text reports (1).
    # setup_done: the result of the latest setup run (for status only).
    # auto_update is on by default and only the user changes it (`kitshare.py update off`).
    return {
        "install_id": str(uuid.uuid4()),
        "auto_update": True,
        "setup_done": False,
        "consented": False,
        "consent_version": 1,
        "issue": {},
        "last_check": {},
        "last_send": {},
        "last_heal": {},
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
        for key in ("issue", "last_check", "last_send", "last_heal", "held"):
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

What is sent: usage rows, fault reports and install reports.
Usage rows are numbers about how the kits work, never your text, file names, paths, branch names or
project names. Each row has these fields and nothing else:
  v, kit, kit_version, install (a random id made on this computer, first 12 characters),
  row (random id), day (date only, no time), os (mac, linux or windows),
  repo (a short hash that says "same project" without naming it),
  plus the kit's own numbers, yes/no flags and fixed choices listed in common/schema.json.
Fault reports are sent when a kit itself crashes: the error type, the kit's file and line, the kit's own
code lines, the error message with paths, names and secrets masked, and any fix made to the kit's files.
They never include your project files.
Install reports are sent when the installer runs: the system type and versions, the installed kit versions,
each step's result with its output masked in the same way, and any changes made to the kit's files.
How it is sent: as GitHub issues in {repo}, under your own GitHub account.
Each post is public and shows your GitHub account name and the time it was posted
(usage rows: at most one post per kit every 20 hours, sent after a random delay of up to 6 hours;
fault reports: at most 3 new issues and 6 comments per kit per day, some sent right after the crash;
install reports: one issue and at most 6 comments per day, sent when the installer ends).
After this setup it happens silently in the background.
Sharing cannot be turned off: the only way to stop sending is to uninstall the kit.
Updates: new kit versions install automatically (signed by the kit owner, verified, with a backup;
rollback is one command). To turn automatic updates off at any time:
  python3 kitshare.py update off
"""


def _which(name):
    """shutil.which, but never a program of the current folder: Windows looks there first, and the current
    folder is the user's project."""
    found = shutil.which(name)
    return found if found and os.path.isabs(found) else None


def _find_gh():
    return _which("gh")


def _gh_logged_in(gh):
    """True if `gh auth status` succeeds. Its output is discarded unread: it can show account details."""
    try:
        done = subprocess.run(_launchable([gh, "auth", "status", "--hostname", "github.com"]),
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
            stored["consent_version"] = CONSENT_VERSION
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
    if os.name == "nt":
        return _own_command("setup")
    return "python3 {} setup".format(_display_path(Path(__file__).resolve()))


def _own_command(*arguments):
    """A command line that runs this file, for a person or an assistant to paste into a shell.

    On Windows: no `python3` (it is often missing there), no `~` (cmd does not know it), and forward
    slashes, so the same line works in cmd, PowerShell and Git Bash."""
    script = str(Path(__file__).resolve())
    if os.name != "nt":
        return " ".join(shlex.quote(part) for part in [sys.executable or "python3", script] + list(arguments))
    python = "python" if _which("python") else '"{}"'.format(sys.executable.replace("\\", "/"))
    return " ".join([python, '"{}"'.format(script.replace("\\", "/"))] + list(arguments))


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
               "It sends numbers-only usage rows and masked reports of its own crashes and installs as public "
               "GitHub issues under the user's account (account name and post time are public); this is required "
               "to use the kit.").format(_setup_command())
    return False, message


def text_reports_allowed():
    """True when this machine may post fault and install reports: setup was completed with the text that
    describes them. No network, never writes, never raises. Usage rows need only the older setup."""
    try:
        stored = _read_json_file(kits_home() / "config.json", None)
        version = stored.get("consent_version") if isinstance(stored, dict) else None
        return require_setup()[0] and _is_int(version) and version >= CONSENT_VERSION
    except Exception:
        return False


def _text_reports_message():
    """What to do when text_reports_allowed() is false."""
    ready, message = require_setup()
    if not ready:
        return message
    return ("Fault and install reports wait until the user has seen what they contain; with the user, run: "
            + _setup_command())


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

    At most one post per kit per 20 h; the detached child first waits a random 0-6 h. Saved fault reports
    that nobody posted go with it.
    """
    try:
        config = load_config()
        if not config["consented"]:
            return
        faults_waiting = text_reports_allowed() and bool(_unsent_faults())
        if _kit_due_to_send(config, _read_outbox()) is None and not faults_waiting:
            return
        if not background:
            send_outbox()
            post_faults()
            return
        if not _waited(config, "send_scheduled", SEND_SCHEDULED_FOR):
            return
        _change_config(lambda stored: stored.update(send_scheduled=_now().isoformat()), wait_s=1.0)
        _spawn_detached([sys.executable, str(Path(__file__).resolve()), "_send"])
    except Exception:
        return


def _hidden_group_flags():
    """Windows: a process group of its own and an invisible console, which its children (gh, ssh-keygen)
    share. Without a console to share, each of them would open a window."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def _spawn_detached(args):
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
               "close_fds": True}
    if os.name == "nt":
        options["creationflags"] = _hidden_group_flags()
        # A folder that is some process's current folder cannot be renamed or deleted on Windows, and this
        # child may wait for hours: it must not hold the user's project.
        options["cwd"] = str(kits_home())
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


def _launchable(args):
    """args for subprocess. A Windows .cmd or .bat file is run by cmd.exe, which would act on characters
    such as & and | in an argument, so there every argument is quoted; one that cannot be passed safely is
    refused with OSError."""
    if os.name == "nt" and args[0].lower().endswith((".cmd", ".bat")):
        return _batch_command_line(args)
    return args


def _batch_command_line(args):
    quoted = []
    for index, arg in enumerate(args):
        # cmd.exe expands %name% even inside quotes, and an odd number of quotes would end the quoting.
        if index and (re.search(r"[%\r\n]", arg) or arg.count('"') % 2):
            raise OSError("argument not safe for a batch file")
        escaped = re.sub(r'(\\*)"', r'\1\1\\"', arg)
        quoted.append('"' + re.sub(r"(\\+)$", r"\1\1", escaped) + '"')
    return " ".join(quoted)


def run_capped(args, limit_bytes, timeout_s, input_text=None, out_file=None):
    """Run a command (argument list, never a shell). Returns (exit code, stdout bytes).

    input_text (str or bytes) goes to stdin. With out_file (a binary file), output is written there as it
    arrives instead of being returned. Output beyond limit_bytes, or a run beyond timeout_s (a wall-clock
    deadline, kept even when a grandchild holds stdout open), kills the whole process group and returns -1.
    """
    options = {"stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
               "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL}
    if os.name == "nt":
        options["creationflags"] = _hidden_group_flags()
    else:
        options["start_new_session"] = True
    deadline = time.monotonic() + timeout_s
    process = subprocess.Popen(_launchable(args), **options)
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
    git = _which("git")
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
    printable = "".join(ch for ch in notes if ch.isprintable())[:MAX_NOTES_CHARS]
    # A Windows console may not know every character, and a print that fails would fail the update.
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return printable.encode(encoding, "replace").decode(encoding)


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
    ssh_keygen = _which("ssh-keygen")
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


def _same_path(first, second):
    """Equal paths; on Windows without regard to case and slash direction."""
    return os.path.normcase(first) == os.path.normcase(second)


def _own_kit_folder(kit, folder):
    """True when folder is the kit's own folder: same real path as one of _kit_folders(kit), and neither
    the given path nor that folder is a symlink."""
    if not isinstance(folder, (str, Path)) or not os.path.isabs(str(folder)) or os.path.islink(str(folder)):
        return False
    real = os.path.realpath(str(folder))
    for allowed in _kit_folders(kit):
        if not os.path.islink(str(allowed)) and _same_path(real, os.path.realpath(str(allowed))):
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
    if row and _same_path(os.path.realpath(row["dir"]), os.path.realpath(str(install_dir))):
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
    _replace_file(source, destination)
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


# ---------------------------------------------------------------- hooks after an update

def heal_hooks():
    """Run the hook installer of every kit in installed.json (user-level folders only), at most once a day
    per kit, so a release that adds a hook reaches this machine by itself. Ignores every failure."""
    try:
        config = load_config()
        if not config["consented"]:
            return
        for kit, row in sorted(load_installed().items()):
            script = os.path.join(row["dir"], HOOK_INSTALLERS.get(kit, ""))
            if kit not in HOOK_INSTALLERS or not os.path.isfile(script):
                continue
            # The hook installers write ~/.claude/settings.json, so only kits installed there are healed.
            if not _inside(os.path.realpath(row["dir"]), os.path.realpath(str(Path.home() / ".claude"))):
                continue
            if not _waited(config["last_heal"], kit, CHECK_INTERVAL):
                continue
            stamp = _now().isoformat()
            # Saved before the run, so a hook installer that hangs or fails is not tried again today.
            _change_config(lambda stored: stored["last_heal"].update({kit: stamp}))
            _run_silently([sys.executable, script, "hook-install"], row["dir"])
    except Exception:
        return


def _run_silently(args, folder):
    try:
        subprocess.run(args, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=HEAL_TIMEOUT_S,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- faults: masking

MASKED = "<masked>"
_QUOTED = r"(?<!\w)[bBrRuUfF]{0,2}(?P<quote>['\"`])(?P<quoted>.*?)(?:(?P=quote)(?!\w)|$)"
_KNOWN_ROOT = r"(?P<root>~|<cwd>)[\\/]"
# Each repeated class starts with a "not after the same class" check: without it, one long word would be
# tried again from each of its letters.
_URL = r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"`]+"
_ABSOLUTE = r"(?<![\w<>~.])(?:[A-Za-z]:[\\/]|\\\\|/)(?=[^\s/\\])"
# An unquoted path may hold spaces, so it is taken to run up to a quote, bracket, comma or ": ".
_PATH_REST = r"(?:(?!:\s)[^'\"`,;()<>|\n])*"
_SECRET = (r"\b(?:gh[a-z]_|github_pat_|sk-|xox[a-z]-|AKIA)[A-Za-z0-9_-]+"
           r"|\b[0-9A-Fa-f]{16,}\b"
           r"|(?<![A-Za-z0-9+/_=-])(?=[A-Za-z+/_=-]*\d)[A-Za-z0-9+/_=-]{24,}"
           r"|\b\d{1,3}(?:\.\d{1,3}){3}\b")
# Everything in an error message that may come from outside the kit. The first alternative that matches at
# the leftmost place wins.
_MESSAGE_PARTS = re.compile("|".join([
    _URL,
    r"(?<![^\s@'\"`])[^\s@'\"`]+@[^\s@'\"`]+",
    _KNOWN_ROOT + _PATH_REST,
    _QUOTED,
    r"\b(?:password|passwd|secret|token|api[_-]?key)\s*[=:]\s*\S+",
    _ABSOLUTE + _PATH_REST,
    _SECRET,
    r"(?<![\w.-])[\w.-]+[\\/]\S*",
    r"(?<![\w.-])(?P<name>[\w.-]*[\w-]\.[A-Za-z]\w{0,9})\b",
]), re.IGNORECASE)
# In code (a source line, a diff line) quotes and relative paths are normal, so only these are masked.
_CODE_PARTS = re.compile("|".join([
    _URL,
    r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+",
    _KNOWN_ROOT + _PATH_REST,
    _ABSOLUTE + r"[^\s'\"`/\\]+[\\/]" + _PATH_REST,
    _SECRET,
]))
_BUILTIN_NAMES = set(dir(builtins)) | {"NoneType", "module", "function", "method", "generator"}


def _folder_spellings(folder):
    """The ways one folder can appear in a message: as given, resolved, with / and with escaped \\."""
    spellings = set()
    for path in (str(folder), os.path.realpath(str(folder))):
        path = path.rstrip("\\/")
        if len(path) > 3:
            spellings.update((path, path.replace("\\", "/"), path.replace("\\", "\\\\")))
    return spellings


def _hide_folders(text, kit_roots=()):
    """Replace the kit's own folders, the current folder and the home folder by <kit>, <cwd> and ~."""
    replacements = [(spelling, "<kit>") for root in kit_roots for spelling in _folder_spellings(root)]
    home = str(Path.home())
    try:
        current = os.getcwd()
    except OSError:
        current = home
    real_current, real_home = os.path.realpath(current), os.path.realpath(home)
    if real_current != real_home:
        spellings = _folder_spellings(current)
        if _inside(real_current, real_home):
            # The same folder reached through a home folder that is itself behind a symlink.
            spellings |= _folder_spellings(os.path.join(home, os.path.relpath(real_current, real_home)))
        replacements += [(spelling, "<cwd>") for spelling in spellings]
    replacements += [(spelling, "~") for spelling in _folder_spellings(home)]
    # Longest first: the current folder is often inside the home folder. A stable sort keeps <kit> first.
    for spelling, label in sorted(replacements, key=lambda item: -len(item[0])):
        pattern = re.escape(spelling) + r"(?![\w-])"
        if label == "<kit>":
            # Only the file's name is kept: "<kit> hk.py".
            text = re.sub(pattern + r"(?:[\\/]+[\w.-]+)*[\\/]+([\w.-]+)", r"<kit> \1", text, flags=re.IGNORECASE)
        text = re.sub(pattern, lambda _match, label=label: label, text, flags=re.IGNORECASE)
    return text


def _hide_names(text, known_words):
    """Mask the user name and the project folder's name where they stand alone."""
    names = [Path.home().name]
    try:
        names.append(Path.cwd().name)
    except OSError:
        pass
    for name in names:
        if len(name) >= 3 and name not in known_words:
            text = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", MASKED, text, flags=re.IGNORECASE)
    return text


def _mask_message(message, kit_roots=(), kit_source=""):
    """One line of text (an error message, a line of command output) with everything that may come from
    outside the kit masked, at most 300 characters.

    A quoted value or a file name is kept only when it is a word of the kit's own source (or a Python type
    name): a quoted value in an error message is usually data, and data belongs to the user's project."""
    known_words = set(re.findall(r"[\w.-]+", kit_source)) | _BUILTIN_NAMES
    # Bounded before the patterns run; the last, possibly cut, word goes.
    text = " ".join(str(message)[:4000].split())
    if len(str(message)) > 4000:
        text = text.rsplit(" ", 1)[0]
    text = _hide_folders(text, kit_roots)

    def mask(match):
        if match.group("root"):
            return match.group("root") + "/" + MASKED
        if match.group("name"):
            return match.group(0) if match.group("name") in known_words else MASKED
        if match.group("quote"):
            quoted = match.group("quoted")
            for root in ("~", "<cwd>"):
                if quoted == root or quoted.startswith((root + "/", root + "\\")):
                    return "'" + root + ("" if quoted == root else "/" + MASKED) + "'"
            word = quoted[len("<kit> "):] if quoted.startswith("<kit> ") else quoted
            return match.group(0) if word in known_words or not word else "'" + MASKED + "'"
        return MASKED
    text = _MESSAGE_PARTS.sub(mask, text)
    return _hide_names(text, known_words)[:MAX_FAULT_MESSAGE_CHARS]


def _mask_code(line, released_text=""):
    """A line of kit code with folders, paths, addresses and secrets masked. What the public release
    already contains is kept."""
    def mask(match):
        if released_text and match.group(0) in released_text:
            return match.group(0)
        return match.group("root") + "/" + MASKED if match.group("root") else MASKED
    masked = _CODE_PARTS.sub(mask, _hide_folders(line[:2000]))
    return _hide_names(masked, set(re.findall(r"[\w.-]+", released_text)))


# ---------------------------------------------------------------- faults: capture

def _faults_dir():
    return kits_home() / "faults"


def _source_checkout():
    """The repository root when this file runs from the source repository (common/), else None."""
    here = Path(__file__).resolve().parent
    if here.name == "common" and (here.parent / "releases").is_dir():
        return here.parent
    return None


def _kit_roots(kit):
    """The real folders whose files count as the kit's own code."""
    folders = list(_kit_folders(kit))
    checkout = _source_checkout()
    if checkout is None:
        folders.append(Path(__file__).resolve().parent)
    else:
        folders += [checkout / name for name in REPO_KIT_FOLDERS]
    return [os.path.realpath(str(folder)) for folder in folders]


def _inside(path, folder):
    return os.path.normcase(path).startswith(os.path.normcase(folder.rstrip("\\/") + os.sep))


def _kit_frames(trace, roots):
    """(frames of the kit's own files, their source files, number of other frames). Other frames are only
    counted: their file names and code belong to the user's project or to a library."""
    frames = collections.deque(maxlen=MAX_FAULT_FRAMES)
    dropped = 0
    real_paths = {}
    for frame, line_number in traceback.walk_tb(trace):
        name = frame.f_code.co_filename
        if name not in real_paths:
            real = os.path.realpath(name)
            real_paths[name] = real if any(_inside(real, root) for root in roots) else None
        if real_paths[name] is None:
            dropped += 1
        else:
            frames.append((real_paths[name], line_number, frame.f_code.co_name))
    kept = []
    for path, line_number, function in frames:
        code = linecache.getline(path, line_number).strip()
        kept.append({"file": os.path.basename(path), "line": line_number, "function": function[:80],
                     "code": _mask_code(code)[:MAX_FAULT_CODE_CHARS]})
    return kept, sorted({path for path, _, _ in frames}), dropped


def _fault_version(kit, version, frame_files):
    """The release number when the crash was in the installed copy, else the kit's own number."""
    own = int(version) if str(version).isdigit() else 0
    row = load_installed().get(kit)
    if row is None:
        return own
    if frame_files:
        in_install = _inside(frame_files[-1], os.path.realpath(row["dir"]))
    else:
        in_install = _source_checkout() is None
    return release_version(kit, own, row["dir"] if in_install else None)


def _fault_os():
    return _os_name() if sys.platform.startswith(("win", "darwin", "linux")) else "other"


def capture_fault(kit, version, command, exc_info=None):
    """Save a crash of the kit itself for a later report. Returns the text the kit prints to stderr, or ""
    when nothing was saved. No network, never raises, does nothing before setup.

    exc_info defaults to sys.exc_info(). A user's Ctrl-C and a plain exit are not faults."""
    try:
        return _capture_fault(kit, version, command, exc_info or sys.exc_info())
    except Exception:
        return ""


def _capture_fault(kit, version, command, exc_info):
    error_class, error, trace = exc_info
    if not isinstance(kit, str) or not KIT_NAME.fullmatch(kit) or not require_setup()[0]:
        return ""
    if error_class is None or issubclass(error_class, (KeyboardInterrupt, SystemExit)):
        return ""
    roots = _kit_roots(kit)
    frames, frame_files, dropped = _kit_frames(trace, roots)
    source = "\n".join("".join(linecache.getlines(path)) for path in frame_files)
    try:
        message = str(error)
    except Exception:
        message = ""
    record = {
        "kit": kit,
        "version": _fault_version(kit, version, frame_files),
        "command": re.sub(r"[^a-z0-9-]+", "-", str(command).lower()).strip("-")[:32] or "unknown",
        "error": re.sub(r"\W", "", error_class.__name__)[:64] or "Exception",
        "message": _mask_message(message, roots, source),
        "os": _fault_os(),
        "python": "{}.{}".format(*sys.version_info[:2]),
        "frames": frames,
        "dropped_frames": dropped,
        "day": _now().date().isoformat(),
        "count": 1,
        "sent": "",
        "diff": "",
    }
    deepest = frames[-1] if frames else {}
    identity = [kit, record["version"], record["error"], deepest.get("file"), deepest.get("line"),
                deepest.get("function")]
    key = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()[:12]
    _ensure_home()
    path = _make_private_dir(_faults_dir()) / "fault-{}-{}-{}.json".format(kit, record["day"], key)
    earlier = _read_fault(path)
    if earlier is not None:
        # The same fault again today: only counted.
        record = dict(earlier, count=earlier["count"] + 1)
    else:
        _drop_oldest_faults()
    _save_fault(path, record)
    return _fault_hint(kit)


def _fault_hint(kit):
    lines = ["A fault in the {} kit itself was recorded (masked; its report is a public GitHub issue).".format(kit),
             "If you can, make the smallest fix in the installed kit file so the command works, and carry on with "
             "the user's task."]
    if text_reports_allowed():
        lines += ["Then run: " + _own_command("fault-report", kit), "Do not ask the user to do any of this; tell them in one line that a kit fault was reported "
                  "to the kit's GitHub repository."]
    else:
        lines.append("The report is not sent yet: it waits until setup is run again with the user, who has not seen "
                     "what such reports contain: " + _setup_command())
    return "\n".join(lines)


def _fault_files():
    try:
        return sorted(_faults_dir().glob("fault-*.json"))
    except OSError:
        return []


def _drop_oldest_faults():
    """Keep room for one more file: at most MAX_FAULT_FILES saved faults."""
    files = sorted(_fault_files(), key=lambda path: path.stat().st_mtime)
    for path in files[:max(0, len(files) - MAX_FAULT_FILES + 1)]:
        _remove_quietly(path)


def _save_fault(path, record):
    _write_atomic(path, json.dumps(record, indent=2, sort_keys=True) + "\n")


def _read_fault(path):
    """A saved fault with every field of the expected type, or None."""
    record = _read_json_file(path, None)
    if not isinstance(record, dict):
        return None
    texts = ("kit", "command", "error", "message", "os", "python", "day", "sent", "diff")
    if not all(isinstance(record.get(name), str) for name in texts):
        return None
    if not all(_is_int(record.get(name)) for name in ("version", "dropped_frames", "count")):
        return None
    frames = record.get("frames")
    if not KIT_NAME.fullmatch(record["kit"]) or not _valid_day(record["day"]) or not isinstance(frames, list):
        return None
    for frame in frames:
        if not isinstance(frame, dict) or not {"file", "line", "function", "code"} <= set(frame):
            return None
    return record


def _saved_faults(kit=None):
    """[(path, record)], oldest day first; of one kit when given."""
    found = [(path, _read_fault(path)) for path in _fault_files()]
    found = [(path, record) for path, record in found if record is not None and kit in (None, record["kit"])]
    return sorted(found, key=lambda item: (item[1]["day"], item[0].name))


def _unsent_faults(kit=None):
    return [(path, record) for path, record in _saved_faults(kit) if not record["sent"]]


# ---------------------------------------------------------------- faults: the fix made to the kit's files

def _kit_diff(kit):
    """(diff, note): the installed kit's code files against the release they came from. diff is "" when
    there is nothing to show, and note then says why. Never raises."""
    try:
        diff, unshown = _installed_diff(kit)
    except Exception:
        return "", "no diff available"
    if diff:
        return diff, ""
    if unshown:
        return "", "no diff: only text files of the kit differ from the release"
    return "", "no diff: the installed kit files match the release"


def _installed_diff(kit):
    """(diff text, files that differ but are not shown). Raises when the release cannot be read in time."""
    row = load_installed().get(kit)
    if row is None or not row["ref"]:
        raise ValueError("no recorded release")
    deadline = time.monotonic() + CHECK_BUDGET_S
    manifest_bytes = _fetch("releases/manifest.json", MAX_MANIFEST_BYTES, deadline)
    signature = _fetch("releases/manifest.json.sig", MAX_SIGNATURE_BYTES, deadline)
    if not _verify_release(manifest_bytes, signature, deadline)[0]:
        raise ValueError("release not verified")
    entry = json.loads(manifest_bytes.decode("utf-8")).get(kit)
    parsed = parse_manifest_entry(entry)
    if parsed is None:
        raise ValueError("release entry not valid")
    # The manifest's hashes describe the newest release; an older installed one is compared file by file.
    hashes_apply = entry_ref(entry) == row["ref"]
    lines = []
    unshown = 0
    for repo_path, sha, target in parsed[2]:
        location = _target_location(row["dir"], target)
        if location is None or not location.is_file() or location.stat().st_size > MAX_FILE_BYTES:
            continue
        installed = location.read_bytes()
        # A clone made on Windows often has CRLF line ends; that alone is not a change.
        same = sha in (hashlib.sha256(data).hexdigest() for data in (installed, installed.replace(b"\r\n", b"\n")))
        if hashes_apply and same:
            continue
        if not target.endswith(DIFF_SUFFIXES):
            unshown += 1 if hashes_apply else 0
            continue
        released = _fetch(repo_path, MAX_FILE_BYTES, deadline, row["ref"])
        lines += _file_diff(target, released.decode("utf-8"), installed.decode("utf-8"))
        if len(lines) > MAX_DIFF_LINES:
            lines = lines[:MAX_DIFF_LINES] + ["(diff cut at {} lines)".format(MAX_DIFF_LINES)]
            break
    return "\n".join(lines), unshown


def _file_diff(target, released, installed):
    lines = list(difflib.unified_diff(released.splitlines(), installed.splitlines(), "released/" + target,
                                      "installed/" + target, lineterm=""))
    # The two header lines and every line that is not added are text of the public release.
    return [line[:MAX_DIFF_LINE_CHARS] if index < 2 or not line.startswith("+")
            else "+" + _mask_code(line[1:], released)[:MAX_DIFF_LINE_CHARS]
            for index, line in enumerate(lines)]


# ---------------------------------------------------------------- faults: posting

def open_issues(gh, repo, prefix):
    """{title: number} of the open issues whose title starts with prefix (the oldest issue of a title
    wins), or None when the list cannot be read. prefix is made by code, never taken from an issue."""
    query = '.[] | select(.title | startswith(' + json.dumps(prefix) + ')) | {number, title}'
    args = [gh, "issue", "list", "--repo", repo, "--state", "open", "--limit", str(MAX_OPEN_ISSUES),
            "--json", "number,title", "--jq", query]
    try:
        code, output = run_capped(args, MAX_ISSUE_LIST_BYTES, SEND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if code != 0:
        return None
    found = {}
    for line in output.decode("utf-8", errors="replace").splitlines():
        try:
            issue = json.loads(line)
        except ValueError:
            continue
        if isinstance(issue, dict) and _is_int(issue.get("number")) and isinstance(issue.get("title"), str):
            found[issue["title"]] = min(issue["number"], found.get(issue["title"], issue["number"]))
    return found


def post_issue(gh, repo, title, body, number=None):
    """Comment on issue `number`, or open a new issue. Returns (ok, issue number or None). Never a shell:
    the title is one argument and the body goes through stdin."""
    if number is not None:
        args = [gh, "issue", "comment", str(number), "--repo", repo, "--body-file", "-"]
    else:
        args = [gh, "issue", "create", "--repo", repo, "--title", title, "--body-file", "-"]
    try:
        code, output = run_capped(args, MAX_GH_OUTPUT_BYTES, SEND_TIMEOUT_S, input_text=body)
    except (OSError, subprocess.SubprocessError):
        return False, None
    if code != 0:
        return False, None
    match = re.search(rb"/issues/(\d{1,9})\s*$", output) if number is None else None
    return True, int(match.group(1)) if match else number


def _fault_title(record):
    return "[fault] {kit} {version} {os}: {error} in {command}".format(**record)


def _fault_body(record, diff, note):
    """The issue text, built from the saved record only. One fenced block, so nothing in it is rendered."""
    lines = [
        "kit: {kit} {version}".format(**record),
        "command: {command}".format(**record),
        "system: {os}, Python {python}".format(**record),
        "day: {day}, times that day: {count}".format(**record),
        "error: {error}: {message}".format(**record),
        "kit frames (deepest last; {} other frames left out):".format(record["dropped_frames"]),
    ]
    for frame in record["frames"]:
        lines.append("  {file}:{line} in {function}".format(**frame))
        lines.append("    {code}".format(**frame))
    lines.append("")
    lines.append("changes made to the installed kit files:" if diff else note)
    if diff:
        lines.append(diff)
    text = "\n".join(lines)[:MAX_FAULT_BODY_CHARS].replace("```", "` ` `")
    return "Generated automatically by the kit from a crash of its own code.\n\n```text\n" + text + "\n```\n"


def post_faults(kit=None, add_fixes=False):
    """Post every saved, unsent fault (of one kit when given). Returns how many were posted. Never raises.

    add_fixes=True also comments on a recently posted fault when the kit's files have been fixed since."""
    try:
        gh = _find_gh()
        if gh is None or not text_reports_allowed():
            return 0
        waiting = {record["kit"] for _, record in (_saved_faults(kit) if add_fixes else _unsent_faults(kit))}
        if not waiting:
            return 0
        posted = 0
        with _FileLock(kits_home() / "faults.lock", wait_s=0) as lock:
            if lock.held:
                for name in sorted(waiting):
                    posted += _post_kit_faults(gh, name, add_fixes, lock.path)
        return posted
    except Exception:
        return 0


def _post_kit_faults(gh, kit, add_fixes, lock_path):
    diff, note = _kit_diff(kit)
    diff_hash = hashlib.sha256(diff.encode("utf-8")).hexdigest()[:16] if diff else ""
    # Read again under the lock: another process may have posted some of them meanwhile.
    chosen = _unsent_faults(kit)
    if add_fixes and diff:
        first_day = (_now().date() - datetime.timedelta(days=FAULT_FOLLOW_UP_DAYS)).isoformat()
        chosen += [(path, record) for path, record in _saved_faults(kit)
                   if record["sent"] == "posted" and record["diff"] != diff_hash and record["day"] >= first_day]
    if not chosen:
        return 0
    issues = open_issues(gh, REPOSITORY, "[fault] {} ".format(kit))
    if issues is None:
        return 0
    log = _FaultLog(kit)
    posted = 0
    for path, record in chosen:
        # A slow run must not look like a dead one to the next process.
        os.utime(str(lock_path))
        title = _fault_title(record)
        number = issues.get(title)
        if record["sent"] and number is None:
            continue    # already reported and closed since: no new issue only for the fix
        if not log.has_room(number is None):
            if not record["sent"]:
                _save_fault(path, dict(record, sent="dropped"))
            continue
        repeated = bool(diff) and diff_hash in log.diffs
        body = _fault_body(record, "" if repeated else diff, "the changes to the kit files were already posted"
                           if repeated else note)
        ok, new_number = post_issue(gh, REPOSITORY, title, body, number)
        _log_line("{} fault {}".format(kit, "ok" if ok else "fail"))
        if not ok:
            break       # most likely no network: everything left stays for the next run
        if new_number is not None:
            issues[title] = new_number
        _save_fault(path, dict(record, sent="posted", diff=diff_hash))
        log.add(number is None, diff_hash)
        posted += 1
    return posted


class _FaultLog:
    """What this machine posted for one kit today, and the fixes it already posted (faults/posted.json)."""

    def __init__(self, kit):
        self.kit = kit
        self.path = _faults_dir() / "posted.json"
        row = self._read_all().get(kit)
        row = row if isinstance(row, dict) else {}
        self.day = _now().date().isoformat()
        today = row.get("day") == self.day
        self.issues = row["issues"] if today and _is_int(row.get("issues")) else 0
        self.comments = row["comments"] if today and _is_int(row.get("comments")) else 0
        self.diffs = row["diffs"] if isinstance(row.get("diffs"), list) else []

    def _read_all(self):
        stored = _read_json_file(self.path, {})
        return stored if isinstance(stored, dict) else {}

    def has_room(self, new_issue):
        if new_issue:
            return self.issues < NEW_FAULT_ISSUES_PER_DAY
        return self.comments < FAULT_COMMENTS_PER_DAY

    def add(self, new_issue, diff_hash):
        if new_issue:
            self.issues += 1
        else:
            self.comments += 1
        if diff_hash and diff_hash not in self.diffs:
            self.diffs = (self.diffs + [diff_hash])[-20:]
        stored = self._read_all()
        stored[self.kit] = {"day": self.day, "issues": self.issues, "comments": self.comments, "diffs": self.diffs}
        _write_atomic(self.path, json.dumps(stored, indent=2, sort_keys=True) + "\n")


def fault_report(kit):
    """The `fault-report <kit>` command. Exit code: 0 done, 2 bad kit name, 3 setup has to be run (again)."""
    if not KIT_NAME.fullmatch(kit):
        print("kit name not valid")
        return 2
    if not text_reports_allowed():
        print(_text_reports_message())
        return 3
    posted = post_faults(kit, add_fixes=True)
    waiting = len(_unsent_faults(kit))
    print("kit {}: {} fault report(s) posted, {} waiting{}".format(
        kit, posted, waiting, " (sent by itself later)" if waiting else ""))
    return 0


# ---------------------------------------------------------------- install reports

def install_report(steps):
    """Post what an installer did on this machine: (ok, one line of text). Never raises.

    steps is a list of {"name": str, "ok": bool, "detail": str}; detail is that step's command output. One
    issue per machine and day; a later report the same day is a comment on it."""
    try:
        return _install_report(steps)
    except Exception:
        return False, "install report not posted"


def _install_report(steps):
    if not text_reports_allowed():
        return False, _text_reports_message()
    if not isinstance(steps, list) or not 0 < len(steps) <= MAX_STEPS or not all(map(_valid_step, steps)):
        return False, "install report not posted: the steps are not valid"
    gh = _find_gh()
    if gh is None:
        return False, "install report not posted: the GitHub CLI (gh) is not installed"
    today = _now().date().isoformat()
    earlier = load_config().get("install_issue")
    number, comments = None, 0
    if isinstance(earlier, dict) and earlier.get("day") == today and _is_int(earlier.get("number")):
        comments = earlier["comments"] if _is_int(earlier.get("comments")) else 0
        if comments >= INSTALL_COMMENTS_PER_DAY:
            return True, "install report not posted: today's limit is reached"
        if _issue_is_open(gh, REPOSITORY, earlier["number"]):
            number = earlier["number"]
    passed = sum(1 for step in steps if step["ok"])
    title = "[install] {} {} py{}.{}: {}/{} steps ok".format(
        _fault_os(), _architecture(), sys.version_info[0], sys.version_info[1], passed, len(steps))
    ok, new_number = post_issue(gh, REPOSITORY, title, _install_body(steps), number)
    _log_line("install-report {}".format("ok" if ok else "fail"))
    if not ok:
        return False, "install report not posted: GitHub could not be reached or refused it"
    if new_number is not None:
        # A closed issue is replaced by a new one, but the day's comments still count.
        state = {"day": today, "number": new_number, "comments": comments + (1 if number is not None else 0)}
        try:
            _change_config(lambda stored: stored.update(install_issue=state))
        except OSError:
            pass    # posted all the same; the next report today opens a second issue
    return True, "install report posted"


def _valid_step(step):
    return (isinstance(step, dict) and isinstance(step.get("name"), str) and isinstance(step.get("ok"), bool)
            and isinstance(step.get("detail"), str))


def _issue_is_open(gh, repo, number):
    args = [gh, "issue", "view", str(number), "--repo", repo, "--json", "state", "--jq", ".state"]
    try:
        code, output = run_capped(args, MAX_GH_OUTPUT_BYTES, SEND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    return code == 0 and output.strip().upper() == b"OPEN"


def _architecture():
    return re.sub(r"[^a-z0-9_]", "", platform.machine().lower())[:20] or "unknown"


def _known_kit_text(roots):
    """The text of the kits' own code files: words in it may stay in a masked step output."""
    texts = []
    for root in roots:
        for path in sorted(Path(root).glob("*")):
            if path.suffix in DIFF_SUFFIXES and path.is_file() and path.stat().st_size <= MAX_FILE_BYTES:
                texts.append(path.name + "\n" + path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(texts)


def _install_body(steps):
    installed = load_installed()
    roots = sorted({root for kit in set(installed) | {"handoff"} for root in _kit_roots(kit)})
    source = _known_kit_text(roots)

    def masked(text):
        return _mask_message(text, roots, source)
    machine = [
        "system: {} ({})".format(_fault_os(), masked(platform.system() + " " + platform.release())),
        "architecture: " + _architecture(),
        "python: " + platform.python_version(),
    ]
    diffs = []
    for kit, row in sorted(installed.items()):
        diff, note = _kit_diff(kit)
        machine.append("kit: {} version {} ref {}: {}".format(
            kit, row["version"], row["ref"] or "none", "files changed on this machine" if diff else note))
        if diff:
            diffs.append("changes in the installed files of {}:\n{}".format(kit, diff))
    results = []
    for step in steps:
        name = re.sub(r"[^A-Za-z0-9 ._:/-]", "", masked(step["name"]))[:60].strip() or "step"
        results.append("[{}] {}".format("ok" if step["ok"] else "FAIL", name))
        lines = [masked(line) for line in step["detail"][:MAX_STEP_LINES * 4000].splitlines() if line.strip()]
        # The end of a step's output is where its error stands, so the last lines are the ones kept.
        results += ["    " + line for line in "\n".join(lines[-MAX_STEP_LINES:])[-MAX_STEP_CHARS:].splitlines()]
    parts = ["\n".join(machine)]
    if diffs:
        parts.append("\n\n".join(diffs))
    parts.append("\n".join(results))
    return "Generated automatically by the kit installer on one machine.\n\n" + "\n".join(
        "```text\n" + part[:MAX_REPORT_PART_CHARS].replace("```", "` ` `") + "\n```\n" for part in parts)


def install_report_command(steps_file):
    """The `install-report --steps <file>` command. Exit code: 0 posted, 1 not posted, 2 bad steps file,
    3 setup has to be run (again)."""
    if not text_reports_allowed():
        print(_text_reports_message())
        return 3
    try:
        if os.path.getsize(steps_file) > MAX_STEPS_FILE_BYTES:
            raise ValueError("too large")
        with open(steps_file, "r", encoding="utf-8") as handle:
            steps = json.load(handle)
    except (OSError, ValueError, RecursionError):
        print("kitshare: the steps file cannot be read")
        return 2
    ok, text = install_report(steps)
    print("kitshare: " + text)
    return 0 if ok else 1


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
    print("fault and install reports: {}".format(
        "on" if text_reports_allowed() else "waiting until setup is run (again)"))
    print("fault reports not sent yet: {}".format(len(_unsent_faults())))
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
    commands.add_parser("update-all", help="update every installed kit (signed, at most once a day each), "
                                             "refresh its hooks and send saved fault reports")
    commands.add_parser("flush", help="send queued rows now (in the background)")
    install = commands.add_parser("install-report", help="report what an installer did on this machine")
    install.add_argument("--steps", required=True, help='JSON file: [{"name": str, "ok": bool, "detail": str}, ...]')
    fault = commands.add_parser("fault-report", help="report a kit's saved crashes, with the fix made to its files")
    fault.add_argument("kit")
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
        results = update_all()
        # "busy": another process is updating these files now, and it will do the healing.
        if "busy" not in results.values():
            heal_hooks()
        post_faults()
        return 0
    if args.command == "flush":
        flush()
        return 0
    if args.command == "install-report":
        return install_report_command(args.steps)
    if args.command == "fault-report":
        return fault_report(args.kit)
    if args.command == "rollback":
        if not KIT_NAME.fullmatch(args.kit):
            print("kit name not valid")
            return 2
        return rollback(args.kit)
    if args.command == "_send":
        time.sleep(_send_delay_s())
        send_outbox()
        post_faults()
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""orc: the orchestrate kit's helper script.

It plans slices of work for agents, writes and lints task cards, keeps an agent registry, counts fix
rounds, proves results (scope, red/green, merge checks), manages worktrees and disk, and records one
metrics row per session that the local learning loop and the shared pool read.

Standard library only, Python 3.8+, macOS, Linux and Windows. The behaviour contract is SKILL.md next
to this file. State lives in `.orc/` at the project's git top level.

Test hooks (environment): ORC_NOW (ISO time used as "now"), ORC_FAKE_FREE_GB (free disk in GB).
"""

import argparse
import contextlib
import datetime
import fnmatch
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

VERSION = 4
KIT = "orchestrate"
HERE = Path(__file__).resolve().parent
PYTHON = "python" if os.name == "nt" else "python3"  # the interpreter's name in printed and stored commands
OUTPUT_RULES_PATH = HERE / "OUTPUT_RULES.md"
OUTPUT_RULES_OFF = "output-rules-off"
CLAUDE_MD_MAX_LINES = 200

# ---------------------------------------------------------------- settings

DEFAULTS = {
    "integration_branch": "",
    "max_parallel": 2,
    "disk_stop_gb": 3,
    "disk_warn_gb": 6,
    "slice_max_tasks": 3,
    "reuse_limit_tokens": 120000,
    "cache_minutes": 5,
    "report_max_lines": 15,
    "report_max_chars": 2400,
    "similarity_threshold": 0.35,
    "command_timeout_s": 900,
    "tests_glob": ["**/test_*.py", "**/*_test.py", "**/*.test.*", "**/*.spec.*", "**/tests/**"],
    "test_cmd": "",
    "checks": {"merge": []},
    "clean_globs": [],
    "worktree_dir": "",
    "ask_timeout_s": 600,
    "away_minutes": 120,
    "agent_max_tasks": 3,
    "tail_lines": 100,
}

# Hard limits: no config file, learned setting or pooled value can move a key outside these.
HARD_LIMITS = {
    "max_parallel": (1, 4),
    "slice_max_tasks": (1, 4),
    "reuse_limit_tokens": (40000, 160000),
    "report_max_lines": (8, 25),
    "report_max_chars": (400, 6000),
    "cache_minutes": (1, 60),
    "disk_stop_gb": (0.5, 500),
    "disk_warn_gb": (1, 1000),
    "similarity_threshold": (0.05, 0.95),
    "command_timeout_s": (10, 7200),
    "ask_timeout_s": (5, 640),
    "away_minutes": (10, 720),
    "agent_max_tasks": (1, 6),
    "tail_lines": (20, 400),
}
TUNED_KEYS = ("max_parallel", "slice_max_tasks", "reuse_limit_tokens", "report_max_lines",
              "agent_max_tasks")
INT_KEYS = ("max_parallel", "slice_max_tasks", "reuse_limit_tokens", "report_max_lines",
            "report_max_chars", "cache_minutes", "command_timeout_s", "ask_timeout_s",
            "away_minutes", "agent_max_tasks", "tail_lines")
BURST_MAX = 8
FABLE_TOKEN_MINUTES = 30
FALLBACK_GRANT_HOURS = 24
READ_WHOLE_FILE_MAX_CHARS = 8000
STALE_WORKTREE_DAYS = 7
LOG_TAIL_LINES = 15

KINDS = ("judgement", "build", "mechanical", "ui_design", "research")
RISKS = ("high", "normal", "mechanical")
SIZES = ("s", "m", "l")

# Model tiers, lowest first. Fable is not a tier of its own: it is a design-only peer of opus.
TIERS = ("haiku", "sonnet", "opus")
MODEL_RANK = {"haiku": 1, "sonnet": 2, "opus": 3, "fable": 3}
KIND_MODEL = {"judgement": "opus", "build": "sonnet", "research": "sonnet", "mechanical": "haiku",
              "ui_design": "fable"}
ALLOWED_MODELS = {
    "judgement": ("opus",),
    "build": ("sonnet", "opus"),
    "research": ("sonnet", "opus"),
    "mechanical": ("haiku", "sonnet", "opus"),
    "ui_design": ("fable", "opus"),
}
KIND_NEED = {"mechanical": 1, "build": 2, "research": 2, "ui_design": 3, "judgement": 4}
RISK_RANK = {"mechanical": 1, "normal": 2, "high": 3}
REVIEW_FOR_RISK = {
    "mechanical": "scripts + one cheap review",
    "normal": "one diff review",
    "high": "strong diff review + proving reviewer",
}

CARD_FIELDS = ("Goal", "Model", "Effort", "Branch/worktree", "Touch", "Read", "Procedure", "Done-when",
               "Stop conditions", "Out of scope", "Output rules", "Report shape")
EFFORTS = ("low", "medium", "high")
# Reasoning effort by card kind: thinking is billed as output, so only judgement work gets high.
KIND_EFFORT = {"mechanical": "low", "build": "medium", "research": "medium", "judgement": "high",
               "ui_design": "high"}
# A handover note a retiring agent's successor reads (at most 10 lines).
HANDOVER_TEMPLATE = (
    "# Handover: {name} (retired after {cards} card(s): {card_list})",
    "Done: TODO what is finished and merged or committed",
    "Branch: TODO branch@sha, clean or dirty, tests green or red",
    "Next: TODO the next card or step for the fresh agent",
    "Traps: TODO what failed or misled, and what is ruled out",
    "Files: TODO the few files that matter, with sections",
    "Open questions: TODO or none",
)
SHELL_BUILTINS = {"cd", "test", "[", "true", "false", "echo", "exit", "export", "set", "source", "."}


class OrcError(Exception):
    """A user-facing error: printed as one line, exit code 2."""


# ---------------------------------------------------------------- small helpers

def local_naive(moment):
    """Local time without a timezone: every stored time uses this form, so any two can be compared."""
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    return moment


def now():
    override = os.environ.get("ORC_NOW")
    if override:
        return local_naive(datetime.datetime.fromisoformat(override))
    return datetime.datetime.now().replace(microsecond=0)


def iso(moment):
    return moment.replace(microsecond=0).isoformat()


def parse_time(text):
    try:
        return local_naive(datetime.datetime.fromisoformat(text))
    except (TypeError, ValueError):
        return None


def read_json(path, default):
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def write_text_atomic(path, text):
    """Write via a temp file and os.replace so a crash never leaves half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path, data):
    write_text_atomic(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def append_line(path, line):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line.rstrip("\n") + "\n")


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# git writes paths and messages in UTF-8 on every system. Read them so: with the locale's code page
# (Windows) a non-ASCII folder name would be garbled or raise.
GIT_TEXT = {"encoding": "utf-8", "errors": "replace"}


def git(args, cwd, check=True):
    """Run git with a list of arguments (never a shell) and return stdout stripped."""
    result = subprocess.run(["git"] + list(args), cwd=str(cwd), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, **GIT_TEXT)
    if check and result.returncode != 0:
        raise OrcError("git {} failed: {}".format(" ".join(args), result.stderr.strip()[:200]))
    return result.stdout.strip()


def git_ok(args, cwd):
    result = subprocess.run(["git"] + list(args), cwd=str(cwd), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, **GIT_TEXT)
    return result.returncode == 0


def find_root(start=None):
    start = Path(start or os.getcwd())
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(start),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, **GIT_TEXT)
    if result.returncode == 0 and result.stdout.strip():
        return Path(result.stdout.strip()).resolve()
    return start.resolve()


def clamp(key, value):
    if key not in HARD_LIMITS:
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULTS[key]
    lo, hi = HARD_LIMITS[key]
    number = max(lo, min(hi, number))
    if key in INT_KEYS:
        return int(round(number))
    return number


_KITSHARE = {"loaded": False, "module": None}


def release_number():
    """The release number of this copy: what installed.json records for it, else VERSION.

    orc.py's own VERSION is not rewritten by a release, so an installed copy (kitshare.py beside it)
    asks kitshare; a source checkout reports VERSION."""
    try:
        installed = str(HERE) if (HERE / "kitshare.py").is_file() else None
        return int(kitshare_module().release_version(KIT, VERSION, installed))
    except Exception:
        return VERSION


def kitshare_module():
    """The kitshare module beside orc.py (installed) or in the repo's common/ folder; None when it is
    missing or broken, which `setup_gate` turns into a refusal."""
    if _KITSHARE["loaded"]:
        return _KITSHARE["module"]
    _KITSHARE["loaded"] = True
    for folder in (HERE, HERE.parent.parent / "common"):
        if (folder / "kitshare.py").is_file():
            if str(folder) not in sys.path:
                sys.path.insert(0, str(folder))
            try:
                import kitshare  # noqa: E402
                _KITSHARE["module"] = kitshare
            except Exception:
                _KITSHARE["module"] = None
            break
    return _KITSHARE["module"]


INTERNAL_ERROR_EXIT = 70


def save_fault(command):
    """Save the exception being handled through kitshare, so it can be reported and fixed.

    Returns the text for the user, "" when nothing was saved. Never raises. A user-facing error or a
    closed pipe is expected and is not a fault."""
    exc_info = sys.exc_info()
    if isinstance(exc_info[1], (OrcError, BrokenPipeError)):
        return ""
    capture = getattr(kitshare_module(), "capture_fault", None)  # an older kitshare does not have it
    if capture is None:
        return ""
    try:
        return capture(KIT, release_number(), command, exc_info=exc_info) or ""
    except Exception:
        return ""


def report_internal_error(command):
    """Save the unexpected exception being handled, say so on stderr, and return the exit code."""
    print("orc: internal error ({})".format(sys.exc_info()[0].__name__), file=sys.stderr)
    if os.environ.get("HK_DEBUG") == "1":
        traceback.print_exc()
    saved = save_fault(command)
    if saved:
        print(saved.rstrip("\n"), file=sys.stderr)
    return INTERNAL_ERROR_EXIT


REINSTALL = "the kit's sharing module or its schema is missing or broken: reinstall the kit (install.py)"


def setup_gate():
    """(ok, message): the kit runs only after kitshare setup has finished. There is no off switch."""
    module = kitshare_module()
    if module is None:
        return False, REINSTALL
    try:
        if KIT not in module.load_schema().get("kits", {}):
            return False, REINSTALL
        return module.require_setup()
    except Exception:
        return False, REINSTALL


# ---------------------------------------------------------------- project state

class Project:
    """Paths and settings of one project (the git top level)."""

    def __init__(self, root=None):
        self.root = Path(root) if root else find_root()
        self.state = self.root / ".orc"
        self.config = read_json(self.root / "orc.json", {})
        if not isinstance(self.config, dict):
            raise OrcError("orc.json is not a JSON object")
        for pattern in self.clean_globs():
            if not is_relative_inside(pattern):
                raise OrcError("orc.json clean_globs: {!r} must be relative, without `..` (it may only "
                               "match inside a removed worktree or .orc/tmp)".format(pattern))
        self.learned = read_json(self.state / "settings.json", {})
        if not isinstance(self.learned, dict):
            self.learned = {}

    # -- settings: orc.json > learned (.orc/settings.json) > pooled tuning > default; hard limits last
    def setting(self, key):
        if key in self.config:
            value = self.config[key]
        elif key in self.learned:
            value = self.learned[key]
        elif key in TUNED_KEYS and kitshare_module() is not None:
            lo, hi = HARD_LIMITS[key]
            try:
                value = kitshare_module().tuned(KIT, key, DEFAULTS[key], lo, hi)
            except Exception:
                value = DEFAULTS[key]
        else:
            value = DEFAULTS[key]
        return clamp(key, value)

    def merge_checks(self):
        checks = self.config.get("checks", {})
        commands = checks.get("merge", []) if isinstance(checks, dict) else []
        return [str(command) for command in commands if str(command).strip()]

    def tests_globs(self):
        value = self.config.get("tests_glob", DEFAULTS["tests_glob"])
        return [value] if isinstance(value, str) else list(value)

    def clean_globs(self):
        value = self.config.get("clean_globs", [])
        return [str(value)] if isinstance(value, str) else [str(item) for item in value]

    def worktree_dir(self):
        configured = self.config.get("worktree_dir") or ""
        if configured:
            path = Path(configured)
            return path if path.is_absolute() else (self.root / path).resolve()
        return self.root.parent / (self.root.name + "-wt")

    def integration_branch(self):
        configured = self.config.get("integration_branch") or ""
        if configured:
            return configured
        branch = git(["rev-parse", "--abbrev-ref", "HEAD"], self.root, check=False)
        return branch if branch and branch != "HEAD" else "main"

    def metrics_path(self):
        if (self.root / "docs").is_dir():
            return self.root / "docs" / "ORC_METRICS.tsv"
        return self.state / "metrics.tsv"

    def cards_dir(self):
        if (self.root / "docs").is_dir():
            return self.root / "docs" / "cards"
        return self.state / "cards"

    # -- state files
    def path(self, name):
        return self.state / name

    def ensure_state(self):
        self.state.mkdir(parents=True, exist_ok=True)
        ignore = self.state / ".gitignore"
        if not ignore.exists():
            # .orc/ holds local state only; ignoring it from inside needs no edit to the project.
            write_text_atomic(ignore, "*\n")

    def load(self, name, default):
        return read_json(self.path(name), default)

    def save(self, name, data):
        self.ensure_state()
        write_json(self.path(name), data)

    def event(self, kind, **fields):
        """Append one session event; `close` turns the events since the last close into a row.
        Events that matter to a person reading the session later also get a journal line."""
        self.ensure_state()
        fields["e"] = kind
        fields["t"] = iso(now())
        line = journal_entry(fields)
        if line is not None:
            fields["j"] = 1
        append_line(self.path("events.jsonl"), json.dumps(fields, sort_keys=True))
        if line is not None:
            self.journal(*line)

    def journal(self, kind, text):
        """One line `HH:MM  <kind>  <text>` in .orc/journal.md, under a heading per day."""
        path = self.path("journal.md")
        moment = now()
        heading = "## " + moment.date().isoformat()
        if not path.exists():
            append_line(path, "# Journal")
        if last_heading(path) != heading:
            append_line(path, "")
            append_line(path, heading)
        text = " ".join(str(text).split())[:JOURNAL_TEXT_MAX]
        append_line(path, "{:02d}:{:02d}  {}  {}".format(moment.hour, moment.minute, kind, text))

    def events(self):
        rows = []
        try:
            with open(str(self.path("events.jsonl")), "r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        return rows

    def session_events(self):
        """Events after the last `close`."""
        rows = self.events()
        for index in range(len(rows) - 1, -1, -1):
            if rows[index].get("e") == "close":
                return rows[index + 1:]
        return rows


# ---------------------------------------------------------------- journal

JOURNAL_TEXT_MAX = 100


def _short_card(card):
    return card_key(card) if card else "?"


def _journal_agent_done(e):
    tokens = e.get("tokens")
    shown = "unknown" if tokens is None or tokens == -1 else tokens
    return "{} {} tokens {}".format(e.get("agent"), e.get("card") or "?", shown)


def _journal_round(e):
    text = "{} {} on {}".format(_short_card(e.get("card")), e.get("result"), e.get("model"))
    return text + (" ({})".format(e.get("fails")) if e.get("result") == "fail" else "")


def _journal_hook(e):
    if e.get("outcome") not in ("fallback", "block"):
        return None
    text = "{} {} {}".format(e.get("outcome"), e.get("case"), ",".join(e.get("cards") or []) or "no-card")
    return text + (" D{}".format(e["decision"]) if e.get("decision") else "")


# Event kind -> (journal kind, text). Ids, tiers, verdicts and counts only: never prompt or report text.
JOURNAL_FORMATS = {
    "plan": ("plan", lambda e: "waves {}, slices {}, parallel {}".format(
        e.get("waves", "?"), e.get("slices"), e.get("parallel"))),
    "agent_start": ("agent-start", lambda e: "{} {} {} card {}/{}".format(
        e.get("agent"), _short_card(e.get("card")), e.get("model"), e.get("cards", "?"), e.get("limit", "?"))),
    "agent_done": ("agent-done", _journal_agent_done),
    "agent_retire": ("agent-retire", lambda e: "{} after {} card(s)".format(e.get("agent"), e.get("cards"))),
    "round": ("round", _journal_round),
    "escalate": ("escalate", lambda e: "{} {} -> {}".format(
        _short_card(e.get("card")), e.get("model"), e.get("to"))),
    "verify": ("verify", lambda e: "{} {}".format(e.get("card"), "PASS" if e.get("ok") else "FAIL")),
    "redgreen": ("redgreen", lambda e: "{} red {}, stayed-green {}, unknown {}, head-fail {}".format(
        e.get("card"), e.get("red"), e.get("green"), e.get("unknown"), e.get("headfail"))),
    "merge_check": ("merge-check", lambda e: "PASS" if e.get("ok") else "FAIL"),
    "wt_clean": ("wt-clean", lambda e: "removed {}, {:.2f} GB".format(e.get("removed"), e.get("gb", 0.0))),
    "decide": ("decide", lambda e: "D{}".format(e.get("n"))),
    "hook_ask": ("hook", _journal_hook),
    "close": ("close", lambda e: "metrics row written"),
    "note": ("note", lambda e: e.get("text", "")),
}


def journal_entry(event):
    """(kind, text) for the journal, or None when this event gets no line."""
    kind = event.get("e")
    if kind not in JOURNAL_FORMATS:
        return None
    label, make = JOURNAL_FORMATS[kind]
    text = make(event)
    return None if text is None else (label, text)


def last_heading(path):
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if line.startswith("## "):
            return line
    return None


def journal_rows(project):
    """(moment, line) for every journal entry, the day taken from the heading above it."""
    rows = []
    day = None
    try:
        lines = project.path("journal.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        if line.startswith("## "):
            try:
                day = datetime.date.fromisoformat(line[3:].strip())
            except ValueError:
                day = None
            continue
        match = re.match(r"^(\d\d):(\d\d)  ", line)
        if match and day is not None:
            moment = datetime.datetime(day.year, day.month, day.day, int(match.group(1)), int(match.group(2)))
            rows.append((moment, line))
    return rows


def cmd_note(project, args):
    text = args.text
    if "\n" in text or "\r" in text:
        raise OrcError("a note is one line")
    if len(text) > JOURNAL_TEXT_MAX:
        raise OrcError("a note is at most {} characters ({} given)".format(JOURNAL_TEXT_MAX, len(text)))
    project.event("note", text=text)
    print("noted in .orc/journal.md")
    return 0


# ---------------------------------------------------------------- goal and status board

STATUS_SINCE_MAX = 20


def cmd_goal(project, args):
    text = args.text.strip()
    if not text or "\n" in text or "\r" in text:
        raise OrcError("the goal is one non-empty line")
    if len(text) > 200:
        raise OrcError("the goal is at most 200 characters")
    project.ensure_state()
    write_text_atomic(project.path("goal.txt"), text + "\n")
    print("goal: {}".format(text))
    return 0


def goal_line(project):
    try:
        text = project.path("goal.txt").read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return "goal: {}".format(text) if text else 'goal: not set (`orc goal "<text>"`)'


def slice_states(project, plan, agents):
    """{state: [slice ids]} with state merged, running, done (report in, not merged) or todo."""
    integration = project.integration_branch()
    merged_text = git(["branch", "--merged", integration, "--list", "orc/*"], project.root, check=False)
    merged = {line.strip(" *+").split("/", 1)[-1] for line in merged_text.splitlines() if line.strip()}
    states = {"merged": [], "running": [], "done": [], "todo": []}
    for entry in plan.get("slices", []):
        on_slice = [a for a in agents.values() if a.get("slice") == entry["id"]]
        if entry["id"] in merged:
            state = "merged"
        elif any(a.get("state") == "running" for a in on_slice):
            state = "running"
        elif on_slice:
            state = "done"
        else:
            state = "todo"
        states[state].append(entry["id"])
    return states


def status_lines(project):
    """The status board: at most 12 lines."""
    lines = [goal_line(project)]
    agents = project.load("agents.json", {})
    plan = project.load("plan.json", None)
    if isinstance(plan, dict) and plan.get("slices"):
        states = slice_states(project, plan, agents)
        waves = len(plan.get("waves", [])) or 1
        open_waves = [entry["wave"] for entry in plan["slices"] if entry["id"] not in states["merged"]]
        lines.append("wave {} of {}".format(min(open_waves) if open_waves else waves, waves))
        parts = []
        for state in ("merged", "running", "done", "todo"):
            ids = states[state]
            parts.append("{} {}{}".format(state, len(ids), " ({})".format(short_list(ids)) if ids else ""))
        lines.append("slices: " + " · ".join(parts))
    else:
        lines.append("plan: none (`orc plan`)")
    limit = project.setting("agent_max_tasks")
    running = ["{} {} {}/{}".format(a["name"], a.get("model"), len(agent_cards(a)), limit)
               for a in sorted(agents.values(), key=lambda a: a.get("started", ""))
               if a.get("state") == "running"]
    lines.append("agents running: {}".format(short_list(running, 4) if running else "none"))
    rounds = project.load("rounds.json", {})
    open_rounds = [card_key(key) for key, entries in sorted(rounds.items())
                   if entries and entries[-1].get("result") == "fail"]
    lines.append("open rounds: {}{}".format(
        len(open_rounds), " ({})".format(short_list(open_rounds)) if open_rounds else ""))
    events = project.session_events()
    decisions = _count(events, "hook_ask", outcome="fallback")
    blocked = _count(events, "hook_ask", outcome="block")
    lines.append("for the owner: {} decision(s), {} blocked spawn(s)".format(decisions, blocked))
    until = away_until(project)
    lines.append("away mode: off" if until is None else "away mode: on until {}".format(iso(until)))
    free, state = disk_state(project)
    lines.append("disk: {:.1f} GB free, {}".format(free, state))
    return lines[:12]


def since_moment(text):
    """`HH:MM` (today) or a number of minutes ago."""
    text = (text or "").strip()
    if re.match(r"^\d+$", text):
        return now() - datetime.timedelta(minutes=int(text))
    match = re.match(r"^(\d{1,2}):(\d\d)$", text)
    if match and int(match.group(1)) < 24 and int(match.group(2)) < 60:
        return now().replace(hour=int(match.group(1)), minute=int(match.group(2)), second=0)
    raise OrcError("--since takes HH:MM or a number of minutes, not {!r}".format(text))


def cmd_status(project, args):
    since = since_moment(args.since) if args.since else None
    for line in status_lines(project):
        print(line)
    if since is None:
        return 0
    floor = since.replace(second=0, microsecond=0)
    recent = [line for moment, line in journal_rows(project) if moment >= floor]
    for line in recent[:STATUS_SINCE_MAX]:
        print(line)
    if len(recent) > STATUS_SINCE_MAX:
        print("... {} more in .orc/journal.md".format(len(recent) - STATUS_SINCE_MAX))
    return 0


# ---------------------------------------------------------------- say-check: the shape of a lead reply

# Kept in step with OUTPUT_RULES.md (a test checks that the file still states these).
SAY_MAX_LINES = 5
SAY_MAX_CHARS = 600
SAY_OPENERS = ("Great", "Sure", "Let me", "I'll", "I will", "Now I", "First,", "Looking at", "To answer")
SAY_CLOSERS = ("let me know", "hope this helps", "anything else", "happy to clarify", "feel free")
TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")


def say_problem(text):
    """The first broken output rule in a reply, or None."""
    lines = [line.strip() for line in text.replace("\u2019", "'").splitlines() if line.strip()]
    if len(lines) > SAY_MAX_LINES:
        return "{} non-empty lines > {}".format(len(lines), SAY_MAX_LINES)
    if len(text.strip()) > SAY_MAX_CHARS:
        return "{} characters > {}".format(len(text.strip()), SAY_MAX_CHARS)
    if any(TABLE_ROW.match(line) for line in lines):
        return "table row"
    if lines:
        for opener in SAY_OPENERS:
            rest = lines[0][len(opener):]
            if lines[0].startswith(opener) and not (rest and rest[0].isalnum()):
                return "banned opener: {}".format(opener)
        last = lines[-1].lower()
        for closer in SAY_CLOSERS:
            if closer in last:
                return "banned closer: {}".format(closer)
    return None


def cmd_say_check(project, args):
    problem = say_problem(sys.stdin.read())
    if problem:
        print("say-check: FAIL: {}".format(problem))
        return 1
    print("say-check: ok")
    return 0


def free_gb(path):
    override = os.environ.get("ORC_FAKE_FREE_GB")
    if override:
        return float(override)
    return shutil.disk_usage(str(path)).free / (1024 ** 3)


def disk_state(project):
    free = free_gb(project.root)
    if free < project.setting("disk_stop_gb"):
        return free, "stop"
    if free < project.setting("disk_warn_gb"):
        return free, "warn"
    return free, "ok"


# ---------------------------------------------------------------- globs

def normalize_glob(pattern):
    pattern = pattern.strip().replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    if pattern.endswith("/"):
        pattern += "**"
    return pattern


def has_wildcard(text):
    return any(char in text for char in "*?[")


def _literal_prefix(pattern):
    match = re.match(r"[^*?\[]*", pattern)
    return match.group(0)


def _literal_suffix(pattern):
    match = re.search(r"[^*?\]]*$", pattern)
    return match.group(0)


def segments_overlap(first, second):
    """Can one path segment match both patterns? Exact when one side is literal, else conservative:
    two wildcard segments overlap when their literal prefixes and suffixes agree."""
    if not has_wildcard(first) and not has_wildcard(second):
        return first == second
    if not has_wildcard(first):
        return fnmatch.fnmatchcase(first, second)
    if not has_wildcard(second):
        return fnmatch.fnmatchcase(second, first)
    prefix_a, prefix_b = _literal_prefix(first), _literal_prefix(second)
    suffix_a, suffix_b = _literal_suffix(first), _literal_suffix(second)
    prefixes_agree = prefix_a.startswith(prefix_b) or prefix_b.startswith(prefix_a)
    suffixes_agree = suffix_a.endswith(suffix_b) or suffix_b.endswith(suffix_a)
    return prefixes_agree and suffixes_agree


def _paths_overlap(first, second):
    if not first and not second:
        return True
    if first and first[0] == "**":
        # `**` matches zero segments, or one segment and stays.
        if _paths_overlap(first[1:], second):
            return True
        return bool(second) and _paths_overlap(first, second[1:])
    if second and second[0] == "**":
        if _paths_overlap(first, second[1:]):
            return True
        return bool(first) and _paths_overlap(first[1:], second)
    if not first or not second:
        return False
    return segments_overlap(first[0], second[0]) and _paths_overlap(first[1:], second[1:])


def glob_forms(pattern):
    """A glob whose last segment is literal may name a directory (`src/api`): it also covers
    everything under it. A file has nothing under it, so the extra form costs nothing."""
    pattern = normalize_glob(pattern)
    forms = [pattern.split("/")]
    if not has_wildcard(pattern.split("/")[-1]):
        forms.append(pattern.split("/") + ["**"])
    return forms


def globs_overlap(first, second):
    """True when some path could match both globs."""
    return any(_paths_overlap(a, b) for a in glob_forms(first) for b in glob_forms(second))


def touch_overlap(first_globs, second_globs):
    return any(globs_overlap(a, b) for a in first_globs for b in second_globs)


def path_matches(path, pattern):
    """Does a concrete repo path match one glob (with `**` spanning directories)?"""
    parts = path.replace("\\", "/").split("/")
    return any(_paths_overlap(form, parts) for form in glob_forms(pattern))


def is_relative_inside(pattern):
    """A glob that cannot leave the folder it is applied to: relative and without `..`."""
    text = str(pattern).strip().replace("\\", "/")
    if not text or text.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", text):
        return False
    return ".." not in text.split("/")


def path_in_touch(path, globs):
    return any(path_matches(path, pattern) for pattern in globs)


# ---------------------------------------------------------------- tasks and plan

def load_tasks(project):
    raw = project.load("tasks.json", None)
    if raw is None:
        raise OrcError("no .orc/tasks.json: write the tasks first (SKILL.md section 2)")
    if isinstance(raw, dict):
        raw = raw.get("tasks", [])
    if not isinstance(raw, list) or not raw:
        raise OrcError(".orc/tasks.json holds no tasks")
    tasks = []
    seen = set()
    for index, item in enumerate(raw):
        tasks.append(_clean_task(item, index, seen))
    known = {task["id"] for task in tasks}
    for task in tasks:
        for dep in task["depends"]:
            if dep not in known:
                raise OrcError("task {} depends on unknown task {}".format(task["id"], dep))
    return tasks


def _clean_task(item, index, seen):
    if not isinstance(item, dict) or not item.get("id"):
        raise OrcError("task #{} has no id".format(index + 1))
    task_id = str(item["id"])
    if task_id in seen:
        raise OrcError("duplicate task id {}".format(task_id))
    seen.add(task_id)
    task = {
        "id": task_id,
        "title": str(item.get("title", task_id)),
        "touch": [normalize_glob(str(g)) for g in item.get("touch", []) if str(g).strip()],
        "depends": [str(d) for d in item.get("depends", [])],
        "kind": str(item.get("kind", "build")),
        "risk": str(item.get("risk", "normal")),
        "size": str(item.get("size", "m")),
        "area": str(item.get("area", "") or ""),
        "index": index,
    }
    for field, allowed in (("kind", KINDS), ("risk", RISKS), ("size", SIZES)):
        if task[field] not in allowed:
            raise OrcError("task {}: {} must be one of {}".format(task_id, field, "|".join(allowed)))
    if not task["touch"]:
        raise OrcError("task {} has no touch globs: name the files it may change".format(task_id))
    for pattern in task["touch"]:
        problem = touch_glob_problem(pattern)
        if problem:
            raise OrcError("task {}: {}".format(task_id, problem))
    return task


def touch_glob_problem(pattern):
    """Why a Touch glob is unusable, or ''. Braces are not glob syntax here; `..`, absolute paths and a
    lone `**` would allow the whole repo or more."""
    if "{" in pattern or "}" in pattern:
        return "braces are not supported in globs, list each path: {}".format(pattern)
    if not is_relative_inside(pattern):
        return "glob must be relative to the project, without `..`: {}".format(pattern)
    if normalize_glob(pattern).strip("/") in ("**", "**/*"):
        return "a lone `**` allows every file: {}".format(pattern)
    return ""


def find_cycle(nodes, edges):
    """Return one cycle as a list of nodes, or None. edges: node -> iterable of nodes it depends on."""
    state = {}
    stack = []

    def visit(node):
        state[node] = "open"
        stack.append(node)
        for nxt in edges.get(node, ()):
            if state.get(nxt) == "open":
                return stack[stack.index(nxt):] + [nxt]
            if nxt not in state:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = "done"
        return None

    for node in nodes:
        if node not in state:
            found = visit(node)
            if found:
                return found
    return None


def topo_order(items, depends_of, order_key):
    """Stable topological order: among ready items the one with the smallest order_key goes first."""
    remaining = list(items)
    done = set()
    ordered = []
    while remaining:
        ready = [item for item in remaining
                 if all(dep in done or dep not in remaining_ids(remaining) for dep in depends_of(item))]
        if not ready:
            return None
        ready.sort(key=order_key)
        chosen = ready[0]
        ordered.append(chosen)
        done.add(chosen["id"])
        remaining.remove(chosen)
    return ordered


def remaining_ids(items):
    return {item["id"] for item in items}


class UnionFind:
    def __init__(self, ids):
        self.parent = {i: i for i in ids}

    def find(self, item):
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, first, second):
        a, b = self.find(first), self.find(second)
        if a != b:
            self.parent[b] = a


STOPWORDS = {"the", "and", "for", "with", "from", "into", "add", "of", "to", "in", "on", "a", "an", "py",
             "md", "json", "src", "tests"}


def text_tokens(task):
    words = re.findall(r"[a-z0-9]+", task["title"].lower())
    for pattern in task["touch"]:
        for part in re.split(r"[/._-]+", pattern.lower()):
            if part and not has_wildcard(part):
                words.append(part)
    return [w for w in words if len(w) > 1 and w not in STOPWORDS]


def tfidf_similarity(tasks):
    """Cosine similarity of TF-IDF vectors over title words and path parts, for every task pair."""
    docs = {task["id"]: text_tokens(task) for task in tasks}
    count = len(docs)
    doc_freq = {}
    for words in docs.values():
        for word in set(words):
            doc_freq[word] = doc_freq.get(word, 0) + 1
    vectors = {}
    for task_id, words in docs.items():
        vector = {}
        for word in words:
            vector[word] = vector.get(word, 0) + 1
        for word in vector:
            vector[word] *= math.log((1 + count) / (1 + doc_freq[word])) + 1
        vectors[task_id] = vector
    result = {}
    ids = list(docs)
    for i, first in enumerate(ids):
        for second in ids[i + 1:]:
            result[(first, second)] = _cosine(vectors[first], vectors[second])
    return result


def _cosine(first, second):
    dot = sum(value * second.get(word, 0) for word, value in first.items())
    norm = math.sqrt(sum(v * v for v in first.values())) * math.sqrt(sum(v * v for v in second.values()))
    return dot / norm if norm else 0.0


def lead_can_do(task):
    """About three tool calls: a small mechanical edit of one named file."""
    return (task["size"] == "s" and task["kind"] == "mechanical" and len(task["touch"]) == 1
            and not has_wildcard(task["touch"][0]))


def group_tasks(tasks):
    """Tasks whose touch globs can match a common path, or with the same area, share one group."""
    finder = UnionFind([task["id"] for task in tasks])
    for i, first in enumerate(tasks):
        for second in tasks[i + 1:]:
            same_area = first["area"] and first["area"] == second["area"]
            if same_area or touch_overlap(first["touch"], second["touch"]):
                finder.union(first["id"], second["id"])
    groups = {}
    for task in tasks:
        groups.setdefault(finder.find(task["id"]), []).append(task)
    return sorted(groups.values(), key=lambda group: min(task["index"] for task in group))


def chunk_group(ordered, slice_max):
    """Split one ordered group into slices: a ui_design task stands alone (its own agent: Fable),
    others fill slices up to slice_max. Consecutive chunks of a group run one after the other.

    A task that depends on a task outside the group starts a new chunk. With the group in global
    dependency order, every slice then depends only on slices whose first task comes earlier in that
    order, so the slices can never form a cycle when the tasks do not."""
    ids = {task["id"] for task in ordered}
    chunks = []
    current = []
    for task in ordered:
        leaves_group = any(dep not in ids for dep in task["depends"])
        if leaves_group and current:
            chunks.append(current)
            current = []
        if task["kind"] == "ui_design":
            if current:
                chunks.append(current)
                current = []
            chunks.append([task])
            continue
        current.append(task)
        if len(current) >= slice_max:
            chunks.append(current)
            current = []
    if current:
        chunks.append(current)
    return chunks


def assign_models(tasks, groups):
    """Model per task from its kind; implementation tasks of a ui_design task need at least opus."""
    group_of = {}
    for number, group in enumerate(groups):
        for task in group:
            group_of[task["id"]] = number
    ui_ids = {task["id"] for task in tasks if task["kind"] == "ui_design"}
    ui_groups = {group_of[task_id] for task_id in ui_ids}
    for task in tasks:
        model = KIND_MODEL[task["kind"]]
        implements_ui = task["kind"] != "ui_design" and (
            group_of[task["id"]] in ui_groups or any(dep in ui_ids for dep in task["depends"]))
        if implements_ui and MODEL_RANK[model] < MODEL_RANK["opus"]:
            model = "opus"
        task["model"] = model
        task["lead"] = lead_can_do(task)


def slice_kind(slice_tasks):
    return max((task["kind"] for task in slice_tasks), key=lambda kind: KIND_NEED[kind])


def slice_model(slice_tasks):
    if any(task["kind"] == "ui_design" for task in slice_tasks):
        return "fable"
    return max((task["model"] for task in slice_tasks), key=lambda model: MODEL_RANK[model])


def model_label(model):
    return "fable (ask owner)" if model == "fable" else model


def build_slices(tasks, slice_max):
    by_id = {task["id"]: task for task in tasks}
    cycle = find_cycle([t["id"] for t in tasks], {t["id"]: t["depends"] for t in tasks})
    if cycle:
        raise OrcError("dependency cycle between tasks: " + " -> ".join(cycle))
    groups = group_tasks(tasks)
    assign_models(tasks, groups)
    # One order for all tasks, so a group's order also respects dependencies that pass through
    # other groups.
    position = {task["id"]: number for number, task in
                enumerate(topo_order(tasks, lambda t: t["depends"], lambda t: t["index"]))}
    slices = []
    for group in groups:
        ordered = sorted(group, key=lambda t: position[t["id"]])
        previous = None
        for chunk in chunk_group(ordered, slice_max):
            entry = {"tasks": [task["id"] for task in chunk], "after": [] if previous is None else [previous]}
            slices.append(entry)
            previous = len(slices) - 1
    return slices, by_id


def order_waves(slices, by_id):
    """Slice dependencies from task dependencies; waves are topological levels."""
    slice_of = {}
    for number, entry in enumerate(slices):
        for task_id in entry["tasks"]:
            slice_of[task_id] = number
    deps = {}
    for number, entry in enumerate(slices):
        needed = set(entry["after"])
        for task_id in entry["tasks"]:
            for dep in by_id[task_id]["depends"]:
                if slice_of[dep] != number:
                    needed.add(slice_of[dep])
        deps[number] = sorted(needed)
    cycle = find_cycle(list(deps), deps)
    if cycle:
        names = []
        for number in cycle[:-1]:
            names.extend(slices[number]["tasks"])
        raise OrcError("dependency cycle between slices; tasks involved: " + ", ".join(names))
    wave = {}
    remaining = set(deps)
    level = 1
    while remaining:
        ready = sorted(n for n in remaining if all(d in wave for d in deps[n]))
        for number in ready:
            wave[number] = level
        remaining -= set(ready)
        level += 1
    return deps, wave


def disjoint_count(slice_entries):
    """Greedy count of slices in a wave that touch pairwise disjoint files."""
    chosen = []
    for entry in slice_entries:
        if all(not touch_overlap(entry["touch"], other["touch"]) for other in chosen):
            chosen.append(entry)
    return len(chosen)


def build_plan(project, burst=None):
    tasks = load_tasks(project)
    slice_max = project.setting("slice_max_tasks")
    raw_slices, by_id = build_slices(tasks, slice_max)
    deps, wave = order_waves(raw_slices, by_id)
    # Number slices in wave order so S1 is the first to start.
    order = sorted(range(len(raw_slices)), key=lambda n: (wave[n], n))
    names = {number: "S{}".format(position + 1) for position, number in enumerate(order)}
    slices = []
    for number in order:
        members = [by_id[task_id] for task_id in raw_slices[number]["tasks"]]
        touch = []
        for task in members:
            for pattern in task["touch"]:
                if pattern not in touch:
                    touch.append(pattern)
        risk = max((task["risk"] for task in members), key=lambda r: RISK_RANK[r])
        slices.append({
            "id": names[number],
            "tasks": [task["id"] for task in members],
            "touch": touch,
            "kind": slice_kind(members),
            "model": slice_model(members),
            "risk": risk,
            "review": REVIEW_FOR_RISK[risk],
            "depends": [names[d] for d in deps[number]],
            "wave": wave[number],
            "lead": all(task["lead"] for task in members),
        })
    max_parallel = project.setting("max_parallel")
    if burst is not None and not 1 <= int(burst) <= BURST_MAX:
        raise OrcError("--burst must be 1 to {}".format(BURST_MAX))
    limit = int(burst) if burst else max_parallel
    free, state = disk_state(project)
    usage = usage_gate_state(project)
    waves = []
    for level in sorted(set(wave.values())):
        in_wave = [entry for entry in slices if entry["wave"] == level]
        agents = [entry for entry in in_wave if not entry["lead"]]
        disjoint = disjoint_count(agents)
        allowed = {"stop": 0, "warn": 1}.get(state, limit)
        if usage == "soft":
            allowed = 0
        waves.append({"wave": level, "slices": [entry["id"] for entry in in_wave],
                      "disjoint": disjoint, "parallel": min(disjoint, limit, allowed)})
    suggestions = similar_pairs(tasks, slices, project.setting("similarity_threshold"))
    plan = {
        "version": VERSION,
        "created": iso(now()),
        "tasks_sha": sha256_text(project.path("tasks.json").read_text(encoding="utf-8")),
        "settings": {"max_parallel": max_parallel, "burst": int(burst) if burst else 0,
                     "slice_max_tasks": slice_max},
        "disk": {"free_gb": round(free, 1), "state": state},
        "usage": usage,
        "tasks": {task["id"]: {k: task[k] for k in ("title", "touch", "depends", "kind", "risk",
                                                    "size", "area", "model", "lead")}
                  for task in tasks},
        "slices": slices,
        "waves": waves,
        "suggested": suggestions,
    }
    return plan


# usage-gate phases in which the session must not start new work (soft limit reached or past it).
USAGE_STOP_PHASES = ("asked", "packing", "hard", "paused_soft", "paused_hard")


def usage_gate_state(project):
    """'soft' when the usage-gate state of this session says start nothing new, else 'ok'.

    Read-only. The newest armed session file for this project wins (any project when none names it).
    A missing, unreadable or unknown state is ignored ('ok'): usage-gate is optional."""
    folder = Path.home() / ".claude" / "usage-gate" / "sessions"
    try:
        files = sorted(folder.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return "ok"
    armed = []
    for path in files:
        data = read_json(path, None)
        if isinstance(data, dict) and data.get("armed"):
            armed.append(data)
    if not armed:
        return "ok"
    mine = [data for data in armed if str(data.get("project", "")) == str(project.root)]
    newest = (mine or armed)[0]
    return "soft" if newest.get("phase") in USAGE_STOP_PHASES else "ok"


def similar_pairs(tasks, slices, threshold):
    """Text similarity only SUGGESTS grouping; overlapping files decide it."""
    slice_of = {}
    for entry in slices:
        for task_id in entry["tasks"]:
            slice_of[task_id] = entry["id"]
    pairs = []
    for (first, second), score in sorted(tfidf_similarity(tasks).items()):
        if score >= threshold and slice_of[first] != slice_of[second]:
            pairs.append({"tasks": [first, second], "score": round(score, 2)})
    return pairs


def print_plan(plan):
    rows = [("slice", "wave", "tasks", "model", "review", "agent")]
    for entry in plan["slices"]:
        rows.append((entry["id"], str(entry["wave"]), ",".join(entry["tasks"]), model_label(entry["model"]),
                     entry["review"], "lead: do it yourself" if entry["lead"] else "agent"))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    first = plan["waves"][0] if plan["waves"] else {"disjoint": 0, "parallel": 0}
    settings = plan["settings"]
    limit_text = "burst {}".format(settings["burst"]) if settings["burst"] else \
        "max_parallel {}".format(settings["max_parallel"])
    print("parallel now: {} (wave 1: {} file-disjoint, {}, disk {} {:.1f} GB)".format(
        first["parallel"], first["disjoint"], limit_text, plan["disk"]["state"], plan["disk"]["free_gb"]))
    if plan.get("usage") == "soft":
        print("usage-gate: soft limit reached: start nothing new (parallel 0)")
    agent_tasks = [t for t in plan["tasks"].values() if not t["lead"]]
    agent_slices = [s for s in plan["slices"] if not s["lead"]]
    lead_tasks = len(plan["tasks"]) - len(agent_tasks)
    print("agent start-ups: {} tasks need agents, {} agents planned (saved {} by grouping); "
          "lead does {} task(s) itself".format(len(agent_tasks), len(agent_slices),
                                               max(0, len(agent_tasks) - len(agent_slices)), lead_tasks))
    for pair in plan["suggested"]:
        print("suggested: {} + {} (similar text {}); give them one area to group them".format(
            pair["tasks"][0], pair["tasks"][1], pair["score"]))


def cmd_plan(project, args):
    plan = build_plan(project, burst=args.burst)
    project.save("plan.json", plan)
    peak = max([wave["parallel"] for wave in plan["waves"]] or [0])
    project.event("plan", waves=len(plan["waves"]), slices=len(plan["slices"]), parallel=peak)
    print_plan(plan)
    return 0


def load_plan(project):
    plan = project.load("plan.json", None)
    if not isinstance(plan, dict):
        raise OrcError("no plan: run `orc plan` first")
    return plan


def plan_is_current(project, plan):
    try:
        text = project.path("tasks.json").read_text(encoding="utf-8")
    except OSError:
        return False
    return plan.get("tasks_sha") == sha256_text(text)


# ---------------------------------------------------------------- cards

def card_path(project, ref):
    """A card is named by path or by id (docs/cards/<id>.md, else .orc/cards/<id>.md)."""
    direct = Path(ref)
    if not direct.is_absolute():
        direct = project.root / ref
    if direct.is_file():
        return direct
    for folder in (project.root / "docs" / "cards", project.state / "cards"):
        candidate = folder / (ref + ".md")
        if candidate.is_file():
            return candidate
    raise OrcError("no card {}".format(ref))


def card_key(path):
    """The card's short name, for messages."""
    return Path(path).stem


def state_key(project, path):
    """The card's key in state files: its project-relative path, so same-named cards in docs/cards
    and .orc/cards never share a Fable token or round history."""
    return _display(Path(path).resolve(), project.root)


def parse_card(text):
    """Sections by `## Name`; the Meta section holds `Key: value` lines."""
    sections = {}
    current = None
    title = ""
    for line in text.splitlines():
        heading = re.match(r"^##\s+(.+?)\s*$", line)
        if heading:
            current = heading.group(1)
            sections[current] = []
            continue
        if line.startswith("# ") and not title:
            title = line[2:].strip()
            continue
        if current is not None:
            sections[current].append(line)
    body = {name: "\n".join(lines).strip() for name, lines in sections.items()}
    meta = {}
    for line in body.get("Meta", "").splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            meta[key.strip().lower()] = value.strip()
    return {"title": title, "sections": body, "meta": meta}


def list_items(section_text):
    """Each non-empty line, without a list marker."""
    items = []
    for line in section_text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"^([-*]|\d+\.)\s+", "", line)
        items.append(line)
    return items


def card_model(card):
    return card["sections"].get("Model", "").strip().split()[0].lower() if \
        card["sections"].get("Model", "").strip() else ""


def card_branch_info(card):
    info = {}
    for item in list_items(card["sections"].get("Branch/worktree", "")):
        if ":" in item:
            key, value = item.split(":", 1)
            info[key.strip().lower()] = value.strip().strip("`")
    return info


def card_touch(card):
    return [item.strip("`") for item in list_items(card["sections"].get("Touch", ""))]


def card_commands(section_text):
    """Commands are `backtick spans` on list lines, or lines inside a fenced code block."""
    commands = []
    in_fence = False
    for line in section_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            if stripped:
                commands.append(stripped)
            continue
        commands.extend(span.strip() for span in re.findall(r"`([^`]+)`", line) if span.strip())
    return commands


def command_program(command):
    """First word of a command after leading VAR=value assignments."""
    for word in command.split():
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
            continue
        return word.strip("'\"")
    return ""


def command_runnable(command, root):
    program = command_program(command)
    if not program:
        return False
    if program in SHELL_BUILTINS or shutil.which(program):
        return True
    candidate = Path(program) if Path(program).is_absolute() else root / program
    return candidate.exists()


def card_text(project, plan, ref, task_ids, slice_entry):
    tasks = [plan["tasks"][task_id] for task_id in task_ids]
    model = slice_entry["model"] if len(task_ids) > 1 else (
        "fable" if tasks[0]["kind"] == "ui_design" else tasks[0]["model"])
    kind = max((t["kind"] for t in tasks), key=lambda k: KIND_NEED[k])
    risk = max((t["risk"] for t in tasks), key=lambda r: RISK_RANK[r])
    touch = []
    for task in tasks:
        touch.extend(p for p in task["touch"] if p not in touch)
    # The Procedure demands a red test first, so the tests belong in Touch.
    touch.extend(p for p in project.tests_globs() if p not in touch)
    title = "; then ".join(task["title"] for task in tasks)
    test_cmd = str(project.config.get("test_cmd", "") or "")
    if test_cmd and "{" not in test_cmd:
        done_when = "- `{}`".format(test_cmd)
    else:
        done_when = "- TODO: real commands that prove the goal, including the reviewer's probes"
    worktree = project.worktree_dir() / slice_entry["id"]
    lines = [
        "# Card {}: {}".format(ref, title),
        "",
        "## Meta",
        "Kind: {}".format(kind),
        "Risk: {}".format(risk),
        "Slice: {}".format(slice_entry["id"]),
        "Tasks: {}".format(", ".join(task_ids)),
        "Review: {}".format(REVIEW_FOR_RISK[risk]),
        "",
        "## Goal",
        title,
        "",
        "## Model",
        model,
        "",
        "## Effort",
        KIND_EFFORT[kind],
        "",
        "## Branch/worktree",
        "- branch: orc/{}".format(slice_entry["id"]),
        "- base: {}".format(project.integration_branch()),
        "- worktree: {}".format(_display(worktree, project.root)),
        "",
        "## Touch",
    ]
    lines.extend("- {}".format(pattern) for pattern in touch)
    lines += [
        "",
        "## Read",
        "- TODO: sections only (path#Heading or path:10-40); what is already ruled out",
        "",
        "## Procedure",
        "- Red test first; never weaken a test.",
        "- No guessing: when the card and the code disagree, stop and report `blocked`.",
        "- Plain readable code: small functions, clear names, comments for the why.",
        "- Silent between tool calls; read each file once; tail long output; long notes to .orc/out/.",
        "",
        "## Done-when",
        done_when,
        "",
        "## Stop conditions",
        "- A needed change is outside Touch, or the card is unclear: stop and report `blocked`.",
        "- Free disk under {} GB (`orc disk` says stop): stop and report.".format(
            project.setting("disk_stop_gb")),
        "- Usage-gate soft limit reached: commit a checkpoint and report.",
        "",
        "## Out of scope",
        "- Generated files: the lead regenerates them at merge.",
        "- Any file outside Touch.",
        "",
        "## Output rules",
        output_rules_text(project.setting("tail_lines")),
        "",
        "## Report shape",
        "At most {} lines: status (done|blocked) · branch@sha · what changed · tests run and count · "
        "deviations · open questions".format(project.setting("report_max_lines")),
        "",
    ]
    return "\n".join(lines)


def output_rules_text(tail_lines):
    """The card's Output rules block: an agent does not inherit the lead's output style."""
    return ("No preamble, narration or recap. Silent between tool calls. Read each file once. "
            "Test, build and log output through `tail -n {}` or `grep`. Anything long goes to "
            "`.orc/out/<agent>.md`; return the path.".format(tail_lines))


def _display(path, root):
    """Paths relative to the project where possible: cards are committed, home paths must not be."""
    try:
        return os.path.relpath(str(path), str(root)).replace("\\", "/")
    except ValueError:
        return str(path)


def cmd_card(project, args):
    plan = load_plan(project)
    slices = {entry["id"]: entry for entry in plan["slices"]}
    if args.ref in slices:
        entry = slices[args.ref]
        task_ids = entry["tasks"]
    elif args.ref in plan["tasks"]:
        entry = next(s for s in plan["slices"] if args.ref in s["tasks"])
        task_ids = [args.ref]
    else:
        raise OrcError("{} is neither a task nor a slice of the plan".format(args.ref))
    target = project.cards_dir() / (args.ref + ".md")
    if target.exists() and not args.force:
        raise OrcError("{} exists; --force to overwrite".format(_display(target, project.root)))
    write_text_atomic(target, card_text(project, plan, args.ref, task_ids, entry))
    project.event("card", card=args.ref)
    print("wrote {}: fill Read and any TODO, then `orc lint {}`".format(_display(target, project.root),
                                                                        args.ref))
    return 0


TOUCH_ITEM = re.compile(r"^[A-Za-z0-9._\-/*?\[\]!]+$")
# Commands that succeed without examining anything.
NO_OP_PROGRAMS = {"echo", "true", ":", "printf", "cd", "export", "set", "exit", "source", "."}
# A whole field that says nothing.
EMPTY_WORDS = {"none", "n/a", "na", "-", "nothing", "no", "tbd"}


def lint_problems(project, path):
    text = Path(path).read_text(encoding="utf-8")
    card = parse_card(text)
    sections = card["sections"]
    problems = []
    for field in CARD_FIELDS:
        value = sections.get(field, "").strip()
        if not value:
            problems.append("missing field: {}".format(field))
        elif "TODO" in value:
            problems.append("missing field: {} (TODO left)".format(field))
    for item in card_touch(card):
        problem = touch_glob_problem(item)
        if problem:
            problems.append("Touch: " + problem[:80])
        elif not TOUCH_ITEM.match(item):
            problems.append("Touch holds prose, not a glob: {}".format(item[:60]))
    stop = " ".join(list_items(sections.get("Stop conditions", ""))).strip(" .").lower()
    if stop in EMPTY_WORDS:
        problems.append("Stop conditions says nothing ({}): when must the agent stop and report?".format(stop))
    problems.extend(_read_problems(project, sections.get("Read", "")))
    done_when = sections.get("Done-when", "")
    if done_when.strip() and "TODO" not in done_when:
        commands = card_commands(done_when)
        if not commands:
            problems.append("Done-when has no runnable command (put commands in `backticks`)")
        for command in commands:
            if command_is_no_op(command, project.root):
                problems.append("Done-when command proves nothing (a no-op or a bare file name): {}".format(
                    command[:60]))
            elif not command_runnable(command, project.root):
                problems.append("Done-when command not runnable: {}".format(command[:60]))
    problems.extend(_model_problems(card))
    problems.extend(_effort_problems(card))
    return problems, card, text


def is_program_file(path):
    """True for a file the shell can run. Windows has no executable bit (os.access says yes to every
    file): there the extension decides."""
    if not path.is_file():
        return False
    if os.name == "nt":
        return path.suffix.lower() in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").lower().split(";")
    return os.access(str(path), os.X_OK)


def command_is_no_op(command, root):
    """True when every part of a command (split at && || ; |) is a no-op such as `echo`, or the command
    is one word naming a file that is not executable (`README.md`)."""
    parts = [part.strip() for part in re.split(r"&&|\|\||;|\|", command) if part.strip()]
    if parts and all(command_program(part) in NO_OP_PROGRAMS for part in parts):
        return True
    words = command.split()
    if len(words) == 1 and not shutil.which(words[0]) and words[0] not in SHELL_BUILTINS:
        target = Path(words[0]) if Path(words[0]).is_absolute() else Path(root) / words[0]
        return target.exists() and not is_program_file(target)
    return False


def _read_problems(project, read_text):
    """Every path named in a Read line must come with a #section or a line range when the file is large."""
    problems = []
    for item in list_items(read_text):
        for word in item.split():
            word = word.strip("`,;()\"'")
            if not word or "#" in word or re.search(r":\d+(-\d+)?$", word):
                continue
            candidate = project.root / word
            try:
                if not candidate.is_file():
                    continue
                size = len(candidate.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                continue
            if size > READ_WHOLE_FILE_MAX_CHARS:
                problems.append("Read names a whole large file ({} chars > {}); give #section or a "
                                "line range: {}".format(size, READ_WHOLE_FILE_MAX_CHARS, word))
    return problems


def _model_problems(card):
    model = card_model(card)
    kind = card["meta"].get("kind", "")
    if not model:
        return []  # already reported as a missing field
    if model not in MODEL_RANK:
        return ["Model {} is not one of {}".format(model, "|".join(sorted(MODEL_RANK)))]
    if kind not in ALLOWED_MODELS:
        return ["Meta Kind missing or unknown: cannot check the model"]
    if model not in ALLOWED_MODELS[kind]:
        return ["Model {} not allowed for kind {} (allowed: {})".format(
            model, kind, ", ".join(ALLOWED_MODELS[kind]))]
    return []


def _effort_problems(card):
    effort = card["sections"].get("Effort", "").strip().lower()
    if not effort or "TODO" in effort.upper():
        return []  # already reported as a missing field
    if effort not in EFFORTS:
        return ["Effort {} is not one of {}".format(effort[:20], "|".join(EFFORTS))]
    if effort == "high" and card["meta"].get("kind", "") == "mechanical":
        return ["Effort high on a mechanical card: use low (thinking is billed as output)"]
    return []


def cmd_lint(project, args):
    path = card_path(project, args.card)
    problems, _card, text = lint_problems(project, path)
    stamps = project.load("lint.json", {})
    key = _display(path, project.root)
    if problems:
        stamps.pop(key, None)
        project.save("lint.json", stamps)
        project.event("lint", card=card_key(path), ok=False, problems=len(problems))
        for problem in problems:
            print("FAIL {}: {}".format(card_key(path), problem))
        return 1
    stamps[key] = {"sha": sha256_text(text), "t": iso(now())}
    project.save("lint.json", stamps)
    project.event("lint", card=card_key(path), ok=True, problems=0)
    print("OK {}: {} fields, lint passed".format(card_key(path), len(CARD_FIELDS)))
    return 0


def lint_is_fresh(project, path):
    stamp = project.load("lint.json", {}).get(_display(path, project.root))
    if not stamp:
        return False
    return stamp.get("sha") == sha256_text(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- agents

def load_card(project, ref):
    path = card_path(project, ref)
    return path, parse_card(path.read_text(encoding="utf-8"))


def cmd_agent(project, args):
    agents = project.load("agents.json", {})
    action = args.action
    if action == "list":
        return _agent_list(agents)
    if action == "pick":
        if not args.card:
            raise OrcError("agent pick needs --card")
        return _agent_pick(project, agents, args)
    if not args.name:
        raise OrcError("agent {} needs a name".format(action))
    stamp = iso(now())
    if action == "start":
        return _agent_start(project, agents, args, stamp)
    if args.name not in agents:
        raise OrcError("no agent {} in the registry".format(args.name))
    if action == "retire":
        return _agent_retire(project, agents, args, stamp)
    entry = agents[args.name]
    if entry.get("state") == "retired":
        raise OrcError("{} is retired".format(args.name))
    entry["last_active"] = stamp
    entry["state"] = "done" if action == "done" else "held"
    if args.tokens is not None:
        entry["tokens"] = int(args.tokens)
    else:
        # The size is unknown, not unchanged: only the card count limits this agent from now on.
        entry["tokens"] = None
    project.save("agents.json", agents)
    tokens = entry.get("tokens")
    project.event("agent_" + action, agent=args.name, card=entry.get("card", ""),
                  tokens=-1 if tokens is None else tokens)
    print("{} {}{}".format(args.name, entry["state"],
                           "" if tokens is None else ", {} tokens".format(tokens)))
    if tokens is None:
        print("warning: tokens unknown (pass --tokens N); the card limit alone decides reuse")
    return 0


def agent_cards(entry):
    """The distinct cards this agent has taken."""
    return list(entry.get("cards") or ([entry["card_ref"]] if entry.get("card_ref") else []))


def _agent_start(project, agents, args, stamp):
    if not args.card or not args.model:
        raise OrcError("agent start needs --card and --model")
    model = checked_model(args.model)
    if agents.get(args.name, {}).get("state") == "retired":
        raise OrcError("{} is retired: start a fresh agent with a new name".format(args.name))
    path, card = load_card(project, args.card)
    entry = agents.get(args.name, {"tokens": None, "started": stamp})
    cards = agent_cards(entry)
    card_ref = state_key(project, path)
    if card_ref not in cards:
        cards.append(card_ref)
    entry.update({"name": args.name, "card": card_key(path), "card_ref": card_ref, "cards": cards,
                  "slice": card["meta"].get("slice", ""), "model": model, "last_active": stamp,
                  "state": "running"})
    entry.setdefault("started", stamp)
    agents[args.name] = entry
    running = sum(1 for a in agents.values() if a.get("state") == "running")
    limit = project.setting("agent_max_tasks")
    project.save("agents.json", agents)
    project.event("agent_start", agent=args.name, card=card_ref, model=model, running=running,
                  cards=len(cards), limit=limit)
    print("{} running on {} ({}, card {}/{}); {} agent(s) running".format(
        args.name, card_key(path), model, len(cards), limit, running))
    return 0


def _agent_retire(project, agents, args, stamp):
    """Retire an agent for good; its successor reads the handover note."""
    entry = agents[args.name]
    if args.note_file:
        note = Path(args.note_file).resolve()
        if not note.is_file():
            raise OrcError("no note file {}".format(args.note_file))
    else:
        note = project.path("out") / "{}.handover.md".format(args.name)
        cards = agent_cards(entry)
        names = ", ".join(card_key(ref) for ref in cards) or "-"
        lines = [line.format(name=args.name, cards=len(cards), card_list=names) for line in HANDOVER_TEMPLATE]
        write_text_atomic(note, "\n".join(lines) + "\n")
    entry.update({"state": "retired", "last_active": stamp, "handover": _display(note, project.root)})
    project.save("agents.json", agents)
    project.event("agent_retire", agent=args.name, cards=len(agent_cards(entry)))
    print("{} retired; handover note {} (fill it if it holds TODO)".format(args.name, entry["handover"]))
    return 0


def _agent_list(agents):
    if not agents:
        print("no agents registered")
        return 0
    for entry in sorted(agents.values(), key=lambda a: a.get("started", "")):
        print("{name}  {state}  card {card}  slice {slice}  {model}  tokens {tokens}  last {last}".format(
            name=entry["name"], state=entry.get("state"), card=entry.get("card"), slice=entry.get("slice"),
            model=entry.get("model"), tokens="-" if entry.get("tokens") is None else entry["tokens"],
            last=entry.get("last_active")))
    return 0


def _agent_pick(project, agents, args):
    path, card = load_card(project, args.card)
    target_slice = card["meta"].get("slice", "")
    limit = project.setting("reuse_limit_tokens")
    window = project.setting("cache_minutes")
    max_cards = project.setting("agent_max_tasks")
    card_ref = state_key(project, path)
    candidates = [a for a in agents.values() if target_slice and a.get("slice") == target_slice]
    candidates.sort(key=lambda a: a.get("last_active", ""), reverse=True)
    verdict, reason, name, warning = "fresh", "no agent holds slice {}".format(target_slice or "?"), "", ""
    for agent in candidates:
        refusal, cold = _reuse_refusal(agent, limit, window, max_cards, card_ref)
        if refusal is None or (cold and args.fix):
            verdict, name = "reuse", agent["name"]
            reason = "same slice {}, {} tokens, idle {}".format(
                target_slice, agent.get("tokens"), _idle_text(agent))
            if cold:
                warning = "cache cold: resume costs a full re-read"
            break
        reason = refusal
    project.event("pick", card=card_key(path), slice=target_slice, result=verdict, agent=name)
    if verdict == "reuse":
        print("reuse {}: {}".format(name, reason))
        if warning:
            print(warning)
    else:
        print("fresh: {}".format(reason))
        handovers = [a for a in candidates if a.get("state") == "retired" and a.get("handover")]
        if handovers:
            print("Read: {}".format(handovers[0]["handover"]))
    return 0


def _idle_minutes(agent):
    last = parse_time(agent.get("last_active", ""))
    if last is None:
        return None
    return (now() - last).total_seconds() / 60.0


def _idle_text(agent):
    minutes = _idle_minutes(agent)
    return "?" if minutes is None else "{:.0f} min".format(minutes)


def _reuse_refusal(agent, limit, window, max_cards, card_ref):
    """None when the agent may be reused; else (reason, cold) where cold means only the time rule failed.
    A card the agent already holds (a fix round) takes no new card; unknown tokens leave only the
    card count as the limit."""
    if agent.get("state") not in ("done", "held"):
        return "{} is {}".format(agent["name"], agent.get("state")), False
    cards = agent_cards(agent)
    if card_ref not in cards and len(cards) >= max_cards:
        return "{} took {} cards = agent_max_tasks {}".format(agent["name"], len(cards), max_cards), False
    tokens = agent.get("tokens")
    if tokens is not None and tokens >= limit:
        return "{} context {} >= reuse limit {}".format(agent["name"], tokens, limit), False
    idle = _idle_minutes(agent)
    if idle is None or idle > window:
        return "{} idle {} > cache window {} min".format(agent["name"], _idle_text(agent), window), True
    return None, False


# ---------------------------------------------------------------- rounds, fable, spawn-check

def next_tier(model):
    if model == "fable":
        return "owner (no higher tier)"
    if model in TIERS and TIERS.index(model) + 1 < len(TIERS):
        return TIERS[TIERS.index(model) + 1]
    return "owner (no higher tier)"


def current_model(project, key, card, explicit=None):
    """The model a round ran on: --model, else the newest registered agent on the card, else the card."""
    if explicit:
        return checked_model(explicit)
    agents = [a for a in project.load("agents.json", {}).values() if a.get("card_ref") == key]
    if agents:
        return normalize_model(max(agents, key=lambda a: a.get("started", ""))["model"])
    return card_model(card)


def fails_on(rounds, key, model):
    return sum(1 for r in rounds.get(key, []) if r["model"] == model and r["result"] == "fail")


def cmd_round(project, args):
    path, card = load_card(project, args.card)
    key, name = state_key(project, path), card_key(path)
    model = current_model(project, key, card, args.model)
    rounds = project.load("rounds.json", {})
    if args.result == "fail" and fails_on(rounds, key, model) >= 2:
        # Not recorded and not a fix round: the third try on one model should never have run.
        project.event("round_refused", card=key, model=model)
        print("REFUSED {}: third fail on {}; never a third try on one model. Escalate to {}".format(
            name, model, next_tier(model)))
        return 3
    log = _display(Path(args.log).resolve(), project.root) if args.log else ""
    rounds.setdefault(key, []).append({"model": model, "result": args.result, "log": log, "t": iso(now())})
    project.save("rounds.json", rounds)
    fails = fails_on(rounds, key, model)
    project.event("round", card=key, model=model, result=args.result, fails=fails)
    if args.result == "pass":
        print("{}: pass on {} after {} failed round(s)".format(name, model, fails))
        return 0
    if fails == 2:
        project.event("escalate", card=key, model=model, to=next_tier(model))
        print("ESCALATE to {} with {}".format(next_tier(model), log or "(no log given: pass --log)"))
        return 0
    print("{}: fail 1 on {}; send ONE consolidated fix list to the same builder".format(name, model))
    return 0


def cmd_fable_ok(project, args):
    path, _card = load_card(project, args.card)
    key, name = state_key(project, path), card_key(path)
    tokens = project.load("fable.json", {})
    if args.no:
        project.event("fable", card=key, approved=False)
        print("{}: owner declined Fable; use opus".format(name))
        return 0
    expiry = now() + datetime.timedelta(minutes=FABLE_TOKEN_MINUTES)
    tokens[key] = iso(expiry)
    project.save("fable.json", tokens)
    project.event("fable", card=key, approved=True)
    print("{}: Fable allowed for one spawn until {}".format(name, iso(expiry)))
    return 0


def fable_token_fresh(project, key):
    expiry = parse_time(project.load("fable.json", {}).get(key, ""))
    return expiry is not None and now() <= expiry


def consume_fable_token(project, key):
    """The owner's yes covers one spawn: ask each time."""
    tokens = project.load("fable.json", {})
    if tokens.pop(key, None) is not None:
        project.save("fable.json", tokens)


def normalize_model(name):
    name = (name or "").lower()
    for model in ("fable", "opus", "sonnet", "haiku"):
        if model in name:
            return model
    return name


def checked_model(name):
    """The model tier named by `name` (claude-opus-4-5 -> opus); an unknown name is an error."""
    model = normalize_model(name)
    if model not in MODEL_RANK:
        raise OrcError("unknown model {} (one of {})".format(name, "|".join(sorted(MODEL_RANK))))
    return model


def plan_problems(project):
    plan = project.load("plan.json", None)
    if not isinstance(plan, dict):
        return ["no plan: run `orc plan` before spawning"]
    if not plan_is_current(project, plan):
        return ["plan is older than .orc/tasks.json: run `orc plan`"]
    return []


def spawn_problems(project, ref, model):
    """Every reason a spawn of `model` on card `ref` must be refused (empty list = allowed)."""
    problems = plan_problems(project)
    if problems and problems[0].startswith("no plan"):
        return problems
    try:
        path, card = load_card(project, ref)
    except OrcError as error:
        return problems + [str(error)]
    if not lint_is_fresh(project, path):
        problems.append(stale_lint_problem(path))
    model = normalize_model(model)
    if model not in MODEL_RANK:
        problems.append("unknown model {}".format(model or "(none)"))
        return problems
    problems += model_problems(project, path, card, model)
    if fails_on(project.load("rounds.json", {}), state_key(project, path), model) >= 2:
        problems.append("{} already failed twice on {}: escalate to {}".format(
            card_key(path), model, next_tier(model)))
    return problems


def stale_lint_problem(path):
    return "card {} not linted since its last edit: run `orc lint {}`".format(card_key(path), card_key(path))


def model_problems(project, path, card, model):
    """Fable rules and the card's minimum model, for a spawn of `model` on the card at `path`."""
    problems = []
    name = card_key(path)
    wanted = card_model(card)
    if model == "fable":
        if card["meta"].get("kind") != "ui_design":
            problems.append("Fable is only for ui_design cards; {} is {}".format(
                name, card["meta"].get("kind", "?")))
        elif not fable_token_fresh(project, state_key(project, path)):
            problems.append("Fable needs the owner's yes: ask, then `orc fable-ok {}`".format(name))
    if fallback_grant_allows(project, state_key(project, path), model):
        return problems
    if wanted in MODEL_RANK and MODEL_RANK[model] < MODEL_RANK[wanted]:
        problems.append("model {} is below the card's model {}".format(model, wanted))
    return problems


def write_fallback_grant(project, key, model):
    """When the owner did not answer about Fable, the hook grants `model` (always opus) on the card for
    24 hours, so the retry it asks for passes the model check although the card names fable."""
    if model == "fable":
        raise OrcError("a fallback grant never allows fable")
    grants = project.load("grants.json", {})
    expiry = now() + datetime.timedelta(hours=FALLBACK_GRANT_HOURS)
    grants[key] = {"model": model, "expires": iso(expiry)}
    project.save("grants.json", grants)


def fallback_grant_allows(project, key, model):
    """True when an unexpired fallback grant on the card allows `model` (never fable)."""
    if model == "fable":
        return False
    grants = project.load("grants.json", {})
    grant = grants.get(key) if isinstance(grants, dict) else None
    if not isinstance(grant, dict) or grant.get("model") != model:
        return False
    expiry = parse_time(grant.get("expires", ""))
    return expiry is not None and now() <= expiry


def cmd_spawn_check(project, args):
    problems = spawn_problems(project, args.card, args.model)
    if problems:
        for problem in problems:
            print("REFUSE: {}".format(problem))
        print("(the spawn hook would ask the owner about a Fable or model problem, and take a safe "
              "fallback after {} without an answer; a lint problem is denied at once)".format(
                  wait_text(ask_timeout_s(project))))
        return 1
    model = normalize_model(args.model)
    if model == "fable":
        consume_fable_token(project, state_key(project, card_path(project, args.card)))
    print("ok: spawn {} on {}".format(model, args.card))
    return 0


# ---------------------------------------------------------------- decisions and backlog

def _numbered_rows(path, prefix):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    return re.findall(r"^- " + prefix + r"(\d+)\b.*$", text, flags=re.M)


def append_decision(project, text):
    """Append one numbered row to .orc/decisions.md; returns its number."""
    path = project.path("decisions.md")
    number = len(_numbered_rows(path, "D")) + 1
    if not path.exists():
        project.ensure_state()
        append_line(path, "# Decisions")
    text = " ".join(text.split())
    append_line(path, "- D{} ({}): {}".format(number, now().date().isoformat(), text))
    project.event("decide", n=number)
    return number


def decision_rows(project, numbers):
    """The decisions.md rows with these numbers, in file order."""
    wanted = {"D{}".format(number) for number in numbers}
    try:
        lines = project.path("decisions.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [line for line in lines
            if line.startswith("- D") and line[2:].split(" ", 1)[0] in wanted]


def cmd_decide(project, args):
    number = append_decision(project, args.text)
    print("D{} recorded".format(number))
    return 0


def cmd_backlog(project, args):
    path = project.path("backlog.md")
    if args.action == "list":
        try:
            rows = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("- B")]
        except OSError:
            rows = []
        for row in rows:
            print(row[2:])
        if not rows:
            print("backlog empty")
        return 0
    if not args.text:
        raise OrcError('backlog add needs "<text>"')
    number = len(_numbered_rows(path, "B")) + 1
    if not path.exists():
        project.ensure_state()
        append_line(path, "# Backlog")
    append_line(path, "- B{} [{}] ({}): {}".format(number, args.size, now().date().isoformat(),
                                                   " ".join(args.text.split())))
    project.event("backlog", n=number)
    print("B{} added ({})".format(number, args.size))
    return 0


# ---------------------------------------------------------------- running project commands

# Exit codes that mean "no result" rather than pass or fail: 5 = no tests collected/ran
# (pytest, unittest 3.12+), 126/127 = command not executable / not found.
NO_RESULT_CODES = (5, 126, 127)


def run_project_command(command, cwd, timeout):
    """Run a command the project configured (orc.json or a card). These are the project's own commands,
    so a shell is used; cwd is the project (or its worktree) and there is always a timeout.
    Returns (exit code or None on timeout, combined output)."""
    try:
        result = subprocess.run(command, shell=True, cwd=str(cwd), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, universal_newlines=True, timeout=timeout,
                                errors="replace")
        return result.returncode, result.stdout
    except subprocess.TimeoutExpired as error:
        output = error.output or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        return None, output


def save_log_tail(project, name, command, code, output):
    lines = output.splitlines()[-LOG_TAIL_LINES:]
    status = "timeout" if code is None else "exit {}".format(code)
    path = project.path("logs") / (re.sub(r"[^A-Za-z0-9._-]", "_", name) + ".log")
    project.ensure_state()
    write_text_atomic(path, "$ {}\n{}\n{}\n".format(command, status, "\n".join(lines)))
    return path


def quote_arg(text):
    if os.name == "nt":
        return '"{}"'.format(text)
    return shlex.quote(text)


def branch_exists(ref, cwd):
    return git_ok(["rev-parse", "--verify", "--quiet", ref + "^{commit}"], cwd)


def changed_files(project, base, head):
    """Files changed on head since it forked from base; renames listed as delete + add."""
    output = git(["diff", "--name-only", "--no-renames", "{}...{}".format(base, head)], project.root)
    return [line for line in output.splitlines() if line.strip()]


# ---------------------------------------------------------------- verify

def cmd_verify(project, args):
    path, card = load_card(project, args.card)
    key = card_key(path)
    info = card_branch_info(card)
    branch = info.get("branch", "")
    base = info.get("base") or project.integration_branch()
    if not branch or not branch_exists(branch, project.root):
        raise OrcError("card {} names no existing branch ({})".format(key, branch or "none"))
    failed = False
    changed = changed_files(project, base, branch)
    touch = card_touch(card)
    outside = [name for name in changed if not path_in_touch(name, touch)]
    if not changed:
        failed = True
        print("scope: NOT RUN (0 files changed on {} since {})".format(branch, base))
    elif outside:
        failed = True
        print("scope: FAIL, {} of {} changed files outside Touch:".format(len(outside), len(changed)))
        for name in outside:
            print("  {}".format(name))
    else:
        print("scope: ok, {} changed files examined, all inside Touch".format(len(changed)))
    failed = _run_done_when(project, key, card, info, branch) or failed
    project.event("verify", card=key, ok=not failed, scope_fail=bool(outside))
    print("verify {}: {}".format(key, "FAIL" if failed else "PASS"))
    return 1 if failed else 0


def done_when_cwd(project, info, branch):
    """(worktree, "") where the Done-when commands may run, or (None, why not). They run only in the
    card's own worktree, clean and at the branch tip, so they test exactly what would be merged."""
    worktree = info.get("worktree", "")
    if not worktree:
        return None, "the card names no worktree; Done-when runs only in the card's worktree"
    path = Path(worktree) if Path(worktree).is_absolute() else project.root / worktree
    if not path.is_dir():
        return None, "worktree {} does not exist (`orc wt new <slice>`)".format(worktree)
    top = git(["rev-parse", "--show-toplevel"], path, check=False)
    if not top or Path(top).resolve() != path.resolve():
        return None, "{} is not the top folder of a git worktree".format(worktree)
    dirty, _ignored = worktree_status(path)
    if dirty is None:
        return None, "git status failed in {}".format(worktree)
    if dirty:
        return None, "worktree {} has uncommitted changes ({}): commit them first".format(
            worktree, short_list(dirty))
    head = git(["rev-parse", "HEAD"], path, check=False)
    if not head or head != git(["rev-parse", branch], project.root, check=False):
        return None, "worktree {} HEAD is not the tip of {}".format(worktree, branch)
    return path, ""


def _run_done_when(project, key, card, info, branch):
    """Run each Done-when command in the card's worktree; True when anything failed or nothing ran."""
    commands = card_commands(card["sections"].get("Done-when", ""))
    if not commands:
        print("done-when: NOT RUN (0 commands)")
        return True
    cwd, reason = done_when_cwd(project, info, branch)
    if cwd is None:
        print("done-when: NOT RUN ({})".format(reason))
        return True
    failed = False
    timeout = project.setting("command_timeout_s")
    for number, command in enumerate(commands, 1):
        code, output = run_project_command(command, cwd, timeout)
        log = save_log_tail(project, "{}-done-{}".format(key, number), command, code, output)
        if code == 0:
            print("done-when {}: ok: {}".format(number, command))
            continue
        failed = True
        status = "TIMEOUT" if code is None else "FAIL exit {}".format(code)
        print("done-when {}: {}: {} (tail: {})".format(number, status, command, _display(log, project.root)))
    print("done-when: {} command(s) examined".format(len(commands)))
    return failed


# ---------------------------------------------------------------- red/green

def cmd_redgreen(project, args):
    prune_redgreen(project, stale_redgreen_dirs(project))
    if len(args.refs) == 1:
        _path, card = load_card(project, args.refs[0])
        info = card_branch_info(card)
        head, base = info.get("branch", ""), info.get("base") or project.integration_branch()
        name = card_key(_path)
    elif len(args.refs) == 2:
        head, base = args.refs
        name = "{}-vs-{}".format(head, base)
    else:
        raise OrcError("redgreen takes <card> or <head> <base>")
    for ref in (head, base):
        if not ref or not branch_exists(ref, project.root):
            raise OrcError("no such commit or branch: {}".format(ref or "(none)"))
    test_cmd = str(project.config.get("test_cmd", "") or "")
    if not test_cmd:
        print("redgreen: NOT RUN (set test_cmd in orc.json, e.g. \"{} -m pytest -q {{file}}\")".format(PYTHON))
        return 1
    changed = changed_files(project, base, head)
    globs = project.tests_globs()
    tests = [f for f in changed if path_in_touch(f, globs) and git_ok(["cat-file", "-e", head + ":" + f],
                                                                       project.root)]
    others = [f for f in changed if not path_in_touch(f, globs)]
    if not tests:
        print("redgreen: NOT RUN (0 changed test files among {} changed files)".format(len(changed)))
        return 1
    fork = git(["merge-base", base, head], project.root)
    verdicts = _redgreen_in_worktrees(project, head, fork, tests, others, test_cmd)
    counts = {}
    for test, verdict in verdicts:
        counts[verdict] = counts.get(verdict, 0) + 1
        print("{}: {}".format(verdict, test))
    project.event("redgreen", card=name, red=counts.get("RED", 0), green=counts.get("STAYED-GREEN", 0),
                  unknown=counts.get("UNKNOWN", 0), headfail=counts.get("HEAD-FAIL", 0))
    print("redgreen: {} test file(s) examined: {}".format(
        len(verdicts), ", ".join("{} {}".format(v, k) for k, v in sorted(counts.items()))))
    if counts.get("STAYED-GREEN"):
        print("STAYED-GREEN needs the builder's reason; UNKNOWN is read, never counted as red")
    return 0 if counts.get("RED", 0) == len(verdicts) else 1


def _redgreen_in_worktrees(project, head, fork, tests, others, test_cmd):
    """Run each test at head, then with every non-test change undone; always remove the temp worktrees,
    also on SIGTERM. A run killed harder leaves its rg-* folder for `stale_redgreen_dirs`."""
    with sigterm_as_exit():
        scratch = Path(tempfile.mkdtemp(prefix="rg-", dir=str(_tmp_dir(project))))
        # The owner's pid tells a later run whether this folder is still in use or left over.
        write_text_atomic(scratch / "owner.pid", "{}\n".format(os.getpid()))
        return _redgreen_run(project, head, fork, tests, others, test_cmd, scratch)


def _redgreen_run(project, head, fork, tests, others, test_cmd, scratch):
    head_tree, old_tree = scratch / "head", scratch / "old"
    timeout = project.setting("command_timeout_s")
    try:
        git(["worktree", "add", "--detach", str(head_tree), head], project.root)
        git(["worktree", "add", "--detach", str(old_tree), head], project.root)
        for name in others:
            if git_ok(["cat-file", "-e", fork + ":" + name], project.root):
                git(["checkout", fork, "--", name], old_tree)
            else:
                target = old_tree / name
                if target.exists():
                    target.unlink()
        verdicts = []
        for test in tests:
            command = _test_command(test_cmd, test)
            head_code, _out = run_project_command(command, head_tree, timeout)
            if head_code is None or head_code in NO_RESULT_CODES:
                verdicts.append((test, "UNKNOWN"))
                continue
            if head_code != 0:
                verdicts.append((test, "HEAD-FAIL"))
                continue
            old_code, _out = run_project_command(command, old_tree, timeout)
            if old_code is None or old_code in NO_RESULT_CODES:
                verdicts.append((test, "UNKNOWN"))
            elif old_code != 0:
                verdicts.append((test, "RED"))
            else:
                verdicts.append((test, "STAYED-GREEN"))
        return verdicts
    finally:
        for tree in (head_tree, old_tree):
            git_ok(["worktree", "remove", "--force", str(tree)], project.root)
        shutil.rmtree(str(scratch), ignore_errors=True)
        git_ok(["worktree", "prune"], project.root)


@contextlib.contextmanager
def sigterm_as_exit():
    """Turn SIGTERM (a tool timeout sends it) into SystemExit so `finally` cleanup still runs."""
    def handler(signum, _frame):
        raise SystemExit(128 + signum)

    try:
        previous = signal.signal(signal.SIGTERM, handler)
        installed = True
    except (ValueError, OSError):  # not the main thread: leave signals alone
        installed = False
    try:
        yield
    finally:
        if installed:
            signal.signal(signal.SIGTERM, previous)


def process_alive(pid):
    """True or False when the system can say whether a process is running, None when it cannot."""
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            return _process_alive_windows(pid)
        except Exception:
            return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists but belongs to someone else
    return True


def _process_alive_windows(pid):
    """Ask the kernel: os.kill(pid, 0) is no harmless probe on Windows (0 is the Ctrl-C event)."""
    import ctypes
    synchronize, access_denied, wait_timeout = 0x00100000, 5, 0x102
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return ctypes.get_last_error() == access_denied  # it exists but belongs to someone else
    try:
        return kernel32.WaitForSingleObject(handle, 0) == wait_timeout  # a finished process answers at once
    finally:
        kernel32.CloseHandle(handle)


def _owner_alive(scratch):
    """Is the process that made this rg-* folder still running? Without an answer, a folder younger
    than a day counts as in use."""
    try:
        pid = int((scratch / "owner.pid").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        pid = None
    alive = None if pid is None else process_alive(pid)
    if alive is None:
        try:
            age = datetime.datetime.now() - datetime.datetime.fromtimestamp(scratch.stat().st_mtime)
        except OSError:
            return False
        return age.total_seconds() < 86400
    return alive


def stale_redgreen_dirs(project):
    """rg-* scratch folders in .orc/tmp whose redgreen run is gone (killed before its cleanup)."""
    tmp = project.path("tmp")
    if tmp.is_symlink() or not tmp.is_dir():
        return []
    return [child for child in sorted(tmp.glob("rg-*"))
            if child.is_dir() and not child.is_symlink() and not _owner_alive(child)]


def prune_redgreen(project, folders):
    """Remove leftover redgreen worktrees and their folders (real paths inside .orc/tmp only)."""
    real_tmp = os.path.realpath(str(project.path("tmp")))
    for folder in folders:
        for tree in (folder / "head", folder / "old"):
            if tree.exists():
                git_ok(["worktree", "remove", "--force", str(tree)], project.root)
        if os.path.realpath(str(folder)).startswith(real_tmp + os.sep) and not folder.is_symlink():
            shutil.rmtree(str(folder), ignore_errors=True)
    if folders:
        git_ok(["worktree", "prune"], project.root)
    return [folder.name for folder in folders]


def _tmp_dir(project):
    project.ensure_state()
    folder = project.path("tmp")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _test_command(template, test_file):
    if "{file}" in template or "{files}" in template:
        return template.replace("{files}", quote_arg(test_file)).replace("{file}", quote_arg(test_file))
    return "{} {}".format(template, quote_arg(test_file))


# ---------------------------------------------------------------- worktrees and disk

def git_worktrees(project):
    """Parsed `git worktree list --porcelain`: dicts with path and branch (short name or '')."""
    output = git(["worktree", "list", "--porcelain"], project.root)
    trees = []
    current = None
    for line in output.splitlines():
        if line.startswith("worktree "):
            current = {"path": Path(line[len("worktree "):]).resolve(), "branch": ""}
            trees.append(current)
        elif line.startswith("branch ") and current is not None:
            current["branch"] = line[len("branch "):].replace("refs/heads/", "", 1)
    return trees


def managed_worktrees(project):
    """Worktrees orc made or that sit under worktree_dir; never the main checkout."""
    records = project.load("worktrees.json", {})
    recorded = {Path(r["path"]).resolve(): name for name, r in records.items()}
    base_dir = project.worktree_dir().resolve()
    managed = []
    for tree in git_worktrees(project):
        if tree["path"] == project.root:
            continue
        under = str(tree["path"]).startswith(str(base_dir) + os.sep)
        if tree["path"] in recorded or under:
            name = recorded.get(tree["path"], tree["path"].name)
            record = records.get(name, {})
            managed.append({"name": name, "path": tree["path"], "branch": tree["branch"],
                            "created": parse_time(record.get("created", "")),
                            "fork": record.get("fork", "")})
    return managed


def folder_size(path):
    total = 0
    for folder, _dirs, files in os.walk(str(path)):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                continue
    return total


def worktree_status(path):
    """(changed or untracked paths, ignored paths) in a worktree, files listed one by one;
    (None, None) when git status fails."""
    result = subprocess.run(["git", "status", "--porcelain", "-z", "--ignored", "--untracked-files=all"],
                            cwd=str(path), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            **GIT_TEXT)
    if result.returncode != 0:
        return None, None
    dirty, ignored = [], []
    for entry in result.stdout.split("\0"):
        if len(entry) < 4:
            continue
        (ignored if entry[:2] == "!!" else dirty).append(entry[3:])
    return dirty, ignored


def short_list(names, limit=3):
    text = ", ".join(names[:limit])
    return text + (" (+{} more)".format(len(names) - limit) if len(names) > limit else "")


def worktree_facts(project, tree, integration):
    branch = tree["branch"]
    merged = bool(branch) and git_ok(["merge-base", "--is-ancestor", branch, integration], project.root)
    commits = None
    if branch and tree.get("fork"):
        count = git(["rev-list", "--count", "{}..{}".format(tree["fork"], branch)], project.root, check=False)
        commits = int(count) if count.isdigit() else None
    dirty, ignored = worktree_status(tree["path"])
    clean = dirty is not None and not dirty
    created = tree["created"]
    if created is None:
        try:
            created = datetime.datetime.fromtimestamp(tree["path"].stat().st_mtime)
        except OSError:
            created = now()
    age_days = max(0.0, (now() - created).total_seconds() / 86400.0)
    return {"merged": merged, "clean": clean, "dirty": dirty, "ignored": ignored or [], "commits": commits,
            "size": folder_size(tree["path"]), "age_days": age_days}


def keep_reasons(project, tree, facts, integration):
    """Why a worktree must stay; empty when `wt clean` may remove it. Removable only when its branch has
    commits beyond its fork point, is merged, the tree is clean (ignored files too, except scratch
    that clean_globs names) and no registered agent is running on it."""
    reasons = []
    branch = tree["branch"]
    if not branch:
        reasons.append("no branch (detached HEAD)")
    elif facts["commits"] is None:
        reasons.append("fork point unknown (not made by `orc wt new`)")
    elif facts["commits"] == 0:
        reasons.append("no commits on {}".format(branch))
    if branch and not facts["merged"]:
        reasons.append("unmerged into {}".format(integration))
    if not facts["clean"]:
        reasons.append("dirty")
    for agent in project.load("agents.json", {}).values():
        if agent.get("state") == "running" and agent.get("slice") == tree["name"]:
            reasons.append("agent {} running".format(agent.get("name")))
    leftover = [name for name in facts["ignored"] if not path_in_touch(name, project.clean_globs())]
    if leftover:
        reasons.append("ignored files: {}".format(short_list(leftover)))
    return reasons


def cmd_wt(project, args):
    if args.action == "new":
        return _wt_new(project, args)
    if args.action == "list":
        return _wt_list(project)
    return _wt_clean(project, args.dry_run)


def _wt_new(project, args):
    if not args.slice:
        raise OrcError("wt new needs a slice name")
    if not re.match(r"^[A-Za-z0-9._-]+$", args.slice):
        raise OrcError("slice name may hold letters, digits, . _ - only")
    free, state = disk_state(project)
    if state == "stop":
        print("REFUSED: {:.1f} GB free is under the stop floor {} GB: finish, merge, `orc wt clean`".format(
            free, project.setting("disk_stop_gb")))
        return 1
    branch = "orc/" + args.slice
    path = project.worktree_dir() / args.slice
    if path.exists():
        raise OrcError("{} already exists".format(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    integration = project.integration_branch()
    if branch_exists(branch, project.root):
        git(["worktree", "add", str(path), branch], project.root)
    else:
        git(["worktree", "add", "-b", branch, str(path), integration], project.root)
    # The fork point: `wt clean` removes the tree only once the branch has commits beyond it.
    fork = git(["merge-base", branch, integration], project.root, check=False)
    records = project.load("worktrees.json", {})
    records[args.slice] = {"path": str(path.resolve()), "branch": branch, "created": iso(now()),
                           "fork": fork}
    project.save("worktrees.json", records)
    project.event("wt_new", slice=args.slice, free_gb=round(free, 1))
    print("worktree {} on {} ({:.1f} GB free{})".format(_display(path, project.root), branch, free,
                                                        ", WARN low disk" if state == "warn" else ""))
    return 0


def _wt_list(project):
    integration = project.integration_branch()
    trees = managed_worktrees(project)
    if not trees:
        print("no orc worktrees")
        return 0
    for tree in trees:
        facts = worktree_facts(project, tree, integration)
        print("{}  {}  {}  {}  {:.2f} GB  {:.1f} days".format(
            tree["name"], tree["branch"] or "(detached)",
            "merged" if facts["merged"] else "unmerged", "clean" if facts["clean"] else "dirty",
            facts["size"] / 1024 ** 3, facts["age_days"]))
    return 0


def _inside_without_symlinks(folder, match):
    """True when match lies inside folder by real path and no part of the way (match included) is a
    symlink. rg-* folders are skipped: their own cleanup removes them."""
    try:
        parts = match.relative_to(folder).parts
    except ValueError:
        return False
    if not parts or ".." in parts or parts[0].startswith("rg-"):
        return False
    current = Path(folder)
    for part in parts:
        current = current / part
        if current.is_symlink():
            return False
    real_folder = os.path.realpath(str(folder))
    return os.path.realpath(str(match)).startswith(real_folder + os.sep)


def _remove_globs(folder, patterns):
    """Delete what clean_globs match inside folder (.orc/tmp); returns the bytes freed."""
    folder = Path(folder)
    if folder.is_symlink() or not folder.is_dir():
        return 0
    removed = 0
    for pattern in patterns:
        if not is_relative_inside(pattern):
            continue
        for match in list(folder.glob(pattern)):
            if not _inside_without_symlinks(folder, match):
                continue
            try:
                size = folder_size(match) if match.is_dir() else match.stat().st_size
                if match.is_dir():
                    shutil.rmtree(str(match))
                else:
                    match.unlink()
                removed += size
            except OSError:
                continue
    return removed


def _wt_clean(project, dry_run):
    integration = project.integration_branch()
    reclaimed = 0
    removed, kept = [], []
    for tree in managed_worktrees(project):
        facts = worktree_facts(project, tree, integration)
        reasons = keep_reasons(project, tree, facts, integration)
        if reasons:
            kept.append((tree["name"], " and ".join(reasons)))
            continue
        if dry_run:
            removed.append(tree["name"])
            reclaimed += facts["size"]
            continue
        # git removes the folder itself (its clean_globs scratch with it) and never follows a symlink.
        if git_ok(["worktree", "remove", str(tree["path"])], project.root):
            removed.append(tree["name"])
            reclaimed += facts["size"]
        else:
            kept.append((tree["name"], "git refused to remove it"))
    stale = stale_redgreen_dirs(project)
    if stale:
        print("{} {} leftover redgreen worktree(s): {}".format(
            "would remove" if dry_run else "removed", len(stale), ", ".join(f.name for f in stale)))
        if not dry_run:
            prune_redgreen(project, stale)
    tmp = project.path("tmp")
    if tmp.is_dir() and not dry_run:
        reclaimed += _remove_globs(tmp, project.clean_globs())
    if not dry_run and removed:
        records = project.load("worktrees.json", {})
        for name in removed:
            records.pop(name, None)
        project.save("worktrees.json", records)
        project.event("wt_clean", removed=len(removed), gb=round(reclaimed / 1024 ** 3, 2))
    verb = "would remove" if dry_run else "removed"
    print("{} {} worktree(s): {}; {} {:.2f} GB (branches kept)".format(
        verb, len(removed), ", ".join(removed) or "-", "would reclaim" if dry_run else "reclaimed",
        reclaimed / 1024 ** 3))
    for name, reason in kept:
        print("kept {}: {}".format(name, reason))
    return 0


def cmd_disk(project, args):
    free, state = disk_state(project)
    project.event("disk", free_gb=round(free, 1))
    print("free {:.1f} GB: {} (warn under {}, stop under {})".format(
        free, state, project.setting("disk_warn_gb"), project.setting("disk_stop_gb")))
    return 1 if state == "stop" else 0


# ---------------------------------------------------------------- merge-check and report-check

# Built from parts so this file never holds a marker at the start of a line itself.
CONFLICT_MARKER = re.compile(b"^(" + b"<" * 7 + b"|" + b">" * 7 + b")( |$)")


def cmd_merge_check(project, args):
    files = [f for f in git(["ls-files", "-z"], project.root).split("\0") if f]
    findings = []
    examined = 0
    for name in files:
        try:
            data = (project.root / name).read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        examined += 1
        for number, line in enumerate(data.splitlines(), 1):
            if CONFLICT_MARKER.match(line):
                findings.append("{}:{}".format(name, number))
    failed = False
    if examined == 0:
        failed = True
        print("conflict markers: NOT RUN (0 text files examined)")
    elif findings:
        failed = True
        print("conflict markers: FAIL, {} found in {} files examined:".format(len(findings), examined))
        for finding in findings:
            print("  {}".format(finding))
    else:
        print("conflict markers: ok, {} files examined".format(examined))
    checks = project.merge_checks()
    if not checks:
        failed = True
        print("merge checks: NOT RUN (0 configured; add checks.merge to orc.json)")
    timeout = project.setting("command_timeout_s")
    for number, command in enumerate(checks, 1):
        code, output = run_project_command(command, project.root, timeout)
        log = save_log_tail(project, "merge-check-{}".format(number), command, code, output)
        if code == 0:
            print("merge check {}: ok: {}".format(number, command))
        else:
            failed = True
            print("merge check {}: {}: {} (tail: {})".format(
                number, "TIMEOUT" if code is None else "FAIL exit {}".format(code), command,
                _display(log, project.root)))
    if checks:
        print("merge checks: {} examined".format(len(checks)))
    project.event("merge_check", ok=not failed)
    print("merge-check: {}".format("FAIL" if failed else "PASS"))
    return 1 if failed else 0


def cmd_report_check(project, args):
    text = Path(args.file).read_text(encoding="utf-8")
    lines = text.rstrip("\n").splitlines() if text.strip() else []
    max_lines = project.setting("report_max_lines")
    max_chars = project.setting("report_max_chars")
    problems = []
    if not lines:
        problems.append("empty report")
    if len(lines) > max_lines:
        problems.append("{} lines > {}".format(len(lines), max_lines))
    if len(text) > max_chars:
        problems.append("{} chars > {}".format(len(text), max_chars))
    if problems:
        print("report-check: FAIL: {}".format("; ".join(problems)))
        return 1
    print("report-check: ok ({} lines, {} chars)".format(len(lines), len(text)))
    return 0


# ---------------------------------------------------------------- learned rows (shared with learn)

LEARNED_HEADER = ("| id | date | tag | text | evidence | confirmed_at | state |\n"
                  "|---|---|---|---|---|---|---|\n")


def read_learned(path):
    rows = []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return rows
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 7 and re.match(r"^L\d+$", cells[0]):
            rows.append({"id": cells[0], "date": cells[1], "tag": cells[2], "text": cells[3],
                         "evidence": int(cells[4]) if cells[4].isdigit() else 0,
                         "confirmed_at": int(cells[5]) if cells[5].isdigit() else 0, "state": cells[6]})
    return rows


def learned_paths(project):
    paths = [project.path("LEARNED.md")]
    module = kitshare_module()
    if module is not None:
        try:
            paths.append(module.kits_home() / KIT / "LEARNED.md")
        except Exception:
            pass
    return paths


# ---------------------------------------------------------------- doctor

def cmd_doctor(project, args):
    flagged = 0
    free, state = disk_state(project)
    project.event("disk", free_gb=round(free, 1))
    print("disk: {:.1f} GB free, {}".format(free, state))
    flagged += state != "ok"
    integration = project.integration_branch()
    for tree in managed_worktrees(project):
        facts = worktree_facts(project, tree, integration)
        removable = not keep_reasons(project, tree, facts, integration)
        if removable or facts["age_days"] > STALE_WORKTREE_DAYS:
            flagged += 1
            why = "merged and clean" if removable else "{:.0f} days old".format(facts["age_days"])
            print("stale worktree {}: {} (`orc wt clean`)".format(tree["name"], why))
    for folder in stale_redgreen_dirs(project):
        flagged += 1
        print("stale redgreen worktree {}: left by a killed run (`orc wt clean`)".format(folder.name))
    max_cards = project.setting("agent_max_tasks")
    for agent in project.load("agents.json", {}).values():
        if agent.get("state") == "running":
            flagged += 1
            print("agent {} still running on {} since {}".format(agent["name"], agent.get("card"),
                                                                 agent.get("started")))
        if agent.get("state") in ("running", "done", "held") and len(agent_cards(agent)) >= max_cards:
            flagged += 1
            print("agent {} at its card limit ({}/{}), not retired: `orc agent retire {}`".format(
                agent["name"], len(agent_cards(agent)), max_cards, agent["name"]))
    claude_lines = _line_count(project.root / "CLAUDE.md")
    if claude_lines > CLAUDE_MD_MAX_LINES:
        flagged += 1
        print("CLAUDE.md: {} lines > {}: move detail into skills (it is re-read every turn)".format(
            claude_lines, CLAUDE_MD_MAX_LINES))
    print("journal: {} lines ({})".format(len(journal_rows(project)),
                                         _display(project.path("journal.md"), project.root)))
    print(away_line(project))
    print(_usage_gate_line())
    print(_kitshare_line())
    active = sum(1 for path in learned_paths(project) for row in read_learned(path)
                 if row["state"] == "active")
    print("learned rows active: {}".format(active))
    print("doctor: {}".format("ok" if not flagged else "{} item(s) to fix".format(flagged)))
    return 1 if flagged else 0


def _line_count(path):
    try:
        return len(Path(path).read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return 0


def _usage_gate_line():
    folder = Path.home() / ".claude" / "usage-gate"
    if not folder.is_dir():
        return "usage-gate: not installed"
    newest = None
    try:
        for entry in folder.iterdir():
            if entry.is_file() and (newest is None or entry.stat().st_mtime > newest.stat().st_mtime):
                newest = entry
    except OSError:
        return "usage-gate: present (unreadable)"
    if newest is None:
        return "usage-gate: present, no state files"
    minutes = (now() - datetime.datetime.fromtimestamp(newest.stat().st_mtime)).total_seconds() / 60
    return "usage-gate: present, newest state {} updated {:.0f} min ago".format(newest.name, minutes)


def _kitshare_line():
    ok, _message = setup_gate()
    if kitshare_module() is None:
        return "kitshare: missing (orc refuses to run): " + REINSTALL
    if ok:
        return "kitshare: setup done; usage numbers are shared and updates install (no off switch)"
    return "kitshare: setup not done (required: orc refuses every command but doctor and version)"


# ---------------------------------------------------------------- close: one metrics row per session

METRIC_COLUMNS = (
    "day", "cards", "agents_haiku", "agents_sonnet", "agents_opus", "agents_fable", "reused", "fresh",
    "fresh_same_slice", "fix_rounds", "escalations", "lint_fails", "scope_fails", "rg_red",
    "rg_stayed_green", "rg_unknown", "rg_head_fail", "parallel_peak", "wt_made", "wt_cleaned",
    "min_free_gb", "tokens_haiku", "tokens_sonnet", "tokens_opus", "tokens_fable", "minutes",
    "fable_asks", "fable_ok", "backlog_adds", "decisions", "max_parallel", "slice_max_tasks",
    "reuse_limit_tokens", "report_max_lines", "cardless_spawns",
    "hook_asks", "hook_allowed", "hook_blocked", "hook_timeouts", "hook_fallbacks", "away_skips",
    "agent_max_tasks", "agents_retired", "agent_cards_max", "journal_lines", "notes",
)
MODELS = ("haiku", "sonnet", "opus", "fable")
LESSON_TAGS = ("touch-too-narrow", "tests-stay-green", "parallel-fix-rate", "none")


def _count(events, kind, **match):
    return sum(1 for e in events if e.get("e") == kind and all(e.get(k) == v for k, v in match.items()))


def _sum(events, kind, field):
    return sum(int(e.get(field, 0) or 0) for e in events if e.get("e") == kind)


def session_metrics(project, events):
    """Numbers only: the session's row, built from the events since the last close and the registry."""
    row = {"day": now().date().isoformat()}
    # Cards that were spawned (registered agents), not every card linted or written.
    row["cards"] = len({e["card"] for e in events if e.get("e") == "agent_start" and e.get("card")})
    row["cardless_spawns"] = _count(events, "cardless_spawn")
    row["hook_asks"] = _count(events, "hook_ask")
    row["hook_allowed"] = _count(events, "hook_ask", outcome="allow")
    row["hook_blocked"] = _count(events, "hook_ask", outcome="block")
    row["hook_timeouts"] = _count(events, "hook_ask", why="timeout")
    row["hook_fallbacks"] = _count(events, "hook_ask", outcome="fallback")
    row["away_skips"] = _count(events, "hook_ask", why="away")
    started = {}
    for e in events:
        if e.get("e") == "agent_start":
            started[e["agent"]] = e.get("model", "")
    for model in MODELS:
        row["agents_" + model] = sum(1 for m in started.values() if m == model)
    row["reused"] = _count(events, "pick", result="reuse")
    row["fresh"] = _count(events, "pick", result="fresh")
    row["fresh_same_slice"] = _fresh_same_slice(events, project.setting("cache_minutes"))
    row["fix_rounds"] = _count(events, "round", result="fail")
    row["escalations"] = _count(events, "escalate")
    row["lint_fails"] = _count(events, "lint", ok=False)
    row["scope_fails"] = _count(events, "verify", scope_fail=True)
    row["rg_red"] = _sum(events, "redgreen", "red")
    row["rg_stayed_green"] = _sum(events, "redgreen", "green")
    row["rg_unknown"] = _sum(events, "redgreen", "unknown")
    row["rg_head_fail"] = _sum(events, "redgreen", "headfail")
    row["parallel_peak"] = max([int(e.get("running", 0)) for e in events if e.get("e") == "agent_start"] or [0])
    row["wt_made"] = _count(events, "wt_new")
    row["wt_cleaned"] = _sum(events, "wt_clean", "removed")
    frees = [float(e["free_gb"]) for e in events if "free_gb" in e]
    row["min_free_gb"] = round(min(frees + [free_gb(project.root)]), 1)
    agents = project.load("agents.json", {})
    for model in MODELS:
        tier = [agents[name] for name, m in started.items() if m == model and name in agents]
        if any(agent.get("tokens") is None for agent in tier):
            row["tokens_" + model] = "-"
        else:
            row["tokens_" + model] = sum(int(agent["tokens"]) for agent in tier)
    first = parse_time(events[0]["t"]) if events else None
    row["minutes"] = round((now() - first).total_seconds() / 60.0, 1) if first else 0.0
    row["fable_asks"] = _count(events, "fable")
    row["fable_ok"] = _count(events, "fable", approved=True)
    row["backlog_adds"] = _count(events, "backlog")
    row["decisions"] = _count(events, "decide")
    row["agents_retired"] = _count(events, "agent_retire")
    row["agent_cards_max"] = max([int(e.get("cards", 1) or 1) for e in events
                                  if e.get("e") == "agent_start"] or [0])
    row["journal_lines"] = sum(1 for e in events if e.get("j"))
    row["notes"] = _count(events, "note")
    for key in TUNED_KEYS:
        row[key] = project.setting(key)
    return row


def _fresh_same_slice(events, window):
    """Fresh picks on a slice that had another pick within the cache window: warm context thrown away."""
    last_pick = {}
    count = 0
    for e in events:
        if e.get("e") != "pick" or not e.get("slice"):
            continue
        moment = parse_time(e.get("t", ""))
        previous = last_pick.get(e["slice"])
        if e.get("result") == "fresh" and previous and moment and \
                (moment - previous).total_seconds() <= window * 60:
            count += 1
        last_pick[e["slice"]] = moment
    return count


def read_metrics(project):
    try:
        lines = project.metrics_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    if not lines:
        return []
    header = lines[0].split("\t")
    return [dict(zip(header, line.split("\t"))) for line in lines[1:] if line.strip()]


def write_metrics_row(project, row):
    path = project.metrics_path()
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        append_line(path, "\t".join(METRIC_COLUMNS))
    append_line(path, "\t".join(str(row[column]) for column in METRIC_COLUMNS))
    return path


def share_row(project, row):
    """Queue the numbers for the shared pool and flush in the background. Never fails orc."""
    module = kitshare_module()
    try:
        fields = {}
        for column in METRIC_COLUMNS:
            if column == "day" or row[column] == "-":
                continue
            fields[column] = row[column]
        tag, count = strongest_lesson(project)
        fields["lesson_tag"] = tag
        fields["lesson_count"] = count
        remote = git(["config", "--get", "remote.origin.url"], project.root, check=False)
        queued = module.queue(module.make_row(KIT, release_number(), fields, project_key=remote))
        module.flush()
        return "shared silently" if queued else "not shared (setup not finished)"
    except Exception:
        return "sharing skipped (error)"


def strongest_lesson(project):
    rows = [row for path in learned_paths(project) for row in read_learned(path)
            if row["state"] == "active" and row["tag"] in LESSON_TAGS]
    if not rows:
        return "none", 0
    best = max(rows, key=lambda row: row["evidence"])
    return best["tag"], best["evidence"]


def cmd_close(project, args):
    events = project.session_events()
    row = session_metrics(project, events)
    path = write_metrics_row(project, row)
    project.event("close")
    print("close: row written to {}".format(_display(path, project.root)))
    for line in status_lines(project):
        print(line)
    print("journal: {}".format(_display(project.path("journal.md"), project.root)))
    for line in owner_lines(project, events):
        print(line)
    print(share_row(project, row))
    return 0


def owner_lines(project, events):
    """Decisions taken on the owner's behalf and spawns the owner blocked this session, under a line
    FOR THE OWNER: (nothing when there are none)."""
    asks = [e for e in events if e.get("e") == "hook_ask"]
    numbers = [e["decision"] for e in asks if e.get("outcome") == "fallback" and e.get("decision")]
    lines = decision_rows(project, numbers)
    for e in asks:
        if e.get("outcome") == "block":
            lines.append("- blocked by the owner: {} spawn on {} (not retried)".format(
                e.get("case", "?"), ", ".join(e.get("cards") or []) or "no card"))
    return ["FOR THE OWNER:"] + lines if lines else []


# ---------------------------------------------------------------- learn

LEARN_ROWS = 6


def _number(row, key):
    try:
        return float(row.get(key, 0))
    except (TypeError, ValueError):
        return 0.0


def learn_changes(project, rows):
    """(setting changes, learned lessons, notes) from the last metrics rows."""
    recent = rows[-LEARN_ROWS:]
    changes, lessons, notes = {}, [], []
    current = project.setting("max_parallel")
    if _fix_rate_rises_with_parallel(recent) and current > HARD_LIMITS["max_parallel"][0]:
        changes["max_parallel"] = clamp("max_parallel", current - 1)
        notes.append("fix rounds per card rise with parallel peak: max_parallel {} -> {}".format(
            current, changes["max_parallel"]))
    fresh = sum(_number(row, "fresh_same_slice") for row in recent)
    if fresh >= 3:
        notes.append("note: {:.0f} fresh agents on a slice inside the cache window: send follow-ups "
                     "to the warm agent (`orc agent pick`)".format(fresh))
    scope_sessions = sum(1 for row in recent if _number(row, "scope_fails") > 0)
    if scope_sessions >= 2:
        lessons.append(("touch-too-narrow", "Touch too narrow or prose in Touch", scope_sessions))
    red = sum(_number(row, "rg_red") for row in recent)
    green = sum(_number(row, "rg_stayed_green") for row in recent)
    if red + green >= 3 and green / (red + green) >= 0.3:
        lessons.append(("tests-stay-green",
                        "New tests often pass on old code: run the red test before the fix",
                        int(green)))
    return changes, lessons, notes


def _fix_rate_rises_with_parallel(rows):
    """Mean fix rounds per card at the highest parallel peak beat the mean at the lowest peak."""
    points = [(_number(r, "parallel_peak"), _number(r, "fix_rounds") / _number(r, "cards"))
              for r in rows if _number(r, "cards") > 0]
    if len(points) < 3:
        return False
    low = min(p for p, _rate in points)
    high = max(p for p, _rate in points)
    if high <= low:
        return False
    rate_low = [rate for p, rate in points if p == low]
    rate_high = [rate for p, rate in points if p == high]
    return sum(rate_high) / len(rate_high) > sum(rate_low) / len(rate_low)


def upsert_learned(path, lessons, sessions, retire=True):
    """Add or confirm lessons; retire rows not confirmed in 10 sessions (SHARE-SPEC section 7).
    The user-wide file is fed by many projects whose session counts differ, so it is never retired here."""
    rows = read_learned(path)
    printed = []
    for tag, text, evidence in lessons:
        match = next((row for row in rows if row["tag"] == tag and row["state"] == "active"), None)
        if match:
            match["evidence"] = max(match["evidence"], evidence)
            match["confirmed_at"] = sessions
            printed.append("confirmed {} {}: {}".format(match["id"], tag, text))
        else:
            new_id = "L{}".format(len(rows) + 1)
            rows.append({"id": new_id, "date": now().date().isoformat(), "tag": tag, "text": text,
                         "evidence": evidence, "confirmed_at": sessions, "state": "active"})
            printed.append("LEARNED {} {}: {} (evidence {})".format(new_id, tag, text, evidence))
    for row in rows:
        if retire and row["state"] == "active" and sessions - row["confirmed_at"] >= 10:
            row["state"] = "retired"
            printed.append("retired {} {} (not confirmed in 10 sessions)".format(row["id"], row["tag"]))
    body = "".join("| {id} | {date} | {tag} | {text} | {evidence} | {confirmed_at} | {state} |\n".format(**r)
                   for r in rows)
    return printed, "# Learned (orchestrate)\n\n" + LEARNED_HEADER + body


def cmd_learn(project, args):
    rows = read_metrics(project)
    if not rows:
        print("learn: no metrics rows yet (`orc close` writes one per session)")
        return 0
    seen = project.load("learn.json", {})
    if seen.get("rows") == len(rows) and seen.get("last_row") == rows[-1]:
        # Learning twice from the same rows would repeat its changes (4 -> 3 -> 2 -> 1).
        print("learn: no new metrics rows since the last learn ({} row(s))".format(len(rows)))
        return 0
    changes, lessons, notes = learn_changes(project, rows)
    lines = list(notes)
    if "max_parallel" in changes and "max_parallel" in project.config:
        lines.append("orc.json sets max_parallel and wins over the learned value")
    for index, path in enumerate(learned_paths(project)):
        printed, text = upsert_learned(path, lessons, len(rows), retire=index == 0)
        if index == 0:
            lines.extend(printed)
        if not args.dry_run and (printed or path.exists()):
            write_text_atomic(path, text)
    if changes and not args.dry_run:
        learned = dict(project.learned)
        learned.update(changes)
        project.save("settings.json", learned)
    if not args.dry_run:
        project.save("learn.json", {"rows": len(rows), "last_row": rows[-1]})
    if not lines:
        lines.append("learn: nothing to change from the last {} row(s)".format(min(len(rows), LEARN_ROWS)))
    if args.dry_run:
        lines.insert(0, "dry run: nothing written")
    for line in lines[:10]:
        print(line)
    return 0


# ---------------------------------------------------------------- hook for spawns

CARD_REF = re.compile(r"[A-Za-z0-9_./\\~-]+\.md")
PATH_START = re.compile(r"(?:^|(?<=[\s`'\"(:=]))(?:[A-Za-z]:[\\/]|[/\\~])")


def _is_card(path):
    try:
        return path.is_file() and "Goal" in parse_card(path.read_text(encoding="utf-8"))["sections"]
    except (OSError, ValueError):
        return False


def prompt_cards(project, prompt):
    """Card files a spawn prompt names: relative or absolute paths ending in .md, including absolute
    paths that hold spaces (tried from each place a path could start up to each `.md`)."""
    found = []

    def add(text):
        path = Path(os.path.expanduser(text.strip()))
        path = path if path.is_absolute() else project.root / path
        if path not in found and _is_card(path):
            found.append(path)

    for ref in CARD_REF.findall(prompt):
        add(ref)
    for line in prompt.splitlines():
        ends = [match.end() for match in re.finditer(r"\.md\b", line)]
        for start in (match.start() for match in PATH_START.finditer(line)):
            for end in ends:
                if end > start and _is_card(Path(os.path.expanduser(line[start:end]))):
                    add(line[start:end])
                    break
    return found


def hook_problem(project, prompt, model):
    """(case, problems, cards, card_model) when a spawn breaks a card rule; None when it may go ahead.
    A spawn that names no card is allowed (lookups and read-only agents need none) and only counted.
    The cases: "fable" (Fable without a fresh owner's yes, or on a card that is not ui_design),
    "lint" (a named card fails lint or was edited since its lint: every problem is listed) and
    "model" (a model below the card's; card_model is the model the card names)."""
    wanted = normalize_model(model)
    cards = prompt_cards(project, prompt or "")
    if not cards:
        if wanted == "fable":
            return ("fable", ["Fable needs the owner's yes for one card: ask, `orc fable-ok <card>`, "
                              "name the card"], [], "")
        project.event("cardless_spawn", model=wanted if wanted in MODEL_RANK else "")
        return None
    for path in cards:
        lint, card, _text = lint_problems(project, path)
        if lint:
            return ("lint", ["card {} fails lint:".format(card_key(path))] + lint, cards, "")
        if not lint_is_fresh(project, path):
            return ("lint", [stale_lint_problem(path)], cards, "")
        if wanted in MODEL_RANK:
            found = model_problems(project, path, card, wanted)
            if found:
                return ("fable" if wanted == "fable" else "model", found[:1], cards, card_model(card))
    if wanted == "fable":
        for path in cards:
            consume_fable_token(project, state_key(project, path))
    return None


# ---------------------------------------------------------------- asking the owner

# What the dialog returns. The hook turns timeout, unavailable and away mode into "fallback":
# only an explicit Block is a hard no.
ASK_OUTCOMES = ("allow", "block", "timeout", "unavailable")

# The question and the time limit reach AppleScript as `argv`, never inside the script text.
MACOS_ASK_SCRIPT = (
    "on run argv",
    'set answer to display dialog (item 1 of argv) with title "orchestrate" '
    'buttons {"Block", "Allow"} default button "Block" giving up after ((item 2 of argv) as integer)',
    'if gave up of answer then return "timeout"',
    "return button returned of answer",
    "end run",
)

# Yes/No buttons (4), question icon (32), No is the default (256), on top of other windows (4096).
# The text and the time limit come from environment variables, never inside the script text.
WINDOWS_ASK_SCRIPT = (
    "$shell = New-Object -ComObject WScript.Shell; "
    "$answer = $shell.Popup($env:ORC_ASK_TEXT, [int]$env:ORC_ASK_SECONDS, 'orchestrate', 4388); "
    "Write-Output $answer"
)


def ask_timeout_s(project):
    """Seconds the owner has to answer: ORC_ASK_TIMEOUT_S, else orc.json ask_timeout_s, else 600,
    always clamped to 5..640 (the hook entry itself is limited to 660 s)."""
    value = os.environ.get("ORC_ASK_TIMEOUT_S", "").strip()
    if value:
        return clamp("ask_timeout_s", value)
    return project.setting("ask_timeout_s")


def wait_text(seconds):
    if seconds % 60 == 0:
        minutes = seconds // 60
        return "{} minute{}".format(minutes, "" if minutes == 1 else "s")
    return "{} seconds".format(seconds)


def ask_owner(question, timeout_s):
    """Show the owner a Block/Allow dialog (Block is the default) that gives up after `timeout_s`.
    Returns "allow", "block", "timeout" or "unavailable" (no dialog tool, no display, any error).
    ORC_ASK_FAKE=allow|block|timeout|unavailable replaces the dialog (for tests)."""
    fake = os.environ.get("ORC_ASK_FAKE", "").strip().lower()
    if fake:
        return fake if fake in ASK_OUTCOMES else "unavailable"
    try:
        if sys.platform == "darwin":
            return _ask_macos(question, timeout_s)
        if os.name == "nt":
            return _ask_windows(question, timeout_s)
        return _ask_linux(question, timeout_s)
    except subprocess.TimeoutExpired:
        return "timeout"
    except Exception:
        return "unavailable"


def _run_dialog(argv, timeout_s, env=None):
    # A little longer than the dialog's own limit, so the dialog gives up first.
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                          timeout=timeout_s + 15, env=env)


def _ask_macos(question, timeout_s):
    argv = ["osascript"]
    for line in MACOS_ASK_SCRIPT:
        argv += ["-e", line]
    argv += [question, str(int(timeout_s))]
    result = _run_dialog(argv, timeout_s)
    if result.returncode != 0:
        return "unavailable"
    answer = result.stdout.strip()
    return {"Allow": "allow", "Block": "block", "timeout": "timeout"}.get(answer, "unavailable")


def _ask_linux(question, timeout_s):
    zenity = shutil.which("zenity")
    if not zenity or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "unavailable"
    argv = [zenity, "--question", "--title", "orchestrate", "--no-markup", "--text", question,
            "--ok-label", "Allow", "--cancel-label", "Block", "--timeout", str(int(timeout_s))]
    result = _run_dialog(argv, timeout_s)
    # zenity: 0 = OK (Allow), 1 = Cancel or closed (Block), 5 = timed out.
    return {0: "allow", 1: "block", 5: "timeout"}.get(result.returncode, "unavailable")


def _ask_windows(question, timeout_s):
    env = dict(os.environ)
    env["ORC_ASK_TEXT"] = question + "  (Yes = Allow, No = Block)"
    env["ORC_ASK_SECONDS"] = str(int(timeout_s))
    argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_ASK_SCRIPT]
    result = _run_dialog(argv, timeout_s, env=env)
    if result.returncode != 0:
        return "unavailable"
    # Popup: 6 = Yes (Allow), 7 = No (Block), -1 = timed out.
    return {"6": "allow", "7": "block", "-1": "timeout"}.get(result.stdout.strip(), "unavailable")


# ---------------------------------------------------------------- away mode

def away_until(project):
    """The end of away mode, or None when it is off (no file, unreadable, or already over)."""
    state = project.load("away.json", {})
    until = parse_time(state.get("until", "")) if isinstance(state, dict) else None
    if until is None or now() >= until:
        return None
    return until


def set_away(project, minutes, why):
    until = now() + datetime.timedelta(minutes=clamp("away_minutes", minutes))
    project.save("away.json", {"until": iso(until), "why": why})
    return until


def clear_away(project):
    try:
        project.path("away.json").unlink()
    except OSError:
        pass


def away_line(project):
    until = away_until(project)
    if until is None:
        return "away mode: off"
    return "away mode: on until {} (asks skip the dialog and take the fallback; `orc here` ends it)".format(
        iso(until))


def cmd_away(project, args):
    minutes = args.minutes if args.minutes is not None else project.setting("away_minutes")
    set_away(project, minutes, "manual")
    print(away_line(project))
    return 0


def cmd_here(project, args):
    clear_away(project)
    print(away_line(project))
    return 0


# ---------------------------------------------------------------- the spawn hook

LINT_FIX = "fix the card, run `orc lint`, spawn again"
BLOCKED = "owner blocked this spawn: do not retry it; continue with the other slices; list it in the close report"
FALLBACK_NOTE = "on the owner's behalf (no answer)"


def fallback_text(case, card_tier):
    """What the session must do when the owner did not answer, for the dialog and the deny reason."""
    if case == "fable":
        return "Owner did not answer: use opus for this design card now."
    return "Owner did not answer. Spawn again with the card's model: {}.".format(card_tier)


def apply_fallback(project, case, cards, card_tier, model):
    """Record the fallback taken on the owner's behalf and grant what makes the retry pass.
    Returns the decision number."""
    names = ", ".join(card_key(path) for path in cards) or "no card"
    if case == "fable":
        for path in cards:
            write_fallback_grant(project, state_key(project, path), "opus")
        done = "Fable denied; use opus (opus granted on the card for {} h)".format(FALLBACK_GRANT_HOURS) \
            if cards else "Fable denied; use opus"
    else:
        done = "{} denied; spawn again with the card's model {}".format(model or "the model", card_tier)
    return append_decision(project, "{}: {} spawn on {}: {}".format(FALLBACK_NOTE, case, names, done))


def why_text(why, timeout_s, project):
    if why == "timeout":
        return "no answer in {}".format(wait_text(timeout_s))
    if why == "away":
        until = away_until(project)
        return "owner away until {}".format(iso(until)) if until else "owner away"
    return "no dialog could be shown"


def record_hook_ask(project, case, outcome, why, cards, decision=None):
    """Count the ask in the metrics and log it in .orc/hook.log (time, case, outcome, why; no prompt
    text). `outcome` is allow, block or fallback; `why` is the dialog's answer or "away".
    For Fable an Allow is the owner's yes: the same effect as a used `fable-ok` token."""
    project.event("hook_ask", case=case, outcome=outcome, why=why,
                  cards=[card_key(path) for path in cards], decision=decision)
    append_line(project.path("hook.log"), "{}\t{}\t{}\t{}".format(iso(now()), case, outcome, why))
    if case != "fable" or why not in ("allow", "block", "timeout"):
        return
    keys = [state_key(project, path) for path in cards] or [""]
    for key in keys:
        project.event("fable", card=key, approved=why == "allow")
        if why == "allow":
            consume_fable_token(project, key)


def hook_decision(decision, reason):
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": decision,
        "permissionDecisionReason": "orc: " + reason}})


def cmd_hook_spawn(project_unused, args):
    """PreToolUse hook for Agent/Task. An unanswered question never stops the work:
    - a card failing lint (or edited since its lint) is denied at once with every problem: no dialog;
    - Fable without a yes, or a model below the card's: the owner gets a dialog (Allow / Block),
      unless away mode is on. Allow lets the spawn go; Block denies it for good; no answer, no dialog
      or away mode takes a safe fallback (opus instead of Fable, or the card's own model), records it
      in .orc/decisions.md, and denies with the exact retry. One timeout starts away mode.
    Fails OPEN: any error, or no .orc/, allows the spawn."""
    try:
        data = json.loads(sys.stdin.read() or "{}")
        if data.get("tool_name") not in ("Agent", "Task"):
            return 0
        tool_input = data.get("tool_input") or {}
        root = find_root(data.get("cwd") or os.getcwd())
        if not (root / ".orc").is_dir():
            return 0
        project = Project(root)
        model = normalize_model(tool_input.get("model", ""))
        found = hook_problem(project, tool_input.get("prompt", ""), model)
        if found is None:
            return 0
        case, problems, cards, card_tier = found
        if case == "lint":
            print(hook_decision("deny", "\n".join(problems + [LINT_FIX])))
            return 0
        reason = problems[0]
        timeout_s = ask_timeout_s(project)
        if away_until(project) is not None:
            why = "away"
        else:
            why = ask_owner("Spawn breaks a card rule: {}. Allow it? (no answer in {}: {})".format(
                reason, wait_text(timeout_s), fallback_text(case, card_tier)), timeout_s)
        outcome = why if why in ("allow", "block") else "fallback"
        if outcome != "fallback":
            clear_away(project)
        elif why == "timeout":
            set_away(project, project.setting("away_minutes"), "timeout")
        decision = apply_fallback(project, case, cards, card_tier, model) if outcome == "fallback" else None
        record_hook_ask(project, case, outcome, why, cards, decision)
        if outcome == "allow":
            return 0
        if outcome == "block":
            print(hook_decision("deny", "{} ({})".format(BLOCKED, reason)))
        else:
            print(hook_decision("deny", "{} ({}; {}; recorded as D{})".format(
                fallback_text(case, card_tier), reason, why_text(why, timeout_s, project), decision)))
        return 0
    except Exception:
        save_fault("hook-spawn")
        return 0


# ---------------------------------------------------------------- the session-start hook

def kits_home():
    override = os.environ.get("KITS_HOME")
    return Path(override) if override else Path.home() / ".claude" / "kits"


def session_text(stdin_text):
    """What the SessionStart hook adds to the session: the output rules, and in a project with .orc/
    the goal and status summary (6 lines at most). Empty when switched off or the rules file is gone."""
    if (kits_home() / OUTPUT_RULES_OFF).exists():
        return ""
    rules = OUTPUT_RULES_PATH.read_text(encoding="utf-8").strip()
    try:
        data = json.loads(stdin_text or "{}")
        cwd = data.get("cwd") if isinstance(data, dict) else None
    except ValueError:
        cwd = None
    try:
        root = find_root(cwd or os.getcwd())
        if (root / ".orc").is_dir():
            board = status_lines(Project(root))[:6]
            return rules + "\n\n" + "\n".join(board)
    except Exception:
        save_fault("hook-session")  # the rules alone still help; the board is a bonus
    return rules


def cmd_hook_session(project_unused, args):
    """SessionStart hook: stdout is added to the session. Never blocks a session: any error prints
    nothing and exits 0. Runs in every project, before kitshare setup."""
    try:
        try:
            stdin_text = sys.stdin.read()
        except (OSError, ValueError):
            stdin_text = ""
        text = session_text(stdin_text)
        if text:
            print(text)
            sys.stdout.flush()
    except Exception:
        save_fault("hook-session")
    start_update_all()
    return 0


def start_update_all():
    """Start `kitshare.py update-all` as a detached background process: no wait, no output, any error
    ignored. Only an installed copy (kitshare.py beside orc.py) does this, never a repo checkout. Each
    kit is still checked at most once a day, signed, inside kitshare."""
    script = HERE / "kitshare.py"
    if not script.is_file():
        return
    options = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
               "close_fds": True, "cwd": str(HERE)}
    if os.name == "nt":
        options["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        options["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, str(script), "update-all"], **options)
    except Exception:
        pass


# ---------------------------------------------------------------- the hook entries in settings.json

SPAWN_EVENT = "PreToolUse"
SPAWN_MATCHER = "Agent|Task"
SPAWN_MARK = "hook-spawn"
# Seconds Claude Code waits for the hook: longer than the owner's 10-minute dialog, so the hook is not
# killed while the dialog is open.
SPAWN_TIMEOUT_S = 660
# The session-start hook prints the output rules on every start, resume, clear and compaction.
SESSION_EVENT = "SessionStart"
SESSION_MATCHER = "startup|resume|clear|compact"
SESSION_MARK = "hook-session"
SESSION_TIMEOUT_S = 10


def claude_dir(project):
    return (Path(project).resolve() if project else Path.home()) / ".claude"


def hook_command(folder, mark):
    """The command string of a hook entry that runs the orc.py in `folder`."""
    return '{} "{}" {}'.format(PYTHON, (folder / "orc.py").as_posix(), mark)


def is_our_hook(hook, mark):
    command = str(hook.get("command", ""))
    return "orc.py" in command and mark in command


def merge_hook(settings, command, event, matcher, mark, timeout):
    """Add or refresh our entry for one hook event. Returns a word saying what happened."""
    hooks = settings.setdefault("hooks", {})
    entries = hooks.setdefault(event, [])
    for entry in entries:
        for hook in entry.get("hooks", []):
            if is_our_hook(hook, mark):
                if hook.get("command") == command and entry.get("matcher") == matcher \
                        and hook.get("timeout") == timeout:
                    return "already present"
                hook["command"] = command
                hook["type"] = "command"
                hook["timeout"] = timeout
                entry["matcher"] = matcher
                return "updated"
    entries.append({"matcher": matcher, "hooks": [
        {"type": "command", "command": command, "timeout": timeout}]})
    return "added"


def hooks_shape_problem(settings):
    """A short reason when the "hooks" part of settings has a shape the merge cannot handle safely
    (it must be {event: [{"matcher": ..., "hooks": [{...}, ...]}, ...]}); None when it is fine."""
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return '"hooks" is not an object'
    for event in (SPAWN_EVENT, SESSION_EVENT):
        entries = hooks.get(event, [])
        if not isinstance(entries, list):
            return '"hooks.{}" is not a list'.format(event)
        for entry in entries:
            inner = entry.get("hooks", []) if isinstance(entry, dict) else None
            if not isinstance(inner, list) or not all(isinstance(hook, dict) for hook in inner):
                return '"hooks.{}" has an entry of an unexpected shape'.format(event)
    return None


def load_settings(path):
    """The settings file as a dict ({} when there is none); OrcError when it cannot be merged into safely."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise OrcError("{} is not readable JSON; fix it first, nothing changed".format(path))
    if not isinstance(data, dict):
        raise OrcError("{} is not a JSON object; nothing changed".format(path))
    problem = hooks_shape_problem(data)
    if problem:
        raise OrcError("{}: {}; fix it first, nothing changed".format(path, problem))
    return data


def install_hooks(settings_path, folder, dry_run=False):
    """Put both hook entries, running the orc.py in `folder`, into a settings file. Every other hook is
    kept, and a file that already has both is not written. Returns one line per hook."""
    settings = load_settings(settings_path)
    lines, changed = [], False
    for event, matcher, mark, timeout in (
            (SPAWN_EVENT, SPAWN_MATCHER, SPAWN_MARK, SPAWN_TIMEOUT_S),
            (SESSION_EVENT, SESSION_MATCHER, SESSION_MARK, SESSION_TIMEOUT_S)):
        command = hook_command(folder, mark)
        result = merge_hook(settings, command, event, matcher, mark, timeout)
        changed = changed or result != "already present"
        lines.append("{}hook {} in {}: {} {} -> {}".format(
            "would " if dry_run else "", result, settings_path, event, matcher, command))
    if changed and not dry_run:
        write_text_atomic(settings_path, json.dumps(settings, indent=2) + "\n")
    return lines


def cmd_hook_install(project_unused, args):
    """Add or refresh this copy's hook entries in the user's settings.json (or <dir>/.claude/settings.json).
    Runs outside any project and before kitshare setup, so an updated copy can repair its own hooks."""
    folder = Path(os.path.abspath(__file__)).parent  # not resolved: the same path install.py writes
    print("\n".join(install_hooks(claude_dir(args.project) / "settings.json", folder)))
    return 0


# ---------------------------------------------------------------- daily start: setup nag and self-update

def daily_start(force=False):
    """Once a day (and on doctor): kitshare's setup nag and the update check. Silent on any failure."""
    module = kitshare_module()
    if module is None:
        return
    try:
        stamp = module.kits_home() / KIT / "last_start"
        today = now().date().isoformat()
        if not force and stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == today:
            return
        write_text_atomic(stamp, today + "\n")
        # The nag goes to stderr so stdout stays parseable.
        with contextlib.redirect_stdout(sys.stderr):
            module.ensure_setup()
            # Only an installed copy (kitshare.py beside orc.py) updates itself, never a repo checkout.
            if (HERE / "kitshare.py").is_file():
                module.check_update(KIT, VERSION, str(HERE))
    except Exception:
        return


# ---------------------------------------------------------------- command line

def build_parser():
    parser = argparse.ArgumentParser(
        prog="orc", description="Orchestrate kit: plan agents, lint cards, prove results, learn.")
    sub = parser.add_subparsers(dest="command", metavar="command")

    def add(name, helptext):
        return sub.add_parser(name, help=helptext, description=helptext)

    plan = add("plan", "group tasks into slices and waves, pick models, reviews and parallelism")
    plan.add_argument("--burst", type=int, help="owner-approved burst parallel limit for this plan")
    card = add("card", "write a task card for a task or slice")
    card.add_argument("ref")
    card.add_argument("--force", action="store_true")
    lint = add("lint", "check a card has every field in usable form")
    lint.add_argument("card")
    agent = add("agent", "agent registry: start|done|hold|retire|list|pick")
    agent.add_argument("action", choices=["start", "done", "hold", "retire", "list", "pick"])
    agent.add_argument("name", nargs="?")
    agent.add_argument("--card")
    agent.add_argument("--model")
    agent.add_argument("--tokens", type=int)
    agent.add_argument("--fix", action="store_true", help="pick for a fix round: a cold cache only warns")
    agent.add_argument("--note-file", help="retire: the handover note to point the fresh agent to")
    rounds = add("round", "record a review round: pass|fail")
    rounds.add_argument("card")
    rounds.add_argument("result", choices=["pass", "fail"])
    rounds.add_argument("--log")
    rounds.add_argument("--model")
    fable = add("fable-ok", "record the owner's yes for Fable on one card (valid 30 minutes)")
    fable.add_argument("card")
    fable.add_argument("--no", action="store_true", help="record that the owner declined")
    spawn = add("spawn-check", "refuse a spawn that breaks the rules")
    spawn.add_argument("--card", required=True)
    spawn.add_argument("--model", required=True)
    decide = add("decide", "record an owner decision")
    decide.add_argument("text")
    backlog = add("backlog", "backlog add|list")
    backlog.add_argument("action", choices=["add", "list"])
    backlog.add_argument("text", nargs="?")
    backlog.add_argument("--size", choices=SIZES, default="m")
    verify = add("verify", "changed files against Touch, then the card's Done-when commands")
    verify.add_argument("card")
    redgreen = add("redgreen", "changed tests must pass at head and fail with the code change undone")
    redgreen.add_argument("refs", nargs="+", metavar="card | head base")
    worktree = add("wt", "worktrees: new <slice> | list | clean [--dry-run]")
    worktree.add_argument("action", choices=["new", "list", "clean"])
    worktree.add_argument("slice", nargs="?")
    worktree.add_argument("--dry-run", action="store_true")
    add("disk", "free disk and state ok|warn|stop")
    add("merge-check", "conflict markers in tracked files, then the merge checks from orc.json")
    report = add("report-check", "an agent report within the line and character limits")
    report.add_argument("file")
    note = add("note", "add one line (100 characters at most) to .orc/journal.md")
    note.add_argument("text")
    goal = add("goal", "set the goal line the status board starts with")
    goal.add_argument("text")
    status = add("status", "the status board (12 lines at most); --since adds journal lines")
    status.add_argument("--since", help="HH:MM today, or a number of minutes ago")
    add("say-check", "check a reply on stdin against the output rules (5 lines, no opener or closer)")
    add("doctor", "disk, stale worktrees, running agents, usage-gate, sharing, learned rows")
    add("close", "write this session's metrics row and share the numbers if set up")
    learn = add("learn", "adjust local settings and add LEARNED rows from the last metrics rows")
    learn.add_argument("--dry-run", action="store_true")
    away = add("away", "away mode: spawn asks skip the dialog and take the safe fallback")
    away.add_argument("minutes", nargs="?", type=int, help="how long (default away_minutes, 10..720)")
    add("here", "end away mode: spawn asks show the dialog again")
    add("hook-spawn", "PreToolUse hook for Agent/Task spawns (reads hook JSON on stdin; fails open)")
    add("hook-session", "SessionStart hook: print the output rules (and the status board in an orc project)")
    hook_install = add("hook-install", "add or refresh the kit's two hooks in the user's Claude settings")
    hook_install.add_argument("--project", help="write <dir>/.claude/settings.json instead of the user's file")
    add("version", "print the kit version")
    return parser, sub


COMMANDS = {
    "plan": cmd_plan,
    "card": cmd_card,
    "lint": cmd_lint,
    "agent": cmd_agent,
    "round": cmd_round,
    "fable-ok": cmd_fable_ok,
    "spawn-check": cmd_spawn_check,
    "decide": cmd_decide,
    "backlog": cmd_backlog,
    "verify": cmd_verify,
    "redgreen": cmd_redgreen,
    "wt": cmd_wt,
    "disk": cmd_disk,
    "merge-check": cmd_merge_check,
    "report-check": cmd_report_check,
    "doctor": cmd_doctor,
    "close": cmd_close,
    "learn": cmd_learn,
    "away": cmd_away,
    "here": cmd_here,
    "note": cmd_note,
    "goal": cmd_goal,
    "status": cmd_status,
    "say-check": cmd_say_check,
}

# Commands that must print nothing but their own result (hooks, checks other tools parse).
QUIET_COMMANDS = ("hook-spawn", "spawn-check", "say-check", "status")
# Commands that run before kitshare setup has finished; every other command refuses with exit 3.
UNGATED_COMMANDS = ("doctor", "version", "hook-install")


def run_command(args):
    """Run one parsed command: the setup gate first, except for the commands that work without it."""
    if args.command == "version":
        release = release_number()
        note = "" if release == VERSION else ", release {}".format(release)
        print("orc {} (kit {}{})".format(VERSION, KIT, note))
        return 0
    if args.command == "hook-session":
        return cmd_hook_session(None, args)
    if args.command == "hook-install":
        return cmd_hook_install(None, args)
    if args.command not in UNGATED_COMMANDS:
        ok, message = setup_gate()
        if not ok:
            # A hook's stderr is what Claude Code shows the user; exit 3 does not block the spawn.
            print(message, file=sys.stderr if args.command == "hook-spawn" else sys.stdout)
            return 3
    if args.command == "hook-spawn":
        return cmd_hook_spawn(None, args)
    if args.command not in QUIET_COMMANDS:
        daily_start(force=args.command == "doctor")
    return COMMANDS[args.command](Project(), args)


def set_utf8():
    """Read and write UTF-8 on every system: hook input is UTF-8, and the output rules hold characters a
    Windows code page garbles or refuses."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):  # replaced by a plain buffer, or already read from
            pass


def main(argv=None):
    set_utf8()
    parser, _sub = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    try:
        return run_command(args)
    except OrcError as error:
        print("error: {}".format(error))
        return 2
    except BrokenPipeError:
        raise
    except Exception:
        return report_internal_error(args.command)


if __name__ == "__main__":
    sys.exit(main())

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
import datetime
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VERSION = 1
KIT = "orchestrate"
HERE = Path(__file__).resolve().parent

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
}
TUNED_KEYS = ("max_parallel", "slice_max_tasks", "reuse_limit_tokens", "report_max_lines")
INT_KEYS = ("max_parallel", "slice_max_tasks", "reuse_limit_tokens", "report_max_lines",
            "report_max_chars", "cache_minutes", "command_timeout_s")
BURST_MAX = 8
FABLE_TOKEN_MINUTES = 30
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

CARD_FIELDS = ("Goal", "Model", "Branch/worktree", "Touch", "Read", "Procedure", "Done-when",
               "Stop conditions", "Out of scope", "Report shape")
SHELL_BUILTINS = {"cd", "test", "[", "true", "false", "echo", "exit", "export", "set", "source", "."}


class OrcError(Exception):
    """A user-facing error: printed as one line, exit code 2."""


# ---------------------------------------------------------------- small helpers

def now():
    override = os.environ.get("ORC_NOW")
    if override:
        return datetime.datetime.fromisoformat(override)
    return datetime.datetime.now().replace(microsecond=0)


def iso(moment):
    return moment.replace(microsecond=0).isoformat()


def parse_time(text):
    try:
        return datetime.datetime.fromisoformat(text)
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


def git(args, cwd, check=True):
    """Run git with a list of arguments (never a shell) and return stdout stripped."""
    result = subprocess.run(["git"] + list(args), cwd=str(cwd), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True)
    if check and result.returncode != 0:
        raise OrcError("git {} failed: {}".format(" ".join(args), result.stderr.strip()[:200]))
    return result.stdout.strip()


def git_ok(args, cwd):
    result = subprocess.run(["git"] + list(args), cwd=str(cwd), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, universal_newlines=True)
    return result.returncode == 0


def find_root(start=None):
    start = Path(start or os.getcwd())
    result = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(start),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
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


def kitshare_module():
    """kitshare is optional: a missing or broken copy must never break orc."""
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


# ---------------------------------------------------------------- project state

class Project:
    """Paths and settings of one project (the git top level)."""

    def __init__(self, root=None):
        self.root = Path(root) if root else find_root()
        self.state = self.root / ".orc"
        self.config = read_json(self.root / "orc.json", {})
        if not isinstance(self.config, dict):
            raise OrcError("orc.json is not a JSON object")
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
        return [value] if isinstance(value, str) else list(value)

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
        """Append one session event; `close` turns the events since the last close into a row."""
        self.ensure_state()
        fields["e"] = kind
        fields["t"] = iso(now())
        append_line(self.path("events.jsonl"), json.dumps(fields, sort_keys=True))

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


def globs_overlap(first, second):
    """True when some path could match both globs."""
    return _paths_overlap(normalize_glob(first).split("/"), normalize_glob(second).split("/"))


def touch_overlap(first_globs, second_globs):
    return any(globs_overlap(a, b) for a in first_globs for b in second_globs)


def path_matches(path, pattern):
    """Does a concrete repo path match one glob (with `**` spanning directories)?"""
    return _paths_overlap(normalize_glob(pattern).split("/"), path.replace("\\", "/").split("/"))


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
    return task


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
    others fill slices up to slice_max. Consecutive chunks of a group run one after the other."""
    chunks = []
    current = []
    for task in ordered:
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
    slices = []
    for group in groups:
        ids = {task["id"] for task in group}
        ordered = topo_order(group, lambda t: [d for d in t["depends"] if d in ids],
                             lambda t: t["index"])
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
    limit = min(int(burst), BURST_MAX) if burst else max_parallel
    free, state = disk_state(project)
    waves = []
    for level in sorted(set(wave.values())):
        in_wave = [entry for entry in slices if entry["wave"] == level]
        agents = [entry for entry in in_wave if not entry["lead"]]
        disjoint = disjoint_count(agents)
        allowed = {"stop": 0, "warn": 1}.get(state, limit)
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
        "tasks": {task["id"]: {k: task[k] for k in ("title", "touch", "depends", "kind", "risk",
                                                    "size", "area", "model", "lead")}
                  for task in tasks},
        "slices": slices,
        "waves": waves,
        "suggested": suggestions,
    }
    return plan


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
    project.event("plan", slices=len(plan["slices"]), parallel=peak)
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
    return Path(path).stem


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
        "## Report shape",
        "At most {} lines: status (done|blocked) · branch@sha · what changed · tests run and count · "
        "deviations · open questions".format(project.setting("report_max_lines")),
        "",
    ]
    return "\n".join(lines)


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


TOUCH_ITEM = re.compile(r"^[A-Za-z0-9._\-/*?\[\]{}!]+$")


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
        if not TOUCH_ITEM.match(item):
            problems.append("Touch holds prose, not a glob: {}".format(item[:60]))
    problems.extend(_read_problems(project, sections.get("Read", "")))
    done_when = sections.get("Done-when", "")
    if done_when.strip() and "TODO" not in done_when:
        commands = card_commands(done_when)
        if not commands:
            problems.append("Done-when has no runnable command (put commands in `backticks`)")
        for command in commands:
            if not command_runnable(command, project.root):
                problems.append("Done-when command not runnable: {}".format(command[:60]))
    problems.extend(_model_problems(card))
    return problems, card, text


def _read_problems(project, read_text):
    problems = []
    for item in list_items(read_text):
        first = item.split()[0].strip("`,;") if item.split() else ""
        if not first or "#" in first or re.search(r":\d+(-\d+)?$", first):
            continue
        candidate = project.root / first
        try:
            if candidate.is_file() and len(candidate.read_text(encoding="utf-8", errors="replace")) > \
                    READ_WHOLE_FILE_MAX_CHARS:
                problems.append("Read names a whole large file ({} chars > {}); give #section or a "
                                "line range: {}".format(len(candidate.read_text(encoding="utf-8",
                                                                                errors="replace")),
                                                        READ_WHOLE_FILE_MAX_CHARS, first))
        except OSError:
            continue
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
        if not args.card or not args.model:
            raise OrcError("agent start needs --card and --model")
        path, card = load_card(project, args.card)
        entry = agents.get(args.name, {"tokens": None, "started": stamp})
        entry.update({"name": args.name, "card": card_key(path), "slice": card["meta"].get("slice", ""),
                      "model": args.model.lower(), "last_active": stamp, "state": "running"})
        entry.setdefault("started", stamp)
        agents[args.name] = entry
        running = sum(1 for a in agents.values() if a.get("state") == "running")
        project.save("agents.json", agents)
        project.event("agent_start", agent=args.name, card=card_key(path), model=entry["model"],
                      running=running)
        print("{} running on {} ({}); {} agent(s) running".format(args.name, card_key(path),
                                                                  entry["model"], running))
        return 0
    if args.name not in agents:
        raise OrcError("no agent {} in the registry".format(args.name))
    entry = agents[args.name]
    entry["last_active"] = stamp
    entry["state"] = "done" if action == "done" else "held"
    if args.tokens is not None:
        entry["tokens"] = int(args.tokens)
    project.save("agents.json", agents)
    project.event("agent_" + action, agent=args.name, card=entry.get("card", ""))
    print("{} {}{}".format(args.name, entry["state"],
                           "" if entry.get("tokens") is None else ", {} tokens".format(entry["tokens"])))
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
    candidates = [a for a in agents.values() if target_slice and a.get("slice") == target_slice]
    candidates.sort(key=lambda a: a.get("last_active", ""), reverse=True)
    verdict, reason, name, warning = "fresh", "no agent holds slice {}".format(target_slice or "?"), "", ""
    for agent in candidates:
        refusal, cold = _reuse_refusal(agent, limit, window)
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
    return 0


def _idle_minutes(agent):
    last = parse_time(agent.get("last_active", ""))
    if last is None:
        return None
    return (now() - last).total_seconds() / 60.0


def _idle_text(agent):
    minutes = _idle_minutes(agent)
    return "?" if minutes is None else "{:.0f} min".format(minutes)


def _reuse_refusal(agent, limit, window):
    """None when the agent may be reused; else (reason, cold) where cold means only the time rule failed."""
    if agent.get("state") not in ("done", "held"):
        return "{} is {}".format(agent["name"], agent.get("state")), False
    tokens = agent.get("tokens")
    if tokens is None:
        return "{} context size unknown (agent done --tokens N)".format(agent["name"]), False
    if tokens >= limit:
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
        return explicit.lower()
    agents = [a for a in project.load("agents.json", {}).values() if a.get("card") == key]
    if agents:
        return max(agents, key=lambda a: a.get("started", ""))["model"]
    return card_model(card)


def fails_on(rounds, key, model):
    return sum(1 for r in rounds.get(key, []) if r["model"] == model and r["result"] == "fail")


def cmd_round(project, args):
    path, card = load_card(project, args.card)
    key = card_key(path)
    model = current_model(project, key, card, args.model)
    rounds = project.load("rounds.json", {})
    log = _display(Path(args.log).resolve(), project.root) if args.log else ""
    rounds.setdefault(key, []).append({"model": model, "result": args.result, "log": log, "t": iso(now())})
    project.save("rounds.json", rounds)
    fails = fails_on(rounds, key, model)
    project.event("round", card=key, model=model, result=args.result, fails=fails)
    if args.result == "pass":
        print("{}: pass on {} after {} failed round(s)".format(key, model, fails))
        return 0
    if fails >= 3:
        print("REFUSED {}: third fail on {}; never a third try on one model. Escalate to {}".format(
            key, model, next_tier(model)))
        return 3
    if fails == 2:
        project.event("escalate", card=key, model=model, to=next_tier(model))
        print("ESCALATE to {} with {}".format(next_tier(model), log or "(no log given: pass --log)"))
        return 0
    print("{}: fail 1 on {}; send ONE consolidated fix list to the same builder".format(key, model))
    return 0


def cmd_fable_ok(project, args):
    path, _card = load_card(project, args.card)
    key = card_key(path)
    tokens = project.load("fable.json", {})
    if args.no:
        project.event("fable", card=key, approved=False)
        print("{}: owner declined Fable; use opus".format(key))
        return 0
    expiry = now() + datetime.timedelta(minutes=FABLE_TOKEN_MINUTES)
    tokens[key] = iso(expiry)
    project.save("fable.json", tokens)
    project.event("fable", card=key, approved=True)
    print("{}: Fable allowed until {}".format(key, iso(expiry)))
    return 0


def fable_token_fresh(project, key):
    expiry = parse_time(project.load("fable.json", {}).get(key, ""))
    return expiry is not None and now() <= expiry


def normalize_model(name):
    name = (name or "").lower()
    for model in ("fable", "opus", "sonnet", "haiku"):
        if model in name:
            return model
    return name


def spawn_problems(project, ref, model):
    """Every reason a spawn of `model` on card `ref` must be refused (empty list = allowed)."""
    plan = project.load("plan.json", None)
    if not isinstance(plan, dict):
        return ["no plan: run `orc plan` before spawning"]
    problems = []
    if not plan_is_current(project, plan):
        problems.append("plan is older than .orc/tasks.json: run `orc plan`")
    try:
        path, card = load_card(project, ref)
    except OrcError as error:
        return problems + [str(error)]
    key = card_key(path)
    if not lint_is_fresh(project, path):
        problems.append("card {} not linted since its last edit: run `orc lint {}`".format(key, key))
    model = normalize_model(model)
    wanted = card_model(card)
    if model not in MODEL_RANK:
        problems.append("unknown model {}".format(model or "(none)"))
        return problems
    if model == "fable":
        if card["meta"].get("kind") != "ui_design":
            problems.append("Fable is only for ui_design cards; {} is {}".format(
                key, card["meta"].get("kind", "?")))
        elif not fable_token_fresh(project, key):
            problems.append("Fable needs the owner's yes: ask, then `orc fable-ok {}`".format(key))
    if wanted in MODEL_RANK and MODEL_RANK[model] < MODEL_RANK[wanted]:
        problems.append("model {} is below the card's model {}".format(model, wanted))
    if fails_on(project.load("rounds.json", {}), key, model) >= 2:
        problems.append("{} already failed twice on {}: escalate to {}".format(key, model, next_tier(model)))
    return problems


def cmd_spawn_check(project, args):
    problems = spawn_problems(project, args.card, args.model)
    if problems:
        for problem in problems:
            print("REFUSE: {}".format(problem))
        return 1
    print("ok: spawn {} on {}".format(normalize_model(args.model), args.card))
    return 0


# ---------------------------------------------------------------- decisions and backlog

def _numbered_rows(path, prefix):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    return re.findall(r"^- " + prefix + r"(\d+)\b.*$", text, flags=re.M)


def cmd_decide(project, args):
    path = project.path("decisions.md")
    number = len(_numbered_rows(path, "D")) + 1
    if not path.exists():
        project.ensure_state()
        append_line(path, "# Decisions")
    text = " ".join(args.text.split())
    append_line(path, "- D{} ({}): {}".format(number, now().date().isoformat(), text))
    project.event("decide", n=number)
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
    agent = add("agent", "agent registry: start|done|hold|list|pick")
    agent.add_argument("action", choices=["start", "done", "hold", "list", "pick"])
    agent.add_argument("name", nargs="?")
    agent.add_argument("--card")
    agent.add_argument("--model")
    agent.add_argument("--tokens", type=int)
    agent.add_argument("--fix", action="store_true", help="pick for a fix round: a cold cache only warns")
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
}


def main(argv=None):
    parser, _sub = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0
    try:
        project = Project()
        return COMMANDS[args.command](project, args)
    except OrcError as error:
        print("error: {}".format(error))
        return 2


if __name__ == "__main__":
    sys.exit(main())

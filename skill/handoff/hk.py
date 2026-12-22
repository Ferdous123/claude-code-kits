#!/usr/bin/env python3
"""hk: handoff kit.

Every check a rule can make is made here, not by a language model. Output is
short by design. Python 3.8+, standard library only, no network except
`git fetch` (run by `hk check`). See SPEC.md for the full specification.
"""

import argparse
import datetime
import fnmatch
import hashlib
import io
import json
import os
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback


class HkError(Exception):
    """A usage or format error. main() prints it on one line and exits 2."""


DEFAULT_PACK_WARN = 50000  # chars; pack warns above this when budget_pack is unset

DEFAULTS = {
    "handoff": "docs/HANDOFF.md",
    "context_map": "docs/CONTEXT_MAP.md",
    "ledger": "docs/CHECKS.tsv",
    "briefs_dir": "docs/briefs",
    "decisions": "docs/DECISIONS.md",
    "lessons_dir": "docs/lessons",
    "remote": "origin",
    "branch": None,
    "doc_paths": ["docs/", "START_PROMPT.md"],
    "budget_handoff": 12000,
    "budget_boot": 40000,
    "read_budget": 400000,
    "main_check": "full",
    "inline_under": 1000,
    "metrics": "docs/HK_METRICS.tsv",
    "learned": "docs/HK_LEARNED.md",
    "procedure": None,
    "checks": {},
    "machines_check": None,
    "external_refs": [],
    "budget_ref": 0,
    "budget_pack": 0,
    "inline_ref_max": 0,
    "archive_dir": "docs/handoffs",
    "zero_ok": [],
    "local_remote_ok": False,
    "permanent_branches": [],
    "format": None,
}

VERSION = "9"
LEARNED_HEADER = ["Id", "Added", "Note", "Evidence", "Last seen"]
LEARNED_MAX_ROWS = 20
LEARNED_MAX_CHARS = 2000
# Columns are only ever appended, so rows written by an older version still parse (missing cells are "-").
METRICS_COLUMNS = ["time", "machine", "commit", "boot_chars", "handoff_chars", "first_fails",
                   "offmap", "fetched", "unused_when", "budget_level", "coldstart", "learned_ids",
                   "last_verdict",
                   # v5 part 2: misses, graded cold start, learn loop
                   "misses", "miss_missing_state", "miss_wrong_next", "miss_stale_ref",
                   "miss_missing_rule", "miss_wrong_fact", "miss_had_to_ask_owner",
                   "coldstart_right", "coldstart_asked", "coldstart_model",
                   "learned_active", "learned_retired", "tune_proposed", "tune_applied",
                   # v5 part 3: session measurements
                   "check_runs", "check_seconds", "model", "session_tokens", "repo", "hooks",
                   # v5 sharing: Next, Parked and Exists rows changed since the previous recorded handoff
                   "tasks_changed",
                   # v5 fix 2: how many refs were fetched (hk get or a hook-seen read); '-' means not measured
                   "fetched_count",
                   # lead rule: pass rows the last check of this handoff could not verify on this machine
                   "unverifiable"]
METRICS_V4_WIDTH = 12
# Why the working session found the previous handoff lacking (hk miss). A closed list, so it can be pooled.
MISS_TAGS = ("missing_state", "wrong_next", "stale_ref", "missing_rule", "wrong_fact", "had_to_ask_owner")
MISSES_LOG = ".hk/misses.tsv"
GRADE_FILE = ".hk/grade.json"
QUIZ_FILE = ".hk/quiz.json"  # the quizzes asked: seed -> asked count, handoff hash, key shown
TUNE_FILE = ".hk/tune.json"
QUIZ_SIZE = 8
# A whole file this large in Read first is what tripled one project's boot; cite a section instead.
LARGE_REF_CHARS = 8000
# Pooled tuning may move a budget only inside these hard limits; an hk.json value always wins.
BUDGET_LIMITS = {"budget_boot": ("boot_budget_chars", 10000, 60000),
                 "budget_handoff": ("handoff_budget_chars", 6000, 20000)}
LEARN_RETIRE_AFTER = 10  # records without confirmation before a learned row is retired
CHECK_RUNS = ".hk/check_runs.tsv"
CHECK_RUNS_COLUMNS = ["time", "tip", "failed", "verdict", "secs", "unverifiable"]
BOOTS_LOG = ".hk/boots.tsv"
CHECK_MEANINGS = {
    "C1": "worktree has uncommitted or untracked changes",
    "C2": "local branch differs from the remote branch",
    "C3": "handoff missing, malformed or over budget",
    "C4": "anchor empty or changed without a recorded decision",
    "C5": "State Main line wrong, stale or without proof",
    "C6": "Next table or its briefs wrong",
    "C7": "a Read first or Read when ref does not resolve",
    "C8": "boot output over budget, or Read first cites a large whole file",
    "C9": "an Exists row is not backed by evidence",
    "C10": "a Parked branch is missing or stale",
    "C11": "a CONTEXT_MAP ref does not resolve",
    "C12": ".hk/ is not git-ignored",
    "C13": "a ledger row was edited by hand",
    "C14": "a secret-like value in the handoff",
    "C15": "a learned file is over its caps or lacks evidence",
    "C16": "a Questions or Findings cross-reference is wrong",
    "C17": "a State 'Merged' line names a commit that is not merged",
    "C18": "the previous handoff was replaced without being archived",
    "C19": "a TODO placeholder is left in the handoff",
}
# One-line fix hint printed at the end of every FAIL line of that check.
FIX_HINTS = {
    "C1": "commit, stash or remove the changes; prune or restore missing worktree folders",
    "C2": "push the branch (or delete it if the work is abandoned), then re-run",
    "C3": "fix the handoff to the format in FORMAT.md and keep it under budget_handoff",
    "C4": "restore the fixed Anchor line, or record the owner decision and cite it on an Anchor change: line",
    "C5": "run `hk run full --record` on the integration branch and put that sha and result on the Main line",
    "C6": "number Next rows 1..n, name a brief (or '-') and a model tier on each, brief row 1 on an open branch",
    "C7": "cite an existing file or section (path#Heading) that exists on the pushed branch",
    "C8": "trim Read first: cite a #Section or @tail:N instead of a whole large file",
    "C9": "tie each Exists row to evidence that touches its Paths; live/deployed need a deploy ledger row",
    "C10": "list every unmerged remote branch in Parked with its tip (or a long-lived data branch in hk.json "
           "permanent_branches); drop merged ones; back pass claims with hk run",
    "C11": "fix the CONTEXT_MAP refs, or create the map (hk init), or list the check in hk.json zero_ok",
    "C12": "add .hk/ to .gitignore and push",
    "C13": "never edit the ledger; restore the row from git or re-run the check with hk run --record",
    "C14": "remove the secret or address from the handoff",
    "C15": "trim the learned file to its caps and give every row its evidence",
    "C16": "make Blocks name an existing Next row and Findings.File an existing path",
    "C17": "list only commits that are ancestors of the pushed tip on a Merged line",
    "C18": "copy the previously recorded handoff into the archive folder (git show <commit>:<handoff>)",
    "C19": "replace every TODO in the handoff with the real text",
}
# What each check counts; a check that examined zero of these is NOT RUN, which fails the verdict.
EXAMINED_ITEMS = {
    "C1": "worktrees", "C2": "branches and detached heads", "C3": "handoff files",
    "C4": "Anchor keys", "C5": "Main lines", "C6": "Next rows", "C7": "Read first/Read when refs",
    "C8": "boot builds", "C9": "Exists rows", "C10": "Parked rows and remote branches",
    "C11": "CONTEXT_MAP rows", "C12": ".gitignore files", "C13": "ledger rows",
    "C14": "handoff files", "C15": "learned file locations", "C16": "Questions/Findings tables",
    "C17": "State lines", "C18": "handoff versions", "C19": "handoff files",
}
# Checks that need the handoff text; when it is missing C3 fails and these are not reported as NOT RUN.
NEEDS_HANDOFF = {"C4", "C5", "C6", "C7", "C8", "C9", "C10", "C14", "C16", "C17", "C18", "C19"}
# Checks that may examine nothing while the handoff is still the untouched `hk init` skeleton.
SKELETON_ZERO_OK = {"C9", "C13"}
NAME_RE = re.compile(r"^[A-Za-z0-9._/][A-Za-z0-9._/-]*$")
INT_KEYS = ["budget_handoff", "budget_boot", "read_budget", "inline_under", "budget_ref",
            "budget_pack", "inline_ref_max"]
PATH_KEYS = ["handoff", "context_map", "ledger", "briefs_dir", "decisions", "lessons_dir",
             "metrics", "learned"]
PATH_KEYS.append("archive_dir")
LOCAL_LEDGER = ".hk/ledger.tsv"
READS_LOG = ".hk/reads.tsv"
JOBS_LOG = ".hk/jobs.tsv"
LEDGER_COLUMNS = ["time", "machine", "commit", "dirty", "label", "exit",
                  "secs", "log_sha", "cmd", "row_sha"]

BOOT_SECTIONS = ["Anchor", "State", "Next", "Questions", "How to work",
                 "Read first", "Read when", "Never read"]
DEMAND_SECTIONS = ["Exists", "Parked", "Findings", "Decisions", "Machines"]
ALL_SECTIONS = BOOT_SECTIONS + DEMAND_SECTIONS

TABLE_HEADERS = {
    "Next": ["#", "Step", "Brief", "Model", "Done when"],
    "Questions": ["#", "Question", "Blocks"],
    "Read first": ["Ref"],
    "Read when": ["Trigger", "Ref"],
    "Never read": ["Path"],
    "Exists": ["Piece", "Status", "Evidence", "Paths"],
    "Parked": ["Branch", "Tip", "Verified", "Not verified", "Next"],
    "Findings": ["Sev", "Finding", "File"],
}

ANCHOR_KEYS = ["Goal", "Milestone", "Ends when", "Workflow", "Out of scope",
               "Decides"]
FIXED_ANCHOR_KEYS = ["Goal", "Workflow", "Out of scope", "Decides"]

MAIN_RE = re.compile(
    r"^Main:\s*(\S+)\s*@\s*([0-9a-fA-F]{7,40})\s+check:(pass|fail|not-run)\s*$")
SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*\S{8,}")
BARE_TOKEN_RE = re.compile(r"\b(ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}"
                           r"|xox[bap]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
MODEL_TIERS = ("smallest", "middle", "strongest")
MODEL_FAMILY_RE = re.compile(r"(?i)(haiku|sonnet|opus|fable|claude|gpt|gemini|llama|qwen|mistral|deepseek|\bo\d)")
PASS_CLAIM_RE = re.compile(r"(?i)\bpass(?:es|ed)?\b|\b\d+\s+tests?\b")
DEPLOY_STATUS_RE = re.compile(r"(?i)\b(live|deployed|shipped|released|in production)\b")
NEGATION_RE = re.compile(r"(?i)\b(not|never|no)\b[\w -]{0,20}$")
DEPLOY_LABEL_RE = re.compile(r"(?i)deploy|live|release|ship|prod")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
TODO_RE = re.compile(r"\bTODO\b")
EVIDENCE_RE = re.compile(r"^(check:)?([0-9a-fA-F]{7,40})$")

REPORT_SHAPE = """REPORT (20 lines at most)
status: <word>
branch: <name> @ <sha>
changed: <files>
check: <last lines of the Done-when command>
questions: <none or list>"""


# ---------------------------------------------------------------- git helpers

def git_run(cwd, args):
    """Run git with an argument list in cwd. Return (returncode, stdout bytes, stderr text)."""
    try:
        proc = subprocess.run(["git", "-c", "core.quotepath=off"] + list(args),
                              cwd=cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE)
    except OSError:
        raise HkError("git not found")
    return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")


def git_out(cwd, args):
    """Run git, raise HkError on failure, return stdout text without the final newline."""
    rc, out, err = git_run(cwd, args)
    if rc != 0:
        first = err.strip().split("\n")[0] if err.strip() else "exit %d" % rc
        raise HkError("git %s failed: %s" % (args[0], first))
    return out.decode("utf-8", "replace").rstrip("\r\n")


def git_lines(cwd, args):
    """Run git and return the non-empty lines of its output (empty list on failure)."""
    rc, out, _ = git_run(cwd, args)
    if rc != 0:
        return []
    text = out.decode("utf-8", "replace")
    return [line.rstrip("\r") for line in text.split("\n") if line.strip()]


def rev_parse(root, rev):
    """Return the full commit sha for a revision, or None if it does not resolve."""
    if rev.startswith("-"):
        return None
    rc, out, _ = git_run(root, ["rev-parse", "--verify", "--quiet", rev + "^{commit}"])
    if rc != 0:
        return None
    return out.decode("utf-8", "replace").strip() or None


def locate_root(cwd=None):
    """Return (root, has_git). Inside a git repository the root is its top folder.

    Outside git it is the nearest ancestor folder holding hk.json or docs/HANDOFF.md."""
    try:
        proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode == 0:
            return os.path.normpath(proc.stdout.decode("utf-8", "replace").strip()), True
    except OSError:
        pass
    current = os.path.abspath(cwd or os.getcwd())
    while True:
        if (os.path.isfile(os.path.join(current, "hk.json"))
                or os.path.isfile(os.path.join(current, "docs", "HANDOFF.md"))):
            return current, False
        parent = os.path.dirname(current)
        if parent == current:
            raise HkError("not inside a git repository or a handoff folder")
        current = parent


def need_git(has_git):
    """Raise HkError when a command that needs git runs outside a git repository."""
    if not has_git:
        raise HkError("this command needs a git repository")


def default_branch(root, remote):
    """Pick the integration branch: dev if the remote has it, else the remote's default."""
    if rev_parse(root, "refs/remotes/%s/dev" % remote):
        return "dev"
    rc, out, _ = git_run(root, ["symbolic-ref", "--short",
                                "refs/remotes/%s/HEAD" % remote])
    if rc == 0:
        name = out.decode("utf-8", "replace").strip()
        prefix = remote + "/"
        if name.startswith(prefix):
            return name[len(prefix):]
    for candidate in ("main", "master"):
        if rev_parse(root, "refs/remotes/%s/%s" % (remote, candidate)):
            return candidate
    return git_out(root, ["rev-parse", "--abbrev-ref", "HEAD"])


def valid_name(value):
    """True if a remote or branch name is safe to hand to git (no leading '-', no '..')."""
    return (isinstance(value, str) and NAME_RE.match(value) is not None
            and ".." not in value)


def parse_config(text):
    """Parse hk.json text. Return (cfg, errors); a bad key keeps its default and adds an error."""
    cfg = dict(DEFAULTS)
    for key in BUDGET_LIMITS:
        cfg[key] = tuned_default(key)
    errors = []
    if text is None:
        return cfg, errors
    try:
        data = json.loads(text)
    except ValueError:
        return cfg, ["hk.json is not valid JSON"]
    if not isinstance(data, dict):
        return cfg, ["hk.json must hold an object"]
    for key, value in data.items():
        if key not in DEFAULTS:
            continue
        problem = None
        if key in ("remote", "branch"):
            if not valid_name(value):
                problem = "must be a safe name matching %s" % NAME_RE.pattern
        elif key == "doc_paths":
            if not (isinstance(value, list) and value
                    and all(isinstance(v, str) and v for v in value)):
                problem = "must be a non-empty list of strings"
        elif key in INT_KEYS:
            if not (isinstance(value, int) and not isinstance(value, bool) and value >= 0):
                problem = "must be a non-negative integer"
        elif key == "zero_ok":
            if not (isinstance(value, list)
                    and all(isinstance(v, str) and re.match(r"^C\d+$", v) for v in value)):
                problem = "must be a list of check ids such as C11"
        elif key == "permanent_branches":
            if not (isinstance(value, list) and all(isinstance(v, str) and v for v in value)):
                problem = "must be a list of branch name globs"
        elif key == "format":
            if not (isinstance(value, int) and not isinstance(value, bool) and value >= 4):
                problem = "must be a format number such as 5"
        elif key == "local_remote_ok":
            if not isinstance(value, bool):
                problem = "must be true or false"
        elif key == "external_refs":
            if not (isinstance(value, list)
                    and all(isinstance(v, str) and os.path.isabs(v) for v in value)):
                problem = "must be a list of absolute paths"
        elif key == "checks":
            if not (isinstance(value, dict) and all(
                    isinstance(k, str) and k and isinstance(v, str) and v
                    for k, v in value.items())):
                problem = "must map label to command string"
        elif key == "procedure":
            if isinstance(value, str) and value:
                pass
            elif (isinstance(value, dict) and isinstance(value.get("path"), str)
                  and value["path"]
                  and (value.get("lines") is None
                       or (isinstance(value["lines"], str)
                           and re.match(r"^\d+-\d+$", value["lines"])))):
                pass
            else:
                problem = 'must be a path or {"path": ..., "lines": "a-b"}'
        elif not (isinstance(value, str) and value):
            problem = "must be a non-empty string"
        elif key in PATH_KEYS:
            try:
                check_ref_path(value, norm_path(value))
            except HkError as err:
                problem = str(err)
        if problem:
            errors.append("hk.json %s: %s" % (key, problem))
        else:
            cfg[key] = value
    return cfg, errors


_KITSHARE = []  # cache: [module or None], filled on first use


def kitshare_module():
    """Return the kitshare module, or None when it is missing or broken (then hk refuses to run).

    The installer puts kitshare.py and schema.json beside hk.py; in the source repository they live in common/."""
    if _KITSHARE:
        return _KITSHARE[0]
    module = None
    here = os.path.dirname(os.path.abspath(__file__))
    for folder in (here, os.path.join(os.path.dirname(os.path.dirname(here)), "common")):
        if not os.path.isfile(os.path.join(folder, "kitshare.py")):
            continue
        if folder not in sys.path:
            sys.path.insert(0, folder)
        try:
            import kitshare as module  # noqa: F811
        except Exception:  # a broken copy is treated as missing
            module = None
        break
    _KITSHARE.append(module)
    return module


INTERNAL_ERROR_EXIT = 70


def save_fault(command):
    """Save the exception being handled through kitshare, so it can be reported and fixed.

    Return the text for the user, '' when nothing was saved. Never raises. A usage error or a closed
    pipe is expected and is not a fault."""
    exc_info = sys.exc_info()
    if isinstance(exc_info[1], (HkError, BrokenPipeError)):
        return ""
    capture = getattr(kitshare_module(), "capture_fault", None)  # an older kitshare does not have it
    if capture is None:
        return ""
    try:
        return capture("handoff", release_number(), command, exc_info=exc_info) or ""
    except Exception:
        return ""


def report_internal_error(command):
    """Save the unexpected exception being handled, say so on stderr, and return the exit code."""
    sys.stderr.write("hk: internal error (%s)\n" % sys.exc_info()[0].__name__)
    if os.environ.get("HK_DEBUG") == "1":
        traceback.print_exc()
    saved = save_fault(command)
    if saved:
        sys.stderr.write(saved.rstrip("\n") + "\n")
    return INTERNAL_ERROR_EXIT


def tuned_default(key):
    """Return the default for a budget key: the pooled tuning value if kitshare has one, clamped to hk's limits."""
    name, low, high = BUDGET_LIMITS[key]
    module = kitshare_module()
    if module is None:
        return DEFAULTS[key]
    try:
        return int(module.tuned("handoff", name, DEFAULTS[key], low, high))
    except Exception:
        return DEFAULTS[key]


def load_config(root, has_git=True):
    """Return the config from hk.json in the working tree; raise HkError if it is bad."""
    cfg, errors = parse_config(read_at(root, "hk.json", None))
    if errors:
        raise HkError(errors[0])
    if not cfg.get("branch"):
        cfg["branch"] = default_branch(root, cfg["remote"]) if has_git else "main"
    cfg["_git"] = has_git
    return cfg


def setup(cwd=None):
    """Find the root and load its config. Return (root, cfg); cfg['_git'] says if git is available."""
    root, has_git = locate_root(cwd)
    return root, load_config(root, has_git)


def norm_path(path):
    """Normalise a repository path: forward slashes, no leading ./."""
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def check_safe_path(root, rel):
    """Refuse a working-tree path that passes through a symlink or whose real path leaves the root."""
    current = root
    for part in rel.split("/"):
        if part:
            current = os.path.join(current, part)
            if os.path.islink(current):
                raise HkError("refused: %s is or passes through a symlink" % rel)
    real_root = os.path.realpath(root)
    real = os.path.realpath(current)
    if real != real_root and not real.startswith(real_root + os.sep):
        raise HkError("refused: %s leaves the repository" % rel)


def read_at(root, path, gitref):
    """Return the text of a file, from the working tree (gitref None) or a git ref. None if absent."""
    path = norm_path(path)
    if gitref is None:
        check_safe_path(root, path)
        full = os.path.join(root, *path.split("/"))
        if not os.path.isfile(full):
            return None
        with open(full, "r", encoding="utf-8", errors="replace", newline="") as fh:
            text = fh.read()
    else:
        if gitref.startswith("-"):
            raise HkError("bad git ref '%s'" % gitref)
        rc, data, _ = git_run(root, ["cat-file", "blob", "%s:%s" % (gitref, path)])
        if rc != 0:
            return None
        text = data.decode("utf-8", "replace")
    return text.replace("\r\n", "\n")


def git_lines_strict(cwd, args):
    """Like git_lines, but raise HkError when git fails, so a failure is never read as 'nothing'."""
    return [line.rstrip("\r") for line in git_out(cwd, args).split("\n") if line.strip()]


def worktrees(root):
    """Return the non-bare worktrees as dicts: path, head, branch ('' when detached), missing.

    Raises HkError when git cannot list them (a failure must not look like zero worktrees)."""
    found = []
    current = None
    for line in git_lines_strict(root, ["worktree", "list", "--porcelain"]) + ["worktree "]:
        if line.startswith("worktree "):
            if current is not None and not current["bare"] and current["path"]:
                found.append(current)
            current = {"path": line[len("worktree "):], "head": "", "branch": "",
                       "bare": False, "missing": False}
        elif current is None:
            continue
        elif line == "bare":
            current["bare"] = True
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("branch refs/heads/"):
            current["branch"] = line[len("branch refs/heads/"):]
        elif line.startswith("prunable"):
            current["missing"] = True
    for tree in found:
        if not os.path.isdir(tree["path"]):
            tree["missing"] = True
    return found


def worktree_paths(root):
    """Return the paths of all non-bare worktrees of the repository (empty if git cannot list them)."""
    try:
        return [tree["path"] for tree in worktrees(root)]
    except HkError:
        return []


def worktree_of_branch(root, branch):
    """Return the path of the worktree that has the branch checked out, or None."""
    path = None
    for line in git_lines(root, ["worktree", "list", "--porcelain"]):
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line == "branch refs/heads/%s" % branch:
            return path
    return None


def status_count(path):
    """Count dirty paths in a worktree: porcelain lines (all untracked files) plus hidden-change flags.

    Raises HkError when the folder is missing or git fails there, never returns 0 for an error."""
    if not os.path.isdir(path):
        raise HkError("worktree folder %s is missing" % path)
    count = len(git_lines_strict(path, ["status", "--porcelain", "--untracked-files=all"]))
    for line in git_lines_strict(path, ["ls-files", "-v"]):
        flag = line[:1]
        if flag.islower():
            count += 1
        elif flag == "S" and os.path.lexists(os.path.join(path, line[2:])):
            # skip-worktree on a file that is present hides a local change; a sparse checkout
            # marks the files it leaves out the same way, and those are absent, so not changes
            count += 1
    return count


def short(sha):
    """Return the first 7 characters of a sha, or 'none'."""
    return sha[:7] if sha else "none"


def now_utc():
    """Return the current UTC time as ISO seconds, e.g. 2026-11-19T10:00:00Z."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------ text and refs

def parse_headings(lines):
    """Return (line index, level, text) for each markdown heading, skipping code fences."""
    heads = []
    in_fence = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = HEADING_RE.match(line)
        if match:
            heads.append((i, len(match.group(1)), match.group(2).strip()))
    return heads


def trim_blank_tail(lines):
    """Drop blank lines from the end of a list of lines."""
    lines = list(lines)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def extract_section(text, wanted):
    """Return the section whose heading equals (case-insensitive) or uniquely starts with wanted."""
    want = wanted.strip().lower()
    if not want:
        raise HkError("empty heading in ref")
    lines = text.split("\n")
    heads = parse_headings(lines)
    exact = [h for h in heads if h[2].lower() == want]
    if len(exact) > 1:
        raise HkError("heading '%s' matches %d sections" % (wanted, len(exact)))
    if len(exact) == 1:
        chosen = exact[0]
    else:
        prefix = [h for h in heads if h[2].lower().startswith(want)]
        if len(prefix) == 0:
            raise HkError("heading '%s' not found" % wanted)
        if len(prefix) > 1:
            raise HkError("heading '%s' is ambiguous (%d matches)" % (wanted, len(prefix)))
        chosen = prefix[0]
    start, level = chosen[0], chosen[1]
    end = len(lines)
    for head in heads:
        if head[0] > start and head[1] <= level:
            end = head[0]
            break
    return "\n".join(trim_blank_tail(lines[start:end]))


def split_ref(refstr):
    """Split a ref into (path, kind, arg); kind is 'file', 'section' or 'tail'."""
    refstr = refstr.strip().strip("`").strip()
    match = re.match(r"^(.*)@tail:(\d+)$", refstr)
    if match:
        return norm_path(match.group(1)), "tail", int(match.group(2))
    if "#" in refstr:
        path, heading = refstr.split("#", 1)
        return norm_path(path), "section", heading
    return norm_path(refstr), "file", None


def check_ref_path(refstr, path):
    """Refuse a ref path that is empty, absolute, has a '..' segment or starts with '-'."""
    if not path:
        raise HkError("ref '%s' has no path" % refstr)
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path) or os.path.isabs(path):
        raise HkError("ref '%s': absolute path not allowed" % refstr)
    if ".." in path.split("/"):
        raise HkError("ref '%s': '..' not allowed" % refstr)
    if path.startswith("-"):
        raise HkError("ref '%s': path must not start with '-'" % refstr)


def parse_ref(root, refstr, cfg=None):
    """Parse a ref. Return (branch gitref or None, path, kind, arg); raise HkError if unsafe.

    A ref starting with '<branch>:' is branch-qualified when that branch exists on the remote."""
    text = refstr.strip().strip("`").strip()
    forced = None
    head = re.split(r"[#@]", text, maxsplit=1)[0]
    if cfg is not None and os.path.isabs(head) and norm_path(head) in [
            norm_path(e) for e in cfg.get("external_refs", [])]:
        path, kind, arg = split_ref(text)
        return None, path, kind, arg
    if cfg is not None and ":" in head:
        if not cfg.get("_git", True):
            raise HkError("ref '%s': branch-qualified refs need a git repository" % refstr)
        name, rest = text.split(":", 1)
        full = "refs/remotes/%s/%s" % (cfg["remote"], name)
        if valid_name(name) and rev_parse(root, full):
            forced = full
            text = rest
    path, kind, arg = split_ref(text)
    check_ref_path(refstr, path)
    return forced, path, kind, arg


class ExternalMissing(HkError):
    """A cited external_refs file does not exist on this machine (a warning, not a failure)."""


def read_external(path):
    """Return the text of an external_refs file; raise ExternalMissing if it is absent."""
    if not os.path.isfile(path):
        raise ExternalMissing("external ref %s not found on this machine" % path)
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        return fh.read().replace("\r\n", "\n")


def is_external(cfg, path):
    """True if path is an absolute file listed in cfg external_refs."""
    return (cfg is not None and os.path.isabs(path)
            and norm_path(path) in [norm_path(e) for e in cfg.get("external_refs", [])])


def resolve_ref(root, refstr, gitref, cfg=None):
    """Return (path, content) for a ref; raise HkError if it does not resolve."""
    forced, path, kind, arg = parse_ref(root, refstr, cfg)
    if is_external(cfg, path):
        text = read_external(path)
        if kind == "file":
            return path, text
        if kind == "tail":
            lines = text.split("\n")
            if lines and lines[-1] == "":
                lines.pop()
            return path, "\n".join(lines[-arg:] if arg > 0 else [])
        try:
            return path, extract_section(text, arg)
        except HkError as err:
            raise HkError("ref '%s': %s" % (refstr, err))
    if forced is not None:
        gitref = forced
    text = read_at(root, path, gitref)
    if text is None:
        raise HkError("ref '%s': file not found" % refstr)
    if gitref is not None:
        listing = git_lines(root, ["ls-tree", gitref, "--", path])
        if listing and listing[0].startswith("120000 "):
            raise HkError("ref '%s': symlink not allowed" % refstr)
    if kind == "file":
        return path, text
    if kind == "tail":
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        return path, "\n".join(lines[-arg:] if arg > 0 else [])
    try:
        return path, extract_section(text, arg)
    except HkError as err:
        raise HkError("ref '%s': %s" % (refstr, err))


def ref_path(root, cfg, refstr):
    """Return only the file path of a ref (the raw text if the ref is unsafe)."""
    try:
        return parse_ref(root, refstr, cfg)[1]
    except HkError:
        return norm_path(refstr)


def glob_match(pattern, path):
    """Match a forward-slash path against a glob; a trailing /** means everything under that folder."""
    pattern = norm_path(pattern)
    path = norm_path(path)
    if pattern.endswith("/**"):
        return path.startswith(pattern[:-2])
    return fnmatch.fnmatchcase(path, pattern)


def literal_prefix(pattern):
    """Return the part of a glob before its first wildcard character."""
    pattern = norm_path(pattern)
    cut = len(pattern)
    for ch in "*?[":
        pos = pattern.find(ch)
        if pos != -1 and pos < cut:
            cut = pos
    return pattern[:cut]


def globs_overlap(a, b):
    """True if two globs could cover a common path (equal, or one matches the other's literal prefix)."""
    a = norm_path(a)
    b = norm_path(b)
    if a == b:
        return True
    return glob_match(a, literal_prefix(b)) or glob_match(b, literal_prefix(a))


def split_list(value, sep):
    """Split a cell on sep, strip backticks and blanks, drop empty items."""
    items = [item.replace("`", "").strip() for item in value.split(sep)]
    return [item for item in items if item]


# -------------------------------------------------------- handoff and tables

def split_row(line):
    """Split one markdown table row into cells, with backticks removed."""
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    cells = re.split(r"(?<!\\)\|", line)
    return [c.replace("\\|", "|").replace("`", "").strip() for c in cells]


def parse_table(lines, expected_header):
    """Parse a markdown table. Return (rows, errors); rows are lists of cell strings."""
    errors = []
    table_lines = [l.strip() for l in lines if l.strip().startswith("|")]
    if len(table_lines) < 2:
        return [], ["table header or separator missing"]
    header = split_row(table_lines[0])
    if [h.lower() for h in header] != [h.lower() for h in expected_header]:
        errors.append("header is '%s', expected '%s'"
                      % (" | ".join(header), " | ".join(expected_header)))
    if not re.match(r"^\|?[\s:\-|]+\|?$", table_lines[1]) or "-" not in table_lines[1]:
        errors.append("separator row missing")
    rows = []
    for number, line in enumerate(table_lines[2:], start=1):
        cells = split_row(line)
        if len(cells) != len(expected_header):
            errors.append("row %d has %d cells, expected %d"
                          % (number, len(cells), len(expected_header)))
            continue
        if any(cells):
            rows.append(cells)
    return rows, errors


def parse_handoff(text):
    """Parse a handoff. Return (sections, errors); sections maps name to {'heading', 'body'}."""
    lines = text.split("\n")
    heads = parse_headings(lines)
    errors = []
    sections = {}
    if not any(h[1] == 1 and h[2].lower() == "handoff" for h in heads):
        errors.append("title '# Handoff' missing")
    top = [h for h in heads if h[1] <= 2]
    for pos, head in enumerate(top):
        index, level, name = head
        if level != 2:
            continue
        end = top[pos + 1][0] if pos + 1 < len(top) else len(lines)
        if name in sections:
            errors.append("duplicate section '%s'" % name)
        elif name not in ALL_SECTIONS:
            errors.append("unknown section '%s'" % name)
        else:
            sections[name] = {"heading": lines[index], "body": lines[index + 1:end]}
    for name in ALL_SECTIONS:
        if name not in sections:
            errors.append("section '%s' missing" % name)
    in_file_order = []
    for head in top:
        if head[1] == 2 and head[2] in ALL_SECTIONS and head[2] not in in_file_order:
            in_file_order.append(head[2])
    expected_order = [n for n in ALL_SECTIONS if n in in_file_order]
    if in_file_order != expected_order:
        errors.append("sections out of order: found %s" % ", ".join(in_file_order))
    for name, header in TABLE_HEADERS.items():
        if name in sections:
            for line in sections[name]["body"]:
                if line.strip() and not line.strip().startswith("|"):
                    errors.append("%s: line is not a table row: %s" % (name, line.strip()[:40]))
            _, table_errors = parse_table(sections[name]["body"], header)
            for err in table_errors:
                errors.append("%s: %s" % (name, err))
    errors.extend(duplicate_errors(sections))
    if "State" in sections:
        info = state_info(sections)
        if info["extra"] > 10:
            errors.append("State: more than 10 free lines")
    return sections, errors


def duplicate_errors(sections):
    """Return errors for a repeated Anchor key, a second Main: line or a second Anchor change: line."""
    errors = []
    if "Anchor" in sections:
        counts = {}
        for line in sections["Anchor"]["body"]:
            match = re.match(r"^([A-Za-z ]+?):[ \t]*(.*)$", line.strip())
            if match and match.group(1) in ANCHOR_KEYS:
                counts[match.group(1)] = counts.get(match.group(1), 0) + 1
        for key in ANCHOR_KEYS:
            if counts.get(key, 0) > 1:
                errors.append("Anchor: '%s' appears %d times" % (key, counts[key]))
    if "State" in sections:
        body = [l.strip() for l in sections["State"]["body"]]
        if len([l for l in body if l.startswith("Main:")]) > 1:
            errors.append("State: more than one Main line")
        if len([l for l in body if l.startswith("Anchor change:")]) > 1:
            errors.append("State: more than one Anchor change line")
    return errors


def section_rows(sections, name):
    """Return the table rows of a section (empty list if the section is missing or malformed)."""
    if name not in sections:
        return []
    rows, _ = parse_table(sections[name]["body"], TABLE_HEADERS[name])
    return rows


def section_text(sections, name):
    """Return the body text of a section without surrounding blank lines."""
    if name not in sections:
        return ""
    return "\n".join(trim_blank_tail(sections[name]["body"])).strip("\n")


def anchor_values(sections):
    """Return a dict of the Anchor keys found in the handoff (missing keys are absent)."""
    values = {}
    if "Anchor" not in sections:
        return values
    for line in sections["Anchor"]["body"]:
        match = re.match(r"^([A-Za-z ]+?):[ \t]*(.*)$", line.strip())
        if match and match.group(1) in ANCHOR_KEYS:
            values[match.group(1)] = match.group(2).strip()
    return values


def state_info(sections):
    """Return the State facts: main_line (first), main_lines, match (or None), anchor_change id, extra count."""
    info = {"main_line": "", "main_lines": [], "match": None, "anchor_change": "", "extra": 0,
            "running": []}
    if "State" not in sections:
        return info
    for line in sections["State"]["body"]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Main:"):
            info["main_lines"].append(stripped)
            if not info["main_line"]:
                info["main_line"] = stripped
        elif stripped.startswith("Running:"):
            info["running"].append(stripped[len("Running:"):].strip())
        elif stripped.startswith("Anchor change:"):
            if not info["anchor_change"]:
                info["anchor_change"] = stripped[len("Anchor change:"):].strip()
        else:
            info["extra"] += 1
    if info["main_line"]:
        info["match"] = MAIN_RE.match(info["main_line"])
    return info


def load_handoff(root, cfg, gitref):
    """Read and parse the handoff from the tree or a git ref. Return (text, sections, errors)."""
    text = read_at(root, cfg["handoff"], gitref)
    if text is None:
        raise HkError("handoff %s not found" % cfg["handoff"])
    sections, errors = parse_handoff(text)
    return text, sections, errors


# ------------------------------------------------------------------- briefs

def brief_path(cfg, name):
    """Turn a brief cell or argument (path or bare id) into a repository path."""
    name = norm_path(name.replace("`", ""))
    if name.endswith(".md") or "/" in name:
        return name
    return "%s/%s.md" % (cfg["briefs_dir"].rstrip("/"), name)


def check_pipe_lines(lines, label):
    """Raise HkError for a line holding ' | ' that does not start with '|' (a broken table row).

    Only for files that are tables (the context map). Briefs are prose, so they never use it.
    Lines inside code fences are ignored."""
    in_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence or " | " not in line or stripped.startswith("|"):
            continue
        raise HkError("%s: line is not a table row: %s" % (label, stripped[:40]))


def parse_brief(text):
    """Parse a brief. Return a dict with id, model, branch, touch, done, read; raise HkError."""
    lines = text.split("\n")
    match = re.match(r"^# Brief:\s*(\S.*?)\s*$", lines[0]) if lines else None
    if not match:
        raise HkError("brief: first line must be '# Brief: <id>'")
    fields = {}
    has_task = False
    first_heading = None
    for line in lines[1:]:
        if line.startswith("## "):
            if line.strip() == "## Task":
                has_task = True
            else:
                first_heading = line.strip()
            break
        field = re.match(r"^(Model|Branch|Base|Touch|Done when|Read):[ \t]*(.*?)\s*$", line)
        if field:
            fields[field.group(1)] = field.group(2)
    for key in ("Model", "Branch", "Touch", "Done when"):
        if not fields.get(key):
            raise HkError("brief %s: field '%s' missing or empty" % (match.group(1), key))
    if not has_task:
        if first_heading:
            raise HkError("brief %s: '## Task' must be the first '##' section; the first is '%s'"
                          % (match.group(1), first_heading))
        raise HkError("brief %s: '## Task' section missing" % match.group(1))
    done = [c.strip() for c in re.findall(r"`([^`]*)`", fields["Done when"]) if c.strip()]
    if not done:
        raise HkError("brief %s: 'Done when' has no backticked command" % match.group(1))
    branch = fields["Branch"].replace("`", "").strip()
    if not valid_name(branch):
        raise HkError("brief %s: bad branch name '%s'" % (match.group(1), branch))
    touch = split_list(fields["Touch"], ",")
    for item in touch:
        if re.search(r"[\s()\"'`;|<>]", item):
            raise HkError("brief %s: Touch item '%s' is not a glob (globs only, comma-separated)"
                          % (match.group(1), item))
    return {
        "id": match.group(1),
        "model": fields["Model"],
        "branch": branch,
        "base": fields.get("Base", "").replace("`", "").strip(),
        "touch": touch,
        "done": done,
        "read": split_list(fields.get("Read", ""), ";"),
    }


def load_brief(root, cfg, name, gitref):
    """Read and parse a brief by path or id. Return (path, text, parsed)."""
    candidate = name.strip()
    if gitref is None and os.path.isfile(candidate):
        rel = os.path.relpath(os.path.abspath(candidate), root)
        path = norm_path(rel)
    else:
        path = brief_path(cfg, candidate)
    text = read_at(root, path, gitref)
    if text is None:
        raise HkError("brief %s not found" % path)
    return path, text, parse_brief(text)


# --------------------------------------------------------------- context map

def load_context_map(root, cfg, gitref):
    """Return the CONTEXT_MAP rows as dicts (paths, read, lessons); empty if no map exists."""
    text = read_at(root, cfg["context_map"], gitref)
    if text is None:
        return []
    check_pipe_lines(text.split("\n"), "context map")
    rows, errors = parse_table(text.split("\n"), ["Paths", "Read", "Lessons"])
    if errors:
        raise HkError("context map: %s" % errors[0])
    result = []
    for cells in rows:
        result.append({"paths": split_list(cells[0], ","),
                       "read": split_list(cells[1], ";"),
                       "lessons": split_list(cells[2], ",")})
    return result


def map_row_refs(root, cfg, row, gitref):
    """Return the refs of a map row: its Read refs, then each existing lesson file."""
    refs = list(row["read"])
    for area in row["lessons"]:
        lesson = "%s/%s.md" % (cfg["lessons_dir"].rstrip("/"), area)
        if read_at(root, lesson, gitref) is not None:
            refs.append(lesson)
    return refs


def dedupe(items):
    """Remove duplicates from a list, keeping the first occurrence of each."""
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


# -------------------------------------------------------------------- ledger

def sha12(text):
    """Return the first 12 hex characters of the sha256 of a text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def row_sha_of(fields):
    """Return the row_sha for the nine fields before row_sha."""
    return sha12("\t".join(fields))


def parse_ledger(text):
    """Return the ledger rows (lists of fields), skipping the header and blank lines."""
    rows = []
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if not line.strip() or line.startswith("time\t"):
            continue
        rows.append(line.split("\t"))
    return rows


def row_valid(fields):
    """True if a ledger row has ten fields and its row_sha recomputes."""
    return len(fields) == 10 and row_sha_of(fields[:9]) == fields[9]


def is_pass_row(fields, commit, label=None):
    """True if a row is a pass row for the full commit sha (and label, when given)."""
    if not row_valid(fields):
        return False
    if fields[2] != commit or fields[5] != "0" or fields[3] != "0":
        return False
    return label is None or fields[4] == label


def append_ledger(root, rel_path, fields):
    """Append one row to a ledger file, writing the header first if the file is new."""
    full = os.path.join(root, *rel_path.split("/"))
    folder = os.path.dirname(full)
    if folder and not os.path.isdir(folder):
        os.makedirs(folder)
    new = not os.path.isfile(full) or os.path.getsize(full) == 0
    with open(full, "a", encoding="utf-8", newline="\n") as fh:
        if new:
            fh.write("\t".join(LEDGER_COLUMNS) + "\n")
        fh.write("\t".join(fields) + "\n")


def clean_field(value):
    """Replace tabs and newlines with spaces so a field fits in one ledger cell."""
    return re.sub(r"[\t\r\n]", " ", value)


# ------------------------------------------------------------------ run/exec

def join_command(parts):
    """Join command words into one shell string (a single word is used as is)."""
    if len(parts) == 1:
        return parts[0]
    if os.name == "nt":
        return subprocess.list2cmdline(parts)
    return " ".join(shlex.quote(p) for p in parts)


def execute_run(root, label, command, record, ledger_path):
    """Run a command through the shell at the root, log it, add a ledger row.

    Return (exit code, output text, RESULT line)."""
    dirty = 1 if status_count(root) > 0 else 0
    commit = rev_parse(root, "HEAD") or "none"
    started = time.time()
    try:
        proc = subprocess.run(command, shell=True, cwd=root,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as err:
        raise HkError("cannot run command: %s" % err)
    secs = "%.1f" % (time.time() - started)
    # Plain newlines, so the log, its hash and the printed tail are the same on every system.
    output = proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    # The first log line names the commit, so a pass row can be tied to a real run of that commit.
    log_text = "hk run: label=%s commit=%s dirty=%d\n%s" % (clean_field(label), commit, dirty, output)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_label = re.sub(r"[^A-Za-z0-9._-]", "_", label)
    log_rel = ".hk/logs/%s-%s.log" % (stamp, safe_label)
    log_full = os.path.join(root, *log_rel.split("/"))
    if not os.path.isdir(os.path.dirname(log_full)):
        os.makedirs(os.path.dirname(log_full))
    with open(log_full, "w", encoding="utf-8", newline="") as fh:
        fh.write(log_text)
    machine = os.environ.get("HK_MACHINE") or socket.gethostname()
    fields = [now_utc(), clean_field(machine), commit, str(dirty),
              clean_field(label), str(proc.returncode), secs,
              sha12(log_text), clean_field(command)]
    fields.append(row_sha_of(fields))
    append_ledger(root, ledger_path if record else LOCAL_LEDGER, fields)
    verdict = "pass" if proc.returncode == 0 else "fail"
    result = "RESULT %s exit=%d commit=%s dirty=%d secs=%s log=%s" % (
        verdict, proc.returncode, short(commit), dirty, secs, log_rel)
    return proc.returncode, output, result


# -------------------------------------------------------------------- output

def set_utf8():
    """Make stdout and stderr write UTF-8 with plain newlines, where the Python version allows."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n")
        except (AttributeError, ValueError):
            pass


def emit(text):
    """Write text to stdout, ending with exactly one newline."""
    sys.stdout.write(text.rstrip("\n") + "\n")


def ref_block(ref, content):
    """Return a '=== ref (n chars)' line followed by the content."""
    return "=== %s (%d chars)\n%s" % (ref, len(content), content)


def listed_ref_block(ref, content, limit, prefix):
    """Return a '=== ref NOT INLINED' block: the size, how to read parts, and the Markdown headings."""
    file_part = ref.split("#", 1)[0]
    headings = [line for line in content.split("\n") if re.match(r"#{1,3} ", line)]
    lines = ["=== %s (%d chars) NOT INLINED (over inline_ref_max %d)" % (ref, len(content), limit),
             "Read only the parts your task needs: `%s get %s#<heading>` for a section, "
             "or your file tools for code." % (prefix, file_part)]
    if headings:
        lines.append("Headings:")
        lines.extend(headings[:60])
    return "\n".join(lines)


# ------------------------------------------------------------------ commands

def hk_command(root):
    """Return the command prefix that runs this hk.py as it must be typed, e.g. python3 .claude/skills/handoff/hk.py."""
    script = os.path.abspath(__file__)
    try:
        rel = os.path.relpath(script, root)
        if not rel.startswith("..") and not os.path.isabs(rel):
            script = rel
    except ValueError:
        pass
    script = script.replace("\\", "/")
    if os.name == "nt":
        interpreter = "python"
        if " " in script:
            script = '"%s"' % script
    else:
        interpreter = "python3"
        script = shlex.quote(script)
    return "%s %s" % (interpreter, script)


def build_boot(root, cfg, gitref, strict):
    """Build the boot output. Return (chunks, sizes, total chars).

    chunks are text pieces joined by newlines; sizes are (name, chars) pairs.
    With strict False, refs that do not resolve are skipped."""
    text, sections, errors = load_handoff(root, cfg, gitref)
    if strict and errors:
        raise HkError("handoff malformed: %s" % errors[0])
    blocks = []
    for name in BOOT_SECTIONS:
        if name in sections:
            body = trim_blank_tail(sections[name]["body"])
            blocks.append("\n".join([sections[name]["heading"]] + body))
    boot_part = "\n\n".join(blocks)
    chunks = [boot_part]
    sizes = [("boot sections", len(boot_part))]
    for cells in section_rows(sections, "Read first"):
        ref = cells[0]
        try:
            _, content = resolve_ref(root, ref, gitref, cfg)
        except ExternalMissing as err:
            warn = "WARN %s" % err
            chunks.append(warn)
            sizes.append((ref, len(warn)))
            continue
        except HkError:
            if strict:
                raise
            continue
        block = ref_block(ref, content)
        chunks.append(block)
        sizes.append((ref, len(block)))
    index_lines = []
    command = hk_command(root)
    for name in DEMAND_SECTIONS:
        if name not in sections:
            continue
        body = section_text(sections, name)
        if len(body) < cfg["inline_under"]:
            block = "\n".join([sections[name]["heading"]] + trim_blank_tail(sections[name]["body"]))
            chunks.append(block)
            sizes.append(("inline " + name, len(block)))
            continue
        if name in TABLE_HEADERS:
            count = len(section_rows(sections, name))
        else:
            count = len([l for l in body.split("\n") if l.strip()])
        index_lines.append("%s: %d rows, %d chars \u2014 %s get %s#%s"
                           % (name, count, len(body), command, cfg["handoff"], name))
    if index_lines:
        index_part = "\n".join(
            ["NOT LOADED. Fetch a section when a step or question needs it:"] + index_lines)
        chunks.append(index_part)
        sizes.append(("index", len(index_part)))
    total = len("\n".join(chunks)) + 1
    return chunks, sizes, total


def cmd_boot(args):
    """hk boot: print the boot sections, Read-first files and index, or only sizes."""
    root, cfg = setup()
    if args.ref:
        need_git(cfg["_git"])
    chunks, sizes, total = build_boot(root, cfg, args.ref, True)
    record_boot(root, cfg)
    boot_share()
    budget = cfg["budget_boot"]
    if args.measure:
        for name, size in sizes:
            emit("%s: %d" % (name, size))
    else:
        emit("\n".join(chunks))
    emit("BOOT %d chars, budget %d" % (total, budget))
    emit_question_reminder(root, cfg, args.ref)
    return 1 if total > budget else 0


def emit_question_reminder(root, cfg, gitref):
    """Open questions belong to the START of the next session, not to the end of the last one:
    tell the booting session to put them to the owner before it begins step 1."""
    _, sections, _ = load_handoff(root, cfg, gitref)
    count = len(section_rows(sections, "Questions"))
    if count:
        noun = "question" if count == 1 else "questions"
        emit("ASK FIRST: %d open %s for the owner (Questions table above). "
             "Ask them now, before starting Next row 1." % (count, noun))


def record_boot(root, cfg):
    """Append a row to .hk/boots.tsv, so sessions that never hand off still leave a trace."""
    commit = (rev_parse(root, "HEAD") or "-") if cfg["_git"] else "-"
    session = os.environ.get("HK_SESSION") or "-"
    try:
        append_tsv(root, BOOTS_LOG, ["time", "commit", "session"], [now_utc(), commit, session])
    except OSError:
        pass  # boot must work in a read-only folder


def log_read(root, path, chars, source="hk", session=None, ref=""):
    """Append one row to the read log .hk/reads.tsv (time session source path chars ref)."""
    full = os.path.join(root, *READS_LOG.split("/"))
    if not os.path.isdir(os.path.dirname(full)):
        os.makedirs(os.path.dirname(full))
    new = not os.path.isfile(full) or os.path.getsize(full) == 0
    if session is None:
        session = os.environ.get("HK_SESSION") or "-"
    with open(full, "a", encoding="utf-8", newline="\n") as fh:
        if new:
            fh.write("time\tsession\tsource\tpath\tchars\tref\n")
        fh.write("\t".join([now_utc(), session, source, path, str(chars),
                            clean_field(ref)]) + "\n")


def never_read_entries(root, cfg):
    """Return (Never-read entries, exact file paths cited by Read first / Read when) from the working-tree handoff."""
    text = read_at(root, cfg["handoff"], None)
    if text is None:
        return [], set()
    sections, _ = parse_handoff(text)
    entries = [cells[0] for cells in section_rows(sections, "Never read") if cells[0]]
    cited = set()
    for name in ("Read first", "Read when"):
        for cells in section_rows(sections, name):
            cited.add(ref_path(root, cfg, cells[-1]))
    return entries, cited


def is_never_read(path, entries, cited):
    """True if a path is under a Never-read entry and not cited exactly by a Read first/Read when ref."""
    path = norm_path(path)
    if path in cited:
        return False
    for entry in entries:
        entry = norm_path(entry)
        if not entry:
            continue
        probes = [path, path + "/"]
        if entry.endswith("/"):
            if any(q.startswith(entry) for q in probes):
                return True
        elif any(glob_match(entry, q) for q in probes):
            return True
        elif not any(ch in entry for ch in "*?[") and path.startswith(entry + "/"):
            return True
    return False


def cmd_get(args):
    """hk get: print each ref's content and log the read."""
    root, cfg = setup()
    if args.ref:
        need_git(cfg["_git"])
    entries, cited = never_read_entries(root, cfg)
    for ref in args.refs:
        path = parse_ref(root, ref, cfg)[1]
        if is_never_read(path, entries, cited):
            raise HkError("refused: %s is on the Never read list" % path)
    results = []
    for ref in args.refs:
        try:
            results.append((ref,) + resolve_ref(root, ref, args.ref, cfg))
        except ExternalMissing as err:
            emit("WARN %s" % err)
    for ref, path, content in results:
        emit(ref_block(ref, content))
        log_read(root, path, len(content), ref=ref)
    return 0


def cmd_for(args):
    """hk for: list the reading the context map requires for the given paths."""
    root, cfg = setup()
    rows = load_context_map(root, cfg, None)
    paths = [norm_path(p) for p in args.paths]
    refs = []
    for row in rows:
        if any(glob_match(g, p) for g in row["paths"] for p in paths):
            refs.extend(map_row_refs(root, cfg, row, None))
    refs = dedupe(refs)
    if not refs:
        return 0
    total = 0
    out = []
    for ref in refs:
        try:
            _, content = resolve_ref(root, ref, None, cfg)
        except ExternalMissing as err:
            out.append("WARN %s" % err)
            continue
        total += len(content)
        if args.print:
            out.append(ref_block(ref, content))
        else:
            out.append("%s (%d chars)" % (ref, len(content)))
    out.append("TOTAL %d chars" % total)
    emit("\n".join(out))
    return 0


def procedure_block(root, cfg, warns):
    """Return the hk.json procedure text as a ref block, or '' (a WARN when an absolute file is absent)."""
    proc = cfg.get("procedure")
    if not proc:
        return ""
    if isinstance(proc, str):
        path, lines = proc, None
    else:
        path, lines = proc["path"], proc.get("lines")
    if os.path.isabs(path):
        try:
            text = read_external(path)
        except ExternalMissing as err:
            warns.append("WARN procedure: %s" % err)
            return ""
    else:
        check_ref_path(path, norm_path(path))
        text = read_at(root, path, None)
        if text is None:
            raise HkError("procedure file %s not found" % path)
    label = "procedure %s" % path
    if lines:
        first, last = [int(n) for n in lines.split("-")]
        text = "\n".join(text.split("\n")[max(first - 1, 0):last])
        label += " lines %s" % lines
    return ref_block(label, text)


def pack_size_warning(total, limit, sizes, map_refs):
    """Return one WARN line naming the three biggest auto-added refs, so the lead can narrow Touch."""
    auto = sorted(((size, ref) for ref, size in sizes if ref in map_refs), reverse=True)
    biggest = ", ".join("%s (%d)" % (ref, size) for size, ref in auto[:3])
    return "WARN pack %d chars > %d; biggest map refs: %s" % (total, limit, biggest or "none")


def cmd_pack(args):
    """hk pack: print a brief, the anchor lines, its reading and the report shape."""
    root, cfg = setup()
    path, brief_text, brief = load_brief(root, cfg, args.brief, None)
    _, sections, _ = load_handoff(root, cfg, None)
    anchor = anchor_values(sections)
    anchor_text = "\n".join("%s: %s" % (k, anchor.get(k, ""))
                            for k in ("Goal", "Workflow", "Out of scope"))
    map_refs = []
    for row in load_context_map(root, cfg, None):
        if any(globs_overlap(g, t) for g in row["paths"] for t in brief["touch"]):
            map_refs.extend(map_row_refs(root, cfg, row, None))
    refs = dedupe(map_refs + brief["read"])
    chunks = [brief_text.rstrip("\n"), anchor_text]
    sizes = [("brief", len(brief_text)), ("anchor", len(anchor_text))]
    warns = []
    for ref in refs:
        try:
            _, content = resolve_ref(root, ref, None, cfg)
        except ExternalMissing as err:
            warns.append("WARN %s" % err)
            continue
        if cfg["inline_ref_max"] and len(content) > cfg["inline_ref_max"]:
            block = listed_ref_block(ref, content, cfg["inline_ref_max"], hk_command(root))
            chunks.append(block)
            sizes.append((ref, len(block)))
            continue
        block = ref_block(ref, content)
        if cfg["budget_ref"] and len(block) > cfg["budget_ref"]:
            warns.append("WARN ref %s is %d chars > budget_ref %d; cite a file#section"
                         % (ref, len(block), cfg["budget_ref"]))
        chunks.append(block)
        sizes.append((ref, len(block)))
    block = procedure_block(root, cfg, warns)
    if block:
        chunks.append(block)
        sizes.append(("procedure", len(block)))
    chunks.append(REPORT_SHAPE)
    sizes.append(("report", len(REPORT_SHAPE)))
    total = len("\n".join(chunks)) + 1
    limit = cfg["budget_pack"] or DEFAULT_PACK_WARN
    if total > limit:
        warns.append(pack_size_warning(total, limit, sizes, set(map_refs)))
    if args.measure:
        for name, size in sizes:
            emit("%s: %d" % (name, size))
    else:
        emit("\n".join(chunks))
    for warn in warns:
        emit(warn)
    if cfg["budget_pack"] and total > cfg["budget_pack"]:
        emit("PACK %d chars > budget_pack %d" % (total, cfg["budget_pack"]))
        return 1
    emit("PACK %d chars" % total)
    return 0


def cmd_run(args):
    """hk run: run a command, log it, record a ledger row, print the tail and RESULT line."""
    root, cfg = setup()
    need_git(cfg["_git"])
    if args.command_tail:
        command = join_command(args.command_tail)
    elif args.label in cfg["checks"]:
        command = cfg["checks"][args.label]
    else:
        raise HkError("run needs a command after -- (or a '%s' entry in hk.json checks); "
                      "nothing was run" % args.label)
    if cfg["machines_check"]:
        proc = subprocess.run(cfg["machines_check"], shell=True, cwd=root,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if proc.returncode != 0:
            tail = proc.stdout.decode("utf-8", "replace").strip().split("\n")[-3:]
            raise HkError("machines_check failed (exit %d), not running: %s"
                          % (proc.returncode, " / ".join(t.strip() for t in tail if t.strip())))
    code, output, result = execute_run(root, args.label, command, args.record,
                                       cfg["ledger"])
    lines = output.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    tail = lines[-args.tail:] if args.tail > 0 else []
    if tail:
        emit("\n".join(tail))
    emit(result)
    return 0 if code == 0 else 1


def branch_ref(root, cfg, name):
    """Return the best ref for a branch name: the local branch, else the remote one, else None."""
    if rev_parse(root, "refs/heads/" + name):
        return "refs/heads/" + name
    if rev_parse(root, "refs/remotes/%s/%s" % (cfg["remote"], name)):
        return "refs/remotes/%s/%s" % (cfg["remote"], name)
    return None


def scope_files(root, brief, integration, task_ref):
    """Return the files a branch changed, measured from the brief's Base or the branch's fork point.

    When the branch later merged the integration branch, only its own first-parent commits count."""
    if brief.get("base"):
        base = rev_parse(root, brief["base"])
        if base is None:
            raise HkError("brief %s: Base '%s' is not a commit" % (brief["id"], brief["base"]))
    else:
        own = git_lines(root, ["rev-list", "--first-parent", task_ref, "--not", integration])
        base = None
        if own:
            parents = git_out(root, ["rev-list", "--parents", "-n", "1", own[-1]]).split()
            base = parents[1] if len(parents) > 1 else None
        if base is None:
            base = git_out(root, ["merge-base", integration, task_ref])
    span = "%s..%s" % (base, task_ref)
    merges = git_lines(root, ["rev-list", "--first-parent", "--merges", span])
    if not merges:
        return git_lines(root, ["diff", "--name-only", "--no-renames", span, "--"])
    files = []
    for sha in git_lines(root, ["rev-list", "--first-parent", "--no-merges", span]):
        for f in git_lines(root, ["diff-tree", "-r", "--no-commit-id", "--name-only",
                                  "--no-renames", "--root", sha]):
            if f not in files:
                files.append(f)
    return sorted(files)


def cmd_verify(args):
    """hk verify: check a finished branch stays inside the brief's Touch globs, then run Done when."""
    root, cfg = setup()
    need_git(cfg["_git"])
    _, _, brief = load_brief(root, cfg, args.brief, None)
    name = args.ref or brief["branch"]
    if not valid_name(name):
        raise HkError("bad branch name '%s'" % name)
    task_ref = branch_ref(root, cfg, name)
    if task_ref is None:
        raise HkError("branch %s not found" % name)
    integration = branch_ref(root, cfg, cfg["branch"])
    if integration is None:
        raise HkError("integration branch %s not found" % cfg["branch"])
    files = scope_files(root, brief, integration, task_ref)
    failed = False
    offenders = [f for f in files if not any(glob_match(g, f) for g in brief["touch"])]
    for offender in offenders:
        emit("SCOPE FAIL %s" % offender)
        failed = True
    if not offenders:
        emit("SCOPE ok (%d files)" % len(files))
    # Accept where the branch is checked out: here, else in its own worktree.
    current = git_out(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    accept_root = root if current == name else worktree_of_branch(root, name)
    if accept_root:
        for command in brief["done"]:
            code, _, result = execute_run(accept_root, "verify-%s" % brief["id"], command,
                                          False, cfg["ledger"])
            emit(result)
            if code != 0:
                failed = True
                break
    else:
        emit("ACCEPT skipped: check out %s" % name)
    return 1 if failed else 0


def format_ledger_row(fields):
    """Return a short one-line description of a ledger row."""
    if not row_valid(fields):
        return "BAD ROW %s" % " ".join(fields[:3])
    return "%s %s exit=%s commit=%s dirty=%s %s" % (
        fields[0], fields[4], fields[5], fields[2][:7], fields[3], fields[1])


def cmd_facts(args):
    """hk facts: print the evidence needed to write the handoff."""
    root, cfg = setup()
    need_git(cfg["_git"])
    out = []
    branch, remote = cfg["branch"], cfg["remote"]
    local = rev_parse(root, "refs/heads/" + branch)
    remote_tip = rev_parse(root, "refs/remotes/%s/%s" % (remote, branch))
    out.append("integration %s: local %s remote %s"
               % (branch, short(local), short(remote_tip)))
    base = local or remote_tip
    if base:
        rc, data, _ = git_run(root, ["log", "-n", "1", "--format=%H", base, "--",
                                     cfg["handoff"]])
        last = data.decode("utf-8", "replace").strip() if rc == 0 else ""
        span = "%s..%s" % (last, base) if last else base
        count = git_out(root, ["rev-list", "--count", span, "--"])
        out.append("since handoff: %s commits" % count)
        for line in git_lines(root, ["log", "--oneline", "-n", "40", span, "--"]):
            out.append("  " + line)
    unmerged = []
    prefix = "refs/remotes/%s/" % remote
    for line in git_lines(root, ["for-each-ref", "--format=%(refname) %(objectname)",
                                 "refs/remotes/" + remote]):
        refname, sha = line.split(" ", 1)
        name = refname[len(prefix):]
        if name == "HEAD" or name == branch:
            continue
        if remote_tip:
            rc, _, _ = git_run(root, ["merge-base", "--is-ancestor", sha, remote_tip])
            if rc == 0:
                continue
        unmerged.append("  %s %s" % (name, sha[:7]))
    out.append("unmerged remote branches: %d" % len(unmerged))
    out.extend(unmerged)
    for rel in (cfg["ledger"], LOCAL_LEDGER):
        text = read_at(root, rel, None)
        rows = parse_ledger(text) if text else []
        out.append("ledger %s (last 5 of %d)" % (rel, len(rows)))
        for fields in rows[-5:]:
            out.append("  " + format_ledger_row(fields))
    out.append("reads outside Read first/Read when:")
    covered = set()
    handoff_text = read_at(root, cfg["handoff"], None)
    if handoff_text:
        sections, _ = parse_handoff(handoff_text)
        for name in ("Read first", "Read when"):
            for cells in section_rows(sections, name):
                covered.add(ref_path(root, cfg, cells[-1]))
    counts = {}
    order = []
    reads_text = read_at(root, READS_LOG, None)
    for line in (reads_text or "").split("\n"):
        fields = line.split("\t")
        if len(fields) < 5 or fields[0] == "time":
            continue
        if fields[3] not in covered:
            if fields[3] not in counts:
                counts[fields[3]] = 0
                order.append(fields[3])
            counts[fields[3]] += 1
    for path in order:
        out.append("  %s x%d" % (path, counts[path]))
    jobs_text = read_at(root, JOBS_LOG, None)
    jobs = [l for l in (jobs_text or "").split("\n") if l.strip()]
    if jobs:
        out.append("jobs (%s, last 10 of %d)" % (JOBS_LOG, len(jobs)))
        for line in jobs[-10:]:
            out.append("  " + line.replace("\t", " | "))
    out.append("worktrees:")
    for path in worktree_paths(root):
        try:
            out.append("  %s %d changed" % (path, status_count(path)))
        except HkError as err:
            out.append("  %s ERROR %s" % (path, err))
    emit("\n".join(out))
    return 0


# --------------------------------------------------------------------- check

def examined(ctx, check_id, count):
    """Record how many items a check looked at (zero means NOT RUN)."""
    ctx["examined"][check_id] = count


def check_c1(ctx):
    """C1: any worktree has uncommitted or untracked changes, or its folder is missing."""
    msgs = []
    try:
        trees = worktrees(ctx["root"])
    except HkError as err:
        examined(ctx, "C1", 0)
        return ["cannot list worktrees: %s" % err]
    examined(ctx, "C1", len(trees))
    for tree in trees:
        if tree["missing"]:
            msgs.append("worktree folder %s is missing" % tree["path"])
            continue
        try:
            count = status_count(tree["path"])
        except HkError as err:
            msgs.append("cannot read the status of %s: %s" % (tree["path"], err))
            continue
        if count:
            msgs.append("%s has %d uncommitted or untracked paths" % (tree["path"], count))
    return msgs


def unpushed_count(root, rev):
    """Return how many commits reachable from rev are on no remote-tracking branch."""
    return int(git_out(root, ["rev-list", "--count", rev, "--not", "--remotes", "--"]) or "0")


def check_c2(ctx):
    """C2: the local integration branch differs from the remote, or any commit is on no remote branch.

    Every local branch and every detached worktree HEAD is looked at, not only the integration branch."""
    root = ctx["root"]
    msgs = []
    local = rev_parse(root, "refs/heads/" + ctx["branch"])
    if local is None:
        msgs.append("local branch %s missing" % ctx["branch"])
    elif local != ctx["tip"]:
        msgs.append("local %s %s != %s %s" % (ctx["branch"], short(local),
                                              ctx["rref"], short(ctx["tip"])))
    branches = git_lines_strict(root, ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
    count = len(branches)
    for name in branches:
        if name == ctx["branch"]:
            continue
        ahead = unpushed_count(root, "refs/heads/" + name)
        if ahead:
            msgs.append("branch %s has %d commits on no remote branch" % (name, ahead))
    try:
        trees = worktrees(root)
    except HkError:
        trees = []  # C1 reports the listing failure
    for tree in trees:
        if tree["branch"] or not tree["head"] or tree["missing"]:
            continue
        count += 1
        ahead = unpushed_count(root, tree["head"])
        if ahead:
            msgs.append("detached HEAD %s in %s has %d commits on no remote branch"
                        % (short(tree["head"]), tree["path"], ahead))
    examined(ctx, "C2", count)
    return msgs


def check_c3(ctx):
    """C3: bad hk.json, handoff missing, malformed (structure, order, duplicates), or over budget."""
    cfg = ctx["cfg"]
    msgs = list(ctx["config_errors"])
    if ctx["text"] is None:
        examined(ctx, "C3", 0)
        msgs.append("handoff %s missing at %s" % (cfg["handoff"], ctx["rref"]))
        return msgs
    examined(ctx, "C3", 1)
    msgs.extend(ctx["errors"])
    if len(ctx["text"]) > cfg["budget_handoff"]:
        msgs.append("handoff %d chars > budget %d" % (len(ctx["text"]), cfg["budget_handoff"]))
    return msgs


def valid_anchor_change(change_id, decisions):
    """True if an Anchor change id has a digit and appears in the decisions text as a whole token."""
    if not change_id or not re.search(r"\d", change_id):
        return False
    pattern = r"(?<![\w-])" + re.escape(change_id) + r"(?![\w-])"
    return re.search(pattern, decisions) is not None


ANCHOR_HISTORY = 200  # handoff versions C4 looks back through for the last recorded Anchor change


def check_c4(ctx):
    """C4: an Anchor key is missing/empty, or a fixed key differs from an older version without a valid decision."""
    if ctx["text"] is None:
        return []
    root, cfg, tip = ctx["root"], ctx["cfg"], ctx["tip"]
    msgs = []
    current = anchor_values(ctx["sections"])
    examined(ctx, "C4", len([k for k in ANCHOR_KEYS if k in current]))
    for key in ANCHOR_KEYS:
        if not current.get(key):
            msgs.append("Anchor '%s' missing or empty" % key)
    commits = git_lines_strict(root, ["log", "-n", str(ANCHOR_HISTORY), "--format=%H", tip, "--",
                                      cfg["handoff"]])
    previous_id = ""
    if len(commits) > 1:
        previous_text = read_at(root, cfg["handoff"], commits[1])
        if previous_text is not None:
            previous_id = state_info(parse_handoff(previous_text)[0])["anchor_change"]
    # Baseline: the older version that recorded the last Anchor change, else the oldest in the window.
    # Versions in between do not count, so a mistake that a later commit reverted is not a change.
    baseline = {}
    for commit in commits[1:]:
        old_text = read_at(root, cfg["handoff"], commit)
        if old_text is None:
            continue
        old_sections, _ = parse_handoff(old_text)
        # A TODO placeholder (the hk init skeleton) is never a baseline for that key.
        for key, value in anchor_values(old_sections).items():
            if not TODO_RE.search(value):
                baseline[key] = value
        if state_info(old_sections)["anchor_change"]:
            break
    changed = [key for key in FIXED_ANCHOR_KEYS
               if key in baseline and current.get(key, "") != baseline[key]]
    if not changed:
        return msgs
    decisions = read_at(root, cfg["decisions"], tip) or ""
    change_id = state_info(ctx["sections"])["anchor_change"]
    if not valid_anchor_change(change_id, decisions):
        msgs.append("%s changed without a valid 'Anchor change: <id>' found in %s"
                    % (", ".join(changed), cfg["decisions"]))
    elif change_id == previous_id:
        msgs.append("%s changed but Anchor change %s was already in the previous version"
                    % (", ".join(changed), change_id))
    return msgs


def in_doc_paths(path, doc_paths):
    """True if a changed file is inside one of the allowed doc paths."""
    for entry in doc_paths:
        if entry.endswith("/"):
            if path.startswith(entry):
                return True
        elif path == entry:
            return True
    return False


def resolve_commit(root, text, remote=None):
    """Resolve a 7-40 hex commit id. Return the full sha, or None.

    The resolved commit's full id must start with the given characters (so a tag or branch named like
    hex cannot pass). With remote, the commit must be reachable from a remote-tracking branch of it."""
    if not re.match(r"^[0-9a-fA-F]{7,40}$", text):
        return None
    full = rev_parse(root, text.lower())
    if full is None or not full.startswith(text.lower()):
        return None
    if remote is not None:
        refs = git_lines(root, ["for-each-ref", "--contains", full, "--format=%(refname)",
                                "refs/remotes/%s" % remote])
        if not [r for r in refs if not r.endswith("/HEAD")]:
            return None
    return full


def ref_exists(root, fullref):
    """True if the exact full ref name exists."""
    rc, _, _ = git_run(root, ["show-ref", "--verify", "--quiet", fullref])
    return rc == 0


def is_ancestor(root, commit, of):
    """True if commit is an ancestor of (or equal to) of."""
    rc, _, _ = git_run(root, ["merge-base", "--is-ancestor", commit, of])
    return rc == 0


def local_logs(ctx):
    """Return {sha12 of a file in .hk/logs here: its first line} (empty when there is no log folder)."""
    if "logs" not in ctx:
        ctx["logs"] = {}
        folder = os.path.join(ctx["root"], ".hk", "logs")
        names = os.listdir(folder) if os.path.isdir(folder) else []
        for name in names:
            full = os.path.join(folder, name)
            if os.path.isfile(full):
                with open(full, "rb") as fh:
                    first = fh.readline().decode("utf-8", "replace")
                ctx["logs"][file_sha12(full)] = first
    return ctx["logs"]


def this_machine():
    """Return the machine name ledger rows carry (HK_MACHINE, else the host name)."""
    return clean_field(os.environ.get("HK_MACHINE") or socket.gethostname())


UNVERIFIABLE_OTHER = "unverifiable here: pass row made on another machine"
UNVERIFIABLE_OLD = "pre-v5 pass row, re-run the check to prove it"


def pass_row_problem(ctx, row, label):
    """Return (kind, why) for a valid pass row: ('', '') when it is proof of the configured check,
    ('fail', why) when it is not, ('warn', why) when it cannot be checked here for an honest reason.

    The row must have run the command hk.json configures for its label. Its log must be in .hk/logs
    and name the row's commit on its first line. A row from another machine whose log is not here, and
    a row written before v5 (a log without that line, or no log here and older than the first v5 metrics row), WARN."""
    configured = ctx["cfg"]["checks"].get(label)
    if configured and row[8] != clean_field(configured):
        return "fail", "ran '%s', not the configured command '%s'" % (row[8], configured)
    first = local_logs(ctx).get(row[7])
    if first is not None and "commit=%s" % row[2] in first:
        return "", ""   # its own log here proves it, however old the row (a new project's first check runs before its first metrics row)
    if ctx.get("v5_since") and row[0] < ctx["v5_since"]:
        return "warn", UNVERIFIABLE_OLD
    if first is None:
        if row[1] != this_machine():
            return "warn", UNVERIFIABLE_OTHER
        return "fail", "has no log file with its hash %s in .hk/logs here" % row[7]
    if "commit=" not in first:
        return "warn", UNVERIFIABLE_OLD
    if "commit=%s" % row[2] not in first:
        return "fail", "has a log %s that does not name commit %s" % (row[7], short(row[2]))
    return "", ""


def pass_proof_problem(ctx, rows, commit, label, check_id):
    """Return '' if one of the rows proves a pass for the commit and label, else why not.

    A row that cannot be checked here (pass_row_problem 'warn') counts as proof but adds a WARN
    line and is counted in ctx['unverifiable'], so it is never a silent pass."""
    candidates = [r for r in rows if is_pass_row(r, commit, label)]
    if not candidates:
        return "there is no pass row for %s label %s" % (short(commit), label)
    results = [(r, pass_row_problem(ctx, r, label)) for r in candidates]
    if [r for r, (kind, _) in results if kind == ""]:
        return ""
    warned = [(r, why) for r, (kind, why) in results if kind == "warn"]
    if warned:
        note_unverifiable(ctx, check_id, warned[-1][0], warned[-1][1])
        return ""
    return "the pass row for %s %s" % (short(commit), results[-1][1][1])


def note_unverifiable(ctx, check_id, row, why):
    """Add a WARN line for a pass row that cannot be checked here and count the row once."""
    ctx["warns"].append("WARN %s %s: %s %s label %s" % (check_id, why, row[1], short(row[2]), row[4]))
    ctx.setdefault("unverifiable", set()).add(row[9])


def check_c5(ctx):
    """C5: State Main line bad, wrong branch, sha not an ancestor, code changed since, or no ledger proof."""
    if ctx["text"] is None:
        return []
    root, cfg, tip = ctx["root"], ctx["cfg"], ctx["tip"]
    info = state_info(ctx["sections"])
    examined(ctx, "C5", len(info["main_lines"]))
    if info["match"] is None:
        if info["main_line"]:
            return ["State Main line malformed: %s" % info["main_line"]]
        return ["State Main line missing"]
    line_branch, sha_text, state = info["match"].group(1), info["match"].group(2), info["match"].group(3)
    msgs = []
    if line_branch != cfg["branch"]:
        msgs.append("Main branch '%s' is not the integration branch '%s'" % (line_branch, cfg["branch"]))
    full = resolve_commit(root, sha_text)
    if full is None:
        msgs.append("Main sha %s is not a commit id" % sha_text)
        return msgs
    if not is_ancestor(root, full, tip):
        msgs.append("Main sha %s is not an ancestor of %s" % (sha_text, ctx["rref"]))
        return msgs
    changed = git_lines_strict(root, ["diff", "--name-only", "--no-renames", full, tip, "--"])
    outside = [f for f in changed if not in_doc_paths(f, cfg["doc_paths"])]
    if outside:
        extra = " (+%d more)" % (len(outside) - 1) if len(outside) > 1 else ""
        msgs.append("code changed since Main %s: %s%s" % (sha_text, outside[0], extra))
    if state == "pass":
        problem = pass_proof_problem(ctx, ctx["ledger_rows"], full, cfg["main_check"], "C5")
        if problem:
            msgs.append("check:pass but %s in %s" % (problem, cfg["ledger"]))
    return msgs


def valid_model(cell):
    """True if a Model cell names a tier (smallest, middle, strongest) or a model family."""
    value = cell.strip().lower()
    return value in MODEL_TIERS or MODEL_FAMILY_RE.search(value) is not None


def merge_commit_naming(root, tip, branch):
    """Return a merge commit on the tip whose subject names the branch ('Merge branch 'x'', '.../x'), or ''."""
    pattern = re.compile(r"(?:'|/|\s)%s(?:'|\s|$)" % re.escape(branch))
    for line in git_lines(root, ["log", "--merges", "-n", "500", "--format=%H %s", tip]):
        sha, _, subject = line.partition(" ")
        if pattern.search(subject):
            return sha
    return ""


def brief_branch_done(root, cfg, tip, branch):
    """Return why a row-1 brief's branch is finished, or '' if it is still open (or not started).

    Finished: the remote branch is already an ancestor of the tip, a merge commit on the tip names it,
    or it was pushed (the local branch tracks a remote) and is gone from the remote."""
    if not valid_name(branch):
        return ""
    remote_tip = rev_parse(root, "refs/remotes/%s/%s" % (cfg["remote"], branch))
    rref = "%s/%s" % (cfg["remote"], cfg["branch"])
    if remote_tip is not None:
        if remote_tip != tip and is_ancestor(root, remote_tip, tip):
            return "is already merged into %s" % rref
        return ""
    merge = merge_commit_naming(root, tip, branch)
    if merge:
        return "was merged into %s by %s and is gone from %s" % (rref, short(merge), cfg["remote"])
    if git_run(root, ["config", "--get", "branch.%s.remote" % branch])[0] == 0:
        return "was pushed but is gone from %s" % cfg["remote"]
    return ""


def check_c6(ctx):
    """C6: Next empty or misnumbered, a row lacks Brief or Model, or a named brief is missing, unparsable,
    has bad refs, or (row 1) works on a branch that is already merged."""
    if ctx["text"] is None:
        return []
    root, cfg, tip = ctx["root"], ctx["cfg"], ctx["tip"]
    rows = section_rows(ctx["sections"], "Next")
    examined(ctx, "C6", len(rows))
    if not rows:
        return ["Next has no rows"]
    msgs = []
    for number, cells in enumerate(rows, start=1):
        if cells[0] != str(number):
            msgs.append("Next row %d is numbered '%s'; number the rows 1, 2, 3 ..." % (number, cells[0]))
        brief_cell, model = cells[2], cells[3]
        if number == 1 and brief_cell in ("", "-"):
            msgs.append("Next row 1 has no Brief")
        elif brief_cell == "":
            format_rule(ctx, "C6", "Next row %d has an empty Brief (name a brief or write '-')" % number, msgs)
        if model in ("", "-"):
            if number == 1:
                msgs.append("Next row 1 has no Model")
        elif not valid_model(model):
            format_rule(ctx, "C6", "Next row %d Model '%s' is not smallest, middle, strongest or a model name"
                        % (number, model), msgs)
        if brief_cell in ("", "-") or TODO_RE.search(brief_cell):
            continue  # a TODO cell is reported by C19
        path = brief_path(cfg, brief_cell)
        text = read_at(root, path, tip)
        if text is None:
            msgs.append("brief %s missing at %s" % (path, ctx["rref"]))
            continue
        try:
            brief = parse_brief(text)
        except HkError as err:
            if number == 1:
                msgs.append("%s (%s, Next row %d)" % (err, path, number))
            else:
                format_rule(ctx, "C6", "%s (%s, Next row %d)" % (err, path, number), msgs)
            continue
        done = brief_branch_done(root, cfg, tip, brief["branch"]) if number == 1 else ""
        if done:
            msgs.append("Next row 1 brief %s works on branch %s, which %s" % (path, brief["branch"], done))
        for ref in brief["read"]:
            try:
                resolve_ref(root, ref, tip, cfg)
            except HkError as err:
                msgs.append("brief %s: %s" % (path, err))
    return msgs


def check_c7(ctx):
    """C7: a Read first or Read when ref does not resolve at the remote ref."""
    if ctx["text"] is None:
        return []
    msgs = []
    count = 0
    for name in ("Read first", "Read when"):
        for cells in section_rows(ctx["sections"], name):
            count += 1
            try:
                resolve_ref(ctx["root"], cells[-1], ctx["tip"], ctx["cfg"])
            except ExternalMissing as err:
                ctx["warns"].append("WARN C7 %s" % err)
            except HkError as err:
                msgs.append("%s: %s" % (name, err))
    examined(ctx, "C7", count)
    return msgs


def largest_read_part(sizes):
    """Return (name, chars) of the biggest Read-first part of a boot build, or None if there is none."""
    reads = [p for p in sizes if p[0] not in ("boot sections", "index") and not p[0].startswith("inline ")]
    return max(reads, key=lambda p: p[1]) if reads else None


def whole_file_ref(ref):
    """True if a ref cites a whole file (no #Section and no @tail:N)."""
    return "#" not in ref and "@tail:" not in ref


def large_whole_refs(root, cfg, sections, gitref):
    """Return (ref, chars) for each Read-first ref that cites a whole file above LARGE_REF_CHARS."""
    found = []
    for cells in section_rows(sections, "Read first"):
        ref = cells[0]
        if not whole_file_ref(ref):
            continue
        try:
            _, content = resolve_ref(root, ref, gitref, cfg)
        except HkError:
            continue  # C7 reports refs that do not resolve
        if len(content) > LARGE_REF_CHARS:
            found.append((ref, len(content)))
    return found


def check_c8(ctx):
    """C8 (boot growth guard): the boot output is over budget_boot, naming its largest Read-first part,
    or a Read-first ref cites a whole file above LARGE_REF_CHARS."""
    if ctx["text"] is None:
        return []
    _, sizes, total = build_boot(ctx["root"], ctx["cfg"], ctx["tip"], False)
    examined(ctx, "C8", 1)
    ctx["boot"] = total
    msgs = []
    if total > ctx["cfg"]["budget_boot"]:
        biggest = largest_read_part(sizes)
        where = "; largest Read-first part: %s (%d chars)" % biggest if biggest else ""
        msgs.append("boot %d chars > budget %d%s" % (total, ctx["cfg"]["budget_boot"], where))
    for ref, chars in large_whole_refs(ctx["root"], ctx["cfg"], ctx["sections"], ctx["tip"]):
        msgs.append("Read first cites the whole of %s (%d chars > %d); cite %s#Section or %s@tail:N"
                    % (ref, chars, LARGE_REF_CHARS, ref, ref))
    return msgs


def commit_files(root, commit):
    """Return the files a commit changed (for a merge, against each parent)."""
    return git_lines_strict(root, ["diff-tree", "--no-commit-id", "--name-only", "-r", "-m",
                                   "--root", commit])


def tree_files(root, commit):
    """Return every file path in a commit's tree."""
    return git_lines_strict(root, ["ls-tree", "-r", "--name-only", commit])


def deploy_claim(status):
    """True if a status claims a deploy: live, deployed, shipped, released or in production, not
    negated within its clause ('not run live', 'never deployed', 'no live check' are no claim)."""
    for match in DEPLOY_STATUS_RE.finditer(status):
        if not NEGATION_RE.search(status[:match.start()]):
            return True
    return False


def check_c9(ctx):
    """C9: an Exists row is 'done', has bad evidence, evidence unrelated to its Paths, no Paths,
    a live/deployed claim without a deploy row, or Paths changed since verified."""
    if ctx["text"] is None:
        return []
    root, cfg, tip = ctx["root"], ctx["cfg"], ctx["tip"]
    msgs = []
    rows = section_rows(ctx["sections"], "Exists")
    examined(ctx, "C9", len(rows))
    for cells in rows:
        piece, status, evidence, paths = cells
        if status.lower() == "done":
            msgs.append("%s: status 'done' is not allowed" % piece)
        match = EVIDENCE_RE.match(evidence)
        if match is None:
            msgs.append("%s: evidence '%s' is not <sha> or check:<sha>" % (piece, evidence))
            continue
        full = resolve_commit(root, match.group(2), cfg["remote"])
        if full is None:
            msgs.append("%s: evidence %s is not a commit on a %s branch"
                        % (piece, match.group(2), cfg["remote"]))
            continue
        if match.group(1):
            problem = pass_proof_problem(ctx, ctx["ledger_rows"], full, cfg["main_check"], "C9")
            if problem:
                msgs.append("%s: check:%s: %s" % (piece, match.group(2), problem))
        deploys = [r for r in ctx["ledger_rows"] if is_pass_row(r, full) and DEPLOY_LABEL_RE.search(r[4])
                   and pass_row_problem(ctx, r, r[4])[0] != "fail"]
        for row in deploys[-1:]:
            kind, why = pass_row_problem(ctx, row, row[4])
            if kind == "warn" and deploy_claim(status):
                note_unverifiable(ctx, "C9", row, why)
        if deploy_claim(status) and not deploys:
            msgs.append("%s: status '%s' needs a deploy/live/release ledger row for %s"
                        % (piece, status, match.group(2)))
        globs = split_list(paths, ",")
        if not globs:
            msgs.append("%s: Paths empty, so nothing ties the evidence to the piece" % piece)
            continue
        # A plain sha is the commit that built the piece, so it must change the piece's files;
        # check:<sha> is a test run, so the piece's files must at least exist at that commit.
        files = tree_files(root, full) if match.group(1) else commit_files(root, full)
        if not [f for f in files if any(glob_match(g, f) for g in globs)]:
            msgs.append("%s: evidence %s does not touch its Paths %s"
                        % (piece, match.group(2), ", ".join(globs)))
            continue
        changed = git_lines_strict(root, ["diff", "--name-only", "--no-renames", full, tip, "--"])
        hit = [f for f in changed if any(glob_match(g, f) for g in globs)]
        if hit:
            msgs.append("%s: changed since verified: %s" % (piece, hit[0]))
    return msgs


def ledger_rows_at(root, cfg, gitref):
    """Return the tracked ledger rows at a git ref (empty if the file is absent there)."""
    text = read_at(root, cfg["ledger"], gitref)
    return parse_ledger(text) if text else []


def check_c10(ctx):
    """C10: a Parked row is unsafe, off the remote, stale, already merged, or claims a pass without a
    ledger row; or a remote branch has commits not in the tip and no Parked row."""
    if ctx["text"] is None:
        return []
    root, cfg = ctx["root"], ctx["cfg"]
    msgs = []
    parked = section_rows(ctx["sections"], "Parked")
    local_rows = parse_ledger(read_at(root, LOCAL_LEDGER, None) or "")
    for cells in parked:
        name, tip_cell = cells[0], cells[1].lower()
        if not valid_name(name):
            msgs.append("parked branch name '%s' is not a safe name" % name)
            continue
        fullref = "refs/remotes/%s/%s" % (cfg["remote"], name)
        if not ref_exists(root, fullref):
            msgs.append("parked branch %s not on %s" % (name, cfg["remote"]))
            continue
        remote_tip = rev_parse(root, fullref)
        if (remote_tip is None or not re.match(r"^[0-9a-f]{7,40}$", tip_cell)
                or not remote_tip.startswith(tip_cell)):
            msgs.append("parked %s tip %s is not a prefix of %s" % (name, cells[1], short(remote_tip)))
            continue
        if is_ancestor(root, remote_tip, ctx["tip"]):
            msgs.append("parked %s %s is already merged into %s; drop the row"
                        % (name, short(remote_tip), ctx["rref"]))
            continue
        if PASS_CLAIM_RE.search(cells[2]):
            rows = ctx["ledger_rows"] + ledger_rows_at(root, cfg, remote_tip) + local_rows
            problem = pass_proof_problem(ctx, rows, remote_tip, cfg["main_check"], "C10")
            if problem:
                msgs.append("parked %s Verified says '%s' but %s" % (name, cells[2], problem))
    listed = set(cells[0] for cells in parked)
    prefix = "refs/remotes/%s/" % cfg["remote"]
    remote_refs = git_lines_strict(root, ["for-each-ref", "--format=%(refname) %(objectname)",
                                          "refs/remotes/" + cfg["remote"]])
    for line in remote_refs:
        refname, sha = line.split(" ", 1)
        name = refname[len(prefix):]
        if name in ("HEAD", ctx["branch"]) or name in listed:
            continue
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in cfg["permanent_branches"]):
            continue  # a long-lived data branch (hk.json permanent_branches) is never merged
        if not is_ancestor(root, sha, ctx["tip"]):
            msgs.append("remote branch %s (%s) has commits not in %s and no Parked row"
                        % (name, short(sha), ctx["rref"]))
    examined(ctx, "C10", len(parked) + len(remote_refs))
    return msgs


def check_c11(ctx):
    """C11: a CONTEXT_MAP ref does not resolve at the remote ref (no map at all is NOT RUN)."""
    root, cfg, tip = ctx["root"], ctx["cfg"], ctx["tip"]
    try:
        rows = load_context_map(root, cfg, tip)
    except HkError as err:
        examined(ctx, "C11", 0)
        return [str(err)]
    examined(ctx, "C11", len(rows))
    msgs = []
    for row in rows:
        for ref in row["read"]:
            try:
                resolve_ref(root, ref, tip, cfg)
            except HkError as err:
                msgs.append(str(err))
    return msgs


def check_c12(ctx):
    """C12: .hk/ is not in .gitignore at the remote ref, or git does not ignore .hk/probe here."""
    root = ctx["root"]
    text = read_at(root, ".gitignore", ctx["tip"])
    examined(ctx, "C12", 0 if text is None else 1)
    accepted = (".hk", ".hk/", "/.hk", "/.hk/", ".hk/*", "/.hk/*", ".hk/**", "/.hk/**")
    if not any(line.strip() in accepted for line in (text or "").split("\n")):
        return [".hk/ is not in .gitignore at %s" % ctx["rref"]]
    rc, _, _ = git_run(root, ["check-ignore", "-q", ".hk/probe"])
    if rc != 0:
        return ["git check-ignore says .hk/probe is not ignored"]
    return []


def check_c13(ctx):
    """C13: a ledger row's row_sha does not recompute."""
    cfg, root = ctx["cfg"], ctx["root"]
    msgs = []
    count = 0
    sources = [(cfg["ledger"], ctx["ledger_text"]),
               (LOCAL_LEDGER, read_at(root, LOCAL_LEDGER, None))]
    for rel, text in sources:
        if not text:
            continue
        for number, fields in enumerate(parse_ledger(text), start=1):
            count += 1
            if not row_valid(fields):
                msgs.append("%s row %d: row_sha does not recompute" % (rel, number))
    examined(ctx, "C13", count)
    return msgs


def check_c14(ctx):
    """C14: the handoff text holds a secret-like value or an email address (searched over the whole text)."""
    if ctx["text"] is None:
        return []
    examined(ctx, "C14", 1)
    msgs = []
    for match in SECRET_RE.finditer(ctx["text"]):
        number = ctx["text"].count("\n", 0, match.start()) + 1
        msgs.append("secret-like value after '%s' at handoff line %d" % (match.group(1), number))
    for match in BARE_TOKEN_RE.finditer(ctx["text"]):
        number = ctx["text"].count("\n", 0, match.start()) + 1
        msgs.append("token-like value '%s...' at handoff line %d" % (match.group(1)[:4], number))
    for match in EMAIL_RE.finditer(ctx["text"]):
        number = ctx["text"].count("\n", 0, match.start()) + 1
        msgs.append("email address at handoff line %d" % number)
    return msgs


BLOCKS_RE = re.compile(r"(?i)\b(?:next(?:\s+rows?)?|rows?)\s*#?\s*(\d+(?:\s*(?:-|,|and|&)\s*#?\d+)*)")


def blocked_rows(cell):
    """Return the Next row numbers a Questions.Blocks cell names: 'Next row 4', 'row 2', 'Next 3',
    ranges 'Next rows 3-4' and lists 'Next rows 1, 2' or '1 and 2'."""
    numbers = []
    for group in BLOCKS_RE.findall(cell):
        for part in re.split(r"\s*(?:,|and|&)\s*", group):
            ends = [int(n) for n in re.findall(r"\d+", part)]
            if len(ends) == 2 and ends[0] <= ends[1] and ends[1] - ends[0] < 50:
                numbers.extend(range(ends[0], ends[1] + 1))
            else:
                numbers.extend(ends)
    return numbers


def finding_path(cell):
    """Return (path, branch) for a Findings.File cell: the path without #section or :line, and the
    branch of a 'path (branch)' cell ('' when none). The path is '' when the cell names none."""
    value = cell.strip()
    branch = ""
    match = re.match(r"^(.*?)\s*\(([^()]+)\)$", value)
    if match:
        value, branch = match.group(1).strip(), match.group(2).strip()
    if value in ("", "-"):
        return "", ""
    value = value.split("#", 1)[0]
    value = re.sub(r":\d+(?:-\d+)?$", "", value)
    return norm_path(value), branch


def check_c16(ctx):
    """C16: a Questions.Blocks cell names no existing Next row, or a Findings.File path does not exist."""
    if ctx["text"] is None:
        return []
    root, tip = ctx["root"], ctx["tip"]
    msgs = []
    next_numbers = set(cells[0] for cells in section_rows(ctx["sections"], "Next"))
    questions = section_rows(ctx["sections"], "Questions")
    findings = section_rows(ctx["sections"], "Findings")
    for cells in questions:
        blocks = cells[2].strip()
        numbers = blocked_rows(blocks)
        if blocks.lower() in ("", "-", "none", "nothing") and not numbers:
            continue
        if not numbers:
            format_rule(ctx, "C16", "question %s: Blocks '%s' names no Next row (write 'Next row N' or '-')"
                        % (cells[0], blocks), msgs)
        for number in numbers:
            if str(number) not in next_numbers:
                msgs.append("question %s blocks Next row %d, which does not exist" % (cells[0], number))
    for cells in findings:
        path, branch = finding_path(cells[2])
        if not path or path.startswith("/"):
            continue
        ref, where = tip, ctx["rref"]
        if branch:
            where = "%s/%s" % (ctx["cfg"]["remote"], branch)
            ref = rev_parse(root, "refs/remotes/" + where) if valid_name(branch) else None
            if ref is None:
                msgs.append("finding '%s': branch %s is not on %s" % (cells[1][:40], branch, ctx["cfg"]["remote"]))
                continue
        if re.search(r"[*?\[]", path):
            found = [f for f in tree_files(root, ref) if glob_match(path, f)]
        else:
            found = git_run(root, ["cat-file", "-e", "%s:%s" % (ref, path)])[0] == 0
        if not found:
            msgs.append("finding '%s': file %s not at %s" % (cells[1][:40], path, where))
    tables = len([name for name in ("Questions", "Findings") if name in ctx["sections"]])
    examined(ctx, "C16", tables + len(questions) + len(findings))
    return msgs


def merged_line_commits(sections):
    """Return (line, [hex ids]) for each State line that starts with 'Merged'."""
    found = []
    if "State" not in sections:
        return found
    for line in sections["State"]["body"]:
        stripped = line.strip()
        if re.match(r"(?i)^merged\b", stripped) and ":" in stripped:
            ids = re.findall(r"\b[0-9a-fA-F]{7,40}\b", stripped.split(":", 1)[1])
            found.append((stripped, ids))
    return found


def check_c17(ctx):
    """C17: a commit on a State 'Merged …:' line is unknown or not an ancestor of the tip."""
    if ctx["text"] is None:
        return []
    info = state_info(ctx["sections"])
    examined(ctx, "C17", len(info["main_lines"]) + info["extra"] + len(info["running"]))
    msgs = []
    for line, ids in merged_line_commits(ctx["sections"]):
        for sha in ids:
            full = resolve_commit(ctx["root"], sha)
            if full is None:
                msgs.append("'%s': %s is not a commit" % (line[:40], sha))
            elif not is_ancestor(ctx["root"], full, ctx["tip"]):
                msgs.append("'%s': %s is not merged into %s" % (line[:40], sha, ctx["rref"]))
    return msgs


def archive_texts(root, cfg, gitref):
    """Return [(path, text)] of the archived handoffs at a ref, sorted by path (oldest name first)."""
    folder = cfg["archive_dir"].rstrip("/")
    rc, out, _ = git_run(root, ["ls-tree", "--name-only", "%s:%s" % (gitref, folder)])
    if rc != 0:
        return []
    names = sorted(n for n in out.decode("utf-8", "replace").split("\n") if n.endswith(".md"))
    found = []
    for name in names:
        text = read_at(root, "%s/%s" % (folder, name), gitref)
        if text is not None:
            found.append(("%s/%s" % (folder, name), text))
    return found


def first_step(text):
    """Return the (Step, Brief, Done when) cells of Next row 1 of a handoff text, or ('', '', '')."""
    rows = section_rows(parse_handoff(text)[0], "Next")
    return (rows[0][1], rows[0][2], rows[0][4]) if rows else ("", "", "")


def check_c18(ctx):
    """C18: the handoff recorded by the last metrics row was replaced without being archived.

    Also WARNs when Next row 1 is unchanged across the last three handoffs (a stale step 1)."""
    if ctx["text"] is None:
        return []
    root, cfg, tip = ctx["root"], ctx["cfg"], ctx["tip"]
    msgs = []
    archives = archive_texts(root, cfg, tip)
    count = len(archives)
    step = first_step(ctx["text"])
    older = [first_step(text) for _, text in archives[-2:]]
    # The same Step, Brief or Done-when for 3 handoffs is a stale step 1, however the Step is reworded.
    for index, what in ((0, "Step"), (1, "Brief"), (2, "Done when")):
        value = step[index]
        if value not in ("", "-") and len(older) == 2 and all(s[index] == value for s in older):
            ctx["warns"].append("WARN stale step 1: Next row 1 %s '%s' is unchanged across 3 handoffs"
                                % (what, value[:60]))
            break
    metrics_text = read_at(root, cfg["metrics"], tip) or ""
    recorded = [f[2] for f in (line.split("\t") for line in metrics_text.split("\n"))
                if len(f) > 2 and f[0] != "time" and re.match(r"^[0-9a-f]{40}$", f[2])]
    if recorded:
        commit = recorded[-1]
        previous = read_at(root, cfg["handoff"], commit) if rev_parse(root, commit) else None
        if previous is None:
            ctx["warns"].append("WARN C18 the last metrics row's commit %s is not here; archive not checked"
                                % short(commit))
        else:
            count += 1
            if previous.strip() != ctx["text"].strip() and not [
                    p for p, text in archives if text.strip() == previous.strip()]:
                msgs.append("the handoff recorded at %s was replaced but is not in %s/"
                            % (short(commit), cfg["archive_dir"].rstrip("/")))
    elif not archives:
        ctx["zero_allowed"]["C18"] = ""  # a first handoff has nothing to compare yet: silent
    examined(ctx, "C18", count)
    return msgs


def check_c19(ctx):
    """C19: a TODO placeholder (such as those `hk init` writes) is left in the handoff."""
    if ctx["text"] is None:
        return []
    examined(ctx, "C19", 1)
    numbers = [str(n) for n, line in enumerate(ctx["text"].split("\n"), start=1) if TODO_RE.search(line)]
    if not numbers:
        return []
    more = " (+%d more)" % (len(numbers) - 5) if len(numbers) > 5 else ""
    return ["TODO placeholder at handoff line %s%s" % (", ".join(numbers[:5]), more)]


def init_handoff_text(cfg, branch, sha, brief_cell):
    """Return the handoff skeleton `hk init` writes."""
    return INIT_HANDOFF.format(branch=branch, sha=sha, brief=brief_cell, decisions=cfg["decisions"])


def is_init_skeleton(text, cfg):
    """True if a handoff text is the untouched `hk init` skeleton (any Main line, either Brief cell)."""
    if text is None:
        return False

    def plain(value):
        return re.sub(r"(?m)^Main: .*$", "Main: -", value.replace("\r\n", "\n")).strip()

    for cell in ("`%s/first-step.md`" % cfg["briefs_dir"], INIT_BRIEF_TODO % cfg["briefs_dir"]):
        if plain(text) == plain(init_handoff_text(cfg, "-", "-", cell)):
            return True
    return False


def remote_url_is_local(root, remote):
    """True if the remote's URL is a folder on this machine (file:// or a plain path)."""
    rc, out, _ = git_run(root, ["remote", "get-url", "--", remote])
    if rc != 0:
        return False
    url = out.decode("utf-8", "replace").strip()
    if url.startswith("file://"):
        return True
    if "://" in url:
        return False
    if re.match(r"^[A-Za-z]:[\\/]", url):  # a Windows drive path
        return True
    # scp-like user@host:path has a colon before the first slash
    return not re.match(r"^[^/\\]+:", url)


CHECKS = [("C1", check_c1), ("C2", check_c2), ("C3", check_c3), ("C4", check_c4),
          ("C5", check_c5), ("C6", check_c6), ("C7", check_c7), ("C8", check_c8),
          ("C9", check_c9), ("C10", check_c10), ("C11", check_c11),
          ("C12", check_c12), ("C13", check_c13), ("C14", check_c14),
          ("C15", None), ("C16", check_c16), ("C17", check_c17), ("C18", check_c18),
          ("C19", check_c19)]


def check_context(root, args):
    """Fetch, find the tip and read the handoff and ledger there. Return ctx; raise HkError on failure."""
    wt_text = read_at(root, "hk.json", None)
    wt_vals = {}
    if wt_text is not None:
        try:
            data = json.loads(wt_text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            wt_vals = data
    remote = wt_vals.get("remote", DEFAULTS["remote"])
    explicit_branch = wt_vals.get("branch")
    early = []
    if not valid_name(remote):
        early.append("hk.json remote is not a safe name")
    if "branch" in wt_vals and not valid_name(explicit_branch):
        early.append("hk.json branch is not a safe name")
    if early:
        return {"early": early}
    if not args.no_fetch:
        rc, _, err = git_run(root, ["fetch", "--quiet", "--prune", "--", remote])
        if rc != 0:
            first = err.strip().split("\n")[0] if err.strip() else "exit %d" % rc
            raise HkError("git fetch %s failed: %s" % (remote, first))
    branch = explicit_branch or default_branch(root, remote)
    tip = rev_parse(root, "refs/remotes/%s/%s" % (remote, branch))
    if tip is None:
        raise HkError("no remote branch %s/%s" % (remote, branch))
    cfg, config_errors = parse_config(read_at(root, "hk.json", tip))
    file_remote = cfg["remote"]
    file_branch = cfg["branch"] or default_branch(root, file_remote)
    if file_remote != remote:
        config_errors.append("hk.json remote differs: working tree '%s', %s/%s file '%s'"
                             % (remote, remote, branch, file_remote))
    if file_branch != branch:
        config_errors.append("hk.json branch differs: working tree '%s', %s/%s file '%s'"
                             % (branch, remote, branch, file_branch))
    cfg["remote"], cfg["branch"], cfg["_git"] = remote, branch, True
    text = read_at(root, cfg["handoff"], tip)
    sections, errors = parse_handoff(text) if text is not None else ({}, [])
    ledger_text = read_at(root, cfg["ledger"], tip) or ""
    return {"root": root, "cfg": cfg, "branch": branch, "tip": tip,
            "rref": "%s/%s" % (remote, branch), "text": text,
            "sections": sections, "errors": errors, "boot": None, "warns": [],
            "config_errors": config_errors, "examined": {}, "zero_allowed": {},
            "format": handoff_format(root, cfg, tip), "v5_since": v5_since(root, cfg, tip),
            "ledger_text": ledger_text, "ledger_rows": parse_ledger(ledger_text)}


def handoff_format(root, cfg, tip):
    """Return the handoff format the project is on: hk.json "format"; else 4 when hk.json exists
    (written before v5) or the metrics file holds only v4 rows; else 5."""
    if cfg["format"]:
        return cfg["format"]
    if read_at(root, "hk.json", tip) is not None:
        return 4
    rows = metrics_rows(root, cfg, tip)
    if rows and all(r["_width"] <= METRICS_V4_WIDTH for r in rows):
        return 4
    return 5


def v5_since(root, cfg, tip):
    """Return the time of the first v5 metrics row at the tip ('' when there is none); a ledger row
    older than it was written before v5. With only v4 metrics rows every ledger row is pre-v5."""
    rows = metrics_rows(root, cfg, tip)
    v5_rows = [r for r in rows if r["_width"] > METRICS_V4_WIDTH]
    if v5_rows:
        return v5_rows[0]["time"]
    return "9999" if rows else ""


def format_rule(ctx, check_id, msg, msgs):
    """Report a v5 format-only rule: a FAIL on format 5, a WARN (run hk migrate) before it."""
    ctx.setdefault("format_msgs", []).append("%s %s" % (check_id, msg))
    if ctx.get("format", 5) >= 5:
        msgs.append(msg)
    else:
        ctx["warns"].append("WARN %s %s (a format 5 rule); run hk migrate" % (check_id, msg))


def run_checks(ctx):
    """Run every check. Return (FAIL lines, failed ids); NOT RUN checks count as failures."""
    out = []
    failed_ids = []
    if is_init_skeleton(ctx["text"], ctx["cfg"]):
        for check_id in SKELETON_ZERO_OK:
            ctx["zero_allowed"][check_id] = "allowed only while the handoff is the untouched hk init skeleton"
    for check_id, func in CHECKS:
        func = func or check_c15
        msgs = func(ctx)
        count = ctx["examined"].get(check_id, 0)
        skip_zero = check_id in ctx["cfg"]["zero_ok"] or (
            ctx["text"] is None and check_id in NEEDS_HANDOFF)
        if not msgs and count == 0 and ctx["zero_allowed"].get(check_id) == "":
            continue
        if not msgs and count == 0 and check_id in ctx["zero_allowed"]:
            ctx["warns"].append("WARN %s NOT RUN: examined 0 %s (%s) | fix: %s"
                                % (check_id, EXAMINED_ITEMS[check_id], ctx["zero_allowed"][check_id],
                                   FIX_HINTS[check_id]))
            continue
        if not msgs and count == 0 and not skip_zero:
            msgs = ["NOT RUN: examined 0 %s" % EXAMINED_ITEMS[check_id]]
        for msg in msgs:
            out.append("FAIL %s %s | fix: %s" % (check_id, msg, FIX_HINTS[check_id]))
            if check_id not in failed_ids:
                failed_ids.append(check_id)
    return out, failed_ids


def cmd_check(args):
    """hk check: run all handoff checks against the remote branch and print the verdict.

    Every run, including one that dies on an error, leaves a row in .hk/check_runs.tsv, so
    `hk record` can tell a clean pass from a check that never finished."""
    root, has_git = locate_root()
    need_git(has_git)
    started = time.time()
    tip = "-"
    try:
        ctx = check_context(root, args)
        if "early" in ctx:
            emit("\n".join(["FAIL C3 %s | fix: %s" % (m, FIX_HINTS["C3"]) for m in ctx["early"]]
                           + ["HANDOFF FAIL %d" % len(ctx["early"])]))
            append_check_run(root, "-", ["C3"], "FAIL", started)
            return 1
        tip = ctx["tip"]
        out, failed_ids = run_checks(ctx)
    except Exception:
        append_check_run(root, tip, ["ERROR"], "ERROR", started)
        raise
    cfg, sections = ctx["cfg"], ctx["sections"]
    out.extend(ctx["warns"])
    version_line = version_warning()
    if version_line:
        out.append(version_line)
    info = state_info(sections)
    red = info["match"] is not None and info["match"].group(3) in ("fail", "not-run")
    if red:
        out.append("WARN State says check:%s" % info["match"].group(3))
    out.append("EXAMINED " + " ".join("%s=%d" % (cid, ctx["examined"].get(cid, 0))
                                      for cid, _ in CHECKS))
    fails = len([line for line in out if line.startswith("FAIL ")])
    marks = []
    if args.no_fetch:
        marks.append("NO-FETCH")
    if (remote_url_is_local(root, cfg["remote"]) and not cfg["local_remote_ok"]
            and os.environ.get("HK_LOCAL_REMOTE_OK") != "1"):
        marks.append("WARN local-remote")
    suffix = "".join(" " + m for m in marks)
    if fails:
        verdict = "FAIL"
        out.append("HANDOFF FAIL %d%s" % (fails, suffix))
    else:
        verdict = "RED" if red else "OK"
        count = len(ctx.get("unverifiable", ()))
        out.append("HANDOFF OK%s%s %s@%s boot=%s%s" % (
            " RED" if red else "", " (%d unverifiable)" % count if count else "", ctx["branch"], short(ctx["tip"]),
            ctx["boot"] if ctx["boot"] is not None else "?", suffix))
    append_check_run(root, tip, failed_ids, verdict, started, len(ctx.get("unverifiable", ())))
    emit("\n".join(out))
    return 1 if fails else 0


def append_check_run(root, tip, failed_ids, verdict, started, unverifiable=0):
    """Append one row to .hk/check_runs.tsv: time, tip, failed ids, verdict, seconds, unverifiable rows."""
    try:
        append_tsv(root, CHECK_RUNS, None, [now_utc(), tip, ",".join(failed_ids), verdict,
                                            "%.1f" % (time.time() - started), str(unverifiable)])
    except OSError:
        pass  # a log that cannot be written must not hide the check's own result


# ---------------------------------------------------------- self-tuning

def file_sha12(path):
    """Return the first 12 hex characters of the sha256 of a file's bytes."""
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()[:12]


def version_warning():
    """Return the version WARN line if ~/.claude/skills/handoff/hk.py differs from this file, else ''."""
    other = os.path.join(os.path.expanduser("~"), ".claude", "skills", "handoff", "hk.py")
    mine = os.path.abspath(__file__)
    if not os.path.isfile(other):
        return ""
    if os.path.exists(mine) and os.path.samefile(other, mine):
        return ""
    if file_sha12(other) == file_sha12(mine):
        return ""
    return "WARN version: project copy differs from %s" % other.replace("\\", "/")


def user_learned_path():
    """Return the user-wide learned file (SHARE-SPEC section 7); KITS_HOME moves it for tests."""
    home = os.environ.get("KITS_HOME") or os.path.join(os.path.expanduser("~"), ".claude", "kits")
    return os.path.join(home, "handoff", "LEARNED.md")


def learned_texts(root, cfg, gitref):
    """Return [(name, text)] for the learned files that exist: project file, user file, then the skill's."""
    found = []
    text = read_at(root, cfg["learned"], gitref)
    if text is not None:
        found.append((cfg["learned"], text))
    for name, path in (("~/.claude/kits/handoff/LEARNED.md", user_learned_path()),
                       ("LEARNED.md", os.path.join(os.path.dirname(os.path.abspath(__file__)), "LEARNED.md"))):
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
                found.append((name, fh.read().replace("\r\n", "\n")))
    return found


def learned_rows(text):
    """Return (rows, errors) of a learned file's table; a file with no table has no rows."""
    lines = text.split("\n")
    if not any(l.strip().startswith("|") for l in lines):
        return [], []
    return parse_table(lines, LEARNED_HEADER)


def check_c15(ctx):
    """C15: a learned file is over 20 rows or 2000 chars, malformed, or a row has no Evidence."""
    msgs = []
    # The check looks in three places (project, user and skill files); any of them may be absent.
    examined(ctx, "C15", 3)
    for name, text in learned_texts(ctx["root"], ctx["cfg"], ctx["tip"]):
        rows, errors = learned_rows(text)
        for err in errors:
            msgs.append("%s: %s" % (name, err))
        if len(rows) > LEARNED_MAX_ROWS:
            msgs.append("%s: %d rows > %d" % (name, len(rows), LEARNED_MAX_ROWS))
        if len(text) > LEARNED_MAX_CHARS:
            msgs.append("%s: %d chars > %d" % (name, len(text), LEARNED_MAX_CHARS))
        for cells in rows:
            if not cells[3]:
                msgs.append("%s: row %s has an empty Evidence cell" % (name, cells[0]))
    return msgs


def append_tsv(root, rel_path, columns, fields):
    """Append a row to a tracked or local TSV file, writing the header first when the file is new or empty."""
    full = os.path.join(root, *rel_path.split("/"))
    if not os.path.isdir(os.path.dirname(full)):
        os.makedirs(os.path.dirname(full))
    new = not os.path.isfile(full) or os.path.getsize(full) == 0
    with open(full, "a", encoding="utf-8", newline="\n") as fh:
        if new and columns:
            fh.write("\t".join(columns) + "\n")
        fh.write("\t".join(clean_field(f) for f in fields) + "\n")


def read_tsv_rows(root, rel_path, min_fields):
    """Return the rows (lists of fields) of a local TSV file, skipping blank and header lines."""
    text = read_at(root, rel_path, None) or ""
    rows = []
    for line in text.split("\n"):
        fields = line.split("\t")
        if len(fields) >= min_fields and fields[0] != "time":
            rows.append(fields)
    return rows


def metrics_rows(root, cfg, gitref=None):
    """Return the metrics rows as dicts keyed by column name.

    Rows written by an older version have fewer columns; their missing cells read as '-'."""
    if gitref is None:
        rows_fields = read_tsv_rows(root, cfg["metrics"], METRICS_V4_WIDTH)
    else:
        text = read_at(root, cfg["metrics"], gitref) or ""
        rows_fields = [l.split("\t") for l in text.split("\n")
                       if len(l.split("\t")) >= METRICS_V4_WIDTH and not l.startswith("time\t")]
    rows = []
    for fields in rows_fields:
        row = dict((name, "-") for name in METRICS_COLUMNS)
        row.update(zip(METRICS_COLUMNS, fields))
        row["_width"] = len(fields)
        if len(fields) <= METRICS_V4_WIDTH:
            row["first_fails"] = "unknown"  # v4 wrote '-' for a check it never ran: never read it as clean
        rows.append(row)
    return rows


def append_metrics_row(root, cfg, row):
    """Append a metrics row, first widening an older header so the new columns are named."""
    full = os.path.join(root, *cfg["metrics"].split("/"))
    if os.path.isfile(full):
        with open(full, "r", encoding="utf-8", newline="") as fh:
            lines = fh.read().split("\n")
        if lines and lines[0].startswith("time\t") and lines[0] != "\t".join(METRICS_COLUMNS):
            lines[0] = "\t".join(METRICS_COLUMNS)
            with open(full, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(lines))
    append_tsv(root, cfg["metrics"], METRICS_COLUMNS, row)


def split_cell(value, sep):
    """Split a metrics cell into items; '-' and '' mean none."""
    if value in ("", "-"):
        return []
    return [v for v in value.split(sep) if v]


def join_cell(items, sep):
    """Join metrics items into one cell; '-' when there are none."""
    return sep.join(items) if items else "-"


def as_int(value):
    """Return an int for a metrics cell, or None if it is not a number."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def covered_paths(root, cfg):
    """Return the file paths of the working-tree handoff's Read first and Read when refs."""
    covered = set()
    text = read_at(root, cfg["handoff"], None)
    if text:
        sections, _ = parse_handoff(text)
        for name in ("Read first", "Read when"):
            for cells in section_rows(sections, name):
                covered.add(ref_path(root, cfg, cells[-1]))
    return covered


def runs_of_this_handoff(root, cfg, previous):
    """Return the check runs since the previous metrics row that checked a different handoff.

    A run made after the previous record on that same handoff text (the closing `hk check`) is
    left over from the previous session and must not stand in for this session's first check."""
    runs = read_tsv_rows(root, CHECK_RUNS, 2)
    if previous is None:
        return runs
    # `hk record` empties the log after it takes its time, so a row of that same second is newer than the
    # record (times have whole seconds, and a fast machine does it all within one).
    runs = [r for r in runs if r[0] >= previous["time"]]
    old_text = None
    if cfg["_git"] and rev_parse(root, previous["commit"]):
        old_text = read_at(root, cfg["handoff"], previous["commit"])
    if old_text is None:
        return runs
    kept = []
    for fields in runs:
        tip = fields[1]
        if re.match(r"^[0-9a-f]{40}$", tip) and read_at(root, cfg["handoff"], tip) == old_text:
            continue
        kept.append(fields)
    return kept


def first_failures(runs):
    """Return the first_fails cell: ids failed before the first clean run, ERROR for a run that died,
    'unrun' when there was no run at all."""
    if not runs:
        return "unrun"
    first = []
    for fields in runs:
        ids = split_cell(fields[2] if len(fields) > 2 else "", ",")
        if not ids:
            break
        for check_id in ids:
            if check_id not in first:
                first.append(check_id)
    return join_cell(first, ",")


def last_unverifiable(runs):
    """Return how many pass rows the last check run could not verify here, '-' when unknown or no run."""
    if not runs or len(runs[-1]) < 6 or as_int(runs[-1][5]) is None:
        return "-"
    return runs[-1][5]


def last_verdict(runs):
    """Return the verdict of the last run (OK, RED, FAIL, ERROR), '-' for old rows, 'unrun' for none."""
    if not runs:
        return "unrun"
    fields = runs[-1]
    if len(fields) > 3 and fields[3]:
        return fields[3]
    return "FAIL" if split_cell(fields[2] if len(fields) > 2 else "", ",") else "-"


def handoff_commits(root, cfg):
    """Return the commits on HEAD that changed the handoff, newest first (at most 200)."""
    return git_lines(root, ["log", "-n", "200", "--format=%H", "HEAD", "--", cfg["handoff"]])


def work_since_handoff(root, cfg):
    """Return how many commits after the last handoff commit changed files outside doc_paths."""
    commits = handoff_commits(root, cfg)
    if not commits:
        return 0
    count = 0
    for commit in git_lines(root, ["rev-list", "-n", "500", "%s..HEAD" % commits[0]]):
        if [f for f in commit_files(root, commit) if not in_doc_paths(f, cfg["doc_paths"])]:
            count += 1
    return count


def unrecorded_handoffs(root, cfg, rows):
    """Return how many handoff commits on HEAD are newer than the newest commit a metrics row names."""
    recorded = [r["commit"] for r in rows
                if re.match(r"^[0-9a-f]{40}$", r["commit"]) and rev_parse(root, r["commit"])]
    count = 0
    for commit in handoff_commits(root, cfg):
        if recorded and is_ancestor(root, commit, recorded[-1]):
            break
        count += 1
    return count


def session_report(root, cfg, rows):
    """Return the lines about work done outside the handoff routine (used by record and doctor)."""
    if not cfg["_git"]:
        return []
    return ["work commits since handoff: %d" % work_since_handoff(root, cfg),
            "handoffs without metrics row: %d" % unrecorded_handoffs(root, cfg, rows)]


def cmd_record(args):
    """hk record: append one metrics row for this session, then truncate the session logs."""
    root, cfg = setup()
    coldstart = args.coldstart or "-"
    right, asked = "-", "-"
    if coldstart != "-":
        right, asked = [str(n) for n in graded_coldstart(root, cfg, coldstart)]
    _, _, boot_total = build_boot(root, cfg, None, False)
    handoff_text = read_at(root, cfg["handoff"], None)
    if handoff_text is None:
        raise HkError("handoff %s not found" % cfg["handoff"])
    previous_rows = metrics_rows(root, cfg)
    runs = runs_of_this_handoff(root, cfg, previous_rows[-1] if previous_rows else None)
    first_fails = first_failures(runs)
    reads = read_tsv_rows(root, READS_LOG, 5)
    covered = covered_paths(root, cfg)
    handoff_path = norm_path(cfg["handoff"])
    sections, _ = parse_handoff(handoff_text)
    when_refs = [cells[-1] for cells in section_rows(sections, "Read when")]
    offmap = []
    fetched = []
    sessions = set()
    for fields in reads:
        sessions.add(fields[1])
        path = fields[3]
        if path not in covered and path != handoff_path and path not in offmap:
            offmap.append(path)
        for ref in refs_fetched_by(root, cfg, fields, when_refs):
            if ref not in fetched:
                fetched.append(ref)
    unused = len([r for r in when_refs if r not in fetched])
    level = 0
    for session in sessions:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", session)
        level_file = os.path.join(root, ".hk", "budget.%s" % safe)
        if os.path.isfile(level_file):
            with open(level_file, "r", encoding="utf-8") as fh:
                level = max(level, as_int(fh.read().strip()) or 0)
    ids = []
    for _, text in learned_texts(root, cfg, None):
        ids.extend(cells[0] for cells in learned_rows(text)[0])
    commit = (rev_parse(root, "HEAD") or "-") if cfg["_git"] else "-"
    machine = os.environ.get("HK_MACHINE") or socket.gethostname()
    repo = repo_id(root, cfg)
    if commit != "-" and [r for r in previous_rows if r["commit"] == commit and r["repo"] == repo]:
        # A worktree copy carries the metrics file with it; the same commit must not be counted twice.
        raise HkError("a metrics row for commit %s (repo %s) exists already; commit first, then record"
                      % (short(commit), repo))
    previous = previous_rows[-1] if previous_rows else None
    misses = miss_counts(root, previous)
    check_count, check_secs = check_run_totals(runs)
    session = {"read_paths": set(f[3] for f in reads), "offmap": offmap,
               "boot": boot_total, "budget": cfg["budget_boot"]}
    learned_active, learned_retired = update_learned(root, cfg, session, len(previous_rows) + 1)
    tune = read_local_json(root, TUNE_FILE)
    row = [now_utc(), machine, commit, str(boot_total), str(len(handoff_text)),
           first_fails, join_cell(offmap[:10], ";"), join_cell(fetched[:10], ";"),
           str(unused), str(level), coldstart, join_cell(ids, ","), last_verdict(runs),
           str(sum(misses.values()))] + [str(misses[tag]) for tag in MISS_TAGS] + [
           right, asked, args.coldstart_model or "-",
           str(learned_active), str(learned_retired),
           str(tune.get("proposed", 0)), str(tune.get("applied", 0)),
           str(check_count), "%.1f" % check_secs, session_model_tier(), session_tokens(root),
           repo, hooks_present(root), str(tasks_changed(root, cfg, previous)),
           str(len(fetched)), last_unverifiable(runs)]
    report = session_report(root, cfg, previous_rows)
    append_metrics_row(root, cfg, row)
    share_row(root, cfg, dict(zip(METRICS_COLUMNS, row)), {"handoffs_total": len(previous_rows) + 1})
    for rel in (READS_LOG, CHECK_RUNS, MISSES_LOG, TRANSCRIPT_FILE):
        full = os.path.join(root, *rel.split("/"))
        if os.path.isfile(full):
            with open(full, "w", encoding="utf-8", newline="\n"):
                pass
    for rel in (TUNE_FILE, GRADE_FILE, QUIZ_FILE):
        full = os.path.join(root, *rel.split("/"))
        if os.path.isfile(full):
            os.remove(full)  # a grade or tune result counts for one record only
    emit("\n".join(["recorded boot=%d handoff=%d first_fails=%s misses=%d" % (
        boot_total, len(handoff_text), first_fails, sum(misses.values()))] + report))
    return 0


def refs_fetched_by(root, cfg, fields, when_refs):
    """Return the refs one read-log row fetched: the ref of an `hk get`, or every Read-when ref
    whose file a hook saw being read (a Read-tool read is a fetch too)."""
    if fields[2] == "hk":
        return [fields[5]] if len(fields) > 5 and fields[5] else []
    return [ref for ref in when_refs if ref_path(root, cfg, ref) == fields[3]]


def fetch_measured(row):
    """True if a metrics row can show that a ref was NOT fetched: hooks were on and the fetched
    list is complete. Rows written by v4, or with '-', never count as evidence of non-use."""
    count = as_int(row.get("fetched_count"))
    return (row.get("hooks") == "yes" and count is not None
            and count == len(split_cell(row.get("fetched", "-"), ";")))


def check_id_of(learned_id):
    """Return the check id (C1..C15) a learned row's Id starts with, or ''."""
    match = re.match(r"^(C\d+)", learned_id)
    return match.group(1) if match else ""


def tune_proposals(root, cfg, rows):
    """Apply rules T1 to T8 to the metrics rows (oldest first). Return the PROPOSE lines."""
    out = []
    recent = rows[-10:]
    # T1
    counts = {}
    for row in recent:
        for name in set(split_cell(row["offmap"], ";")):
            counts[name] = counts.get(name, 0) + 1
    for name in sorted(counts, key=lambda n: (-counts[n], n)):
        if counts[name] >= 2:
            out.append("add Read-when row for %s|offmap in %d of last %d rows"
                       % (name, counts[name], len(recent)))
    # T2
    last6 = rows[-6:]
    if len(last6) >= 6:
        text = read_at(root, cfg["handoff"], None)
        sections = parse_handoff(text)[0] if text else {}
        for cells in section_rows(sections, "Read when"):
            ref = cells[-1]
            if all(ref not in split_cell(r["fetched"], ";") for r in last6):
                why = "not fetched in any of the last 6 rows"
                if not all(fetch_measured(r) for r in last6):
                    why += " (not all measured with hooks=yes, so a proposal only)"
                out.append("drop Read-when row %s|%s" % (ref, why))
    # T3
    learned_check_ids = set()
    learned_all = []
    for _, text in learned_texts(root, cfg, None):
        for cells in learned_rows(text)[0]:
            learned_all.append(cells[0])
            if check_id_of(cells[0]):
                learned_check_ids.add(check_id_of(cells[0]))
    last5 = rows[-5:]
    fail_counts = {}
    for row in last5:
        for check_id in set(split_cell(row["first_fails"], ",")):
            if re.match(r"^C\d+$", check_id):
                fail_counts[check_id] = fail_counts.get(check_id, 0) + 1
    for check_id in sorted(fail_counts, key=lambda c: (-fail_counts[c], c)):
        if fail_counts[check_id] >= 2 and check_id not in learned_check_ids:
            out.append("add learned note: %s keeps failing first time: %s|%s in first_fails in %d of last %d rows"
                       % (check_id, CHECK_MEANINGS.get(check_id, "see hk check"), check_id,
                          fail_counts[check_id], len(last5)))
    # T4
    sizes = [as_int(r["boot_chars"]) for r in rows[-3:]]
    last_size = as_int(rows[-1]["boot_chars"]) if rows else None
    rising = len(sizes) == 3 and None not in sizes and sizes[0] < sizes[1] < sizes[2]
    over = last_size is not None and last_size > 0.8 * cfg["budget_boot"]
    if rising or over:
        parts = build_boot(root, cfg, None, False)[1]
        reads = [p for p in parts if p[0] not in ("boot sections", "index")
                 and not p[0].startswith("inline ")] or parts
        biggest = max(reads, key=lambda p: p[1])
        why = ("boot_chars rising %s" % "->".join(str(x) for x in sizes)) if rising else (
            "boot_chars %d is above 80%% of budget %d" % (last_size, cfg["budget_boot"]))
        out.append("trim Read first: largest part is %s (%d chars)|%s" % (biggest[0], biggest[1], why))
    # T5
    marks = []
    for row in rows[-3:]:
        match = re.match(r"^(\d+)/(\d+)$", row["coldstart"])
        if match:
            marks.append((int(match.group(1)), int(match.group(2))))
    short_marks = [m for m in marks if m[0] < m[1]]
    if len(short_marks) >= 2:
        out.append("rewrite the boot sections the cold-start reader got wrong|coldstart below full marks in %d of last %d rows (%s)"
                   % (len(short_marks), len(rows[-3:]), ", ".join("%d/%d" % m for m in marks)))
    # T6 and T7
    last3 = rows[-3:]
    for learned_id in learned_all:
        check_id = check_id_of(learned_id)
        if not check_id:
            continue
        active = len([r for r in recent if learned_id in split_cell(r["learned_ids"], ",")])
        still = len([r for r in last3 if check_id in split_cell(r["first_fails"], ",")])
        if active >= 5 and still >= 2:
            out.append("remove learned note %s: no effect|active for %d rows yet %s still in first_fails in %d of last 3 rows"
                       % (learned_id, active, check_id, still))
        elif len(recent) >= 10 and all(r["first_fails"] != "unknown"
                                       and check_id not in split_cell(r["first_fails"], ",") for r in recent):
            out.append("retire learned note %s: no longer needed|%s absent from first_fails for %d rows"
                       % (learned_id, check_id, len(recent)))
    # T8
    high = len([r for r in last3 if (as_int(r["budget_level"]) or 0) >= 1])
    if high >= 2:
        out.append("delegate more reading: main session over its read budget|budget_level >= 1 in %d of last 3 rows" % high)
    return out


def cmd_learned(args):
    """hk learned: print the active learned rows (project file first) and a count line."""
    root, cfg = setup()
    out = []
    chars = 0
    for _, text in learned_texts(root, cfg, None):
        for cells in learned_rows(text)[0]:
            line = " | ".join(cells)
            out.append(line)
            chars += len(line)
    out.append("LEARNED %d rows, %d chars" % (len(out), chars))
    emit("\n".join(out))
    return 0


def release_number():
    """Return the release number of this copy: what installed.json records for it, else VERSION.

    hk.py's own VERSION is not rewritten by a release, so an installed copy asks kitshare."""
    own = int(VERSION)
    try:
        return int(kitshare_module().release_version("handoff", own, installed_dir()))
    except Exception:
        return own


def version_text():
    """Return 'VERSION sha12', with ' (release N)' added when the release number differs."""
    text = "%s %s" % (VERSION, file_sha12(os.path.abspath(__file__)))
    release = release_number()
    return text if release == int(VERSION) else "%s (release %d)" % (text, release)


def cmd_version(args):
    """hk version: the version constant, the first 12 hex of the sha256 of hk.py, and the release number."""
    emit(version_text())
    return 0


# ------------------------------------------------------ export, quiz, key

def cmd_export(args):
    """hk export: write the tree of <remote>/<branch> into a new or empty plain folder."""
    root, cfg = setup()
    need_git(cfg["_git"])
    target = os.path.abspath(args.dir)
    if os.path.exists(target):
        if not os.path.isdir(target) or os.listdir(target):
            raise HkError("%s exists and is not an empty folder" % args.dir)
    tip = rev_parse(root, "refs/remotes/%s/%s" % (cfg["remote"], cfg["branch"]))
    if tip is None:
        raise HkError("no remote branch %s/%s" % (cfg["remote"], cfg["branch"]))
    rc, data, err = git_run(root, ["archive", "--format=tar", tip])
    if rc != 0:
        raise HkError("git archive failed: %s" % err.strip().split("\n")[0])
    skipped = []
    count = 0
    try:
        if not os.path.isdir(target):
            os.makedirs(target)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
            members = []
            for member in tar.getmembers():
                if member.issym() or member.islnk():
                    skipped.append(member.name)
                else:
                    members.append(member)
                    if member.isfile():
                        count += 1
            if hasattr(tarfile, "data_filter"):
                tar.extractall(target, members=members, filter="data")
            else:
                tar.extractall(target, members=members)
    except (tarfile.TarError, OSError, ValueError) as err:
        raise HkError("export failed: %s" % str(err).split("\n")[0])
    for name in skipped:
        emit("skipped symlink %s" % name)
    emit("exported %s@%s to %s (%d files)" % (cfg["branch"], short(tip), args.dir, count))
    return 0


# ------------------------------------------------- quiz, key and grade

def remote_tip_of(root, cfg, branch):
    """Return the remote-tracking tip of a branch, or None (also when git is not available)."""
    if not cfg["_git"] or not valid_name(branch):
        return None
    return rev_parse(root, "refs/remotes/%s/%s" % (cfg["remote"], branch))


def last_main_check_commit(root, cfg):
    """Return the commit of the newest ledger row for the main check label, or None."""
    rows = parse_ledger(read_at(root, cfg["ledger"], None) or "")
    commits = [fields[2] for fields in rows if len(fields) > 4 and fields[4] == cfg["main_check"]]
    return commits[-1] if commits else None


def step1_branch_truth(root, cfg, branch):
    """Return the step-1 branch as git sees it: the name, or 'merged' when C6 would call it finished."""
    tip = remote_tip_of(root, cfg, cfg["branch"])
    if tip and brief_branch_done(root, cfg, tip, branch):
        return "merged"
    return branch


def quiz_facts(root, cfg):
    """Return the askable facts of the working-tree handoff as (question, written, truth) triples.

    'written' is what the handoff (or its brief) says; 'truth' is what git and the ledger say where they
    can, so a false or stale fact in the handoff makes a careful reader's answer wrong."""
    _, sections, _ = load_handoff(root, cfg, None)
    facts = []
    anchor = anchor_values(sections)
    for key in ("Milestone", "Decides"):
        if anchor.get(key):
            facts.append(("What is the %s line of the Anchor?" % key, anchor[key], anchor[key]))
    info = state_info(sections)
    if info["match"]:
        written = info["match"].group(2)
        truth = last_main_check_commit(root, cfg) or written
        facts.append(("Which commit did the main check run on (State)?", written, truth))
    for number, cells in enumerate(section_rows(sections, "Next"), start=1):
        if cells[4]:
            facts.append(("What is the Done-when of Next row %d?" % number, cells[4], cells[4]))
        if cells[2] in ("", "-"):
            continue
        facts.append(("Which brief holds Next row %d?" % number, cells[2], cells[2]))
        if number == 1:
            try:
                brief = load_brief(root, cfg, cells[2], None)[2]
            except HkError:
                continue
            facts.append(("Which branch does Next row 1 work on ('merged' if it is already merged)?",
                          brief["branch"], step1_branch_truth(root, cfg, brief["branch"])))
    for cells in section_rows(sections, "Parked"):
        truth = remote_tip_of(root, cfg, cells[0])
        facts.append(("What is the tip of parked branch %s?" % cells[0], cells[1],
                      truth[:7] if truth else ("missing" if cfg["_git"] else cells[1])))
    for cells in section_rows(sections, "Read when"):
        facts.append(("Which ref do you read when: %s?" % cells[0], cells[1], cells[1]))
    questions = section_rows(sections, "Questions")
    if questions:
        facts.append(("What is the first open Question?", questions[0][1], questions[0][1]))
    return facts


def quiz_pick(facts, seed):
    """Return the facts asked for this seed: all of them when there are QUIZ_SIZE or fewer, in handoff order."""
    if len(facts) <= QUIZ_SIZE:
        return list(facts)
    chosen = sorted(random.Random(seed).sample(range(len(facts)), QUIZ_SIZE))
    return [facts[i] for i in chosen]


def normalise_answer(text):
    """Normalise an answer for exact matching: case, spacing, backticks and a final full stop do not count."""
    text = re.sub(r"\s+", " ", text.replace("`", "").strip().lower())
    return text.rstrip(".").strip()


def answers_match(given, expected):
    """True if two answers match after normalising; commit ids match on a common prefix of 7 or more."""
    given, expected = normalise_answer(given), normalise_answer(expected)
    if re.match(r"^[0-9a-f]{7,40}$", given) and re.match(r"^[0-9a-f]{7,40}$", expected):
        return given.startswith(expected) or expected.startswith(given)
    return given == expected


def cmd_quiz(args):
    """hk quiz: print up to 8 questions drawn from this handoff's facts, with the seed that drew them."""
    root, cfg = setup()
    seed = args.seed if args.seed is not None else random.SystemRandom().randint(1, 99999)
    picked = quiz_pick(quiz_facts(root, cfg), seed)
    if not picked:
        raise HkError("the handoff has no askable facts")
    store_quiz(root, cfg, seed, len(picked), key_shown=False)
    out = ["QUIZ seed %d: answer each as 'N. <answer>', copying names, refs and commits exactly." % seed]
    out.extend("%d. %s" % (n, fact[0]) for n, fact in enumerate(picked, start=1))
    emit("\n".join(out))
    return 0


def cmd_key(args):
    """hk key --seed N: the answers to that quiz (git's view; --as-written: the handoff's).
    Without --seed: the summary of what hk boot shows."""
    if args.seed is not None:
        root, cfg = setup()
        picked = quiz_pick(quiz_facts(root, cfg), args.seed)
        store_quiz(root, cfg, args.seed, len(picked), key_shown=True)
        column = 1 if args.as_written else 2
        emit("\n".join("%d. %s" % (n, fact[column]) for n, fact in enumerate(picked, start=1)))
        return 0
    return key_summary(args)


def store_quiz(root, cfg, seed, asked, key_shown):
    """Store a quiz in .hk/quiz.json. A key once shown for a seed and handoff text stays shown,
    even when `hk quiz` asks that seed again afterwards."""
    quizzes = read_local_json(root, QUIZ_FILE)
    handoff_sha = sha12(read_at(root, cfg["handoff"], None) or "")
    old = quizzes.get(str(seed), {})
    shown = key_shown or (old.get("handoff_sha") == handoff_sha and bool(old.get("key_shown")))
    quizzes[str(seed)] = {"asked": asked, "handoff_sha": handoff_sha, "key_shown": shown}
    write_local_json(root, QUIZ_FILE, quizzes)


def stored_quiz(root, seed):
    """Return the stored quiz for a seed, or {}."""
    quiz = read_local_json(root, QUIZ_FILE).get(str(seed))
    return quiz if isinstance(quiz, dict) else {}


def parse_answers(text):
    """Return {question number: answer} from lines such as '3. docs/x.md' or '3: docs/x.md'."""
    answers = {}
    for line in text.split("\n"):
        match = re.match(r"^\s*(\d+)\s*[.):]\s*(.*?)\s*$", line)
        if match and int(match.group(1)) not in answers:
            answers[int(match.group(1))] = match.group(2)
    return answers


def cmd_grade(args):
    """hk grade <answers> --seed N: grade a reader's answers by normalised exact match; store the grade."""
    root, cfg = setup()
    picked = quiz_pick(quiz_facts(root, cfg), args.seed)
    quiz = stored_quiz(root, args.seed)
    if not quiz:
        raise HkError("no stored quiz for seed %d; run hk quiz --seed %d first" % (args.seed, args.seed))
    handoff_now = sha12(read_at(root, cfg["handoff"], None) or "")
    if quiz.get("asked") != len(picked) or quiz.get("handoff_sha") != handoff_now:
        raise HkError("the stored quiz for seed %d was asked on another handoff text; run hk quiz again" % args.seed)
    try:
        with open(args.answers, "r", encoding="utf-8", errors="replace") as fh:
            answers = parse_answers(fh.read())
    except OSError as err:
        raise HkError("cannot read %s: %s" % (args.answers, err))
    results = []
    out = []
    for number, fact in enumerate(picked, start=1):
        given = answers.get(number, "")
        right = answers_match(given, fact[2])
        results.append(right)
        if not right:
            out.append("WRONG %d. %s | expected: %s | got: %s" % (number, fact[0], fact[2], given or "-"))
    right_count = len([r for r in results if r])
    handoff_text = read_at(root, cfg["handoff"], None) or ""
    grade = {"time": now_utc(), "seed": args.seed, "right": right_count, "asked": len(picked),
             "handoff_sha": sha12(handoff_text), "answers": [answers.get(n, "") for n in range(1, len(picked) + 1)],
             "results": results, "self": bool(quiz.get("key_shown"))}
    write_local_json(root, GRADE_FILE, grade)
    if grade["self"]:
        out.append("NOTE the key for seed %d was shown, so this grade is recorded as self" % args.seed)
    out.append("GRADE %d/%d" % (right_count, len(picked)))
    emit("\n".join(out))
    return 0


def write_local_json(root, rel_path, data):
    """Write a small JSON file under .hk/ (local, never committed)."""
    full = os.path.join(root, *rel_path.split("/"))
    if not os.path.isdir(os.path.dirname(full)):
        os.makedirs(os.path.dirname(full))
    with open(full, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh)


def read_local_json(root, rel_path):
    """Return the dict in a local JSON file, or {} when it is missing or unreadable."""
    try:
        with open(os.path.join(root, *rel_path.split("/")), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def graded_coldstart(root, cfg, value):
    """Return (right, asked) for --coldstart, which must be the score hk grade stored for this handoff."""
    match = re.match(r"^(\d+)/(\d+)$", value)
    if not match:
        raise HkError("--coldstart must look like N/M")
    grade = read_local_json(root, GRADE_FILE)
    if not grade:
        raise HkError("--coldstart takes only a score from hk grade; run hk quiz, hk grade first")
    if (grade.get("right"), grade.get("asked")) != (int(match.group(1)), int(match.group(2))):
        raise HkError("--coldstart %s is not the score hk grade stored (%s/%s)"
                      % (value, grade.get("right"), grade.get("asked")))
    if grade.get("handoff_sha") != sha12(read_at(root, cfg["handoff"], None) or ""):
        raise HkError("the stored grade is for an older handoff text; run the quiz and hk grade again")
    quiz = stored_quiz(root, grade.get("seed"))
    if not quiz or (quiz.get("asked"), quiz.get("handoff_sha")) != (grade.get("asked"), grade.get("handoff_sha")):
        raise HkError("the stored grade matches no stored quiz; run hk quiz, then hk grade")
    if grade.get("self") or quiz.get("key_shown"):
        raise HkError("the key for seed %s was shown, so this grade is self and --coldstart refuses it"
                      % grade.get("seed"))
    return grade["right"], grade["asked"]


# ------------------------------------------------------------- misses

def cmd_miss(args):
    """hk miss <tag>: note that this session found the previous handoff lacking (counted by hk record)."""
    root, cfg = setup()
    commit = (rev_parse(root, "HEAD") or "-") if cfg["_git"] else "-"
    append_tsv(root, MISSES_LOG, ["time", "tag", "commit"], [now_utc(), args.tag, commit])
    emit("miss recorded: %s" % args.tag)
    return 0


def miss_counts(root, previous):
    """Return {tag: count} for the misses noted since the previous metrics row."""
    counts = dict((tag, 0) for tag in MISS_TAGS)
    for fields in read_tsv_rows(root, MISSES_LOG, 2):
        if previous is not None and fields[0] < previous["time"]:  # the same second counts: see runs_of_this_handoff
            continue
        if fields[1] in counts:
            counts[fields[1]] += 1
    return counts


# --------------------------------------------------- tune --apply, learned

LEARNED_FILE_TOP = ("# Learned (hk)\n\nWritten by `hk tune --apply`; a row unconfirmed for %d records is retired.\n\n"
                    "| Id | Added | Note | Evidence | Last seen |\n|---|---|---|---|---|\n" % LEARN_RETIRE_AFTER)


def section_span(lines, name):
    """Return (start, end) line indexes of a level-2 section body, or None if the heading is absent."""
    start = None
    for index, line in enumerate(lines):
        if start is None and re.match(r"^## %s\s*$" % re.escape(name), line):
            start = index + 1
        elif start is not None and line.startswith("## "):
            return start, index
    return (start, len(lines)) if start is not None else None


def table_row_index(lines, span, column, value):
    """Return the index of the first table row in span whose cell `column` equals value, or None."""
    for index in range(span[0], span[1]):
        if lines[index].strip().startswith("|"):
            cells = split_row(lines[index])
            if len(cells) > abs(column) and cells[column] == value:
                return index
    return None


def last_table_line(lines, span):
    """Return the index of the last table line in span, or None."""
    found = None
    for index in range(span[0], span[1]):
        if lines[index].strip().startswith("|"):
            found = index
    return found


def first_heading_of(text):
    """Return the first heading below the file's top level (a real section, not the whole file), or None."""
    heads = parse_headings(text.split("\n"))
    if not heads:
        return None
    top = min(level for _, level, _ in heads)
    for _, level, title in heads:
        if level > top:
            return title
    return None


SECRET_NAME_RE = re.compile(r"(?i)(^\.env(\..*)?$|\.envrc$|secret|credential|passw|token|private"
                            r"|\.pem$|\.key$|\.p12$|\.pfx$|^id_(rsa|dsa|ecdsa|ed25519))")


def addable_path(root, cfg, path):
    """True if tune --apply may add this file to Read when: a tracked, not ignored file that is not
    under .hk/ and does not look like an environment or secret file."""
    path = norm_path(path)
    if path.startswith(".hk/") or "/.hk/" in path or SECRET_NAME_RE.search(path.split("/")[-1]):
        return False
    if not cfg["_git"]:
        return False
    if git_run(root, ["ls-files", "--error-unmatch", "--", path])[0] != 0:
        return False
    return git_run(root, ["check-ignore", "-q", "--no-index", "--", path])[0] != 0


def apply_map_change(root, cfg, lines, kind, ref):
    """Apply one read-map change to the handoff lines in place. Return the learned Note, or None if not applicable."""
    if kind == "add":
        span = section_span(lines, "Read when")
        if span is None or not addable_path(root, cfg, ref) or read_at(root, ref, None) is None:
            return None
        if table_row_index(lines, span, -1, ref) is not None:
            return None
        lines.insert(last_table_line(lines, span) + 1, "| read off-map in 2+ sessions | `%s` |" % ref)
        return "add-read-when %s" % ref
    if kind == "drop":
        span = section_span(lines, "Read when")
        index = table_row_index(lines, span, -1, ref) if span else None
        if index is None:
            return None
        del lines[index]
        return "drop-read-when %s" % ref
    # kind == "trim": a whole-file Read-first ref becomes its first section; the rest moves to Read when.
    span = section_span(lines, "Read first")
    index = table_row_index(lines, span, 0, ref) if span else None
    if index is None or not whole_file_ref(ref) or ":" in ref:
        return None
    text = read_at(root, ref, None)
    heading = first_heading_of(text) if text else None
    if heading is None:
        return None
    lines[index] = "| `%s#%s` |" % (ref, heading)
    when = section_span(lines, "Read when")
    if when is not None and table_row_index(lines, when, -1, ref) is None:
        lines.insert(last_table_line(lines, when) + 1, "| more of %s is needed | `%s` |" % (ref, ref))
    return "trim-read-first %s" % ref


APPLY_PATTERNS = [("add", re.compile(r"^add Read-when row for (\S+)$")),
                  ("drop", re.compile(r"^drop Read-when row (\S+)$")),
                  ("trim", re.compile(r"^trim Read first: largest part is (\S+) \(\d+ chars\)$"))]


def appliable(action):
    """Return (kind, ref) when a tune proposal only touches the read map, else None."""
    for kind, pattern in APPLY_PATTERNS:
        match = pattern.match(action)
        if match:
            return kind, match.group(1)
    return None


def learned_table(path):
    """Return (top text, rows) of a learned file on disk; a missing file gives the standard top and no rows."""
    if not os.path.isfile(path):
        return LEARNED_FILE_TOP, []
    with open(path, "r", encoding="utf-8", newline="") as fh:
        text = fh.read().replace("\r\n", "\n")
    lines = text.split("\n")
    first = [i for i, l in enumerate(lines) if l.strip().startswith("|")]
    if not first:
        return text.rstrip("\n") + "\n\n" + LEARNED_FILE_TOP.split("\n\n", 2)[2], []
    top = "\n".join(lines[:first[0] + 2]) + "\n"
    rows = [split_row(l) for l in lines[first[0] + 2:] if l.strip().startswith("|")]
    return top, rows


def write_learned_table(path, top, rows):
    """Write a learned file from its top text and rows."""
    if not os.path.isdir(os.path.dirname(path)):
        os.makedirs(os.path.dirname(path))
    body = "".join("| %s |\n" % " | ".join(c.replace("|", "/") for c in cells) for cells in rows)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(top + body)


def next_learned_id(rows):
    """Return the next free id for a read-map row (M1, M2 ...); M ids name no check, so T6/T7 skip them."""
    taken = [int(c[0][1:]) for c in rows if re.match(r"^M\d+$", c[0])]
    return "M%d" % (max(taken) + 1 if taken else 1)


def cmd_tune(args):
    """hk tune: print at most 12 PROPOSE lines from the last 10 metrics rows.
    With --apply, apply the proposals that only touch the read map and write a learned row for each."""
    root, cfg = setup()
    rows = metrics_rows(root, cfg)
    proposals = []
    for item in tune_proposals(root, cfg, rows[-10:]) if rows else []:
        proposals.append(item.split("|", 1))
    proposals = proposals[:12]
    applied = []
    lines = []
    waiting = unarchived_recorded_handoff(root, cfg, rows)
    if args.apply and proposals and waiting:
        lines.append("NOTE nothing applied: archive the handoff recorded at %s in %s/ first; "
                     "tune --apply edits the new handoff" % (short(waiting), cfg["archive_dir"].rstrip("/")))
    elif args.apply and proposals:
        applied = apply_proposals(root, cfg, proposals, rows)
    for action, evidence in proposals:
        tag = "APPLIED" if action in applied else "PROPOSE"
        lines.append("%s %s — evidence: %s" % (tag, action, evidence))
    try:
        write_local_json(root, TUNE_FILE, {"proposed": len(proposals), "applied": len(applied)})
    except OSError:
        pass
    if lines:
        emit("\n".join(lines))
    return 0


def unarchived_recorded_handoff(root, cfg, rows):
    """Return the commit of the handoff the last metrics row recorded when no file in the working-tree
    archive folder holds that text yet, else ''. Editing it before archiving would break C18."""
    commits = [r["commit"] for r in rows if re.match(r"^[0-9a-f]{40}$", r["commit"])]
    if not commits or not cfg["_git"] or not rev_parse(root, commits[-1]):
        return ""
    recorded = read_at(root, cfg["handoff"], commits[-1])
    if recorded is None:
        return ""
    folder = os.path.join(root, *cfg["archive_dir"].rstrip("/").split("/"))
    names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
    for name in names:
        full = os.path.join(folder, name)
        if name.endswith(".md") and os.path.isfile(full):
            with open(full, "r", encoding="utf-8", newline="") as fh:
                if fh.read().replace("\r\n", "\n").strip() == recorded.strip():
                    return ""
    return commits[-1]


def apply_proposals(root, cfg, proposals, metrics):
    """Apply the read-map proposals to the working-tree handoff and log each in the project learned file.
    Return the actions applied. A change that would break the learned file's caps is left as a proposal,
    and so is a drop unless each of the last 6 metrics rows measured its fetches (fetch_measured)."""
    records = len(metrics)
    drop_proven = len(metrics) >= 6 and all(fetch_measured(r) for r in metrics[-6:])
    handoff_full = os.path.join(root, *cfg["handoff"].split("/"))
    with open(handoff_full, "r", encoding="utf-8", newline="") as fh:
        lines = fh.read().replace("\r\n", "\n").split("\n")
    learned_full = os.path.join(root, *cfg["learned"].split("/"))
    top, rows = learned_table(learned_full)
    applied = []
    for action, evidence in proposals:
        target = appliable(action)
        if target is None or len(rows) >= LEARNED_MAX_ROWS:
            continue
        if target[0] == "drop" and not drop_proven:
            continue
        trial = list(lines)
        note = apply_map_change(root, cfg, trial, target[0], target[1])
        if note is None:
            continue
        row = [next_learned_id(rows), now_utc()[:10], note, evidence, "r%d" % records]
        if len(top) + sum(len(" | ".join(c)) + 4 for c in rows + [row]) > LEARNED_MAX_CHARS:
            continue
        lines = trial
        rows.append(row)
        applied.append(action)
    if applied:
        with open(handoff_full, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines))
        write_learned_table(learned_full, top, rows)
    return applied


def learned_confirmed(note, session):
    """True if this session's evidence confirms a read-map learned row (see FORMAT.md, Self-tuning files)."""
    kind, _, ref = note.partition(" ")
    path = ref.split("#")[0]
    if kind == "add-read-when":
        return path in session["read_paths"]
    if kind == "drop-read-when":
        return path not in session["offmap"]
    if kind == "trim-read-first":
        return session["boot"] <= session["budget"]
    return False


def update_learned(root, cfg, session, records):
    """Confirm or retire the project's read-map learned rows. Return (active rows in all files, retired now)."""
    full = os.path.join(root, *cfg["learned"].split("/"))
    retired = 0
    if os.path.isfile(full):
        top, rows = learned_table(full)
        kept = []
        for cells in rows:
            if len(cells) < 5 or not re.match(r"^M\d+$", cells[0]):
                kept.append(cells)
                continue
            if learned_confirmed(cells[2], session):
                cells[4] = "r%d" % records
            seen = re.match(r"^r(\d+)$", cells[4])
            if seen and records - int(seen.group(1)) >= LEARN_RETIRE_AFTER:
                retired += 1
                continue
            kept.append(cells)
        if kept != rows or retired:
            write_learned_table(full, top, kept)
    active = sum(len(learned_rows(text)[0]) for _, text in learned_texts(root, cfg, None))
    return active, retired


# ---------------------------------------------------------------- init

INIT_HANDOFF = """# Handoff

## Anchor
Goal: TODO one sentence: what the project is for
Milestone: TODO the current milestone
Ends when: TODO the evidence that ends the milestone
Workflow: TODO one line: how work is done
Out of scope: TODO one line
Decides: TODO who decides

## State
Main: {branch} @ {sha} check:not-run

## Next
| # | Step | Brief | Model | Done when |
|---|---|---|---|---|
| 1 | TODO first step | {brief} | middle | TODO evidence |

## Questions
| # | Question | Blocks |
|---|---|---|

## How to work
- Start with `hk boot`; fetch more with `hk get <ref>` only when a step needs it.

## Read first
| Ref |
|---|
| `{decisions}` |

## Read when
| Trigger | Ref |
|---|---|
| starting a session | `START_PROMPT.md` |

## Never read
| Path |
|---|
| `.hk/**` |

## Exists
| Piece | Status | Evidence | Paths |
|---|---|---|---|

## Parked
| Branch | Tip | Verified | Not verified | Next |
|---|---|---|---|---|

## Findings
| Sev | Finding | File |
|---|---|---|

## Decisions
None yet.

## Machines
TODO this machine.
"""

INIT_BRIEF = """# Brief: first-step
Model: middle
Branch: first-step
Touch: TODO/**
Done when: `TODO command`

## Task
TODO describe the first step.
"""

INIT_BRIEF_TODO = "TODO name a brief in %s/"

INIT_START_PROMPT = """# Start prompt

1. Run `python3 <skill folder>/hk.py boot` (Windows: `python`) and read nothing else.
   If boot prints `ASK FIRST`, put those open questions to the owner before any other step.
2. When a Read-when trigger fires or a step names a file, `hk get <ref>` for that section, not the whole file.
3. If the handoff turns out to be lacking, run `hk miss <tag>` (tags: {tags}).
4. Every task is a brief; long commands go through `hk run`.
5. Hand off with the handoff skill at the next clean point.
"""


def cmd_migrate(args):
    """hk migrate: write "format": 5 into hk.json and list exactly what to edit in the current handoff
    so the v5 format-only rules (Brief in rows 2+, Model a tier, Blocks syntax) pass."""
    root, cfg = setup()
    need_git(cfg["_git"])
    full = os.path.join(root, "hk.json")
    data = {}
    if os.path.isfile(full):
        with open(full, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    data["format"] = 5
    with open(full, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, indent=2) + "\n")
    text = read_at(root, cfg["handoff"], None)
    if text is None:
        raise HkError("handoff %s not found" % cfg["handoff"])
    cfg["_git"] = True
    ctx = {"root": root, "cfg": cfg, "tip": rev_parse(root, "HEAD"), "rref": "HEAD", "text": text,
           "sections": parse_handoff(text)[0], "warns": [], "examined": {}, "format": 4, "format_msgs": []}
    check_c6(ctx)
    check_c16(ctx)
    out = ["hk.json: format 5"]
    out.extend("EDIT %s" % msg for msg in ctx["format_msgs"])
    if not ctx["format_msgs"]:
        out.append("nothing to edit in %s" % cfg["handoff"])
    emit("\n".join(out))
    return 0


def cmd_init(args):
    """hk init: create what a first handoff needs, never overwriting a file that exists. Print what was made."""
    root, cfg = setup()
    sha = (rev_parse(root, "HEAD") or "0000000") if cfg["_git"] else "0000000"
    briefs_full = os.path.join(root, *cfg["briefs_dir"].split("/"))
    has_briefs = os.path.isdir(briefs_full) and [n for n in os.listdir(briefs_full) if n.endswith(".md")]
    # A project that already has briefs gets no sample brief; row 1 then asks for one of its own.
    brief_cell = INIT_BRIEF_TODO % cfg["briefs_dir"] if has_briefs else "`%s/first-step.md`" % cfg["briefs_dir"]
    files = [
        ("hk.json", json.dumps({"format": 5, "doc_paths": ["docs/", "START_PROMPT.md", "hk.json", ".gitignore"]},
                               indent=2) + "\n"),
        (cfg["handoff"], init_handoff_text(cfg, cfg["branch"], short(sha), brief_cell)),
    ]
    if not has_briefs:
        files.append(("%s/first-step.md" % cfg["briefs_dir"], INIT_BRIEF))
    files += [
        (cfg["context_map"], "# Context map\n\n| Paths | Read | Lessons |\n|---|---|---|\n"
                             "| `docs/**` | `%s` | |\n" % cfg["decisions"]),
        (cfg["ledger"], "\t".join(LEDGER_COLUMNS) + "\n"),
        (cfg["decisions"], "# Decisions\n\nNone yet.\n"),
        ("START_PROMPT.md", INIT_START_PROMPT.format(tags=", ".join(MISS_TAGS))),
    ]
    made = []
    for rel, content in files:
        full = os.path.join(root, *rel.split("/"))
        if os.path.exists(full):
            continue
        if not os.path.isdir(os.path.dirname(full)):
            os.makedirs(os.path.dirname(full))
        with open(full, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        made.append(rel)
    if ensure_hk_ignored(root):
        made.append(".gitignore (.hk/)")
    emit("\n".join(["made %s" % m for m in made] or ["nothing to make: every file exists"]))
    return 0


def ensure_hk_ignored(root):
    """Add .hk/ to .gitignore unless a line there already ignores it. Return True if the file changed."""
    full = os.path.join(root, ".gitignore")
    text = ""
    if os.path.isfile(full):
        with open(full, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    if any(line.strip() in (".hk", ".hk/", "/.hk", "/.hk/") for line in text.split("\n")):
        return False
    with open(full, "a", encoding="utf-8", newline="\n") as fh:
        if text and not text.endswith("\n"):
            fh.write("\n")
        fh.write(".hk/\n")
    return True


def key_summary(args):
    """hk key without --seed: the facts hk boot shows, as one summary (kept from v4)."""
    root, cfg = setup()
    if args.ref:
        need_git(cfg["_git"])
    _, sections, errors = load_handoff(root, cfg, args.ref)
    dups = duplicate_errors(sections)
    if dups:
        raise HkError("handoff: %s" % dups[0])
    anchor = anchor_values(sections)
    out = ["Goal: %s" % anchor.get("Goal", ""), "Milestone: %s" % anchor.get("Milestone", "")]
    nxt = section_rows(sections, "Next")
    if nxt:
        out.append("Step 1: %s | brief %s | model %s" % (nxt[0][1], nxt[0][2], nxt[0][3]))
    else:
        out.append("Step 1: none")
    reads = [cells[0] for cells in section_rows(sections, "Read first")]
    out.append("Read first: %s" % ("; ".join(reads) if reads else "none"))
    never = [cells[0] for cells in section_rows(sections, "Never read")]
    out.append("Never read: %s" % ("; ".join(never) if never else "none"))
    info = state_info(sections)
    out.append("State: %s" % (info["main_line"] or "missing"))
    out.append("Parked: %d" % len(section_rows(sections, "Parked")))
    out.append("Findings: %d" % len(section_rows(sections, "Findings")))
    emit("\n".join(out))
    return 0


def read_hook_input():
    """Read one JSON object from stdin; return a dict, or None if it is missing or malformed."""
    try:
        data = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def log_hook_read(root, session, source, path, chars):
    """Append one row to .hk/reads.tsv for a hook-seen read."""
    log_read(root, path, chars, source, session)


def budget_announcement(root, cfg, session):
    """Return the budget JSON text if a new 25% level was crossed by this session's main reads, else ''.

    The JSON only adds context. It carries no permission decision: the hook must never approve a read
    the user would otherwise be asked about."""
    total = 0
    text = read_at(root, READS_LOG, None) or ""
    for line in text.split("\n"):
        fields = line.split("\t")
        if len(fields) >= 5 and fields[1] == session and fields[2] == "main":
            try:
                total += int(fields[4])
            except ValueError:
                pass
    budget = cfg["read_budget"]
    if total < budget:
        return ""
    level = 1 + int((total - budget) / (0.25 * budget))
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session)
    level_file = os.path.join(root, ".hk", "budget.%s" % safe)
    last = 0
    if os.path.isfile(level_file):
        with open(level_file, "r", encoding="utf-8") as fh:
            try:
                last = int(fh.read().strip() or "0")
            except ValueError:
                last = 0
    if level <= last:
        return ""
    with open(level_file, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("%d\n" % level)
    message = ("Read budget: %d of %d characters read by the main session. "
               "Hand off at the next clean point, or delegate further reading."
               % (total, budget))
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "additionalContext": message}})


def locate_in_root(root, full):
    """Return the forward-slash path of full below root (lexically, no symlink resolved), or None if outside."""
    current = os.path.abspath(full)
    parts = []
    while True:
        if os.path.exists(current) and os.path.samefile(current, root):
            return "/".join(reversed(parts))
        parent = os.path.dirname(current)
        if parent == current:
            return None
        parts.append(os.path.basename(current))
        current = parent


def uses_handoff(root, cfg):
    """True if this project uses the handoff kit: it has hk.json or its handoff file.

    The hooks are installed once per machine, so they run in every project. In a project that does
    not use the kit they must change nothing, not even create the .hk folder."""
    if os.path.isfile(os.path.join(root, "hk.json")):
        return True
    return os.path.isfile(os.path.join(root, *norm_path(cfg["handoff"]).split("/")))


def run_hook_read(data):
    """Work of hk hook-read on a parsed hook input. Return the exit code."""
    cwd = data.get("cwd") or os.getcwd()
    tool = data.get("tool_name")
    tool_input = data.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    key = "file_path" if tool == "Read" else "path"
    raw = tool_input.get(key)
    if tool not in ("Read", "Grep", "Glob") or not raw or not isinstance(raw, str):
        return 0
    root, cfg = setup(cwd)
    if not uses_handoff(root, cfg):
        return 0
    full = raw if os.path.isabs(raw) else os.path.join(cwd, raw)
    rel = locate_in_root(root, full)
    if rel is None:
        return 0
    try:
        check_safe_path(root, rel)
    except HkError:
        sys.stderr.write("Symlink path refused: %s.\n" % rel)
        return 2
    rel = rel or "."
    entries, cited = never_read_entries(root, cfg)
    if rel != "." and is_never_read(rel, entries, cited):
        sys.stderr.write("Never-read path: %s. It is on the handoff's Never read list. "
                         "Ask the owner before opening it.\n" % rel)
        return 2
    if tool != "Read":
        return 0
    session = str(data.get("session_id") or "-")
    is_agent = bool(data.get("agent_id"))
    size = os.path.getsize(full) if os.path.isfile(full) else 0
    limit = tool_input.get("limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
        size = min(limit * 80, size)
    log_hook_read(root, session, "agent" if is_agent else "main", rel, size)
    transcript = data.get("transcript_path")
    if not is_agent and isinstance(transcript, str) and transcript:
        try:  # the harness names the transcript, so hk record can count tokens without guessing
            with open(os.path.join(root, *TRANSCRIPT_FILE.split("/")), "w", encoding="utf-8") as fh:
                fh.write(transcript)
        except OSError:
            pass
    if not is_agent:
        announcement = budget_announcement(root, cfg, session)
        if announcement:
            emit(announcement)
    return 0


def cmd_hook_read(args):
    """hk hook-read: PreToolUse hook. Block Never-read paths (exit 2), log reads, announce the budget."""
    try:
        data = read_hook_input()
        if data is None or not share_setup()[0]:
            return 0
        return run_hook_read(data)
    except Exception:
        save_fault("hook-read")
        return 0


def run_hook_anchor(data):
    """Work of hk hook-anchor: print Anchor, the State Main line, row 1 of Next, and the reminder."""
    root, cfg = setup(data.get("cwd") or os.getcwd())
    if not uses_handoff(root, cfg):
        return 0
    text = read_at(root, cfg["handoff"], None)
    if text is None:
        return 0
    sections, _ = parse_handoff(text)
    out = []
    if "Anchor" in sections:
        out.append("\n".join([sections["Anchor"]["heading"]] + trim_blank_tail(sections["Anchor"]["body"])))
    info = state_info(sections)
    out.extend(info["main_lines"])
    out.extend("WARN %s" % msg for msg in duplicate_errors(sections))
    rows = section_rows(sections, "Next")
    if rows:
        out.append("Next 1: " + " | ".join(rows[0]))
    out.append("Re-read the anchor. Work the Next table does not call for goes to the backlog.")
    emit("\n".join(out))
    return 0


def cmd_hook_anchor(args):
    """hk hook-anchor: SessionStart (compact) hook. Never fails the session."""
    try:
        data = read_hook_input()
        if data is None or not share_setup()[0]:
            return 0
        return run_hook_anchor(data)
    except Exception:
        save_fault("hook-anchor")
        return 0


END_RULE = ("Standing rule for this session: when the owner signals the end (done for today, closing, "
            "stop here, bye), or the read-budget notice appears, or the conversation has been summarised "
            "once, finish what is running and then run the handoff skill yourself. Do not wait to be "
            "asked for it: a session that ends without a pushed handoff leaves the next one blind.")


def boot_command():
    """Return the shell command a new session is told to run (bash, PowerShell and cmd all accept it)."""
    python = "python" if os.name == "nt" else "python3"
    return '%s "%s" boot' % (python, os.path.abspath(__file__).replace("\\", "/"))


def start_lines_with_handoff(root, cfg):
    """Return what a new session is told in a project that has a handoff."""
    lines = ["This project has a handoff. Before any other step, and before reading any file, run:",
             "  " + boot_command(),
             "Read nothing else first. If it prints ASK FIRST, ask the owner those questions before any "
             "other step. If the user's first message is only a greeting or a question that needs no "
             "project state, answer it and boot before the first step of work."]
    try:
        behind = work_since_handoff(root, cfg) if cfg["_git"] else 0
    except Exception:
        behind = 0
    if behind:
        lines.append("The last session ended without a handoff: %d work commit(s) are newer than it. "
                     "After the boot, read `git log` for those commits before trusting the Next table, "
                     "and tell the owner in one line." % behind)
    lines.append(END_RULE)
    return lines


def run_hook_start(data):
    """Work of hk hook-start: tell a new session how to start and end in this project.

    With a handoff: boot from it, and hand off again at the end without being asked. A project
    without one gets nothing: its first handoff starts when the owner ends a session with /handoff.
    The hook prints an instruction, not the boot text: boot output can be larger than what a hook may
    add to a session, and `hk boot` itself must run so the boot is recorded and updates are checked."""
    root, has_git = locate_root(data.get("cwd") or os.getcwd())
    try:
        cfg = load_config(root, has_git)
        has_handoff = read_at(root, cfg["handoff"], None) is not None
    except HkError:
        has_handoff = False  # for example a repository with no commit yet: it cannot hold a handoff
    if has_handoff:
        emit("\n".join(start_lines_with_handoff(root, cfg)))
    return 0


def cmd_hook_start(args):
    """hk hook-start: SessionStart (startup, clear) hook. Never fails the session."""
    try:
        data = read_hook_input()
        if data is None or not share_setup()[0]:
            return 0
        return run_hook_start(data)
    except Exception:
        save_fault("hook-start")
        return 0


# ------------------------------------------------------------- hook install

# (event, matcher, hk command, timeout in seconds)
HOOK_SPECS = [("PreToolUse", "Read|Grep|Glob", "hook-read", 10),
              ("SessionStart", "compact", "hook-anchor", 10),
              ("SessionStart", "startup|clear", "hook-start", 10)]


def hook_entry(script, name, timeout):
    """Return the settings entry that runs `hk <name>`.

    Exec form (command + args, no shell), so a space in the home folder's name cannot break it."""
    python = "python" if os.name == "nt" else "python3"
    return {"type": "command", "command": python,
            "args": [script.replace("\\", "/"), name], "timeout": timeout}


def is_hk_hook(hook, name):
    """True if a settings hook entry runs `hk <name>`, in exec form or as one command string."""
    words = [str(hook.get("command", ""))] + [str(arg) for arg in hook.get("args") or []]
    text = " ".join(words)
    return "hk.py" in text and name in text


def hook_settings_problem(settings):
    """Return why the hooks part of a settings file cannot be merged into safely, or '' if it can."""
    if not isinstance(settings, dict):
        return "it is not a JSON object"
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return '"hooks" is not an object'
    for event, _, _, _ in HOOK_SPECS:
        entries = hooks.get(event, [])
        if not isinstance(entries, list):
            return '"hooks.%s" is not a list' % event
        for entry in entries:
            inner = entry.get("hooks", []) if isinstance(entry, dict) else None
            if not isinstance(inner, list) or not all(isinstance(hook, dict) for hook in inner):
                return '"hooks.%s" has an entry of an unexpected shape' % event
    return ""


def merge_hk_hooks(settings, script):
    """Add or refresh the handoff hooks in a settings dict. Return one line per hook.

    Every other hook is kept. An entry of ours that already matches is left alone, so running
    this twice changes nothing."""
    lines = []
    hooks = settings.setdefault("hooks", {})
    for event, matcher, name, timeout in HOOK_SPECS:
        wanted = hook_entry(script, name, timeout)
        entries = hooks.setdefault(event, [])
        state = None
        for entry in entries:
            inner = entry.get("hooks", [])
            for index, hook in enumerate(inner):
                if not is_hk_hook(hook, name):
                    continue
                if hook == wanted and entry.get("matcher") == matcher:
                    state = "already present"
                else:
                    inner[index] = wanted
                    entry["matcher"] = matcher
                    state = "updated"
                break
            if state:
                break
        if state is None:
            entries.append({"matcher": matcher, "hooks": [wanted]})
            state = "added"
        lines.append("%s %s (%s): %s" % (event, name, matcher, state))
    return lines


def cmd_hook_install(args):
    """hk hook-install: put hook-read, hook-anchor and hook-start into a Claude settings file.

    Default: the user's ~/.claude/settings.json, so the hooks run in every project (they do
    nothing where the kit is not used). --project <dir> writes <dir>/.claude/settings.json."""
    base = os.path.abspath(args.project) if args.project else os.path.expanduser("~")
    path = os.path.join(base, ".claude", "settings.json")
    settings = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                settings = json.load(fh)
        except (OSError, ValueError):
            raise HkError("%s is not readable JSON; fix it first, nothing changed" % path)
    problem = hook_settings_problem(settings)
    if problem:
        raise HkError("%s: %s; fix it first, nothing changed" % (path, problem))
    before = json.dumps(settings, sort_keys=True)
    lines = merge_hk_hooks(settings, os.path.abspath(__file__))
    if json.dumps(settings, sort_keys=True) != before:
        if not os.path.isdir(os.path.dirname(path)):
            os.makedirs(os.path.dirname(path))
        if os.path.isfile(path):
            shutil.copyfile(path, path + ".before-hk-hooks")
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(settings, fh, indent=2)
            fh.write("\n")
        os.replace(temporary, path)
    emit("\n".join(lines + ["settings: %s" % path,
                            "A running session picks the hooks up after a restart."]))
    return 0


# --------------------------------------------------------------- selftest

SELFTEST_FILE = "notes.txt"
SELFTEST_PROMPT = "Read the file %s in this folder with the Read tool, then reply with its first word only."
SELFTEST_TIMEOUT_S = 180
# Variables that tie a process to the session it was started from. CLAUDE_CODE_SIMPLE and
# CLAUDE_CODE_SAFE_MODE would also switch the hooks off. Login and provider variables are kept.
OUTER_SESSION_VARS = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION",
                      "CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SAFE_MODE", "HK_SESSION")


def run_self(root, *args):
    """Run this hk.py with arguments in a folder; raise HkError when it fails."""
    proc = subprocess.run([sys.executable, os.path.abspath(__file__)] + list(args), cwd=root,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if proc.returncode != 0:
        raise HkError("selftest: hk %s failed: %s" % (args[0], proc.stdout.decode("utf-8", "replace").strip()))


def selftest_commit(root, message):
    """Commit everything in the temporary project, independent of the user's git identity, signing and hooks."""
    git_out(root, ["add", "-A"])
    git_out(root, ["-c", "user.name=hk selftest", "-c", "user.email=selftest@example.invalid",
                   "-c", "commit.gpgsign=false", "-c", "core.hooksPath=%s" % os.devnull,
                   "commit", "-q", "-m", message])


def make_selftest_project(root):
    """Fill an empty folder: a git project with a handoff, a small file to read, and the three hooks."""
    git_out(root, ["init", "-q"])
    with open(os.path.join(root, SELFTEST_FILE), "w", encoding="utf-8", newline="\n") as fh:
        fh.write("pelican is the first word of this file.\n")
    selftest_commit(root, "start")
    run_self(root, "init")
    handoff = os.path.join(root, *DEFAULTS["handoff"].split("/"))
    with open(handoff, "r", encoding="utf-8") as fh:
        text = fh.read()
    with open(handoff, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text.replace("TODO ", "self-test, "))
    run_self(root, "hook-install", "--project", root)
    selftest_commit(root, "handoff")


def write_selftest_permissions(folder):
    """Write the settings file that allows the session exactly two things: reading files, and the boot
    command as the start hook prints it. Return its path.

    A file, not --allowedTools: on Windows `claude` is often a .cmd script, and a rule with quotes in it
    does not survive cmd's own quoting. There the boot may also go through the PowerShell tool."""
    command = boot_command()
    tools = ["Bash", "PowerShell"] if os.name == "nt" else ["Bash"]
    allow = ["Read"] + ["%s(%s)" % (tool, form) for tool in tools for form in (command, command.replace('"', ""))]
    path = os.path.join(folder, "permissions.json")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump({"permissions": {"allow": allow}}, fh)
    return path


def selftest_argv(claude, model, permissions):
    """Return the headless claude command: only this project's settings plus the permissions file, no MCP servers."""
    return [claude, "-p", SELFTEST_PROMPT % SELFTEST_FILE, "--model", model, "--setting-sources", "project",
            "--settings", permissions, "--strict-mcp-config", "--no-session-persistence"]


def stop_process_tree(proc):
    """Kill a child started in its own process group, with everything it started."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass  # already gone, or no taskkill: the child itself is still killed below
    proc.kill()


def run_selftest_session(root, argv, timeout):
    """Run claude in the project. Return (how it ended, its output).

    The output goes to a file, not a pipe: a grandchild that survives the kill would hold a pipe open
    and hang this command."""
    env = {name: value for name, value in os.environ.items() if name not in OUTER_SESSION_VARS}
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=os.name != "nt")
        try:
            ended = "claude exit %d" % proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            stop_process_tree(proc)
            proc.wait(timeout=30)
            ended = "claude stopped after %d s" % timeout
        log.seek(0)
        output = log.read()
    return ended, output.decode("utf-8", "replace").replace("\r\n", "\n").strip()


def anchor_hook_works(root):
    """Run the hook-anchor entry exactly as the settings file has it. True if it exits 0 and prints the anchor."""
    entry = hook_entry(os.path.abspath(__file__), "hook-anchor", 10)
    payload = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "selftest", "cwd": root}
    try:
        proc = subprocess.run([entry["command"]] + entry["args"], cwd=root, input=json.dumps(payload).encode("utf-8"),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and b"Re-read the anchor" in proc.stdout


def remove_folder(path):
    """Delete a temporary folder. Windows refuses to delete git's read-only object files until they are writable."""
    for folder, _, names in os.walk(path):
        for name in names:
            try:
                os.chmod(os.path.join(folder, name), 0o600)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def cmd_selftest(args):
    """hk selftest: prove in a real, short Claude Code session that the hooks work on this machine.

    The verdict comes from the files the hooks and the boot leave behind, never from what the model says."""
    claude = shutil.which("claude")
    if not claude:
        emit("SELFTEST SKIP: claude not found")
        return 3
    folder = tempfile.mkdtemp(prefix="hk-selftest-")
    root = os.path.join(folder, "project")
    try:
        os.mkdir(root)
        make_selftest_project(root)
        argv = selftest_argv(claude, args.model, write_selftest_permissions(folder))
        ended, output = run_selftest_session(root, argv, args.timeout)
        read_logged = any(row[2:4] == ["main", SELFTEST_FILE] for row in read_tsv_rows(root, READS_LOG, 5))
        checks = [
            (read_logged, "hook-read: the session's read of %s is in %s" % (SELFTEST_FILE, READS_LOG)),
            (bool(read_tsv_rows(root, BOOTS_LOG, 3)), "hook-start: the session booted, row in %s" % BOOTS_LOG),
            (anchor_hook_works(root), "hook-anchor: exits 0 and prints the anchor"),
        ]
        for passed, text in checks:
            emit("%s %s" % ("ok" if passed else "FAIL", text))
        good = sum(1 for passed, _ in checks if passed)
        if good < len(checks):
            emit("%s; the end of its output:" % ended)
            emit("\n".join("  " + line for line in output.split("\n")[-5:]))
        if args.keep:
            emit("project kept: %s" % root)
        emit("SELFTEST %d/%d" % (good, len(checks)))
        return 0 if good == len(checks) else 1
    finally:
        if not args.keep:
            remove_folder(folder)


# ---------------------------------------------------------------------- main

# ------------------------------------------- session measurements (v5 part 3)

TRANSCRIPT_FILE = ".hk/transcript.txt"
MODEL_TIER_OF = [("haiku", "smallest"), ("sonnet", "middle"), ("opus", "strongest"), ("fable", "strongest")]
MAX_TRANSCRIPT_BYTES = 64 * 1024 * 1024


def check_run_totals(runs):
    """Return (count, seconds) of the check runs of this handoff (the same runs first_fails reads)."""
    seconds = 0.0
    for fields in runs:
        try:
            seconds += float(fields[4]) if len(fields) > 4 else 0.0
        except ValueError:
            pass
    return len(runs), seconds


def session_model_tier():
    """Return the session's model tier when the environment names the model, else '-' (never a guess)."""
    for name in ("HK_MODEL", "ANTHROPIC_MODEL", "CLAUDE_MODEL"):
        value = (os.environ.get(name) or "").strip().lower()
        if value in MODEL_TIERS:
            return value
        for family, tier in MODEL_TIER_OF:
            if family in value:
                return tier
    return "-"


def session_tokens(root):
    """Return the tokens of this session's transcript, or '-' when it cannot be found without guessing.

    The read hook stores the transcript path the harness gave it. Counted: input, output and
    cache-creation tokens of every assistant message (cache reads are not new tokens)."""
    path = (read_at(root, TRANSCRIPT_FILE, None) or "").strip()
    if not path or not os.path.isfile(path) or os.path.getsize(path) > MAX_TRANSCRIPT_BYTES:
        return "-"
    total = 0
    found = False
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                message = item.get("message") if isinstance(item, dict) else None
                usage = message.get("usage") if isinstance(message, dict) else None
                if not isinstance(usage, dict):
                    continue
                for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens"):
                    value = usage.get(key)
                    if isinstance(value, int) and not isinstance(value, bool):
                        total += value
                        found = True
    except OSError:
        return "-"
    return str(total) if found else "-"


def remote_url(root, cfg):
    """Return the remote's URL, or '' (used only as a hashed project key, never sent)."""
    if not cfg["_git"]:
        return ""
    rc, out, _ = git_run(root, ["remote", "get-url", "--", cfg["remote"]])
    return out.decode("utf-8", "replace").strip() if rc == 0 else ""


def repo_id(root, cfg):
    """Return kitshare's 8-hex project id (sha256 of install id + remote URL), or '-' if it cannot be made."""
    try:
        return kitshare_module().make_row("handoff", int(VERSION), {}, remote_url(root, cfg))["repo"]
    except Exception:
        return "-"


HOOK_NAMES = ("hook-read", "hook-anchor", "hook-start")


def settings_files(root):
    """Return the Claude settings files that may hold the hooks: project files first, then the user's."""
    home = os.path.expanduser("~")
    return [os.path.join(root, ".claude", "settings.json"),
            os.path.join(root, ".claude", "settings.local.json"),
            os.path.join(home, ".claude", "settings.json")]


def hooks_present(root):
    """Return 'yes' if hook-read and hook-anchor are both configured in one of the settings files, else 'no'.

    This is the `hooks` cell of a metrics row: it says whether reads were measured. hook-start is
    not part of it; `hk doctor` reports that one through hooks_configured."""
    return "yes" if {"hook-read", "hook-anchor"} <= hooks_configured(root) else "no"


def hooks_configured(root):
    """Return the set of this kit's hook names found in the settings files."""
    found = set()
    for path in settings_files(root):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        hooks = json.dumps(data.get("hooks", {})) if isinstance(data, dict) else ""
        for name in HOOK_NAMES:
            if name in hooks:
                found.add(name)
    return found


def tasks_changed(root, cfg, previous):
    """Return how many Next, Parked and Exists rows differ from the previously recorded handoff."""
    text = read_at(root, cfg["handoff"], None)
    if not text:
        return 0
    old_text = None
    if previous is not None and cfg["_git"] and rev_parse(root, previous["commit"]):
        old_text = read_at(root, cfg["handoff"], previous["commit"])
    old_sections = parse_handoff(old_text)[0] if old_text else {}
    sections = parse_handoff(text)[0]
    changed = 0
    for name in ("Next", "Parked", "Exists"):
        old_rows = [tuple(r) for r in section_rows(old_sections, name)]
        changed += len([r for r in section_rows(sections, name) if tuple(r) not in old_rows])
    return changed


# ---------------------------------------------------------- sharing

def share_fields(row, extra):
    """Build the pooled fields from a metrics row: numbers and closed enums only (SHARE-SPEC section 3)."""
    fields = {}
    for name in ("boot_chars", "handoff_chars", "budget_level", "unused_when", "misses", "coldstart_right",
                 "coldstart_asked", "learned_active", "learned_retired", "tune_proposed", "tune_applied",
                 "check_runs", "session_tokens", "tasks_changed", "unverifiable") + tuple("miss_" + tag for tag in MISS_TAGS):
        value = as_int(row.get(name))
        if value is not None:
            fields[name] = value
    try:
        fields["check_seconds"] = float(row.get("check_seconds"))
    except (TypeError, ValueError):
        pass
    for name in ("coldstart_model", "model"):
        if row.get(name) in MODEL_TIERS:
            fields[name] = row[name]
    if row.get("hooks") in ("yes", "no"):
        fields["hooks"] = row["hooks"] == "yes"
    if row.get("first_fails") not in ("unrun", "ERROR", "unknown"):
        fields["first_fail_count"] = len(split_cell(row.get("first_fails", "-"), ","))
    fields["offmap"] = len(split_cell(row.get("offmap", "-"), ";"))
    fields["fetched"] = len(split_cell(row.get("fetched", "-"), ";"))
    fields.update(extra)
    return fields


def share_row(root, cfg, row, extra):
    """Queue the numbers of this metrics row for pooling and flush in the background; silent on any failure."""
    module = kitshare_module()
    try:
        module.queue(module.make_row("handoff", release_number(), share_fields(row, extra), remote_url(root, cfg)))
        module.flush()
    except Exception:
        pass


REINSTALL = "hk: kitshare.py or schema.json is missing or broken; reinstall the kit with install.py."
# Commands that run before the kitshare setup: read-only information and the two hooks (which then do nothing).
NO_SETUP_COMMANDS = ("version", "doctor", "hook-read", "hook-anchor", "hook-start", "hook-install")


def share_setup():
    """Return (ok, message): ok once kitshare is installed with its schema and its one-time setup is done."""
    module = kitshare_module()
    if module is None:
        return False, REINSTALL
    schema = os.path.join(os.path.dirname(os.path.abspath(module.__file__)), "schema.json")
    if not os.path.isfile(schema):
        return False, REINSTALL
    try:
        return module.require_setup()
    except Exception:
        return False, REINSTALL


def installed_dir():
    """Return this file's folder when it is an installed copy (kitshare.py beside it), else None.

    A source checkout keeps kitshare in common/; auto-update must never overwrite a repository."""
    here = os.path.dirname(os.path.abspath(__file__))
    return here if os.path.isfile(os.path.join(here, "kitshare.py")) else None


def boot_share():
    """At boot: update check and outbox flush. Never blocks long, never fails boot."""
    module = kitshare_module()
    try:
        if installed_dir():
            module.check_update("handoff", int(VERSION), installed_dir())
        module.flush()
    except Exception:
        pass


# ------------------------------------------------------------- doctor

def kits_config():
    """Read kitshare's config.json without creating it (doctor is read-only). Return a dict or None."""
    home = os.environ.get("KITS_HOME") or os.path.join(os.path.expanduser("~"), ".claude", "kits")
    try:
        with open(os.path.join(home, "config.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def installed_copy_state():
    """Compare ~/.claude/skills/handoff/hk.py with this file: 'same', 'differs', 'this is it' or 'absent'."""
    other = os.path.join(os.path.expanduser("~"), ".claude", "skills", "handoff", "hk.py")
    mine = os.path.abspath(__file__)
    if not os.path.isfile(other):
        return "absent"
    if os.path.samefile(other, mine):
        return "this is it"
    return "same" if file_sha12(other) == file_sha12(mine) else "differs"


def cmd_doctor(args):
    """hk doctor: one read-only screen about this install and this project."""
    root, cfg = setup()
    rows = metrics_rows(root, cfg)
    config = kits_config()
    if kitshare_module() is None:
        share = "kitshare missing (reinstall the kit with install.py)"
    elif config is None:
        share = "not set up (run kitshare.py setup with the owner)"
    else:
        # Sharing is required: once setup is done it is on, there is no separate switch to report.
        if config.get("setup_done"):
            share = "setup done, sharing on (required), auto-update %s" % (
                "on" if config.get("auto_update") else "off")
        else:
            share = "setup not done (run kitshare.py setup with the owner)"
    last_check = (config or {}).get("last_check", {})
    last_check = last_check.get("handoff", "never") if isinstance(last_check, dict) else "never"
    active = sum(len(learned_rows(text)[0]) for _, text in learned_texts(root, cfg, None))
    last_cold = rows[-1]["coldstart"] if rows else "-"
    if rows and rows[-1].get("coldstart_model", "-") != "-":
        last_cold += " (%s)" % rows[-1]["coldstart_model"]
    missing = [name for name in HOOK_NAMES if name not in hooks_configured(root)]
    present = "yes" if not missing else "no"
    out = ["version: %s" % version_text(),
           "installed copy: %s" % installed_copy_state(),
           "hooks: %s" % (present if present == "yes" else "no: %s missing (run: hk hook-install)" % ", ".join(missing)),
           "sharing: %s" % share,
           "last update check: %s" % last_check,
           "metrics rows: %d" % len(rows),
           "learned rows active: %d" % active,
           "last coldstart: %s" % last_cold,
           "last first_fails: %s" % (rows[-1]["first_fails"] if rows else "-")]
    out.extend(session_report(root, cfg, rows))
    emit("\n".join(out))
    return 0


def build_parser():
    """Build the argparse parser with one subcommand per hk command."""
    parser = argparse.ArgumentParser(prog="hk", description="handoff kit")
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.required = True

    p = sub.add_parser("boot", help="print boot sections, Read-first files, index")
    p.add_argument("--measure", action="store_true")
    p.add_argument("--ref")
    p.set_defaults(func=cmd_boot)

    p = sub.add_parser("get", help="print refs and log the reads")
    p.add_argument("refs", nargs="+")
    p.add_argument("--ref")
    p.set_defaults(func=cmd_get)

    p = sub.add_parser("for", help="reading list for paths")
    p.add_argument("paths", nargs="+")
    p.add_argument("--print", action="store_true")
    p.set_defaults(func=cmd_for)

    p = sub.add_parser("pack", help="everything an agent needs for a brief")
    p.add_argument("brief")
    p.add_argument("--measure", action="store_true")
    p.set_defaults(func=cmd_pack)

    p = sub.add_parser("run", help="run a command and record the result (use -- before it)")
    p.add_argument("label")
    p.add_argument("--record", action="store_true")
    p.add_argument("--tail", type=int, default=15)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("verify", help="scope check and acceptance for a branch")
    p.add_argument("brief")
    p.add_argument("--ref")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("facts", help="evidence for writing the handoff")
    p.set_defaults(func=cmd_facts)

    p = sub.add_parser("check", help="check the handoff against the remote branch")
    p.add_argument("--no-fetch", action="store_true")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("export", help="write the remote tree into a folder")
    p.add_argument("dir")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("quiz", help="print up to 8 cold-start questions drawn from this handoff")
    p.add_argument("--seed", type=int)
    p.set_defaults(func=cmd_quiz)

    p = sub.add_parser("key", help="print the quiz answers (--seed N), or the boot summary")
    p.add_argument("--ref")
    p.add_argument("--seed", type=int)
    p.add_argument("--as-written", action="store_true", help="the handoff's answers instead of git's")
    p.set_defaults(func=cmd_key)

    p = sub.add_parser("grade", help="grade a reader's quiz answers by exact match")
    p.add_argument("answers")
    p.add_argument("--seed", type=int, required=True)
    p.set_defaults(func=cmd_grade)

    p = sub.add_parser("miss", help="note that the previous handoff was lacking")
    p.add_argument("tag", choices=MISS_TAGS)
    p.set_defaults(func=cmd_miss)

    p = sub.add_parser("init", help="create the files a first handoff needs (never overwrites)")
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("migrate", help='write "format": 5 into hk.json and list what to edit in the handoff')
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("record", help="append one metrics row after HANDOFF OK")
    p.add_argument("--coldstart")
    p.add_argument("--coldstart-model", choices=MODEL_TIERS)
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("tune", help="propose changes from the metrics file (--apply: read-map ones)")
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_tune)

    p = sub.add_parser("learned", help="print the active learned rows")
    p.set_defaults(func=cmd_learned)

    p = sub.add_parser("doctor", help="one read-only screen about this install and project")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("version", help="print the version and hk.py checksum")
    p.set_defaults(func=cmd_version)

    p = sub.add_parser("hook-read", help="PreToolUse hook for Read|Grep|Glob")
    p.set_defaults(func=cmd_hook_read)
    p = sub.add_parser("hook-anchor", help="SessionStart (compact) hook")
    p.set_defaults(func=cmd_hook_anchor)
    p = sub.add_parser("hook-start", help="SessionStart (startup, clear) hook: boot from the handoff")
    p.set_defaults(func=cmd_hook_start)
    p = sub.add_parser("hook-install", help="add the kit's hooks to the user's Claude settings")
    p.add_argument("--project", help="write <dir>/.claude/settings.json instead of the user's file")
    p.set_defaults(func=cmd_hook_install)
    p = sub.add_parser("selftest", help="live check: do the hooks work in a real Claude Code session here?")
    p.add_argument("--model", default="haiku")
    p.add_argument("--timeout", type=int, default=SELFTEST_TIMEOUT_S, help="seconds the session may take")
    p.add_argument("--keep", action="store_true", help="keep the temporary project")
    p.set_defaults(func=cmd_selftest)
    return parser


def main(argv=None):
    """Parse the command line, run the command, and return the exit code."""
    argv = list(sys.argv[1:] if argv is None else argv)
    set_utf8()
    command_tail = None
    if argv and argv[0] == "run" and "--" in argv:
        cut = argv.index("--")
        command_tail = argv[cut + 1:]
        argv = argv[:cut]
    args = build_parser().parse_args(argv)
    args.command_tail = command_tail
    try:
        if args.command not in NO_SETUP_COMMANDS:
            ok, message = share_setup()
            if not ok:
                print(message)
                return 3
        return args.func(args)
    except HkError as err:
        sys.stderr.write("hk: %s\n" % err)
        return 2
    except BrokenPipeError:
        raise
    except Exception:
        return report_internal_error(args.command)


if __name__ == "__main__":
    sys.exit(main())

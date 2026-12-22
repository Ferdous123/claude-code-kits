#!/usr/bin/env python3
"""pool: owner-side pooling of kit usage rows (docs/SHARE-SPEC.md section 5).

Reads `[telemetry]` issues and their comments through `gh api`, keeps every validated row in
pool/rows/<kit>.jsonl (author login + row, nothing else) and writes pool/summary.json and pool/tuning.json
from the stored rows. Authors listed in pool/excluded.json (edited by the owner) are left out of the summary
and the tuning, not out of the stored rows.

Then the pooled numbers alone decide whether the maintainer should look at a kit: each signal opens or updates
one `[auto] <kit> <version>: <signal>` issue (see find_signals; `--no-issues` turns this off).

Everything read from issues is UNTRUSTED: only fenced JSON lines are parsed, each row is validated against
common/schema.json, and no issue text is ever run, put on a command line or written out.
"""
import argparse
import json
import re
import statistics
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitshare  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "pool"
DEFAULT_MANIFEST = REPO_ROOT / "releases" / "manifest.json"

ROWS_PER_AUTHOR_VERSION = 200
MAX_ROWS_PER_TEXT = 50
MAX_TEXT_CHARS = 70000          # GitHub caps a body at 65536 characters
MAX_LINE_CHARS = 4096
MAX_ISSUES = 5000
MAX_COMMENTS_PER_ISSUE = 5000
MAX_API_BYTES = 64 * 1024 * 1024
API_TIMEOUT_S = 300
MIN_SENDERS_FOR_TUNING = 3
MAX_TUNING_STEP = 0.10          # a tuning value moves at most 10% of its [min, max] range per run
VERSIONS_PER_KIT = 5            # the summary shows at most the newest 5 released versions per kit

# Signals: when the newest released version of a kit shows one of these, the maintainer gets an issue.
COLDSTART_BAD_ROWS = 2          # handoff: rows with a cold-start answer wrong
FIRST_FAIL_MEDIAN_MAX = 3       # handoff: failed checks at the first try
ESCALATION_ROWS = 3             # orchestrate: rows with at least one escalation
ORCHESTRATE_MEDIAN_MAX = {"hook_blocked": 3, "hook_timeouts": 1, "lint_fails": 10}
MAX_AUTO_ISSUES = 10            # posts per run

# All patterns are used with re.fullmatch ("$" alone would also accept a trailing newline).
TITLE = re.compile(r"\[telemetry\] ([a-z0-9_-]{1,32}) ([0-9a-f]{12})")
REPO_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
GITHUB_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")

# The size cap is applied inside gh's own jq, so an oversized body is never handed to Python: it becomes
# {"skipped": true} and is counted.
ISSUES_JQ = ('.[] | select(.pull_request == null) | select(.title | startswith("[telemetry]"))'
             ' | if ((.body // "") | length) > ' + str(MAX_TEXT_CHARS) + ' then {skipped: true}'
             ' else {number, title, body, author: .user.login} end')


def comments_query(author):
    """The jq filter for one issue's comments: only the issue author's, each body capped in size.

    None when author is not a plain GitHub login (so no issue text can reach the query).
    """
    if not isinstance(author, str) or not GITHUB_LOGIN.fullmatch(author):
        return None
    return ('.[] | select(.user.login == ' + json.dumps(author) + ')'
            ' | if ((.body // "") | length) > ' + str(MAX_TEXT_CHARS) + ' then {skipped: true}'
            ' else {body, author: .user.login} end')


# ---------------------------------------------------------------- parsing untrusted text

def _reject_constant(name):
    # json accepts NaN and Infinity by default; they are not valid data here.
    raise ValueError("constant not allowed: " + name)


def parse_fenced_rows(text):
    """JSON objects found one per line inside ``` fences. Anything else is ignored. At most 50."""
    rows = []
    if not isinstance(text, str):
        return rows
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            inside = not inside
            continue
        if not inside or not stripped or len(stripped) > MAX_LINE_CHARS:
            continue
        try:
            value = json.loads(stripped, parse_constant=_reject_constant)
        except Exception:
            # Hostile input can raise more than ValueError (deep nesting raises RecursionError).
            continue
        if isinstance(value, dict):
            rows.append(value)
            if len(rows) >= MAX_ROWS_PER_TEXT:
                break
    return rows


def _issue_texts(issue, author):
    """The issue body plus the bodies of comments written by the issue's own author."""
    texts = [issue.get("body")]
    comments = issue.get("comments")
    if isinstance(comments, list):
        for comment in comments[:MAX_COMMENTS_PER_ISSUE]:
            # A comment by anyone else could forge rows for this install, so it is skipped.
            if isinstance(comment, dict) and comment.get("author") == author:
                texts.append(comment.get("body"))
    return texts


def collect_rows(issues, schema):
    """Valid, de-duplicated, capped rows as (author, row) pairs.

    issues may be any iterable (fetch_issues yields one issue at a time). A row counts only if it matches
    the kit and install named in its issue title, and only from the issue author.
    """
    found = []
    for index, issue in enumerate(issues):
        if index >= MAX_ISSUES:
            break
        found.extend(_issue_rows(issue, schema))
    return dedupe_and_cap(found)


def _issue_rows(issue, schema):
    if not isinstance(issue, dict) or not kitshare._is_int(issue.get("number")):
        return []
    title = issue.get("title")
    author = issue.get("author")
    if not isinstance(title, str) or not isinstance(author, str) or not GITHUB_LOGIN.fullmatch(author):
        return []
    match = TITLE.fullmatch(title)
    if not match or match.group(1) not in schema["kits"]:
        return []
    kit, install = match.groups()
    rows = []
    for text in _issue_texts(issue, author):
        if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
            continue
        for raw in parse_fenced_rows(text):
            row = kitshare.validate(raw, schema)
            if row is not None and row["kit"] == kit and row["install"] == install:
                rows.append((author, row))
    return rows


def dedupe_and_cap(entries):
    """Drop repeated (author, row id) pairs, then keep the newest 200 rows per author per kit version.

    Newest means latest day, then latest in the input order; the input order is kept in the result.
    """
    seen = set()
    groups = {}
    for sequence, (author, row) in enumerate(entries):
        key = (author, row["row"])
        if key in seen:
            continue
        seen.add(key)
        groups.setdefault((author, row["kit"], row["kit_version"]), []).append((row["day"], sequence, author, row))
    kept = []
    for items in groups.values():
        items.sort(key=lambda item: (item[0], item[1]))
        kept.extend(items[-ROWS_PER_AUTHOR_VERSION:])
    kept.sort(key=lambda item: item[1])
    return [(author, row) for _, _, author, row in kept]


# ---------------------------------------------------------------- stored rows and owner lists

def load_stored_rows(rows_dir, schema):
    """Every stored (author, row) pair from rows_dir/<kit>.jsonl, validated again (the files are public)."""
    entries = []
    for kit in sorted(schema["kits"]):
        path = Path(rows_dir) / (kit + ".jsonl")
        try:
            handle = open(str(path), "r", encoding="utf-8")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    item = json.loads(line, parse_constant=_reject_constant)
                except Exception:
                    continue
                if not isinstance(item, dict):
                    continue
                author = item.get("author")
                row = kitshare.validate(item.get("row"), schema)
                if isinstance(author, str) and GITHUB_LOGIN.fullmatch(author) and row and row["kit"] == kit:
                    entries.append((author, row))
    return entries


def write_stored_rows(rows_dir, entries, schema):
    """One file per kit: one {"author", "row"} object per line, nothing else."""
    rows_dir = Path(rows_dir)
    rows_dir.mkdir(parents=True, exist_ok=True)
    by_kit = {kit: [] for kit in schema["kits"]}
    for author, row in entries:
        by_kit.setdefault(row["kit"], []).append(
            json.dumps({"author": author, "row": row}, sort_keys=True, separators=(",", ":")))
    for kit, lines in sorted(by_kit.items()):
        text = "".join(line + "\n" for line in lines)
        kitshare._write_atomic(rows_dir / (kit + ".jsonl"), text, private=False)


def load_excluded(path):
    """Lower-case logins from {"authors": [...]}; a missing or broken file excludes nobody."""
    data = kitshare._read_json_file(path, {})
    authors = data.get("authors") if isinstance(data, dict) else None
    if not isinstance(authors, list):
        return set()
    return {author.lower() for author in authors if isinstance(author, str)}


def released_versions(manifest):
    """Per kit, the newest 5 versions in the manifest's release history (signed releases only exist there)."""
    versions = {}
    if not isinstance(manifest, dict):
        return versions
    for kit, entry in manifest.items():
        if not isinstance(kit, str) or not kitshare.KIT_NAME.fullmatch(kit) or not isinstance(entry, dict):
            continue
        history = entry.get("history")
        if not isinstance(history, list):
            history = [entry.get("version")]
        numbers = sorted({v for v in history if kitshare._is_int(v)})
        if numbers:
            versions[kit] = numbers[-VERSIONS_PER_KIT:]
    return versions


def _not_excluded(entries, excluded):
    excluded = {name.lower() for name in excluded}
    return [(author, row) for author, row in entries if author.lower() not in excluded]


# ---------------------------------------------------------------- summary and tuning

def _field_specs(schema, kit):
    return schema["kits"].get(kit, {}).get("fields", {})


def summarize(entries, schema, versions=None, excluded=()):
    """Per kit and version: authors, installs, rows, medians of numbers, rates of flags and choices.

    One vote per author: each author's own median (or rate) first, then the median (or mean) of those.
    versions ({kit: [released versions]}) limits the versions shown; None shows the newest 5 found.
    Excluded authors are left out.
    """
    by_version = {}
    for author, row in _not_excluded(entries, excluded):
        by_version.setdefault(row["kit"], {}).setdefault(row["kit_version"], []).append((author, row))
    summary = {}
    for kit, found in sorted(by_version.items()):
        allowed = sorted(found) if versions is None else [v for v in versions.get(kit, []) if v in found]
        fields = _field_specs(schema, kit)
        for version in allowed[-VERSIONS_PER_KIT:]:
            items = found[version]
            per_author = {}
            for author, row in items:
                per_author.setdefault(author.lower(), []).append(row)
            summary.setdefault(kit, {})[str(version)] = {
                "authors": len(per_author),
                "installs": len({(author, row["install"]) for author, row in items}),
                "rows": len(items),
                "medians": _medians(list(per_author.values()), fields),
                "rates": _rates(list(per_author.values()), fields),
            }
    return summary


def _medians(rows_by_author, fields):
    medians = {}
    for name, spec in fields.items():
        if spec.get("type") not in ("int", "float"):
            continue
        votes = []
        for rows in rows_by_author:
            values = [row[name] for row in rows if name in row]
            if values:
                votes.append(statistics.median(values))
        if votes:
            medians[name] = round(statistics.median(votes), 4)
    return medians


def _rates(rows_by_author, fields):
    rates = {}
    for name, spec in fields.items():
        if spec.get("type") == "bool":
            choices = [(name, True)]
        elif spec.get("type") == "enum":
            choices = [(name + "=" + choice, choice) for choice in spec.get("values", [])]
        else:
            continue
        for label, wanted in choices:
            votes = []
            for rows in rows_by_author:
                present = [row[name] for row in rows if name in row]
                if present:
                    votes.append(sum(1 for value in present if value == wanted) / len(present))
            if votes:
                rates[label] = round(sum(votes) / len(votes), 4)
    return rates


def build_tuning(entries, schema, excluded=(), previous=None):
    """Median across authors (one value per author, then the median), at least 3 authors.

    An author is the GitHub account that filed the issue: install ids are free to invent, accounts are
    not, so one person with many installs still has one voice. The owner removes sock-puppet accounts
    through excluded. The value is clamped to the schema limits and, when the previous pool/tuning.json
    had a value, moves at most 10% of the [min, max] range from it per run.
    """
    entries = _not_excluded(entries, excluded)
    previous = previous if isinstance(previous, dict) else {}
    tuning = {}
    for kit, kit_spec in schema["kits"].items():
        fields = kit_spec.get("fields", {})
        before = previous.get(kit) if isinstance(previous.get(kit), dict) else {}
        for key, limits in kit_spec.get("tuning", {}).items():
            spec = fields.get(key, {})
            if spec.get("type") not in ("int", "float"):
                continue
            value = _pooled_value(entries, kit, key)
            if value is None:
                continue
            value = max(limits["min"], min(limits["max"], value))
            old = before.get(key)
            if kitshare._is_number(old):
                step = MAX_TUNING_STEP * (limits["max"] - limits["min"])
                value = max(old - step, min(old + step, value))
                value = max(limits["min"], min(limits["max"], value))
            value = int(round(value)) if spec["type"] == "int" else round(float(value), 4)
            tuning.setdefault(kit, {})[key] = value
    return tuning


def _pooled_value(entries, kit, key):
    per_author = {}
    for author, row in entries:
        if row["kit"] == kit and key in row:
            per_author.setdefault(author.lower(), []).append(row[key])
    if len(per_author) < MIN_SENDERS_FOR_TUNING:
        return None
    return statistics.median(statistics.median(values) for values in per_author.values())


# ---------------------------------------------------------------- signals for the maintainer

def find_signals(entries, schema, versions, excluded=()):
    """[{"kit", "version", "signal", "value", "rows"}] for the newest released version of each kit.

    value is the number that crossed its limit; medians have one vote per author (as in summarize)."""
    entries = _not_excluded(entries, excluded)
    signals = []
    for kit, find in (("handoff", _handoff_signals), ("orchestrate", _orchestrate_signals)):
        if not versions.get(kit):
            continue
        version = versions[kit][-1]
        pairs = [(author, row) for author, row in entries if row["kit"] == kit and row["kit_version"] == version]
        if not pairs:
            continue
        medians = summarize(pairs, schema)[kit][str(version)]["medians"]
        rows = [row for _, row in pairs]
        for signal, value in find(rows, medians, _field_specs(schema, kit)):
            signals.append({"kit": kit, "version": version, "signal": signal, "value": value, "rows": pairs})
    return signals


def _handoff_signals(rows, medians, fields):
    for field in sorted(name for name in fields if name.startswith("miss_")):
        total = sum(row.get(field, 0) for row in rows)
        if total > 0:
            yield field + " reported", total
    wrong = sum(1 for row in rows if row.get("coldstart_right", 0) < row.get("coldstart_asked", 0))
    if wrong >= COLDSTART_BAD_ROWS:
        yield "cold start below 100%", wrong
    if medians.get("first_fail_count", 0) > FIRST_FAIL_MEDIAN_MAX:
        yield "median first_fail_count above {}".format(FIRST_FAIL_MEDIAN_MAX), medians["first_fail_count"]


def _orchestrate_signals(rows, medians, fields):
    for field, limit in sorted(ORCHESTRATE_MEDIAN_MAX.items()):
        if medians.get(field, 0) > limit:
            yield "median {} above {}".format(field, limit), medians[field]
    escalated = sum(1 for row in rows if row.get("escalations", 0) > 0)
    if escalated >= ESCALATION_ROWS:
        yield "escalations in {} or more rows".format(ESCALATION_ROWS), escalated


def _signal_title(signal):
    return "[auto] {kit} {version}: {signal}".format(**signal)


def _signal_body(signal):
    """Numbers only: counts of rows, installs, authors and days, never a name or an issue text."""
    pairs = signal["rows"]
    days = sorted({row["day"] for _, row in pairs})
    return ("Generated automatically from the pooled usage numbers.\n\n```text\n"
            "kit: {} {}\nsignal: {}\nvalue: {}\nrows: {}\ninstalls: {}\nauthors: {}\ndays: {} ({} to {})\n```\n").format(
                signal["kit"], signal["version"], signal["signal"], signal["value"], len(pairs),
                len({(author, row["install"]) for author, row in pairs}),
                len({author.lower() for author, _ in pairs}), len(days), days[0], days[-1])


def report_signals(repo, signals, state):
    """Open or update one issue per signal; returns the new state ({title: {"value", "day"}}).

    An open issue gets a comment only when its value changed, at most once a day. An issue the maintainer
    closed is opened again only when the value got worse. A failure keeps the old state for that signal."""
    state = dict(state) if isinstance(state, dict) else {}
    if not signals:
        return state
    gh = kitshare._find_gh()
    issues = kitshare.open_issues(gh, repo, "[auto] ") if gh else None
    if issues is None:
        print("pool: the [auto] issues could not be read, none posted", file=sys.stderr)
        return state
    today = kitshare._now().date().isoformat()
    posts = 0
    for signal in signals:
        title = _signal_title(signal)
        number = issues.get(title)
        before = state.get(title)
        if isinstance(before, dict) and kitshare._is_number(before.get("value")):
            unchanged = signal["value"] == before["value"]
            better = signal["value"] < before["value"]
            if unchanged or before.get("day") == today or (number is None and better):
                continue
        if posts >= MAX_AUTO_ISSUES:
            break
        ok, _ = kitshare.post_issue(gh, repo, title, _signal_body(signal), number)
        if not ok:
            print("pool: an [auto] issue could not be posted", file=sys.stderr)
            break
        posts += 1
        state[title] = {"value": signal["value"], "day": today}
    print("pool: {} signals, {} [auto] issues posted".format(len(signals), posts))
    return state


# ---------------------------------------------------------------- fetching through gh

def _json_lines(handle):
    """The JSON objects in a text stream, one per line; other lines are ignored."""
    for line in handle:
        try:
            value = json.loads(line, parse_constant=_reject_constant)
        except Exception:
            continue
        if isinstance(value, dict):
            yield value


def _api_to_file(gh, path, jq, handle):
    """Run `gh api --paginate` with output streamed into handle (a binary temp file)."""
    code, _ = kitshare.run_capped([gh, "api", "--paginate", path, "--jq", jq], MAX_API_BYTES, API_TIMEOUT_S,
                                  out_file=handle)
    if code != 0:
        raise RuntimeError("gh api failed for " + path)
    handle.seek(0)


def fetch_issues(repo, stats):
    """Yield telemetry issues one at a time, each with its author's comments.

    The issue listing is streamed to a temp file and read back line by line, so all bodies are never held
    at once. An oversized issue or comment, or an issue whose comments cannot be read, is skipped and
    counted in stats["skipped"]; only a failed listing stops the run.
    """
    gh = kitshare._find_gh()
    if gh is None:
        raise RuntimeError("gh is not installed")
    with tempfile.TemporaryFile() as listing:
        _api_to_file(gh, "repos/{}/issues?state=all&per_page=100".format(repo), ISSUES_JQ, listing)
        reader = (line.decode("utf-8", errors="replace") for line in listing)
        for count, issue in enumerate(_json_lines(reader)):
            if count >= MAX_ISSUES:
                break
            if issue.get("skipped") is True:
                stats["skipped"] += 1
                continue
            number = issue.get("number")
            title = issue.get("title")
            query = comments_query(issue.get("author"))
            if not kitshare._is_int(number) or not isinstance(title, str) or not TITLE.fullmatch(title):
                continue
            if query is None:
                stats["skipped"] += 1
                continue
            issue["comments"] = _fetch_comments(gh, repo, number, query, stats)
            if issue["comments"] is None:
                stats["skipped"] += 1
                continue
            yield issue


def _fetch_comments(gh, repo, number, query, stats):
    """The issue author's comments (each a dict), or None if they cannot be read."""
    # The number is a checked int, so the path below carries no issue text.
    path = "repos/{}/issues/{}/comments?per_page=100".format(repo, number)
    comments = []
    try:
        with tempfile.TemporaryFile() as handle:
            _api_to_file(gh, path, query, handle)
            reader = (line.decode("utf-8", errors="replace") for line in handle)
            for comment in _json_lines(reader):
                if comment.get("skipped") is True:
                    stats["skipped"] += 1
                elif len(comments) < MAX_COMMENTS_PER_ISSUE:
                    comments.append(comment)
    except (OSError, RuntimeError):
        return None
    return comments


def write_outputs(out_dir, summary, tuning):
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, data in (("summary.json", summary), ("tuning.json", tuning)):
        text = json.dumps(data, indent=2, sort_keys=True) + "\n"
        kitshare._write_atomic(out_dir / name, text, private=False)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pool.py", description="Pool telemetry issues into summary and tuning.")
    parser.add_argument("--repo", default=kitshare.REPOSITORY, help="owner/name (default: %(default)s)")
    parser.add_argument("--out", default=str(DEFAULT_OUT),
                        help="pool folder: rows/, excluded.json, summary.json, tuning.json (default: pool/)")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST),
                        help="release manifest whose history lists the versions to summarize")
    parser.add_argument("--no-issues", action="store_true", help="do not open or update [auto] issues")
    args = parser.parse_args(argv)
    if not REPO_NAME.fullmatch(args.repo):
        print("pool: repository name not valid", file=sys.stderr)
        return 2
    out_dir = Path(args.out)
    schema = kitshare.load_schema()
    stats = {"skipped": 0}
    issues_seen = []

    def counted(issues):
        for issue in issues:
            issues_seen.append(issue["number"])
            yield issue

    try:
        new_entries = collect_rows(counted(fetch_issues(args.repo, stats)), schema)
    except (OSError, RuntimeError) as error:
        # Keep the previous pool files rather than writing an empty pool after a failed read.
        print("pool: " + str(error), file=sys.stderr)
        return 1
    stored = dedupe_and_cap(load_stored_rows(out_dir / "rows", schema) + new_entries)
    write_stored_rows(out_dir / "rows", stored, schema)
    excluded = load_excluded(out_dir / "excluded.json")
    versions = released_versions(kitshare._read_json_file(Path(args.manifest), {}))
    previous = kitshare._read_json_file(out_dir / "tuning.json", {})
    write_outputs(out_dir, summarize(stored, schema, versions, excluded),
                  build_tuning(stored, schema, excluded, previous))
    signals_path = out_dir / "signals.json"
    state = kitshare._read_json_file(signals_path, {})
    if not args.no_issues:
        state = report_signals(args.repo, find_signals(stored, schema, versions, excluded), state)
    # Always written, so the workflow's `git add` finds it.
    kitshare._write_atomic(signals_path, json.dumps(state, indent=2, sort_keys=True) + "\n", private=False)
    print("pool: {} new rows from {} issues, {} rows stored, {} skipped".format(
        len(new_entries), len(issues_seen), len(stored), stats["skipped"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

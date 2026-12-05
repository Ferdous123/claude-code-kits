#!/usr/bin/env python3
"""pool: owner-side pooling of kit usage rows (docs/SHARE-SPEC.md section 5).

Reads `[telemetry]` issues and their comments through `gh api` and writes pool/summary.json and
pool/tuning.json. Everything read from issues is UNTRUSTED: only fenced JSON lines are parsed, each row is
validated against common/schema.json, and no issue text is ever run, put on a command line or written out.
"""
import argparse
import json
import re
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitshare  # noqa: E402

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "pool"

ROWS_PER_INSTALL_VERSION = 200
MAX_ROWS_PER_TEXT = 50
MAX_TEXT_CHARS = 70000          # GitHub caps a body at 65536 characters
MAX_LINE_CHARS = 4096
MAX_ISSUES = 5000
MAX_COMMENTS_PER_ISSUE = 5000
MAX_API_BYTES = 64 * 1024 * 1024
API_TIMEOUT_S = 300
MIN_SENDERS_FOR_TUNING = 3

TITLE = re.compile(r"^\[telemetry\] ([a-z0-9_-]{1,32}) ([0-9a-f]{12})$")
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
ISSUES_JQ = ('.[] | select(.pull_request == null) | select(.title | startswith("[telemetry]"))'
             ' | {number, title, body, author: .user.login}')
COMMENTS_JQ = ".[] | {body, author: .user.login}"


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

    A row counts only if it matches the kit and install named in its issue title, and only from the
    issue author. Each (author, install, kit version) keeps its newest 200 rows.
    """
    seen = set()
    found = []
    sequence = 0
    for issue in issues[:MAX_ISSUES]:
        if not isinstance(issue, dict) or not kitshare._is_int(issue.get("number")):
            continue
        title = issue.get("title")
        author = issue.get("author")
        if not isinstance(title, str) or not isinstance(author, str) or not author or len(author) > 100:
            continue
        match = TITLE.match(title)
        if not match or match.group(1) not in schema["kits"]:
            continue
        kit, install = match.groups()
        for text in _issue_texts(issue, author):
            if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
                continue
            for raw in parse_fenced_rows(text):
                row = kitshare.validate(raw, schema)
                if row is None or row["kit"] != kit or row["install"] != install:
                    continue
                key = (author, row["row"])
                if key in seen:
                    continue
                seen.add(key)
                found.append((author, row, sequence))
                sequence += 1
    return _cap_per_install(found)


def _cap_per_install(found):
    groups = {}
    for author, row, sequence in found:
        groups.setdefault((author, row["install"], row["kit"], row["kit_version"]), []).append(
            (row["day"], sequence, author, row))
    kept = []
    for items in groups.values():
        items.sort(key=lambda item: (item[0], item[1]))
        kept.extend(items[-ROWS_PER_INSTALL_VERSION:])
    kept.sort(key=lambda item: item[1])
    return [(author, row) for _, _, author, row in kept]


# ---------------------------------------------------------------- summary and tuning

def _field_specs(schema, kit):
    return schema["kits"].get(kit, {}).get("fields", {})


def summarize(entries, schema):
    """Per kit and version: installs, rows, medians of numbers, rates of flags and choices."""
    by_version = {}
    for author, row in entries:
        by_version.setdefault(row["kit"], {}).setdefault(str(row["kit_version"]), []).append((author, row))
    summary = {}
    for kit, versions in by_version.items():
        fields = _field_specs(schema, kit)
        summary[kit] = {}
        for version, items in versions.items():
            rows = [row for _, row in items]
            summary[kit][version] = {
                "installs": len({(author, row["install"]) for author, row in items}),
                "rows": len(rows),
                "medians": _medians(rows, fields),
                "rates": _rates(rows, fields),
            }
    return summary


def _medians(rows, fields):
    medians = {}
    for name, spec in fields.items():
        if spec.get("type") not in ("int", "float"):
            continue
        values = [row[name] for row in rows if name in row]
        if values:
            medians[name] = round(statistics.median(values), 4)
    return medians


def _rates(rows, fields):
    rates = {}
    for name, spec in fields.items():
        present = [row[name] for row in rows if name in row]
        if not present:
            continue
        if spec.get("type") == "bool":
            rates[name] = round(sum(1 for value in present if value) / len(present), 4)
        elif spec.get("type") == "enum":
            for choice in spec.get("values", []):
                share = sum(1 for value in present if value == choice) / len(present)
                rates[name + "=" + choice] = round(share, 4)
    return rates


def build_tuning(entries, schema):
    """Median across senders (one value per sender, then the median), at least 3, clamped to schema limits.

    A sender is the GitHub account that filed the issue: install ids are free to invent, accounts are
    not, so one person with many installs still has one voice.
    """
    tuning = {}
    for kit, kit_spec in schema["kits"].items():
        fields = kit_spec.get("fields", {})
        for key, limits in kit_spec.get("tuning", {}).items():
            spec = fields.get(key, {})
            if spec.get("type") not in ("int", "float"):
                continue
            value = _pooled_value(entries, kit, key)
            if value is None:
                continue
            value = max(limits["min"], min(limits["max"], value))
            value = int(round(value)) if spec["type"] == "int" else round(float(value), 4)
            tuning.setdefault(kit, {})[key] = value
    return tuning


def _pooled_value(entries, kit, key):
    per_sender = {}
    for author, row in entries:
        if row["kit"] == kit and key in row:
            per_sender.setdefault(author, []).append(row[key])
    if len(per_sender) < MIN_SENDERS_FOR_TUNING:
        return None
    return statistics.median(statistics.median(values) for values in per_sender.values())


# ---------------------------------------------------------------- fetching through gh

def _api_lines(gh, path, jq):
    """Run `gh api --paginate` and return the JSON objects it prints, one per line."""
    code, output = kitshare.run_capped([gh, "api", "--paginate", path, "--jq", jq], MAX_API_BYTES, API_TIMEOUT_S)
    if code != 0:
        raise RuntimeError("gh api failed for " + path)
    objects = []
    for line in output.decode("utf-8", errors="replace").splitlines():
        try:
            value = json.loads(line, parse_constant=_reject_constant)
        except Exception:
            continue
        if isinstance(value, dict):
            objects.append(value)
    return objects


def fetch_issues(repo):
    gh = kitshare._find_gh()
    if gh is None:
        raise RuntimeError("gh is not installed")
    issues = []
    listed = _api_lines(gh, "repos/{}/issues?state=all&per_page=100".format(repo), ISSUES_JQ)
    for issue in listed[:MAX_ISSUES]:
        number = issue.get("number")
        title = issue.get("title")
        if not kitshare._is_int(number) or not isinstance(title, str) or not TITLE.match(title):
            continue
        # The number is a checked int, so the path below carries no issue text.
        path = "repos/{}/issues/{}/comments?per_page=100".format(repo, number)
        issue["comments"] = _api_lines(gh, path, COMMENTS_JQ)
        issues.append(issue)
    return issues


def write_outputs(out_dir, summary, tuning):
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, data in (("summary.json", summary), ("tuning.json", tuning)):
        text = json.dumps(data, indent=2, sort_keys=True) + "\n"
        kitshare._write_atomic(out_dir / name, text, private=False)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pool.py", description="Pool telemetry issues into summary and tuning.")
    parser.add_argument("--repo", default=kitshare.REPOSITORY, help="owner/name (default: %(default)s)")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="output folder (default: pool/)")
    args = parser.parse_args(argv)
    if not REPO_NAME.match(args.repo):
        print("pool: repository name not valid", file=sys.stderr)
        return 2
    schema = kitshare.load_schema()
    try:
        issues = fetch_issues(args.repo)
    except (OSError, RuntimeError) as error:
        # Keep the previous pool files rather than writing an empty pool after a failed read.
        print("pool: " + str(error), file=sys.stderr)
        return 1
    entries = collect_rows(issues, schema)
    write_outputs(Path(args.out), summarize(entries, schema), build_tuning(entries, schema))
    print("pool: {} rows from {} issues".format(len(entries), len(issues)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

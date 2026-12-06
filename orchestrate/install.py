#!/usr/bin/env python3
"""Install the orchestrate kit as a Claude Code skill.

Copies SKILL.md, OUTPUT_RULES.md, orc.py, kitshare.py and schema.json to ~/.claude/skills/orchestrate/
(or, with --project <dir>, to <dir>/.claude/skills/orchestrate/). With --hook it also merges two entries
into the matching settings.json, idempotently and keeping every other hook: a PreToolUse entry for the
Agent/Task tools (the spawn check) and a SessionStart entry that loads the output rules into every session.
--dry-run prints the plan and changes nothing. Standard library only, Python 3.8+.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

KIT_DIR = Path(__file__).resolve().parent
REPO = KIT_DIR.parent
SOURCES = {
    "SKILL.md": KIT_DIR / "skill" / "SKILL.md",
    "OUTPUT_RULES.md": KIT_DIR / "skill" / "OUTPUT_RULES.md",
    "orc.py": KIT_DIR / "skill" / "orc.py",
    "kitshare.py": REPO / "common" / "kitshare.py",
    "schema.json": REPO / "common" / "schema.json",
}
HOOK_MATCHER = "Agent|Task"
HOOK_MARK = "hook-spawn"
# Seconds Claude Code waits for the hook: longer than the owner's 10-minute dialog, so the hook is not
# killed while the dialog is open.
HOOK_TIMEOUT_S = 660
# The session-start hook prints the output rules on every start, resume, clear and compaction.
SESSION_EVENT = "SessionStart"
SESSION_MATCHER = "startup|resume|clear|compact"
SESSION_MARK = "hook-session"
SESSION_TIMEOUT_S = 10


def claude_dir(project):
    return (Path(project).resolve() if project else Path.home()) / ".claude"


def hook_command(dest, mark=HOOK_MARK):
    python = "python" if os.name == "nt" else "python3"
    return '{} "{}" {}'.format(python, (dest / "orc.py").as_posix(), mark)


def is_our_hook(hook, mark=HOOK_MARK):
    command = str(hook.get("command", ""))
    return "orc.py" in command and mark in command


def merge_hook(settings, command, event="PreToolUse", matcher=HOOK_MATCHER, mark=HOOK_MARK,
               timeout=HOOK_TIMEOUT_S):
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


def merge_session_hook(settings, dest):
    return merge_hook(settings, hook_command(dest, SESSION_MARK), event=SESSION_EVENT,
                      matcher=SESSION_MATCHER, mark=SESSION_MARK, timeout=SESSION_TIMEOUT_S)


def write_json_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, str(path))


def load_settings(path):
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise SystemExit("error: {} is not valid JSON; fix it first, nothing changed".format(path))
    if not isinstance(data, dict):
        raise SystemExit("error: {} is not a JSON object; nothing changed".format(path))
    problem = hooks_shape_problem(data)
    if problem:
        raise SystemExit("error: {}: {}; fix it first, nothing changed".format(path, problem))
    return data


def hooks_shape_problem(settings):
    """A short reason when the "hooks" part of settings has a shape this installer cannot merge into
    safely (it must be {event: [{"matcher": ..., "hooks": [{...}, ...]}, ...]}); None when it is fine."""
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return '"hooks" is not an object'
    for event in ("PreToolUse", SESSION_EVENT):
        entries = hooks.get(event, [])
        if not isinstance(entries, list):
            return '"hooks.{}" is not a list'.format(event)
        for entry in entries:
            inner = entry.get("hooks", []) if isinstance(entry, dict) else None
            if not isinstance(inner, list) or not all(isinstance(hook, dict) for hook in inner):
                return '"hooks.{}" has an entry of an unexpected shape'.format(event)
    return None


def record_version(dest):
    """Record the installed version in ~/.claude/kits/installed.json, so update-all keeps it current."""
    sys.path.insert(0, str(REPO / "common"))
    import kitshare
    version, ref = kitshare.released_version("orchestrate", REPO / "releases" / "manifest.json")
    try:
        kitshare.record_install("orchestrate", version, str(dest), ref)
    except (ValueError, OSError) as error:
        print("orchestrate: installed version not recorded ({})".format(error))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install the orchestrate kit.")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    parser.add_argument("--project", help="install into <dir>/.claude/ instead of the home folder")
    parser.add_argument("--hook", action="store_true", help="add the PreToolUse spawn hook to settings.json")
    args = parser.parse_args(argv)

    missing = [str(source) for source in SOURCES.values() if not source.is_file()]
    if missing:
        print("error: missing source files: {}".format(", ".join(missing)))
        return 1
    base = claude_dir(args.project)
    dest = base / "skills" / "orchestrate"
    prefix = "would " if args.dry_run else ""
    settings_path = base / "settings.json"
    if args.hook:
        try:
            settings = load_settings(settings_path)
        except SystemExit as stop:
            print(stop.code)
            return 1
    for name, source in SOURCES.items():
        print("{}copy {} -> {}".format(prefix, source.relative_to(REPO).as_posix(), dest / name))
        if not args.dry_run:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(dest / name))
    if args.hook:
        result = merge_hook(settings, hook_command(dest))
        print("{}hook {} in {}: PreToolUse {} -> {}".format(
            prefix, result, settings_path, HOOK_MATCHER, hook_command(dest)))
        session = merge_session_hook(settings, dest)
        print("{}hook {} in {}: {} {} -> {}".format(
            prefix, session, settings_path, SESSION_EVENT, SESSION_MATCHER, hook_command(dest, SESSION_MARK)))
        if not args.dry_run and (result, session) != ("already present", "already present"):
            write_json_atomic(settings_path, settings)
    else:
        print("hooks not installed (add --hook for the spawn check and the always-on output rules)")
    if not args.dry_run and not args.project:
        record_version(dest)
    if not args.dry_run:
        print("installed; run `python3 {} doctor` in a project".format((dest / "orc.py").as_posix()))
    return 0


if __name__ == "__main__":
    sys.exit(main())

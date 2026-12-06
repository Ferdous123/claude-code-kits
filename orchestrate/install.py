#!/usr/bin/env python3
"""Install the orchestrate kit as a Claude Code skill.

Copies SKILL.md, orc.py, kitshare.py and schema.json to ~/.claude/skills/orchestrate/ (or, with
--project <dir>, to <dir>/.claude/skills/orchestrate/). With --hook it also merges one PreToolUse entry
for the Agent/Task tools into the matching settings.json, idempotently and keeping every other hook.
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
    "orc.py": KIT_DIR / "skill" / "orc.py",
    "kitshare.py": REPO / "common" / "kitshare.py",
    "schema.json": REPO / "common" / "schema.json",
}
HOOK_MATCHER = "Agent|Task"
HOOK_MARK = "hook-spawn"
# Seconds Claude Code waits for the hook: longer than the owner's 10-minute dialog, so the hook is not
# killed while the dialog is open.
HOOK_TIMEOUT_S = 660


def claude_dir(project):
    return (Path(project).resolve() if project else Path.home()) / ".claude"


def hook_command(dest):
    python = "python" if os.name == "nt" else "python3"
    return '{} "{}" {}'.format(python, (dest / "orc.py").as_posix(), HOOK_MARK)


def is_our_hook(hook):
    command = str(hook.get("command", ""))
    return "orc.py" in command and HOOK_MARK in command


def merge_hook(settings, command):
    """Add or refresh our PreToolUse entry. Returns a word saying what happened."""
    hooks = settings.setdefault("hooks", {})
    entries = hooks.setdefault("PreToolUse", [])
    for entry in entries:
        for hook in entry.get("hooks", []):
            if is_our_hook(hook):
                if hook.get("command") == command and entry.get("matcher") == HOOK_MATCHER \
                        and hook.get("timeout") == HOOK_TIMEOUT_S:
                    return "already present"
                hook["command"] = command
                hook["type"] = "command"
                hook["timeout"] = HOOK_TIMEOUT_S
                entry["matcher"] = HOOK_MATCHER
                return "updated"
    entries.append({"matcher": HOOK_MATCHER, "hooks": [
        {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}]})
    return "added"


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
    return data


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
    for name, source in SOURCES.items():
        print("{}copy {} -> {}".format(prefix, source.relative_to(REPO).as_posix(), dest / name))
        if not args.dry_run:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(dest / name))
    if args.hook:
        settings_path = base / "settings.json"
        settings = load_settings(settings_path)
        result = merge_hook(settings, hook_command(dest))
        print("{}hook {} in {}: PreToolUse {} -> {}".format(
            prefix, result, settings_path, HOOK_MATCHER, hook_command(dest)))
        if not args.dry_run and result != "already present":
            write_json_atomic(settings_path, settings)
    else:
        print("hook not installed (add --hook to ask the owner about spawns that break the card rules)")
    if not args.dry_run:
        print("installed; run `python3 {} doctor` in a project".format((dest / "orc.py").as_posix()))
    return 0


if __name__ == "__main__":
    sys.exit(main())

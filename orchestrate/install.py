#!/usr/bin/env python3
"""Install the orchestrate kit as a Claude Code skill.

Copies SKILL.md, OUTPUT_RULES.md, orc.py, kitshare.py and schema.json to ~/.claude/skills/orchestrate/
(or, with --project <dir>, to <dir>/.claude/skills/orchestrate/). With --hook it also merges two entries
into the matching settings.json, idempotently and keeping every other hook: a PreToolUse entry for the
Agent/Task tools (the spawn check) and a SessionStart entry that loads the output rules into every session.
--dry-run prints the plan and changes nothing. Standard library only, Python 3.8+.
"""

import argparse
import shutil
import sys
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
sys.path.insert(0, str(KIT_DIR / "skill"))
import orc  # noqa: E402  (it holds the one implementation of the settings merge: `orc hook-install`)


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
    parser.add_argument("--hook", action="store_true", help="add the spawn and session hooks to settings.json")
    args = parser.parse_args(argv)

    missing = [str(source) for source in SOURCES.values() if not source.is_file()]
    if missing:
        print("error: missing source files: {}".format(", ".join(missing)))
        return 1
    base = orc.claude_dir(args.project)
    dest = base / "skills" / "orchestrate"
    prefix = "would " if args.dry_run else ""
    settings_path = base / "settings.json"
    if args.hook:
        try:
            orc.load_settings(settings_path)  # refuse a malformed file before anything is copied
        except orc.OrcError as error:
            print("error: {}".format(error))
            return 1
    for name, source in SOURCES.items():
        print("{}copy {} -> {}".format(prefix, source.relative_to(REPO).as_posix(), dest / name))
        if not args.dry_run:
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(source), str(dest / name))
    if args.hook:
        print("\n".join(orc.install_hooks(settings_path, dest, args.dry_run)))
    else:
        print("hooks not installed (add --hook for the spawn check and the always-on output rules)")
    if not args.dry_run and not args.project:
        record_version(dest)
    if not args.dry_run:
        print('installed; run `{} "{}" doctor` in a project'.format(orc.PYTHON, (dest / "orc.py").as_posix()))
    return 0


if __name__ == "__main__":
    sys.exit(main())

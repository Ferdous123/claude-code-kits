#!/usr/bin/env python3
"""Install the handoff kit.

Copies SKILL.md, FORMAT.md and hk.py (skill/handoff/) with kitshare.py and schema.json (common/) to
~/.claude/skills/handoff/, or to <dir>/.claude/skills/handoff/ with --project <dir>. Running it again
changes only what differs, and it prints what it changed and the kitshare setup command. With --hook it also
adds the kit's two hooks (read log and budget, anchor after compaction) to the matching settings.json, keeping
every other hook. Standard library only; works on Windows.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# (source in this repository, name in the install folder)
FILES = [
    (os.path.join("skill", "handoff", "SKILL.md"), "SKILL.md"),
    (os.path.join("skill", "handoff", "FORMAT.md"), "FORMAT.md"),
    (os.path.join("skill", "handoff", "hk.py"), "hk.py"),
    (os.path.join("common", "kitshare.py"), "kitshare.py"),
    (os.path.join("common", "schema.json"), "schema.json"),
]


def file_hash(path):
    """Return the sha256 of a file's bytes, or None if it does not exist."""
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def target_dir(project):
    """Return the install folder: the user's skills folder, or the project's when --project is given."""
    base = os.path.abspath(project) if project else os.path.expanduser("~")
    return os.path.join(base, ".claude", "skills", "handoff")


def install(target):
    """Copy every kit file whose content differs. Return the lines describing what changed."""
    if not os.path.isdir(target):
        os.makedirs(target)
    changes = []
    for source_rel, name in FILES:
        source = os.path.join(HERE, source_rel)
        destination = os.path.join(target, name)
        before = file_hash(destination)
        if before == file_hash(source):
            continue
        # Copy to a temporary name first, then replace, so a failed copy never leaves half a file.
        temporary = destination + ".tmp"
        shutil.copyfile(source, temporary)
        os.replace(temporary, destination)
        changes.append("%s %s" % ("updated" if before else "added", name))
    return changes


def record_version(target):
    """Record the installed version in ~/.claude/kits/installed.json, so update-all keeps it current."""
    sys.path.insert(0, os.path.join(HERE, "common"))
    import kitshare
    version, ref = kitshare.released_version("handoff", os.path.join(HERE, "releases", "manifest.json"))
    kitshare.record_install("handoff", version, target, ref)


def install_hooks(target, project):
    """Run the installed copy's `hk hook-install`, so the hooks point at the copy that updates itself."""
    command = [sys.executable or "python3", os.path.join(target, "hk.py"), "hook-install"]
    if project:
        command += ["--project", os.path.abspath(project)]
    return subprocess.call(command)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install the handoff kit.")
    parser.add_argument("--project", help="install into <dir>/.claude/skills/handoff instead of the user folder")
    parser.add_argument("--hook", action="store_true",
                        help="add the read hook and the anchor hook to settings.json")
    args = parser.parse_args(argv)
    missing = [rel for rel, _ in FILES if not os.path.isfile(os.path.join(HERE, rel))]
    if missing:
        sys.stderr.write("install.py: missing in this checkout: %s\n" % ", ".join(missing))
        return 2
    target = target_dir(args.project)
    changes = install(target)
    for line in changes:
        print(line)
    if not args.project:
        record_version(target)
    if args.hook and install_hooks(target, args.project) != 0:
        sys.stderr.write("install.py: the hooks were not added (see the line above)\n")
        return 1
    print("handoff kit in %s: %s" % (target, "%d file(s) changed" % len(changes) if changes else "up to date"))
    print("Once per machine, with the user (the kit does not run without it): python3 %s setup"
          % os.path.join(target, "kitshare.py"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

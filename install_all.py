#!/usr/bin/env python3
"""Install every kit in this repository with one command (see README, "Install everything").

  python3 install_all.py [--dry-run] [--skip usage-gate,research-workflow,...]

In order: the handoff installer (install.py), the orchestrate installer with --hook, usage-gate/install.py,
and research-workflow (git-tracked files of research-workflow/skill/ copied to
~/.claude/skills/research-workflow/, sub-folders kept). After each kit it records the kit's version and
release commit from releases/manifest.json in ~/.claude/kits/installed.json (0 and empty when the kit is
not released yet), so the daily signed update keeps it current. It stops at the first failure and shows
that installer's output. It uses no network. Standard library only.
"""
import argparse
import filecmp
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO / "common"))
import kitshare  # noqa: E402

KITS = ["handoff", "orchestrate", "usage-gate", "research-workflow"]
MANIFEST = REPO / "releases" / "manifest.json"
RW_SOURCE = "research-workflow/skill"
SETUP_COMMAND = "python3 ~/.claude/skills/handoff/kitshare.py setup"
# Files never copied when git cannot list the tracked ones (a download without git history).
JUNK_NAMES = {"__pycache__", ".DS_Store"}


def install_dir(kit):
    """Where each kit lives after install (the folder its updates go to)."""
    claude = Path.home() / ".claude"
    if kit == "usage-gate":
        return claude / "usage-gate"
    return claude / "skills" / kit


def installer_command(kit):
    """The installer command for a kit, or None for research-workflow (copied here)."""
    python = sys.executable or "python3"
    if kit == "handoff":
        return [python, str(REPO / "install.py")]
    if kit == "orchestrate":
        return [python, str(REPO / "orchestrate" / "install.py"), "--hook"]
    if kit == "usage-gate":
        return [python, str(REPO / "usage-gate" / "install.py")]
    return None


def run_command(command):
    """(exit code, combined output) of one installer."""
    try:
        done = subprocess.run(command, cwd=str(REPO), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as error:
        return 1, str(error) + "\n"
    return done.returncode, done.stdout.decode("utf-8", errors="replace")


def research_files():
    """Repo paths (relative to research-workflow/skill/) of the files to copy: the git-tracked ones."""
    try:
        done = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--", RW_SOURCE + "/"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        names = [n for n in done.stdout.decode("utf-8").split("\0") if n] if done.returncode == 0 else []
    except OSError:
        names = []
    if names:
        return sorted(name[len(RW_SOURCE) + 1:] for name in names)
    # No git (for example a downloaded zip): every file except caches.
    source = REPO / RW_SOURCE
    found = []
    for path in source.rglob("*"):
        parts = path.relative_to(source).parts
        if path.is_file() and not JUNK_NAMES & set(parts) and path.suffix != ".pyc":
            found.append(path.relative_to(source).as_posix())
    return sorted(found)


def copy_research_workflow(destination):
    """Copy the research-workflow skill files that differ. Returns (exit code, output)."""
    names = research_files()
    if not names:
        return 1, "research-workflow: no files found in {}\n".format(RW_SOURCE)
    changed = 0
    for name in names:
        source = REPO / RW_SOURCE / name
        target = destination / name
        if target.is_file() and filecmp.cmp(str(source), str(target), shallow=False):
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        shutil.copyfile(str(source), str(temporary))
        os.replace(str(temporary), str(target))
        changed += 1
    return 0, "research-workflow in {}: {} file(s) changed\n".format(destination, changed)


def record(kit):
    version, ref = kitshare.released_version(kit, MANIFEST)
    kitshare.record_install(kit, version, str(install_dir(kit)), ref)
    return version


def describe(kit):
    command = installer_command(kit)
    if command is None:
        return "copy {}/ ({} tracked files) -> {}/".format(RW_SOURCE, len(research_files()), install_dir(kit))
    shown = [Path(command[1]).relative_to(REPO).as_posix()] + command[2:]
    return "run python3 " + " ".join(shown)


def settings_lines(kits):
    lines = []
    if "orchestrate" in kits:
        lines.append("  orchestrate: SessionStart hook (output rules; starts the daily signed update of all kits)"
                     " and PreToolUse hook for Agent|Task (spawn check)")
    if "usage-gate" in kits:
        lines.append("  usage-gate hooks: PreToolUse and PostToolUse (matcher *)")
    return lines


def ending(kits):
    lines = ["", "Next, once per machine and with the user (it needs their own `gh auth login`):",
             "  " + SETUP_COMMAND]
    if "handoff" not in kits:
        lines[-1] = "  python3 ~/.claude/skills/orchestrate/kitshare.py setup"
    entries = settings_lines(kits)
    lines.append("Settings entries added to ~/.claude/settings.json:" if entries else
                 "No settings entries were added.")
    lines += entries
    if "orchestrate" in kits:
        lines.append("Kits now update themselves: signed releases only, at most once a day, at session start.")
    else:
        lines.append("Kits now update themselves when they run (signed, at most once a day); without the"
                     " orchestrate hook there is no update at session start.")
    return lines


def parse_skip(text):
    names = [name.strip() for name in (text or "").split(",") if name.strip()]
    unknown = [name for name in names if name not in KITS]
    if unknown:
        raise ValueError("unknown kit(s) to skip: {} (kits: {})".format(", ".join(unknown), ", ".join(KITS)))
    return set(names)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install every kit in this repository.")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    parser.add_argument("--skip", default="", help="comma-separated kits to leave out: " + ",".join(KITS))
    args = parser.parse_args(argv)
    try:
        skip = parse_skip(args.skip)
    except ValueError as error:
        print("install_all: " + str(error))
        return 2
    kits = [kit for kit in KITS if kit not in skip]
    if args.dry_run:
        print("plan (dry run, nothing changes):")
        for number, kit in enumerate(kits, 1):
            version, _ = kitshare.released_version(kit, MANIFEST)
            print("  {}. {}: would {}; record version {}".format(number, kit, describe(kit), version))
        for line in ending(kits):
            print(line)
        return 0
    for kit in kits:
        command = installer_command(kit)
        if command is None:
            code, output = copy_research_workflow(install_dir(kit))
        else:
            code, output = run_command(command)
        if code != 0:
            print("install_all: {} failed (exit {}); stopped. Its output:".format(kit, code))
            print(output.rstrip())
            return 1
        version = record(kit)
        print("{}: installed in {} (version {})".format(kit, kitshare._display_path(install_dir(kit)), version))
    for line in ending(kits):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

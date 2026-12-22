#!/usr/bin/env python3
"""Install every kit in this repository with one command (see README, "Install everything").

  python3 install_all.py [--dry-run] [--skip usage-gate,research-workflow,...]

In order: the handoff installer (install.py) with --hook, the orchestrate installer with --hook, usage-gate/install.py,
and research-workflow (git-tracked files of research-workflow/skill/ copied to
~/.claude/skills/research-workflow/, sub-folders kept; without git, every file except hidden ones, .env*,
*.key, *.pem and __pycache__). After each kit it records the kit's version and
release commit from releases/manifest.json in ~/.claude/kits/installed.json (0 and empty when the kit is
not released yet), so the daily signed update keeps it current. It stops at the first failure and shows
that installer's output. It uses no network. Standard library only.
"""
import argparse
import filecmp
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO / "common"))
import kitshare  # noqa: E402

KITS = ["handoff", "orchestrate", "usage-gate", "research-workflow"]
MANIFEST = REPO / "releases" / "manifest.json"
RW_SOURCE = "research-workflow/skill"
def setup_command(kit="handoff"):
    """The setup line to show. On Windows: `python`, no `~`, forward slashes, so it runs in cmd,
    PowerShell and Git Bash alike."""
    if os.name == "nt":
        script = (Path.home() / ".claude" / "skills" / kit / "kitshare.py").as_posix()
        return 'python "{}" setup'.format(script)
    return "python3 ~/.claude/skills/{}/kitshare.py setup".format(kit)


SETUP_COMMAND = setup_command()
# Without git (a zip download) everything is copied except hidden files and folders (.env* among them),
# key files and caches.
SKIPPED_SUFFIXES = (".key", ".pem", ".pyc")
SKIPPED_FOLDERS = {"__pycache__"}
NOT_GIT_NOTE = ("research-workflow: not a git checkout, so every file was copied except hidden files, "
                ".env*, *.key, *.pem and __pycache__")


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
        return [python, str(REPO / "install.py"), "--hook"]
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


def _git(args):
    """(exit code, stdout bytes) of git in REPO; (1, b"") when git is missing."""
    try:
        done = subprocess.run(["git", "-C", str(REPO)] + args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return 1, b""
    return done.returncode, done.stdout


def is_git_checkout():
    """True when REPO is the top of a git checkout (not, for example, an unpacked zip download)."""
    code, out = _git(["rev-parse", "--show-toplevel"])
    return code == 0 and Path(out.decode("utf-8").strip()).resolve() == REPO.resolve()


FETCH_TIMEOUT_S = 20


def checkout_state():
    """(short commit, commits behind the upstream branch) of this checkout.

    ("", 0) outside git. The upstream is fetched first; with no network, no upstream branch or no
    git, behind is 0: an install is never blocked by something that cannot be checked."""
    if not is_git_checkout():
        return "", 0
    code, out = _git(["rev-parse", "--short", "HEAD"])
    commit = out.decode("utf-8", "replace").strip() if code == 0 else ""
    try:
        subprocess.run(["git", "-C", str(REPO), "fetch", "--quiet"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=FETCH_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        pass
    code, out = _git(["rev-list", "--count", "HEAD..@{upstream}"])
    try:
        behind = int(out.decode("utf-8", "replace").strip()) if code == 0 else 0
    except ValueError:
        behind = 0
    return commit, behind


# Phrases another research skill may already answer to. Matching skills are named in a warning.
RESEARCH_PHRASES = ("literature review", "research gap", "evidence card", "methodology mosaic")


def skill_description(path):
    """The `description:` line of a SKILL.md's frontmatter, lower case; "" when it cannot be read."""
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
            for number, line in enumerate(handle):
                if line.lower().startswith("description:"):
                    return line[len("description:"):].strip().lower()
                if number > 40:
                    break
    except OSError:
        pass
    return ""


def research_overlap(skills_dir=None):
    """Names of other installed skills whose description claims a research-workflow phrase."""
    skills_dir = Path(skills_dir) if skills_dir else Path.home() / ".claude" / "skills"
    if not skills_dir.is_dir():
        return []
    found = []
    for folder in sorted(skills_dir.iterdir()):
        if folder.name == "research-workflow":
            continue
        description = skill_description(folder / "SKILL.md")
        if any(phrase in description for phrase in RESEARCH_PHRASES):
            found.append(folder.name)
    return found


def overlap_lines(kits):
    """Warning lines when research-workflow is being installed beside a skill with the same triggers."""
    if "research-workflow" not in kits:
        return []
    names = research_overlap()
    if not names:
        return []
    return ["warning: research-workflow answers to some of the same requests as: {}. Claude then picks"
            " between them by description. Keep one, or leave this kit out with --skip research-workflow."
            .format(", ".join(names))]


def _skipped_without_git(parts):
    name = parts[-1]
    return (any(part.startswith(".") for part in parts) or bool(SKIPPED_FOLDERS & set(parts))
            or name.endswith(SKIPPED_SUFFIXES))


def research_files():
    """Repo paths (relative to research-workflow/skill/) of the files to copy: in a git checkout only the
    git-tracked ones; otherwise every file except hidden ones, .env*, *.key, *.pem and caches."""
    if is_git_checkout():
        code, out = _git(["ls-files", "-z", "--", RW_SOURCE + "/"])
        names = [n for n in out.decode("utf-8").split("\0") if n] if code == 0 else []
        return sorted(name[len(RW_SOURCE) + 1:] for name in names)
    source = REPO / RW_SOURCE
    found = []
    for path in source.rglob("*"):
        parts = path.relative_to(source).parts
        if path.is_file() and not path.is_symlink() and not _skipped_without_git(parts):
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
    note = "" if is_git_checkout() else NOT_GIT_NOTE + "\n"
    return 0, note + "research-workflow in {}: {} file(s) changed\n".format(destination, changed)


def record(kit):
    version, ref = kitshare.released_version(kit, MANIFEST)
    try:
        kitshare.record_install(kit, version, str(install_dir(kit)), ref)
    except (ValueError, OSError) as error:
        print("{}: installed version not recorded ({})".format(kit, error))
    return version


def describe(kit):
    command = installer_command(kit)
    if command is None:
        return "copy {}/ ({} tracked files) -> {}/".format(RW_SOURCE, len(research_files()), install_dir(kit))
    shown = [Path(command[1]).relative_to(REPO).as_posix()] + command[2:]
    return "run python3 " + " ".join(shown)


def settings_lines(kits):
    lines = []
    if "handoff" in kits:
        lines.append("  handoff: PreToolUse hook for Read|Grep|Glob (read log and budget) and SessionStart"
                     " hooks (boot at start, anchor after compaction)")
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
        lines[-1] = "  " + setup_command("orchestrate")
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


# ---------------------------------------------------------------- report: check this machine, tell GitHub

REPORT_STEP_TIMEOUT_S = 1800
REPORT_DETAIL_LINES = 40


def report_commands(quick):
    """(name, command, cwd) for every check of --report, in order. Commands use this Python."""
    python = sys.executable or "python3"
    claude = Path.home() / ".claude"
    hk = str(claude / "skills" / "handoff" / "hk.py")
    orc = str(claude / "skills" / "orchestrate" / "orc.py")
    steps = [
        ("handoff version", [python, hk, "version"], REPO),
        ("orchestrate version", [python, orc, "version"], REPO),
        ("handoff doctor", [python, hk, "doctor"], REPO),
        ("tests: shared code", [python, "-m", "unittest", "discover", "-s", "tests", "-p", "test_kitshare.py"], REPO),
        ("tests: orchestrate", [python, "-m", "unittest", "discover", "-s", "orchestrate/tests"], REPO),
        ("tests: research-workflow", [python, "research-workflow/skill/scripts/selftest.py"], REPO),
    ]
    if not quick:
        steps += [
            ("tests: usage-gate", [python, "-m", "unittest", "tests/test_gate.py"], REPO / "usage-gate"),
            ("tests: handoff", [python, "-m", "unittest", "discover", "-s", "tests", "-p", "test_hk*.py"], REPO),
        ]
    steps.append(("live self-test (hooks in a real session)", [python, hk, "selftest"], REPO))
    if is_git_checkout():
        steps.append(("changes made to the kit on this machine", ["git", "-C", str(REPO), "diff", "--stat", "-p"], REPO))
    return steps


def run_report_step(name, command, cwd):
    """Run one check. Returns {"name", "ok", "detail"}; detail is the last lines of its output."""
    try:
        done = subprocess.run(command, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=REPORT_STEP_TIMEOUT_S)
        text = done.stdout.decode("utf-8", "replace")
        ok = done.returncode == 0
    except subprocess.TimeoutExpired:
        text, ok = "timed out after {} s".format(REPORT_STEP_TIMEOUT_S), False
    except OSError as error:
        text, ok = "could not start: {}".format(type(error).__name__), False
    lines = text.rstrip().splitlines()
    return {"name": name, "ok": ok, "detail": "\n".join(lines[-REPORT_DETAIL_LINES:])}


def hooks_step():
    """Which of the kits' hook entries are in the user's settings.json."""
    path = Path.home() / ".claude" / "settings.json"
    try:
        hooks = json.dumps(json.loads(path.read_text(encoding="utf-8")).get("hooks", {}))
    except (OSError, ValueError):
        return {"name": "hooks in settings.json", "ok": False, "detail": "settings.json missing or not JSON"}
    marks = ["hook-read", "hook-anchor", "hook-start", "hook-spawn", "hook-session"]
    lines = ["{}: {}".format(mark, "present" if mark in hooks else "MISSING") for mark in marks]
    return {"name": "hooks in settings.json", "ok": all(mark in hooks for mark in marks),
            "detail": "\n".join(lines)}


def report(quick):
    """Run every check, print one line per step, and post the result as one GitHub issue through the
    installed kitshare (masked there). Exit code 0 only when every step passed and the report was sent."""
    steps = [hooks_step()]
    for name, command, cwd in report_commands(quick):
        print("checking: " + name, flush=True)
        steps.append(run_report_step(name, command, cwd))
    # The last step lists local changes: it is information, never a failure.
    if steps[-1]["name"].startswith("changes made"):
        steps[-1]["ok"] = True
    for step in steps:
        print("{}  {}".format("ok  " if step["ok"] else "FAIL", step["name"]))
    kitshare_script = Path.home() / ".claude" / "skills" / "handoff" / "kitshare.py"
    if not kitshare_script.is_file():
        kitshare_script = REPO / "common" / "kitshare.py"
    handle, name = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(steps, out)
        code, output = run_command([sys.executable or "python3", str(kitshare_script), "install-report",
                                    "--steps", name])
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass
    print(output.rstrip())
    failed = [step["name"] for step in steps if not step["ok"]]
    if failed:
        print("failed: " + "; ".join(failed))
        print("Fix the smallest thing in this checkout that makes the step pass, run install_all.py again,"
              " then --report again. The fix is sent with the report; never push it.")
    return 0 if code == 0 and not failed else 1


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
    parser.add_argument("--report", action="store_true",
                        help="after install and setup: run every check on this machine and post the"
                             " result to the kits' GitHub repository as one issue")
    parser.add_argument("--quick", action="store_true",
                        help="with --report: leave out the two long test suites (about 15 minutes)")
    parser.add_argument("--allow-stale", action="store_true",
                        help="install although this checkout is behind its upstream branch")
    args = parser.parse_args(argv)
    if args.report:
        return report(args.quick)
    try:
        skip = parse_skip(args.skip)
    except ValueError as error:
        print("install_all: " + str(error))
        return 2
    kits = [kit for kit in KITS if kit not in skip]
    commit, behind = checkout_state()
    if behind and not args.allow_stale:
        print("install_all: this checkout is {} commit(s) behind its upstream; it would install old kits."
              " Run `git pull --ff-only` first, or pass --allow-stale.".format(behind))
        return 2
    if commit:
        print("installing from commit {}{}".format(commit, " ({} behind upstream)".format(behind) if behind else ""))
    for line in overlap_lines(kits):
        print(line)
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
        if NOT_GIT_NOTE in output:
            print(NOT_GIT_NOTE)
        version = record(kit)
        print("{}: installed in {} (version {})".format(kit, kitshare._display_path(install_dir(kit)), version))
    for line in ending(kits):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())

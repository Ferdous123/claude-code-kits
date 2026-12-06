#!/usr/bin/env python3
"""ship: the owner's one command after any change (docs/SHARE-SPEC.md section 6).

  python3 common/ship.py [--dry-run] [--key <private key>] [--notes "one line"]

1. Refuses while the working tree has uncommitted or untracked changes, or while any kit cannot be
   released (a deleted listed file, an unsafe name, a symlink): nothing is pushed then.
2. `git push` (releases are fetched from a commit that is on the remote).
3. `release.py --all`: every kit whose files changed since its release gets version + 1, signed with the
   key from --key, env KITS_RELEASE_KEY, or the default <kits home>/release_key (~/.claude/kits/release_key).
4. Commits releases/ if it changed ("Release: <kit> <n>, ...") and pushes again.
5. `release.py --check`, then prints what was released.
--dry-run prints the plan and changes nothing. Every installed kit updates itself from the signed manifest
(at most once a day, at session start); a plain push without a signed release updates no one.
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitshare  # noqa: E402
import release  # noqa: E402


class ShipError(Exception):
    pass


def default_key_path():
    return kitshare.kits_home() / "release_key"


def _git_ok(root, args, what):
    code, out = release._git(root, args)
    if code != 0:
        raise ShipError("{} failed{}".format(what, ": " + out if out else ""))
    return out


def _dirty(root):
    code, out = release._git(root, ["status", "--porcelain"])
    if code != 0:
        raise ShipError("git status failed: is {} a clone of the kits repo?".format(root))
    return out


def dry_run(root, key, notes):
    dirty = _dirty(root)
    print("plan (dry run, nothing changes):")
    print("  tree: " + ("has uncommitted changes, a real run refuses:\n" + dirty if dirty else "clean"))
    print("  signing key: {} ({})".format(kitshare._display_path(key), "found" if key.is_file() else "missing"))
    print("  1. git push")
    print("  2. release.py --all:")
    try:
        release.release_all(root, notes, None, dry_run=True)
    except release.ReleaseError as error:
        print("  a real run stops before pushing: " + str(error))
        return 1
    print("  3. commit releases/ if it changed (\"Release: <kit> <n>, ...\"), then git push")
    print("  4. release.py --check")
    return 0


def ship(root, key, notes):
    dirty = _dirty(root)
    if dirty:
        raise ShipError("uncommitted changes: commit them first, nothing was pushed\n" + dirty)
    if not key.is_file():
        raise ShipError("signing key not found: {} (give --key or env KITS_RELEASE_KEY)".format(
            kitshare._display_path(key)))
    problems = release.problems_all(root, notes)
    if problems:
        raise ShipError("a kit cannot be released, nothing was pushed:\n" + "\n".join(problems))
    _git_ok(root, ["push", "-q"], "git push")
    released = release.release_all(root, notes, str(key))
    if released:
        message = "Release: " + ", ".join("{} {}".format(kit, version) for kit, version in released)
        _git_ok(root, ["add", "--", str(release.MANIFEST), str(release.SIGNATURE)], "git add")
        _git_ok(root, ["commit", "-q", "-m", message], "git commit")
        _git_ok(root, ["push", "-q"], "git push")
    code = release.check(root)
    if released:
        print("released: " + ", ".join("{} {}".format(kit, version) for kit, version in released))
    else:
        print("nothing to release: every kit matches its release")
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ship.py", description="Push, release every changed kit, push again.")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    parser.add_argument("--key", default=None, help="private signing key (default: env KITS_RELEASE_KEY, "
                                                    "then <kits home>/release_key)")
    parser.add_argument("--notes", default="", help="one line for every kit released (default: update)")
    parser.add_argument("--root", default=str(release.DEFAULT_ROOT), help="repository root (default: this repo)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    key = Path(args.key or os.environ.get("KITS_RELEASE_KEY") or default_key_path()).expanduser()
    try:
        if args.dry_run:
            return dry_run(root, key, args.notes)
        return ship(root, key, args.notes)
    except (ShipError, release.ReleaseError, OSError) as error:
        print("ship: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

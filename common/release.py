#!/usr/bin/env python3
"""release: owner-side writer of releases/manifest.json (docs/SHARE-SPEC.md section 6).

  release.py <kit> --version N --notes "one line" --file common/kitshare.py=kitshare.py [--file ...]
             [--key <private key path>]   (or env KITS_RELEASE_KEY)
  release.py --check        (every manifest hash matches the file in the repo)

Each --file is a repo path, optionally `=name` for the file name in the install folder (default: the
repo file's own name). The manifest entry for the kit is replaced (its "history" of released versions is
kept); other kits are kept. The manifest is signed with `ssh-keygen -Y sign -n kits-release` into
releases/manifest.json.sig; clients install nothing without a valid signature.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kitshare  # noqa: E402

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = Path("releases") / "manifest.json"
SIGNATURE = Path("releases") / "manifest.json.sig"
MAX_HISTORY = 100
SIGN_TIMEOUT_S = 300


class ReleaseError(Exception):
    pass


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_manifest(root):
    manifest = kitshare._read_json_file(root / MANIFEST, {})
    if not isinstance(manifest, dict):
        raise ReleaseError("releases/manifest.json is not a JSON object")
    return manifest


def _repo_file(root, repo_path):
    """Resolve a repo path, refusing anything that leaves the repo or is not a plain file."""
    if not kitshare.SAFE_REPO_PATH.fullmatch(repo_path) or ".." in repo_path.split("/"):
        raise ReleaseError("unsafe repo path: " + repo_path)
    path = (root / repo_path).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        raise ReleaseError("not a file in the repo: " + repo_path)
    return path


def _parse_file_spec(spec):
    repo_path, _, target = spec.partition("=")
    target = target or repo_path.rsplit("/", 1)[-1]
    if not kitshare._safe_target_name(target):
        raise ReleaseError("unsafe install name: " + target)
    return repo_path, target


def build_entry(root, version, notes, file_specs):
    if "\n" in notes or "\r" in notes or kitshare._clean_notes(notes) != notes:
        raise ReleaseError("notes must be one printable line of at most {} characters".format(
            kitshare.MAX_NOTES_CHARS))
    files = {}
    for spec in file_specs:
        repo_path, target = _parse_file_spec(spec)
        files[repo_path] = {"sha256": _sha256_file(_repo_file(root, repo_path)), "to": target}
    entry = {"version": version, "notes": notes, "files": files}
    if kitshare.parse_manifest_entry(entry) is None:
        raise ReleaseError("entry rejected by the client's own checks (duplicate or protected names?)")
    return entry


def sign(data, key_path):
    """The `ssh-keygen -Y sign` signature (bytes) of data with the private key at key_path."""
    ssh_keygen = shutil.which("ssh-keygen")
    if ssh_keygen is None:
        raise ReleaseError("ssh-keygen not found; it is needed to sign the release")
    key = Path(key_path).expanduser()
    if not key.is_file():
        raise ReleaseError("signing key not found: " + str(key_path))
    try:
        done = subprocess.run([ssh_keygen, "-Y", "sign", "-n", kitshare.SIGNATURE_NAMESPACE, "-f", str(key)],
                              input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=SIGN_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as error:
        raise ReleaseError("signing failed: " + str(error))
    if done.returncode != 0 or not done.stdout:
        raise ReleaseError("signing failed: " + done.stderr.decode("utf-8", errors="replace").strip())
    return done.stdout


def release(root, kit, version, notes, file_specs, key_path):
    if not kitshare.KIT_NAME.fullmatch(kit):
        raise ReleaseError("kit name must be lower-case letters, digits, - or _")
    if not file_specs:
        raise ReleaseError("give at least one --file")
    if not key_path:
        raise ReleaseError("give the signing key with --key or env KITS_RELEASE_KEY")
    manifest = _load_manifest(root)
    old = manifest.get(kit) if isinstance(manifest.get(kit), dict) else {}
    current = old.get("version")
    if kitshare._is_int(current) and version <= current:
        raise ReleaseError("version must be greater than the released {}".format(current))
    history = old.get("history") if isinstance(old.get("history"), list) else []
    if not history and kitshare._is_int(current):
        history = [current]
    entry = build_entry(root, version, notes, file_specs)
    entry["history"] = ([v for v in history if kitshare._is_int(v)] + [version])[-MAX_HISTORY:]
    manifest[kit] = entry
    data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    # Sign first: if signing fails, nothing is written.
    signature = sign(data, key_path)
    (root / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    kitshare._write_atomic(root / MANIFEST, data, private=False)
    kitshare._write_atomic(root / SIGNATURE, signature, private=False)
    print("released {} version {} ({} files), signed".format(kit, version, len(file_specs)))


def check(root):
    """List every problem; exit code 1 if any manifest hash differs from the repo file."""
    problems = []
    for kit, entry in sorted(_load_manifest(root).items()):
        parsed = kitshare.parse_manifest_entry(entry)
        if parsed is None:
            problems.append("{}: entry not valid".format(kit))
            continue
        for repo_path, sha, _ in parsed[2]:
            try:
                actual = _sha256_file(_repo_file(root, repo_path))
            except ReleaseError as error:
                problems.append("{}: {}".format(kit, error))
                continue
            if actual != sha:
                problems.append("{}: {} changed since release".format(kit, repo_path))
    for problem in problems:
        print(problem)
    if not problems:
        print("manifest matches the repo")
    return 1 if problems else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="release.py", description="Write releases/manifest.json.")
    parser.add_argument("kit", nargs="?", help="kit name")
    parser.add_argument("--version", type=int, help="new version number (greater than the released one)")
    parser.add_argument("--notes", default="", help="one line shown to users when the update installs")
    parser.add_argument("--file", action="append", default=[], help="repo/path[=install-name]; repeatable")
    parser.add_argument("--root", default=str(DEFAULT_ROOT), help="repository root (default: this repo)")
    parser.add_argument("--check", action="store_true", help="verify manifest hashes against the repo")
    parser.add_argument("--key", default=None, help="private signing key (default: env KITS_RELEASE_KEY)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    try:
        if args.check:
            return check(root)
        if not args.kit or args.version is None:
            raise ReleaseError("give a kit and --version (or --check)")
        release(root, args.kit, args.version, args.notes, args.file, args.key or os.environ.get("KITS_RELEASE_KEY"))
    except (ReleaseError, OSError) as error:
        print("release: " + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

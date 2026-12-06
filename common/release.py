#!/usr/bin/env python3
"""release: owner-side writer of releases/manifest.json (docs/SHARE-SPEC.md section 6).

  release.py <kit> [--version N] --notes "one line" --file common/kitshare.py=kitshare.py [--file ...]
             [--add-dir research-workflow/skill=.] [--key <private key path>]   (or env KITS_RELEASE_KEY)
  release.py --all [--notes "one line"] [--dry-run]   (release every kit whose files changed since its release)
  release.py --check        (every manifest hash matches the file at that kit's own commit)

Each --file is a repo path, optionally `=path` for its place in the install folder (default: the repo
file's own name; sub-folders allowed, `scripts/agree.py`). Each --add-dir `<repo dir>=<sub-folder or .>`
adds every file tracked by git under that folder at HEAD, keeping its sub-folders; the folder is recorded
in the entry's "dirs" so later releases pick up new files. --version defaults to the released version + 1.
Without --file and --add-dir the kit's file list from the manifest is reused. --all does that for every
kit in the manifest whose files at HEAD differ from its release (notes default to "update"). The manifest entry for the kit is replaced (its "history" of released versions is
kept); other kits are kept. The entry records "ref", the HEAD commit, and clients download its files at
that commit, so a later change to a shared file never breaks another kit's hashes. Release refuses while
a listed file has uncommitted changes or HEAD is not on a remote branch (push first). The manifest is signed with `ssh-keygen -Y sign -n kits-release` into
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
GIT_TIMEOUT_S = 60
SYMLINK_MODE = "120000"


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
    current = root
    for segment in repo_path.split("/"):
        current = current / segment
        if current.is_symlink():
            raise ReleaseError("symlink, never released: " + repo_path)
    path = (root / repo_path).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        raise ReleaseError("not a file in the repo: " + repo_path)
    return path


def _git(root, args, text=True):
    """(exit code, stdout) of git in root; stdout is bytes when text is False."""
    git = shutil.which("git")
    if git is None:
        raise ReleaseError("git not found; releases are made from a clone of the kits repo")
    try:
        done = subprocess.run([git, "-C", str(root)] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as error:
        raise ReleaseError("git failed: " + str(error))
    out = done.stdout.decode("utf-8", errors="replace").strip() if text else done.stdout
    return done.returncode, out


def head_commit(root):
    """The 40-hex HEAD commit of the repo at root (root must be the top of a git repository)."""
    code, top = _git(root, ["rev-parse", "--show-toplevel"])
    if code != 0 or Path(top).resolve() != Path(root).resolve():
        raise ReleaseError("{} is not the top of a git repository: release from a clone".format(root))
    code, ref = _git(root, ["rev-parse", "HEAD"])
    if code != 0 or not kitshare.GIT_REF.fullmatch(ref):
        raise ReleaseError("no HEAD commit")
    return ref


def refuse_unreleasable(root, repo_paths):
    """Refuse while a listed file has uncommitted changes or HEAD is not on a remote branch."""
    # Untracked files are never released (only tracked files at HEAD are), so they do not block.
    code, status = _git(root, ["status", "--porcelain", "--untracked-files=no", "--"] + list(repo_paths))
    if code != 0 or status:
        raise ReleaseError("uncommitted changes in the listed files: commit and push first\n" + status)
    code, branches = _git(root, ["branch", "-r", "--contains", "HEAD"])
    if code != 0 or not branches:
        raise ReleaseError("HEAD is not on any remote branch: push first")


def refuse_symlink_at_ref(root, ref, repo_path):
    """Refuse a path git records as a symlink (mode 120000) at commit ref: its bytes are only the link text."""
    code, out = _git(root, ["ls-tree", "-z", ref, "--", repo_path])
    if code == 0 and out.split(" ", 1)[0] == SYMLINK_MODE:
        raise ReleaseError("symlink, never released: " + repo_path)


def file_at_ref(root, ref, repo_path):
    """The bytes of repo_path at commit ref (`git show <ref>:<path>`)."""
    if not kitshare.SAFE_REPO_PATH.fullmatch(repo_path) or ".." in repo_path.split("/"):
        raise ReleaseError("unsafe repo path: " + repo_path)
    code, data = _git(root, ["show", "{}:{}".format(ref, repo_path)], text=False)
    if code != 0:
        raise ReleaseError("{} not found at commit {}".format(repo_path, ref))
    return data


def _parse_file_spec(spec):
    repo_path, _, target = spec.partition("=")
    target = target or repo_path.rsplit("/", 1)[-1]
    if not kitshare._safe_target_path(target):
        raise ReleaseError("unsafe install name: " + target)
    return repo_path, target


def _parse_dir_spec(spec):
    """`<repo dir>=<install sub-folder or .>` -> (repo dir, sub-folder); the sub-folder defaults to "."."""
    repo_dir, _, sub = spec.partition("=")
    repo_dir = repo_dir.rstrip("/")
    sub = sub or "."
    if not kitshare.SAFE_REPO_PATH.fullmatch(repo_dir) or ".." in repo_dir.split("/") or "." in repo_dir.split("/"):
        raise ReleaseError("unsafe repo folder: " + repo_dir)
    if sub != "." and not kitshare._safe_target_path(sub):
        raise ReleaseError("unsafe install sub-folder: " + sub)
    return repo_dir, sub


def tracked_files(root, repo_dir, ref="HEAD"):
    """Every file git tracks under repo_dir at commit ref (sorted repo paths). A symlink is refused."""
    code, out = _git(root, ["ls-tree", "-r", "-z", ref, "--", repo_dir + "/"])
    files = []
    for line in (out.split("\0") if code == 0 else []):
        if not line:
            continue
        # "<mode> <type> <object>\t<path>"
        info, _, name = line.partition("\t")
        if info.split(" ", 1)[0] == SYMLINK_MODE:
            raise ReleaseError("symlink, never released: " + name)
        files.append(name)
    if not files:
        raise ReleaseError("no files tracked by git under " + repo_dir)
    return sorted(files)


def _dir_file_specs(root, dirs, ref="HEAD"):
    """--file specs for every tracked file under each recorded folder ({repo dir: sub-folder})."""
    specs = []
    for repo_dir, sub in sorted(dirs.items()):
        for repo_path in tracked_files(root, repo_dir, ref):
            inside = repo_path[len(repo_dir) + 1:]
            specs.append("{}={}".format(repo_path, inside if sub == "." else sub + "/" + inside))
    return specs


def _entry_lists(entry):
    """(file specs, dirs) kept in a manifest entry: the files not under a recorded folder, and the
    folders ({repo dir: sub-folder}) whose files are listed again at every release."""
    dirs = entry.get("dirs") if isinstance(entry.get("dirs"), dict) else {}
    dirs = dict(_parse_dir_spec("{}={}".format(repo_dir, sub)) for repo_dir, sub in dirs.items())
    specs = []
    for repo_path, info in sorted(entry.get("files", {}).items()):
        if not any(repo_path.startswith(repo_dir + "/") for repo_dir in dirs):
            specs.append("{}={}".format(repo_path, info.get("to", "")))
    return specs, dirs


def build_entry(root, version, notes, file_specs, ref=None):
    """The manifest entry for the given files. With `ref` (a commit) the hashes are of the files at that
    commit and the entry records it; without, of the files in the working tree."""
    if "\n" in notes or "\r" in notes or kitshare._clean_notes(notes) != notes:
        raise ReleaseError("notes must be one printable line of at most {} characters".format(
            kitshare.MAX_NOTES_CHARS))
    files = {}
    for spec in file_specs:
        repo_path, target = _parse_file_spec(spec)
        if ref is None:
            sha = _sha256_file(_repo_file(root, repo_path))
        else:
            _repo_file(root, repo_path)
            refuse_symlink_at_ref(root, ref, repo_path)
            sha = hashlib.sha256(file_at_ref(root, ref, repo_path)).hexdigest()
        files[repo_path] = {"sha256": sha, "to": target}
    entry = {"version": version, "notes": notes, "files": files}
    if ref is not None:
        entry["ref"] = ref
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


def _next_entry(root, old, version, notes, file_specs, dirs, ref):
    """The new manifest entry for a kit: files at commit ref, history extended, folders recorded."""
    current = old.get("version")
    if version is None:
        version = current + 1 if kitshare._is_int(current) else 1
    if kitshare._is_int(current) and version <= current:
        raise ReleaseError("version must be greater than the released {}".format(current))
    history = old.get("history") if isinstance(old.get("history"), list) else []
    if not history and kitshare._is_int(current):
        history = [current]
    specs = list(file_specs) + _dir_file_specs(root, dirs, ref)
    entry = build_entry(root, version, notes, specs, ref=ref)
    entry["history"] = ([v for v in history if kitshare._is_int(v)] + [version])[-MAX_HISTORY:]
    if dirs:
        entry["dirs"] = dict(sorted(dirs.items()))
    return entry


def _write_signed(root, manifest, key_path):
    data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    # Sign first: if signing fails, nothing is written.
    signature = sign(data, key_path)
    (root / MANIFEST).parent.mkdir(parents=True, exist_ok=True)
    kitshare._write_atomic(root / MANIFEST, data, private=False)
    kitshare._write_atomic(root / SIGNATURE, signature, private=False)


def release(root, kit, version, notes, file_specs, key_path, dir_specs=()):
    """Release one kit. version None means the released version + 1; no file_specs and no dir_specs
    means the kit's file list from the manifest."""
    if not kitshare.KIT_NAME.fullmatch(kit):
        raise ReleaseError("kit name must be lower-case letters, digits, - or _")
    if not key_path:
        raise ReleaseError("give the signing key with --key or env KITS_RELEASE_KEY")
    manifest = _load_manifest(root)
    old = manifest.get(kit) if isinstance(manifest.get(kit), dict) else {}
    if file_specs or dir_specs:
        dirs = dict(_parse_dir_spec(spec) for spec in dir_specs)
    else:
        file_specs, dirs = _entry_lists(old)
    if not file_specs and not dirs:
        raise ReleaseError("give at least one --file or --add-dir")
    ref = head_commit(root)
    paths = [_parse_file_spec(spec)[0] for spec in file_specs] + list(dirs)
    refuse_unreleasable(root, paths)
    entry = _next_entry(root, old, version, notes, file_specs, dirs, ref)
    manifest[kit] = entry
    _write_signed(root, manifest, key_path)
    print("released {} version {} ({} files), signed".format(kit, entry["version"], len(entry["files"])))


def _plan_all(root, notes):
    """(manifest, changed, unchanged, failed) for --all at HEAD. changed: [(kit, new entry, repo paths)];
    unchanged: [kit]; failed: ["<kit>: <problem>"], one per kit whose entry cannot be built."""
    manifest = _load_manifest(root)
    ref = head_commit(root)
    changed, unchanged, failed = [], [], []
    for kit, old in sorted(manifest.items()):
        try:
            if not kitshare.KIT_NAME.fullmatch(kit) or kitshare.parse_manifest_entry(old) is None:
                raise ReleaseError("manifest entry not valid")
            file_specs, dirs = _entry_lists(old)
            entry = _next_entry(root, old, None, notes, file_specs, dirs, ref)
        except ReleaseError as error:
            failed.append("{}: {}".format(kit, error))
            continue
        if entry["files"] == old["files"]:
            unchanged.append(kit)
            continue
        paths = [_parse_file_spec(spec)[0] for spec in file_specs] + list(dirs)
        changed.append((kit, entry, paths))
    return manifest, changed, unchanged, failed


def problems_all(root, notes=""):
    """The "<kit>: <problem>" lines --all would fail with, changing nothing (ship runs it before pushing)."""
    return _plan_all(root, notes or "update")[3]


def release_all(root, notes, key_path, dry_run=False):
    """Release every kit in the manifest whose files at HEAD differ from its release (same file list,
    folders listed again, version + 1). Prints one line per kit; signs once. Returns [(kit, version)]
    of the kits released (or that would be, with dry_run). A problem in one kit fails that kit only:
    the others are released, then ReleaseError lists one line per failed kit."""
    if not dry_run and not key_path:
        raise ReleaseError("give the signing key with --key or env KITS_RELEASE_KEY")
    manifest, changed, unchanged, failed = _plan_all(root, notes or "update")
    ready = []
    for kit, entry, paths in changed:
        if not dry_run:
            try:
                refuse_unreleasable(root, paths)
            except ReleaseError as error:
                failed.append("{}: {}".format(kit, error))
                continue
        ready.append((kit, entry))
    if ready and not dry_run:
        for kit, entry in ready:
            manifest[kit] = entry
        _write_signed(root, manifest, key_path)
    for kit in unchanged:
        print("{}: unchanged".format(kit))
    for kit, entry in ready:
        print("{}: {} {}".format(kit, "would release" if dry_run else "released", entry["version"]))
    if failed:
        raise ReleaseError("{} kit(s) not released:\n".format(len(failed)) + "\n".join(failed))
    return [(kit, entry["version"]) for kit, entry in ready]


def check(root):
    """List every problem; exit code 1 if any manifest hash differs from the file at that kit's own
    commit ("ref"), or in the working tree for an old entry without one."""
    problems = []
    for kit, entry in sorted(_load_manifest(root).items()):
        parsed = kitshare.parse_manifest_entry(entry)
        if parsed is None:
            problems.append("{}: entry not valid".format(kit))
            continue
        ref = kitshare.entry_ref(entry)
        for repo_path, sha, _ in parsed[2]:
            try:
                if ref is None:
                    actual = _sha256_file(_repo_file(root, repo_path))
                else:
                    actual = hashlib.sha256(file_at_ref(root, ref, repo_path)).hexdigest()
            except ReleaseError as error:
                problems.append("{}: {}".format(kit, error))
                continue
            if actual != sha and ref is None:
                problems.append("{}: {} changed since release".format(kit, repo_path))
            elif actual != sha:
                problems.append("{}: {} does not match its hash at commit {}".format(kit, repo_path, ref[:12]))
    for problem in problems:
        print(problem)
    if not problems:
        print("manifest matches the repo")
    return 1 if problems else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="release.py", description="Write releases/manifest.json.")
    parser.add_argument("kit", nargs="?", help="kit name")
    parser.add_argument("--version", type=int, help="new version number (default: the released one + 1)")
    parser.add_argument("--notes", default="", help="one line shown to users when the update installs")
    parser.add_argument("--file", action="append", default=[], help="repo/path[=install/path]; repeatable")
    parser.add_argument("--add-dir", action="append", default=[], dest="add_dir",
                        help="<repo dir>=<install sub-folder or .>: every tracked file under it; repeatable")
    parser.add_argument("--all", action="store_true", help="release every kit whose files changed")
    parser.add_argument("--dry-run", action="store_true", help="with --all: print the plan, write nothing")
    parser.add_argument("--root", default=str(DEFAULT_ROOT), help="repository root (default: this repo)")
    parser.add_argument("--check", action="store_true", help="verify manifest hashes against the repo")
    parser.add_argument("--key", default=None, help="private signing key (default: env KITS_RELEASE_KEY)")
    args = parser.parse_args(argv)
    root = Path(args.root)
    try:
        if args.check:
            return check(root)
        key = args.key or os.environ.get("KITS_RELEASE_KEY")
        if args.all:
            if args.kit or args.file or args.add_dir or args.version is not None:
                raise ReleaseError("--all takes no kit, --file, --add-dir or --version")
            release_all(root, args.notes, key, dry_run=args.dry_run)
            return 0
        if not args.kit:
            raise ReleaseError("give a kit (or --all, or --check)")
        release(root, args.kit, args.version, args.notes, args.file, key, args.add_dir)
    except (ReleaseError, OSError) as error:
        print("release: " + str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

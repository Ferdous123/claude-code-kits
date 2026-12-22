"""Tests for common/kitshare.py, common/pool.py and common/release.py (docs/SHARE-SPEC.md section 8).

Every test runs with its own KITS_HOME, a fake `gh` on PATH that records its arguments, and a fake
download base (KITS_RAW_BASE) that is a plain local folder. Nothing touches the network.
"""
import contextlib
import datetime
import hashlib
import http.server
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
COMMON = ROOT / "common"
sys.path.insert(0, str(COMMON))

import faults  # noqa: E402
import kitshare  # noqa: E402
import pool  # noqa: E402
import release  # noqa: E402
import ship  # noqa: E402

SOURCES = [COMMON / "kitshare.py", COMMON / "pool.py", COMMON / "release.py", COMMON / "ship.py",
           COMMON / "faults.py"]

# The fake gh. It logs argv and stdin, prints a fake secret on `auth status` (which the kit must never
# echo), fails issue commands on demand, and serves canned `gh api` output from a folder.
FAKE_GH = r'''
import json, os, sys
conf = json.load(open(os.environ["FAKE_GH_CONF"]))
args = sys.argv[1:]
stdin = sys.stdin.read() if "--body-file" in args else ""
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps({"argv": args, "stdin": stdin}) + "\n")
if args[:2] == ["auth", "status"]:
    print("Logged in to github.com. Token: gho_FAKESECRET123")
    sys.stderr.write("Token: gho_FAKESECRET123\n")
    sys.exit(conf.get("auth_exit", 0))
if args[:1] == ["issue"]:
    if conf.get("fail"):
        sys.stderr.write("network down\n")
        sys.exit(1)
    if args[1] == "list":
        for issue in conf.get("open", []):
            print(json.dumps(issue))
    if args[1] == "view":
        print(conf.get("state", "OPEN"))
    if args[1] == "create":
        print(conf.get("create_url", "https://github.com/owner/repo/issues/7"))
    sys.exit(0)
if args[:1] == ["api"]:
    path = [a for a in args[1:] if a.startswith("repos/")][0]
    if "/comments" in path:
        name = "comments-" + path.split("/issues/")[1].split("/")[0] + ".txt"
    else:
        name = "issues.txt"
    if name in conf.get("api_fail", []):
        sys.exit(1)
    target = os.path.join(conf["api_dir"], name)
    if os.path.exists(target):
        sys.stdout.write(open(target).read())
    sys.exit(0)
sys.exit(2)
'''


def install_fake_gh(folder):
    """Put a `gh` that runs FAKE_GH into folder.

    Windows cannot run a `#!` file, so there it is gh.cmd, which hands its arguments on unread (`%*`) to
    this Python; kitshare quotes every argument for a .cmd file, so they arrive unchanged."""
    if os.name == "nt":
        (folder / "gh_fake.py").write_text(FAKE_GH, encoding="utf-8")
        (folder / "gh.cmd").write_text('@"{}" "%~dp0gh_fake.py" %*\n'.format(sys.executable))
        return
    (folder / "gh").write_text("#!" + sys.executable + "\n" + FAKE_GH)
    (folder / "gh").chmod(0o755)


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


# Release signing keys made once for the whole run. Without ssh-keygen the signature tests are skipped.
SSH_KEYGEN = shutil.which("ssh-keygen")
KEYS = {}
needs_ssh_keygen = unittest.skipIf(SSH_KEYGEN is None, "ssh-keygen not installed: release signature tests skipped")


def setUpModule():
    if SSH_KEYGEN is None:
        return
    folder = Path(tempfile.mkdtemp())
    KEYS["dir"] = folder
    for name in ("release", "stranger"):
        subprocess.run([SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "test-" + name,
                        "-f", str(folder / name)], check=True, stdin=subprocess.DEVNULL)


def tearDownModule():
    if "dir" in KEYS:
        shutil.rmtree(str(KEYS["dir"]), True)


def key_path(name="release"):
    return KEYS["dir"] / name


def public_key(name="release"):
    if "dir" not in KEYS:
        return ""
    return (KEYS["dir"] / (name + ".pub")).read_text().strip()


def sign_bytes(data, name="release"):
    done = subprocess.run([SSH_KEYGEN, "-Y", "sign", "-n", "kits-release", "-f", str(key_path(name))],
                          input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
    return done.stdout


def git(cwd, *args):
    """Run git in cwd with a fixed test identity; returns stdout."""
    base = ["git", "-c", "user.name=tester", "-c", "user.email=tester@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull]
    done = subprocess.run(base + list(args), cwd=str(cwd), check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True)
    return done.stdout.strip()


def make_release_repo(repo, files, push=True):
    """A git repo holding `files` ({repo path: text}) in one commit, pushed to a bare remote."""
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo.parent, "init", "-q", "-b", "main", str(repo))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "files")
    remote = repo.parent / (repo.name + "-remote.git")
    git(repo.parent, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    if push:
        git(repo, "push", "-q", "origin", "main")
    return git(repo, "rev-parse", "HEAD")


def commit_change(repo, files, push=True):
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change")
    if push:
        git(repo, "push", "-q", "origin", "main")
    return git(repo, "rev-parse", "HEAD")


class _TestServer(http.server.BaseHTTPRequestHandler):
    """/redirect/<path> answers 302 to /plain/<path>; /plain/ serves a small JSON; /drip/ sends a byte at a time."""

    def do_GET(self):
        if self.path.startswith("/redirect/"):
            self.send_response(302)
            self.send_header("Location", "/plain/" + self.path[len("/redirect/"):])
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path.startswith("/plain/"):
            body = json.dumps({"example": {"duration_s": 45}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/drip/"):
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            for _ in range(100):
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.2)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):
        pass


class KitTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "kits"
        self.bin = self.tmp / "bin"
        self.raw = self.tmp / "raw"
        self.api = self.tmp / "api"
        for folder in (self.bin, self.raw, self.api):
            folder.mkdir()
        self.gh_log = self.tmp / "gh.log"
        self.gh_conf = self.tmp / "gh.json"
        self.set_gh()
        install_fake_gh(self.bin)
        env = {
            "KITS_HOME": str(self.home),
            "KITS_RAW_BASE": str(self.raw),
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_GH_LOG": str(self.gh_log),
            "FAKE_GH_CONF": str(self.gh_conf),
            "KITS_TEST": "1",
            "KITS_TEST_SIGNERS": public_key(),
            "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"),
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- helpers ---
    def set_gh(self, **conf):
        conf.setdefault("api_dir", str(self.api))
        self.gh_conf.write_text(json.dumps(conf))

    def gh_calls(self):
        if not self.gh_log.exists():
            return []
        return [json.loads(line) for line in self.gh_log.read_text().splitlines() if line.strip()]

    def quiet(self, func, *args, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = func(*args, **kwargs)
        return result, out.getvalue()

    def do_setup(self):
        result, _ = self.quiet(kitshare.setup)
        self.assertEqual(result, 0)
        self.assertTrue(kitshare.load_config()["consented"])

    def make_row(self, **fields):
        return kitshare.make_row("example", 3, fields, project_key="project")

    def outbox_rows(self):
        path = self.home / "outbox.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def sent_log(self):
        path = self.home / "sent.log"
        return path.read_text() if path.exists() else ""

    def serve(self):
        """Start a local HTTP server for this test; returns its base URL."""
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TestServer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d" % server.server_address[1]


class ValidationTests(KitTestCase):
    def setUp(self):
        super().setUp()
        self.do_setup()

    def test_valid_row_passes_whole(self):
        row = self.make_row(duration_s=12.5, steps=4, ok=True, mode="fast")
        clean = kitshare.validate(row)
        self.assertEqual(clean, row)

    def test_free_text_and_unknown_keys_are_dropped(self):
        row = self.make_row(steps=4, mode="my secret branch name")
        row["note"] = "free text from the user"
        row["path"] = "~/projects/client-x"
        clean = kitshare.validate(row)
        self.assertEqual(clean["steps"], 4)
        for key in ("mode", "note", "path"):
            self.assertNotIn(key, clean)

    def test_wrong_types_are_dropped(self):
        row = self.make_row(steps="5", ok=1, duration_s=True, lesson_count=10 ** 9)
        clean = kitshare.validate(row)
        for key in ("steps", "ok", "duration_s", "lesson_count"):
            self.assertNotIn(key, clean)

    def test_nan_and_infinity_are_dropped(self):
        row = self.make_row(duration_s=float("nan"))
        self.assertNotIn("duration_s", kitshare.validate(row))
        row = self.make_row(duration_s=float("inf"))
        self.assertNotIn("duration_s", kitshare.validate(row))

    def test_bad_common_field_drops_whole_row(self):
        for key, value in [("os", "my-laptop"), ("kit", "unknown"), ("install", "x" * 12),
                           ("day", "2026-12-06T10:00"), ("v", True), ("repo", "github.com/a/b")]:
            row = self.make_row(steps=1)
            row[key] = value
            self.assertIsNone(kitshare.validate(row), key)
        row = self.make_row(steps=1)
        del row["row"]
        self.assertIsNone(kitshare.validate(row))

    def test_non_dict_is_rejected(self):
        for value in (None, [], "text", 5):
            self.assertIsNone(kitshare.validate(value))

    def test_common_fields_hide_identity(self):
        row = self.make_row()
        install_id = kitshare.load_config()["install_id"]
        self.assertEqual(row["install"], install_id.replace("-", "")[:12])
        self.assertNotIn("project", json.dumps(row))
        self.assertRegex(row["day"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertIn(row["os"], ("mac", "linux", "windows"))


class SetupTests(KitTestCase):
    def test_setup_refuses_without_gh_login(self):
        self.set_gh(auth_exit=1)
        result, out = self.quiet(kitshare.setup)
        self.assertNotEqual(result, 0)
        self.assertIn("gh auth login", out)
        self.assertFalse(kitshare.load_config()["consented"])

    def test_setup_refuses_without_gh_installed(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            result, out = self.quiet(kitshare.setup)
        self.assertNotEqual(result, 0)
        self.assertIn("gh auth login", out)
        self.assertFalse(kitshare.load_config()["consented"])

    def test_setup_prints_consent_and_never_reads_credentials(self):
        result, out = self.quiet(kitshare.setup)
        self.assertEqual(result, 0)
        for words in ("kitshare.py update off", "GitHub issue", "install", "required", "uninstall the kit"):
            self.assertIn(words, out)
        self.assertNotIn("share off", out)
        self.assertNotIn("FAKESECRET", out)
        calls = self.gh_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"][:2], ["auth", "status"])
        self.assertFalse(any("token" in arg.lower() for arg in calls[0]["argv"]))
        config = kitshare.load_config()
        self.assertTrue(config["setup_done"] and config["consented"] and config["auto_update"])

    def test_sources_never_touch_credentials(self):
        for source in SOURCES:
            text = source.read_text()
            for banned in ("auth token", "--show-token", "hosts.yml", "GH_TOKEN", "getpass", "input("):
                self.assertNotIn(banned, text, f"{banned} in {source.name}")

    def test_rerun_setup_keeps_user_off_choice(self):
        self.do_setup()
        self.quiet(kitshare.main, ["update", "off"])
        self.do_setup()
        self.assertFalse(kitshare.load_config()["auto_update"])

    def test_sharing_has_no_off_switch(self):
        with self.assertRaises(SystemExit):
            self.quiet(kitshare.main, ["share", "off"])

    def test_ensure_setup_nags_at_most_once_per_day(self):
        day1 = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc)
        with mock.patch.object(kitshare, "_now", return_value=day1):
            first, out1 = self.quiet(kitshare.ensure_setup)
            second, out2 = self.quiet(kitshare.ensure_setup)
        self.assertFalse(first)
        self.assertEqual(len(out1.strip().splitlines()), 1)
        self.assertIn("setup", out1)
        self.assertEqual(out2, "")
        with mock.patch.object(kitshare, "_now", return_value=day1 + datetime.timedelta(days=1)):
            _, out3 = self.quiet(kitshare.ensure_setup)
        self.assertNotEqual(out3, "")
        self.do_setup()
        done, out4 = self.quiet(kitshare.ensure_setup)
        self.assertTrue(done)
        self.assertEqual(out4, "")


class QueueFlushTests(KitTestCase):
    def test_nothing_queued_before_setup(self):
        kitshare.queue(self.make_row(steps=1))
        self.assertEqual(self.outbox_rows(), [])
        self.do_setup()
        kitshare.queue(self.make_row(steps=1))
        self.assertEqual(len(self.outbox_rows()), 1)

    def test_queue_stores_only_validated_rows(self):
        self.do_setup()
        row = self.make_row(steps=2)
        row["note"] = "secret"
        kitshare.queue(row)
        kitshare.queue({"kit": "example", "text": "junk"})
        rows = self.outbox_rows()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("note", rows[0])

    def test_flush_with_gh_failing_keeps_outbox(self):
        self.do_setup()
        for _ in range(3):
            kitshare.queue(self.make_row(steps=1))
        self.set_gh(fail=True)
        self.quiet(kitshare.flush, background=False)
        self.assertEqual(len(self.outbox_rows()), 3)
        self.assertIn("fail", (self.home / "sent.log").read_text())
        self.assertNotIn("example", kitshare.load_config().get("issue", {}))

    def test_flush_without_gh_is_silent_noop(self):
        self.do_setup()
        kitshare.queue(self.make_row(steps=1))
        empty = self.tmp / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            _, out = self.quiet(kitshare.flush, background=False)
        self.assertEqual(out, "")
        self.assertEqual(len(self.outbox_rows()), 1)

    def test_first_flush_creates_issue_then_comments(self):
        self.do_setup()
        for _ in range(60):
            kitshare.queue(self.make_row(steps=1))
        _, out = self.quiet(kitshare.flush, background=False)
        self.assertEqual(out, "")
        create = self.gh_calls()[-1]
        self.assertEqual(create["argv"][:2], ["issue", "create"])
        install = kitshare.load_config()["install_id"].replace("-", "")[:12]
        self.assertIn("[telemetry] example " + install, create["argv"])
        self.assertIn(kitshare.REPOSITORY, create["argv"])
        sent = pool.parse_fenced_rows(create["stdin"])
        self.assertEqual(len(sent), 50)
        self.assertEqual(len(self.outbox_rows()), 10)
        self.assertEqual(kitshare.load_config()["issue"]["example"], 7)

        later = kitshare._now() + datetime.timedelta(hours=21)
        with mock.patch.object(kitshare, "_now", return_value=later):
            self.quiet(kitshare.flush, background=False)
        comment = self.gh_calls()[-1]
        self.assertEqual(comment["argv"][:3], ["issue", "comment", "7"])
        self.assertEqual(len(pool.parse_fenced_rows(comment["stdin"])), 10)
        self.assertEqual(self.outbox_rows(), [])

    def test_outbox_is_capped_oldest_dropped(self):
        self.do_setup()
        first = None
        for index in range(kitshare.OUTBOX_CAP + 20):
            row = self.make_row(steps=index % 100)
            first = first or row["row"]
            kitshare.queue(row)
        rows = self.outbox_rows()
        self.assertEqual(len(rows), kitshare.OUTBOX_CAP)
        self.assertNotIn(first, [r["row"] for r in rows])

    def test_background_flush_returns_at_once_and_sends(self):
        self.do_setup()
        kitshare.queue(self.make_row(steps=1))
        started = time.monotonic()
        _, out = self.quiet(kitshare.flush)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(out, "")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and self.outbox_rows():
            time.sleep(0.1)
        self.assertEqual(self.outbox_rows(), [])
        self.assertIn(" ok ", (self.home / "sent.log").read_text())


class PoolBase(KitTestCase):
    def setUp(self):
        super().setUp()
        self.schema = kitshare.load_schema()

    def row(self, install, day="2026-12-01", version=3, **fields):
        row = {"v": 1, "kit": "example", "kit_version": version, "install": install,
               "row": os.urandom(16).hex(), "day": day, "os": "linux", "repo": "0123abcd"}
        row.update(fields)
        return row

    def issue(self, number, install, rows, author="alice", comments=()):
        return {"number": number, "title": "[telemetry] example " + install, "author": author,
                "body": self.block(rows), "comments": list(comments)}

    def block(self, rows, extra_lines=()):
        lines = [json.dumps(r) for r in rows] + list(extra_lines)
        return "```json\n" + "\n".join(lines) + "\n```"

    def pool_args(self, out_dir, manifest=None):
        """Arguments for pool.main with a local manifest (example version 3 released)."""
        manifest_path = self.tmp / "manifest.json"
        manifest_path.write_text(json.dumps(manifest or {"example": {"version": 3, "history": [3], "files": {}}}))
        return ["--repo", "owner/repo", "--out", str(out_dir), "--manifest", str(manifest_path),
                "--no-issues"]

class PoolTests(PoolBase):
    def test_hostile_text_is_never_run_or_copied(self):
        marker = self.tmp / "pwned"
        install = "a" * 12
        hostile = self.row(install, mode="$(touch " + str(marker) + ")", steps=3)
        body = self.block([hostile], ["$(touch " + str(marker) + "); rm -rf ~", "`id`", "{not json"])
        issues = [{"number": 1, "title": "[telemetry] example " + install, "author": "x",
                   "body": body, "comments": []}]
        entries = pool.collect_rows(issues, self.schema)
        self.assertEqual(len(entries), 1)
        self.assertNotIn("mode", entries[0][1])
        summary = json.dumps(pool.summarize(entries, self.schema))
        self.assertNotIn("touch", summary)
        self.assertFalse(marker.exists())

    def test_huge_body_is_skipped(self):
        install = "b" * 12
        body = self.block([self.row(install, steps=1)]) + "x" * (2 * 1024 * 1024)
        issues = [{"number": 1, "title": "[telemetry] example " + install, "author": "x",
                   "body": body, "comments": []}]
        self.assertEqual(pool.collect_rows(issues, self.schema), [])

    def test_deeply_nested_and_long_lines_do_not_crash(self):
        install = "c" * 12
        body = "```json\n" + "[" * 5000 + "\n" + "1" * 5000 + "\n```"
        issues = [{"number": 1, "title": "[telemetry] example " + install, "author": "x",
                   "body": body, "comments": []}]
        self.assertEqual(pool.collect_rows(issues, self.schema), [])

    def test_wrong_types_and_bad_titles_are_dropped(self):
        install = "d" * 12
        bad = self.row(install, steps="7")
        bad["v"] = "1"
        good = self.row(install, steps="7", ok=True)
        issues = [self.issue(1, install, [bad, good]),
                  {"number": 2, "title": "[telemetry] example ../../etc", "author": "x",
                   "body": self.block([self.row(install)]), "comments": []},
                  {"number": "3; rm", "title": "[telemetry] example " + install, "author": "x",
                   "body": self.block([self.row(install)]), "comments": []}]
        entries = pool.collect_rows(issues, self.schema)
        self.assertEqual(len(entries), 1)
        self.assertNotIn("steps", entries[0][1])
        self.assertTrue(entries[0][1]["ok"])

    def test_rows_must_match_issue_install_and_author(self):
        install = "e" * 12
        other = "f" * 12
        forged = {"body": self.block([self.row(install, steps=9)]), "author": "mallory"}
        own = {"body": self.block([self.row(install, steps=2)]), "author": "alice"}
        issues = [self.issue(1, install, [self.row(other, steps=5)], comments=[forged, own])]
        entries = pool.collect_rows(issues, self.schema)
        self.assertEqual([e[1]["steps"] for e in entries], [2])

    def test_duplicate_rows_count_once(self):
        install = "1" * 12
        row = self.row(install, steps=4)
        issues = [self.issue(1, install, [row, row], comments=[{"body": self.block([row]), "author": "alice"}])]
        self.assertEqual(len(pool.collect_rows(issues, self.schema)), 1)

    def test_one_install_flooding_is_capped_newest_kept(self):
        install = "2" * 12
        comments = []
        for day in range(1, 21):
            rows = [self.row(install, day="2026-11-%02d" % day, steps=day) for _ in range(50)]
            comments.append({"body": self.block(rows), "author": "alice"})
        issues = [self.issue(1, install, [], comments=comments)]
        entries = pool.collect_rows(issues, self.schema)
        self.assertEqual(len(entries), pool.ROWS_PER_AUTHOR_VERSION)
        self.assertEqual(min(e[1]["steps"] for e in entries), 17)

    def test_too_many_rows_in_one_text_are_cut(self):
        install = "3" * 12
        rows = [self.row(install, steps=1) for _ in range(80)]
        issues = [self.issue(1, install, rows)]
        self.assertEqual(len(pool.collect_rows(issues, self.schema)), pool.MAX_ROWS_PER_TEXT)

    def test_summary_counts_and_medians(self):
        entries = []
        for index, install in enumerate(["4" * 12, "5" * 12]):
            for steps in (2, 4):
                entries.append(("user%d" % index, self.row(install, steps=steps, ok=steps == 2, mode="fast")))
        summary = pool.summarize(entries, self.schema, versions={"example": [3]})
        version = summary["example"]["3"]
        self.assertEqual(version["authors"], 2)
        self.assertEqual(version["installs"], 2)
        self.assertEqual(version["rows"], 4)
        self.assertEqual(version["medians"]["steps"], 3)
        self.assertEqual(version["rates"]["ok"], 0.5)
        self.assertEqual(version["rates"]["mode=fast"], 1.0)

    def test_full_run_through_fake_gh(self):
        install = "6" * 12
        issue_lines = [
            {"number": 11, "title": "[telemetry] example " + install, "author": "alice",
             "body": self.block([self.row(install, steps=3)])},
            {"number": 12, "title": "unrelated", "author": "bob", "body": "hi"},
        ]
        (self.api / "issues.txt").write_text("\n".join(json.dumps(i) for i in issue_lines) + "\n")
        comment = {"body": self.block([self.row(install, steps=5)]), "author": "alice"}
        (self.api / "comments-11.txt").write_text(json.dumps(comment) + "\n")
        out_dir = self.tmp / "pool"
        result, _ = self.quiet(pool.main, self.pool_args(out_dir))
        self.assertEqual(result, 0)
        summary = json.loads((out_dir / "summary.json").read_text())
        self.assertEqual(summary["example"]["3"]["rows"], 2)
        self.assertEqual(json.loads((out_dir / "tuning.json").read_text()), {})
        for call in self.gh_calls():
            self.assertEqual(call["argv"][0], "api")


class TuningTests(PoolBase):
    def entries(self, values_by_author):
        entries = []
        for author_index, (author, values) in enumerate(values_by_author):
            for value_index, value in enumerate(values):
                install = ("%x" % (author_index + 1)) * 12 if len(values) == 1 else \
                    hashlib.sha256(f"{author}{value_index}".encode()).hexdigest()[:12]
                entries.append((author, self.row(install, duration_s=float(value))))
        return entries

    def test_needs_three_installs(self):
        two = self.entries([("a", [20]), ("b", [30])])
        self.assertEqual(pool.build_tuning(two, self.schema), {})
        three = self.entries([("a", [20]), ("b", [30]), ("c", [40])])
        self.assertEqual(pool.build_tuning(three, self.schema), {"example": {"duration_s": 30.0}})

    def test_values_are_clamped(self):
        high = self.entries([("a", [5000]), ("b", [7000]), ("c", [9000])])
        self.assertEqual(pool.build_tuning(high, self.schema)["example"]["duration_s"], 600)
        low = self.entries([("a", [0]), ("b", [1]), ("c", [2])])
        self.assertEqual(pool.build_tuning(low, self.schema)["example"]["duration_s"], 5)

    def test_one_sender_with_many_installs_cannot_move_value(self):
        attacker = ("mallory", [600] * 10)
        entries = self.entries([("a", [20]), ("b", [30]), attacker])
        self.assertEqual(pool.build_tuning(entries, self.schema)["example"]["duration_s"], 30.0)
        only_attacker = self.entries([attacker])
        self.assertEqual(pool.build_tuning(only_attacker, self.schema), {})

    def test_tuned_reads_and_clamps_again(self):
        (self.home).mkdir(parents=True, exist_ok=True)
        (self.home / "tuning.json").write_text(json.dumps({"example": {"duration_s": 500, "steps": "x"}}))
        self.assertEqual(kitshare.tuned("example", "duration_s", 30, 10, 120), 120)
        self.assertEqual(kitshare.tuned("example", "steps", 4, 1, 10), 4)
        self.assertEqual(kitshare.tuned("example", "missing", 7, 1, 10), 7)
        (self.home / "tuning.json").write_text("{broken")
        self.assertEqual(kitshare.tuned("example", "duration_s", 30, 10, 120), 30)


@needs_ssh_keygen
class UpdateTests(KitTestCase):
    def setUp(self):
        super().setUp()
        self.do_setup()
        self.install_dir = self.tmp / "installed"
        self.install_dir.mkdir()
        (self.install_dir / "tool.py").write_text("old")
        (self.install_dir / "LEARNED.md").write_text("my lessons")
        self.now = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc)

    def publish(self, version, content, sha=None, to="tool.py", notes="better", signer="release"):
        (self.raw / "common").mkdir(exist_ok=True)
        (self.raw / "common" / "tool.py").write_text(content)
        (self.raw / "releases").mkdir(exist_ok=True)
        manifest = {"example": {"version": version, "notes": notes, "files": {
            "common/tool.py": {"sha256": sha or sha256_text(content), "to": to}}}}
        data = json.dumps(manifest).encode()
        (self.raw / "releases" / "manifest.json").write_bytes(data)
        signature = self.raw / "releases" / "manifest.json.sig"
        if signer:
            signature.write_bytes(sign_bytes(data, signer))
        elif signature.exists():
            signature.unlink()

    def check(self, version=3, hours=0):
        when = self.now + datetime.timedelta(hours=hours)
        with mock.patch.object(kitshare, "_now", return_value=when):
            return self.quiet(kitshare.check_update, "example", version, str(self.install_dir))

    def installed(self):
        return (self.install_dir / "tool.py").read_text()

    def leftovers(self):
        return sorted(p.name for p in self.install_dir.iterdir() if p.name not in ("tool.py", "LEARNED.md"))

    def test_update_installs_verified_files_and_backs_up(self):
        self.publish(4, "new")
        result, out = self.check()
        self.assertEqual(result, "updated")
        self.assertEqual(self.installed(), "new")
        self.assertEqual(out.strip(), "kit example updated 3 -> 4: better")
        self.assertEqual((self.home / "backup" / "example-3" / "tool.py").read_text(), "old")
        self.assertEqual((self.install_dir / "LEARNED.md").read_text(), "my lessons")
        self.assertEqual(self.leftovers(), [])

    def test_sha_mismatch_changes_nothing(self):
        self.publish(4, "evil", sha=sha256_text("new"))
        result, out = self.check()
        self.assertEqual(result, "failed")
        self.assertEqual(self.installed(), "old")
        self.assertEqual(self.leftovers(), [])
        self.assertFalse((self.home / "backup").exists())

    def test_unsafe_target_names_are_refused(self):
        targets = ("../escape.py", "LEARNED.md", "config.json", "/abs.py", "a/../b.py", "a\\b.py", "..")
        for index, target in enumerate(targets):
            self.publish(4, "new", to=target)
            result, _ = self.check(hours=index * 25)
            self.assertEqual(result, "failed", target)
            self.assertEqual(self.installed(), "old")
            self.assertEqual((self.install_dir / "LEARNED.md").read_text(), "my lessons")
        self.assertFalse((self.tmp / "escape.py").exists())

    def test_same_or_older_version_does_nothing(self):
        self.publish(3, "new")
        result, _ = self.check()
        self.assertEqual(result, "current")
        self.assertEqual(self.installed(), "old")

    def test_auto_update_off_or_no_setup_does_nothing(self):
        self.publish(4, "new")
        self.quiet(kitshare.main, ["update", "off"])
        result, _ = self.check()
        self.assertEqual(result, "off")
        self.assertEqual(self.installed(), "old")
        config = kitshare.load_config()
        config["consented"] = False
        kitshare.save_config(config)
        result, _ = self.check(hours=48)
        self.assertEqual(result, "not-setup")

    def test_rate_limited_to_once_per_day(self):
        self.publish(4, "new")
        self.assertEqual(self.check()[0], "updated")
        self.publish(5, "newer")
        self.assertEqual(self.check(version=4, hours=23)[0], "rate-limited")
        self.assertEqual(self.installed(), "new")
        self.assertEqual(self.check(version=4, hours=25)[0], "updated")
        self.assertEqual(self.installed(), "newer")

    def test_tuning_is_fetched_with_the_check(self):
        self.publish(3, "same")
        (self.raw / "pool").mkdir()
        (self.raw / "pool" / "tuning.json").write_text(json.dumps({"example": {"duration_s": 45}}))
        self.check()
        self.assertEqual(kitshare.tuned("example", "duration_s", 30, 10, 120), 45)

    def test_rollback_restores_newest_backup_and_holds_version(self):
        self.publish(4, "new")
        self.check()
        result, out = self.quiet(kitshare.main, ["rollback", "example"])
        self.assertEqual(result, 0)
        self.assertEqual(self.installed(), "old")
        self.assertIn("example", out)
        self.assertEqual(self.check(hours=25)[0], "held")
        self.assertEqual(self.installed(), "old")
        self.publish(5, "fixed")
        self.assertEqual(self.check(hours=50)[0], "updated")
        self.assertEqual(self.installed(), "fixed")

    def test_rollback_without_backup_fails_cleanly(self):
        result, out = self.quiet(kitshare.main, ["rollback", "example"])
        self.assertNotEqual(result, 0)
        self.assertIn("no backup", out)


@needs_ssh_keygen
class ReleaseTests(KitTestCase):
    def test_release_writes_manifest_the_client_accepts(self):
        repo = self.tmp / "repo"
        make_release_repo(repo, {"common/tool.py": "v4 code"})
        args = ["example", "--version", "4", "--notes", "faster start", "--file", "common/tool.py=tool.py",
                "--root", str(repo), "--key", str(key_path())]
        result, _ = self.quiet(release.main, args)
        self.assertEqual(result, 0)
        manifest = json.loads((repo / "releases" / "manifest.json").read_text())
        entry = manifest["example"]
        self.assertEqual(entry["version"], 4)
        self.assertEqual(entry["files"]["common/tool.py"]["sha256"], sha256_text("v4 code"))
        self.assertEqual(self.quiet(release.main, ["--check", "--root", str(repo)])[0], 0)
        with mock.patch.dict(os.environ, {"KITS_RAW_BASE": str(repo)}):
            self.do_setup()
            install_dir = self.tmp / "inst"
            install_dir.mkdir()
            result, _ = self.quiet(kitshare.check_update, "example", 3, str(install_dir))
        self.assertEqual(result, "updated")
        self.assertEqual((install_dir / "tool.py").read_text(), "v4 code")

    def test_release_refuses_bad_input(self):
        repo = self.tmp / "repo"
        make_release_repo(repo, {"common/tool.py": "code"})
        ok = ["example", "--version", "4", "--notes", "n", "--file", "common/tool.py", "--root", str(repo),
              "--key", str(key_path())]
        self.assertEqual(self.quiet(release.main, ok)[0], 0)
        bad_cases = [
            ["example", "--version", "4", "--notes", "n", "--file", "common/tool.py", "--root", str(repo)],
            ["example", "--version", "5", "--notes", "n", "--file", "../outside.py", "--root", str(repo)],
            ["example", "--version", "5", "--notes", "n", "--file", "common/tool.py=../x", "--root", str(repo)],
            ["example", "--version", "5", "--notes", "two\nlines", "--file", "common/tool.py", "--root", str(repo)],
            ["Bad Kit", "--version", "5", "--notes", "n", "--file", "common/tool.py", "--root", str(repo)],
        ]
        with mock.patch.dict(os.environ, {"KITS_RELEASE_KEY": str(key_path())}):
            for args in bad_cases:
                result, _ = self.quiet(release.main, args)
                self.assertNotEqual(result, 0, args)


    def release_args(self, repo, kit, version, *files):
        args = [kit, "--version", str(version), "--notes", "n", "--root", str(repo), "--key", str(key_path())]
        for spec in files:
            args += ["--file", spec]
        return args

    def test_release_records_the_head_commit_and_check_reads_each_kit_at_its_ref(self):
        repo = self.tmp / "repo"
        first = make_release_repo(repo, {"common/tool.py": "tool", "common/shared.json": "shared v1"})
        self.assertEqual(self.quiet(release.main, self.release_args(
            repo, "example", 4, "common/tool.py", "common/shared.json"))[0], 0)
        second = commit_change(repo, {"common/shared.json": "shared v2", "common/other.py": "other"})
        self.assertEqual(self.quiet(release.main, self.release_args(
            repo, "other", 1, "common/other.py", "common/shared.json"))[0], 0)
        manifest = json.loads((repo / "releases" / "manifest.json").read_text())
        self.assertRegex(first, r"^[0-9a-f]{40}$")
        self.assertEqual(manifest["example"]["ref"], first)
        self.assertEqual(manifest["other"]["ref"], second)
        self.assertEqual(manifest["example"]["files"]["common/shared.json"]["sha256"], sha256_text("shared v1"))
        # The shared file changed after example's release: example still checks out at its own ref.
        code, out = self.quiet(release.main, ["--check", "--root", str(repo)])
        self.assertEqual(code, 0, out)
        (repo / "common" / "shared.json").write_text("uncommitted edit")
        self.assertEqual(self.quiet(release.main, ["--check", "--root", str(repo)])[0], 0)
        # A manifest hash that does not match the file at the ref is still caught.
        manifest["example"]["files"]["common/tool.py"]["sha256"] = sha256_text("other text")
        (repo / "releases" / "manifest.json").write_text(json.dumps(manifest))
        code, out = self.quiet(release.main, ["--check", "--root", str(repo)])
        self.assertNotEqual(code, 0)
        self.assertIn("common/tool.py", out)

    def test_release_refuses_uncommitted_unpushed_or_non_git(self):
        repo = self.tmp / "repo"
        make_release_repo(repo, {"common/tool.py": "code"})
        (repo / "common" / "tool.py").write_text("edited")
        code, out = self.quiet(release.main, self.release_args(repo, "example", 4, "common/tool.py"))
        self.assertNotEqual(code, 0)
        self.assertIn("uncommitted", out)
        commit_change(repo, {"common/tool.py": "edited"}, push=False)
        code, out = self.quiet(release.main, self.release_args(repo, "example", 4, "common/tool.py"))
        self.assertNotEqual(code, 0)
        self.assertIn("push first", out)
        self.assertFalse((repo / "releases" / "manifest.json").exists())
        plain = self.tmp / "plain"
        (plain / "common").mkdir(parents=True)
        (plain / "common" / "tool.py").write_text("code")
        code, out = self.quiet(release.main, self.release_args(plain, "example", 4, "common/tool.py"))
        self.assertNotEqual(code, 0)
        self.assertFalse((plain / "releases" / "manifest.json").exists())

    def test_client_downloads_files_at_the_entry_ref_from_a_local_git_folder(self):
        repo = self.tmp / "repo"
        make_release_repo(repo, {"common/tool.py": "v4 code"})
        self.assertEqual(self.quiet(release.main, self.release_args(repo, "example", 4, "common/tool.py=tool.py"))[0], 0)
        # main moves on and the working tree changes: the client still gets the released bytes.
        commit_change(repo, {"common/tool.py": "later work"})
        (repo / "common" / "tool.py").write_text("uncommitted work")
        with mock.patch.dict(os.environ, {"KITS_RAW_BASE": str(repo)}):
            self.do_setup()
            install_dir = self.tmp / "inst"
            install_dir.mkdir()
            result, _ = self.quiet(kitshare.check_update, "example", 3, str(install_dir))
        self.assertEqual(result, "updated")
        self.assertEqual((install_dir / "tool.py").read_text(), "v4 code")


class RefTests(KitTestCase):
    SHA = "0123456789abcdef0123456789abcdef01234567"

    def entry(self, **extra):
        entry = {"version": 4, "notes": "n", "files": {"common/tool.py": {"sha256": sha256_text("new"),
                                                                         "to": "tool.py"}}}
        entry.update(extra)
        return entry

    def test_ref_is_strictly_validated(self):
        self.assertIsNotNone(kitshare.parse_manifest_entry(self.entry()))
        self.assertIsNone(kitshare.entry_ref(self.entry()))
        self.assertIsNotNone(kitshare.parse_manifest_entry(self.entry(ref=self.SHA)))
        self.assertEqual(kitshare.entry_ref(self.entry(ref=self.SHA)), self.SHA)
        for bad in ("main", self.SHA[:39], self.SHA.upper(), self.SHA + "0", "../" + self.SHA[3:], 7, None, "",
                    self.SHA[:39] + "\n"):
            self.assertIsNone(kitshare.parse_manifest_entry(self.entry(ref=bad)), repr(bad))

    def test_file_urls_use_the_ref_and_the_manifest_stays_on_main(self):
        with mock.patch.dict(os.environ, {"KITS_RAW_BASE": "https://raw.example.invalid/owner/repo/main"}):
            self.assertEqual(kitshare._file_url("common/x.py", self.SHA),
                             "https://raw.example.invalid/owner/repo/" + self.SHA + "/common/x.py")
            self.assertEqual(kitshare._file_url("releases/manifest.json"),
                             "https://raw.example.invalid/owner/repo/main/releases/manifest.json")
        os.environ.pop("KITS_RAW_BASE")
        self.assertEqual(kitshare._file_url("common/x.py", self.SHA),
                         "https://raw.githubusercontent.com/" + kitshare.REPOSITORY + "/" + self.SHA + "/common/x.py")

    @needs_ssh_keygen
    def test_invalid_ref_refuses_the_update_and_plain_folder_ignores_a_valid_ref(self):
        self.do_setup()
        install_dir = self.tmp / "inst"
        install_dir.mkdir()
        (install_dir / "tool.py").write_text("old")
        (self.raw / "common").mkdir()
        (self.raw / "common" / "tool.py").write_text("new")
        (self.raw / "releases").mkdir()
        now = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc)
        for index, (ref, expected) in enumerate((("main", "failed"), (self.SHA, "updated"))):
            data = json.dumps({"example": self.entry(ref=ref)}).encode()
            (self.raw / "releases" / "manifest.json").write_bytes(data)
            (self.raw / "releases" / "manifest.json.sig").write_bytes(sign_bytes(data))
            with mock.patch.object(kitshare, "_now", return_value=now + datetime.timedelta(hours=25 * index)):
                result, _ = self.quiet(kitshare.check_update, "example", 3, str(install_dir))
            self.assertEqual(result, expected, ref)
        self.assertEqual((install_dir / "tool.py").read_text(), "new")


class SafetyAndCliTests(KitTestCase):
    def test_no_shell_no_eval(self):
        for source in SOURCES:
            text = source.read_text()
            for banned in ("shell=True", "eval(", "exec(", "os.system", "pickle"):
                self.assertNotIn(banned, text, f"{banned} in {source.name}")

    def test_fchmod_only_behind_a_guard(self):
        for source in SOURCES:
            lines = source.read_text().splitlines()
            for index, line in enumerate(lines):
                if "os.fchmod(" in line:
                    self.assertIn('hasattr(os, "fchmod")', lines[index - 1], source.name)

    def test_created_names_are_windows_safe(self):
        self.do_setup()
        kitshare.queue(self.make_row(steps=1))
        self.quiet(kitshare.flush, background=False)
        self.quiet(kitshare.main, ["status"])
        forbidden = set('<>:"|?*')
        for path in self.home.rglob("*"):
            self.assertFalse(forbidden & set(path.name), path.name)

    def test_status_prints_state(self):
        self.do_setup()
        kitshare.queue(self.make_row(steps=1))
        result, out = self.quiet(kitshare.main, ["status"])
        self.assertEqual(result, 0)
        self.assertIn("outbox rows: 1", out)
        self.assertIn("sharing: on", out)

    def test_cli_help(self):
        for name in ("kitshare.py", "pool.py", "release.py", "faults.py"):
            done = subprocess.run([sys.executable, str(COMMON / name), "--help"], capture_output=True,
                                  text=True, timeout=30)
            self.assertEqual(done.returncode, 0, name)
            self.assertIn("usage", done.stdout.lower())



class WindowsRulesTests(KitTestCase):
    """What Windows needs, as far as it can be checked on every system."""

    def test_arguments_reach_gh_unchanged(self):
        args = ["issue", "list", "--jq", '.[] | select(.title | startswith("[a] ")) | {n: (1 > 0)}', "a&b?c=1", "", "x\\"]
        code, _ = kitshare.run_capped([kitshare._find_gh()] + args, 1000, 30)
        self.assertEqual(code, 0)
        self.assertEqual(self.gh_calls()[-1]["argv"], args)

    def test_batch_command_line(self):
        self.assertEqual(kitshare._batch_command_line(["C:\\g h\\gh.cmd", "a&b", 'x "y" | z', "end\\"]),
                         '"C:\\g h\\gh.cmd" "a&b" "x \\"y\\" | z" "end\\\\"')
        for bad in ("%PATH%", "two\nlines", 'odd " quote'):
            with self.assertRaises(OSError):
                kitshare._batch_command_line(["gh.cmd", bad])
        # Every jq filter the kits use can be passed to a gh.cmd.
        for query in (pool.ISSUES_JQ, pool.comments_query("alice"), faults.LIST_QUERY, faults.TEXT_QUERY):
            kitshare._batch_command_line(["gh.cmd", query])

    def test_a_program_in_the_current_folder_is_not_used(self):
        with mock.patch.object(kitshare.shutil, "which", return_value=os.path.join(".", "gh.CMD")):
            self.assertIsNone(kitshare._find_gh())

    def test_replace_waits_for_a_reader_on_windows_only(self):
        source, target = self.tmp / "a", self.tmp / "b"
        source.write_text("new")
        real = os.replace
        failures = [PermissionError("in use"), PermissionError("in use")]

        def busy(src, dst):
            if failures:
                raise failures.pop()
            return real(src, dst)
        with mock.patch.object(kitshare.os, "replace", side_effect=busy):
            if os.name != "nt":
                with self.assertRaises(PermissionError):
                    kitshare._replace_file(source, target)
                return
            kitshare._replace_file(source, target)
        self.assertEqual(target.read_text(), "new")

    def test_notes_never_break_a_print(self):
        with mock.patch.object(kitshare.sys, "stdout", mock.Mock(encoding="cp1252")):
            self.assertEqual(kitshare._clean_notes("faster \u2192 better"), "faster ? better")


class AttackFixTests(PoolBase):
    """One test per fix of card C1-fix (attack review). Each failed on the code before the fix."""

    def setup_update(self):
        self.do_setup()
        install_dir = self.tmp / "installed"
        install_dir.mkdir()
        (install_dir / "tool.py").write_text("old")
        return install_dir

    def check(self, install_dir, hours=0):
        when = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=hours)
        with mock.patch.object(kitshare, "_now", return_value=when):
            return self.quiet(kitshare.check_update, "example", 3, str(install_dir))

    # 1
    def test_fix01_redirects_are_refused(self):
        base = self.serve()
        install_dir = self.setup_update()
        with mock.patch.object(kitshare, "ALLOWED_SCHEMES", ("https", "file", "http")):
            with mock.patch.dict(os.environ, {"KITS_RAW_BASE": base + "/plain"}):
                data = kitshare._fetch("pool/tuning.json", 1000, time.monotonic() + 5)
                self.assertIn(b"duration_s", data)
            with mock.patch.dict(os.environ, {"KITS_RAW_BASE": base + "/redirect"}):
                with self.assertRaises(Exception):
                    kitshare._fetch("pool/tuning.json", 1000, time.monotonic() + 5)
                result, out = self.check(install_dir)
        self.assertEqual(result, "failed")
        self.assertEqual(out, "")
        self.assertFalse((self.home / "tuning.json").exists())
        self.assertEqual((install_dir / "tool.py").read_text(), "old")

    # 2
    def test_fix02_slow_server_hits_the_check_budget(self):
        base = self.serve()
        install_dir = self.setup_update()
        with mock.patch.object(kitshare, "ALLOWED_SCHEMES", ("https", "file", "http")), \
                mock.patch.object(kitshare, "CHECK_BUDGET_S", 1.0), \
                mock.patch.dict(os.environ, {"KITS_RAW_BASE": base + "/drip"}):
            started = time.monotonic()
            result, out = self.check(install_dir)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.0)
        self.assertEqual(result, "failed")
        self.assertEqual(out, "")
        self.assertEqual((install_dir / "tool.py").read_text(), "old")
        self.assertEqual(kitshare.CHECK_BUDGET_S, 8)

    # 3
    def test_fix03_failing_or_oversized_issue_is_skipped_and_counted(self):
        good, failing = "6" * 12, "7" * 12
        issue_lines = [
            {"number": 11, "title": "[telemetry] example " + good, "author": "alice",
             "body": self.block([self.row(good, steps=3)])},
            {"number": 12, "title": "[telemetry] example " + failing, "author": "bob",
             "body": self.block([self.row(failing, steps=4)])},
            {"number": 13, "title": "[telemetry] example " + "8" * 12, "author": "carol", "skipped": True},
        ]
        (self.api / "issues.txt").write_text("\n".join(json.dumps(i) for i in issue_lines) + "\n")
        comments = [{"body": self.block([self.row(good, steps=5)]), "author": "alice"}, {"skipped": True}]
        (self.api / "comments-11.txt").write_text("\n".join(json.dumps(c) for c in comments) + "\n")
        self.set_gh(api_fail=["comments-12.txt"])
        out_dir = self.tmp / "pool"
        result, out = self.quiet(pool.main, self.pool_args(out_dir))
        self.assertEqual(result, 0)
        summary = json.loads((out_dir / "summary.json").read_text())
        self.assertEqual(summary["example"]["3"]["rows"], 2)
        self.assertIn("3 skipped", out)
        listing = [c["argv"] for c in self.gh_calls() if not any("/comments" in a for a in c["argv"])][0]
        self.assertIn("length", listing[listing.index("--jq") + 1])
        comment_call = [c["argv"] for c in self.gh_calls() if any("issues/11/comments" in a for a in c["argv"])][0]
        query = comment_call[comment_call.index("--jq") + 1]
        self.assertIn('select(.user.login == "alice")', query)
        self.assertIn("length", query)
        # An author name that is not a plain GitHub login never reaches a query.
        self.assertIsNone(pool.comments_query('x") | halt_error'))

    # 4 (owner rules update): keep everyone's rows; the owner excludes authors later
    def test_fix04_tuning_uses_non_excluded_authors_and_moves_slowly(self):
        def entries(pairs):
            found = []
            for index, (author, value) in enumerate(pairs):
                found.append((author, self.row("%012x" % (index + 1), duration_s=float(value))))
            return found
        honest = [("a", 20), ("b", 30), ("c", 40)]
        puppets = [("m1", 600), ("m2", 600), ("m3", 600), ("m4", 600)]
        both = entries(honest + puppets)
        self.assertEqual(pool.build_tuning(both, self.schema)["example"]["duration_s"], 600)
        excluded = pool.load_excluded(self.write_excluded(["M1", "m2", "m3", "m4"]))
        self.assertEqual(pool.build_tuning(both, self.schema, excluded)["example"]["duration_s"], 30.0)
        self.assertEqual(pool.build_tuning(both, self.schema, {"m1", "m2", "m3", "a", "b"}), {})
        moved = pool.build_tuning(entries([("a", 600), ("b", 600), ("c", 600)]), self.schema,
                                  previous={"example": {"duration_s": 30, "steps": 10}})
        self.assertEqual(moved["example"]["duration_s"], 89.5)   # 10% of the 5..600 range
        self.assertEqual(pool.load_excluded(self.tmp / "missing.json"), set())
        self.assertEqual(json.loads((ROOT / "pool" / "excluded.json").read_text()), {"authors": []})
        self.assertFalse((COMMON / "trusted.json").exists())

    def write_excluded(self, authors, folder=None):
        path = (folder or self.tmp) / "excluded.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"authors": authors}))
        return path

    def test_fix04_rows_are_kept_across_runs_and_excluded_only_from_outputs(self):
        out_dir = self.tmp / "pool"
        for number, author in ((11, "alice"), (12, "bob"), (13, "carol")):
            install = "%x" % number * 12
            line = {"number": number, "title": "[telemetry] example " + install[:12], "author": author,
                    "body": self.block([self.row(install[:12], steps=number, duration_s=float(number * 10))])}
            (self.api / "issues.txt").write_text(json.dumps(line) + "\n")
            self.assertEqual(self.quiet(pool.main, self.pool_args(out_dir))[0], 0)
        stored = [json.loads(l) for l in (out_dir / "rows" / "example.jsonl").read_text().splitlines()]
        self.assertEqual(sorted(item["author"] for item in stored), ["alice", "bob", "carol"])
        self.assertEqual(sorted(stored[0]), ["author", "row"])
        tuning = json.loads((out_dir / "tuning.json").read_text())
        self.assertEqual(tuning["example"]["duration_s"], 120.0)
        self.write_excluded(["Carol"], out_dir)
        self.assertEqual(self.quiet(pool.main, self.pool_args(out_dir))[0], 0)
        summary = json.loads((out_dir / "summary.json").read_text())["example"]["3"]
        self.assertEqual(summary["authors"], 2)
        self.assertEqual(json.loads((out_dir / "tuning.json").read_text()), {})
        self.assertEqual(len((out_dir / "rows" / "example.jsonl").read_text().splitlines()), 3)
        # A forged stored line (bad author or bad row) is dropped when read back.
        with open(str(out_dir / "rows" / "example.jsonl"), "a") as handle:
            handle.write(json.dumps({"author": "x\ny", "row": self.row("9" * 12)}) + "\n")
            handle.write(json.dumps({"author": "dave", "row": {"kit": "example"}}) + "\n")
        self.assertEqual(len(pool.load_stored_rows(out_dir / "rows", self.schema)), 3)

    def test_fix04_summary_one_vote_per_author_released_versions_only(self):
        entries = [("alice", self.row("1" * 12, steps=2)), ("bob", self.row("2" * 12, steps=10)),
                   ("bob", self.row("2" * 12, version=99, steps=10))]
        summary = pool.summarize(entries, self.schema, versions={"example": [3]})
        self.assertEqual(list(summary["example"]), ["3"])
        self.assertEqual(summary["example"]["3"]["medians"]["steps"], 6)
        self.assertEqual(pool.summarize(entries, self.schema, {"example": [3]}, {"bob"})["example"]["3"]["authors"], 1)
        manifest = {"example": {"version": 9, "history": [1, 2, 3, 4, 5, 6, 7, 8, 9], "files": {}},
                    "bad": "x"}
        self.assertEqual(pool.released_versions(manifest), {"example": [5, 6, 7, 8, 9]})
        many = [("a", self.row("1" * 12, version=v, steps=1)) for v in range(1, 9)]
        self.assertEqual(sorted(pool.summarize(many, self.schema)["example"], key=int), ["4", "5", "6", "7", "8"])
        rows = [("alice", self.row("1" * 12, day="2026-11-%02d" % (d % 28 + 1))) for d in range(250)]
        self.assertEqual(len(pool.dedupe_and_cap(rows + rows[:10])), pool.ROWS_PER_AUTHOR_VERSION)

    # 5 (owner rules update): sharing is required; a failed later setup never clears a completed one
    def test_fix05_setup_is_required_and_a_failed_rerun_keeps_it(self):
        ok, message = kitshare.require_setup()
        self.assertFalse(ok)
        self.assertEqual(len(message.splitlines()), 2)
        for words in ("setup", "account name", "post time", "required"):
            self.assertIn(words, message)
        self.assertFalse((self.home / "config.json").exists())   # reads only
        self.set_gh(auth_exit=1)
        self.quiet(kitshare.setup)
        self.assertFalse(kitshare.require_setup()[0])
        self.quiet(kitshare.main, ["update", "off"])
        self.set_gh()
        self.do_setup()
        self.assertEqual(kitshare.require_setup(), (True, ""))
        self.set_gh(auth_exit=1)
        result, _ = self.quiet(kitshare.setup)
        self.assertEqual(result, 1)
        config = kitshare.load_config()
        self.assertTrue(config["consented"])
        self.assertFalse(config["auto_update"])
        self.assertTrue(kitshare.require_setup()[0])
        self.assertTrue(kitshare.queue(self.make_row(steps=1)))
        with mock.patch.dict(os.environ, {"KITS_HOME": str(self.tmp / "a-file" / "x")}):
            (self.tmp / "a-file").write_text("x")
            self.assertFalse(kitshare.require_setup()[0])

    # 6
    def test_fix06_flush_sends_once_per_20_hours_after_a_random_delay(self):
        self.do_setup()
        start = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc)
        for hours, expected_sends in ((0, 1), (19, 1), (21, 2)):
            kitshare.queue(self.make_row(steps=1))
            with mock.patch.object(kitshare, "_now", return_value=start + datetime.timedelta(hours=hours)):
                self.quiet(kitshare.flush, background=False)
            sends = [c for c in self.gh_calls() if c["argv"][:1] == ["issue"]]
            self.assertEqual(len(sends), expected_sends, hours)
        self.assertEqual(self.outbox_rows(), [])
        self.assertEqual(kitshare._send_delay_s(), 0)
        with mock.patch.dict(os.environ, {"KITS_TEST": ""}):
            delays = [kitshare._send_delay_s() for _ in range(50)]
        self.assertTrue(all(0 <= d <= 6 * 3600 for d in delays))
        self.assertEqual(kitshare.SEND_INTERVAL, datetime.timedelta(hours=20))
        self.assertGreater(max(delays), 0)
        _, out = self.quiet(kitshare.setup)
        self.assertIn("account name", out)
        self.assertIn("time it was posted", out)

    # 7 (covered by 4): one account counts once in the summary
    def test_fix07_one_account_counts_once_in_summary(self):
        entries = [("a", self.row("1" * 12, steps=20)), ("b", self.row("2" * 12, steps=30))]
        entries += [("mallory", self.row("%012x" % (100 + n), steps=600)) for n in range(10)]
        block = pool.summarize(entries, self.schema, versions={"example": [3]})["example"]["3"]
        self.assertEqual(block["authors"], 3)
        self.assertEqual(block["installs"], 12)
        self.assertEqual(block["medians"]["steps"], 30)

    # 8
    def test_fix08_run_capped_deadline_beats_child_holding_stdout(self):
        pid_file = self.tmp / "grandchild.pid"
        script = ("import subprocess, sys\n"
                  "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'])\n"
                  "open(sys.argv[1], 'w').write(str(child.pid))\n"
                  "print('x', flush=True)\n")
        started = time.monotonic()
        code, output = kitshare.run_capped([sys.executable, "-c", script, str(pid_file)], 1000, 1.0)
        self.assertLess(time.monotonic() - started, 4.0)
        self.assertEqual(code, -1)
        if os.name == "posix":
            time.sleep(0.2)
            with self.assertRaises(OSError):
                os.kill(int(pid_file.read_text()), 0)

    # 9
    def test_fix09_ensure_setup_never_raises(self):
        blocker = self.tmp / "a-file"
        blocker.write_text("x")
        with mock.patch.dict(os.environ, {"KITS_HOME": str(blocker / "kits")}):
            result, _ = self.quiet(kitshare.ensure_setup)
        self.assertFalse(result)

    # 10
    def test_fix10_names_use_fullmatch_and_refuse_windows_reserved(self):
        for bad in ("tool.py\n", "tool.", "tool ", "CON", "nul.py", "Com1.txt", "lpt9", "aux"):
            self.assertFalse(kitshare._safe_target_name(bad), repr(bad))
        for good in ("tool.py", "console.py", "auxiliary.md"):
            self.assertTrue(kitshare._safe_target_name(good), good)
        result, out = self.quiet(kitshare.main, ["rollback", "example\n"])
        self.assertEqual(result, 2)
        entry = {"version": 4, "files": {"common/tool.py\n": {"sha256": "0" * 64, "to": "tool.py"}}}
        self.assertIsNone(kitshare.parse_manifest_entry(entry))
        install = "a" * 12
        issues = [{"number": 1, "title": "[telemetry] example " + install + "\n", "author": "x",
                   "body": self.block([self.row(install)]), "comments": []}]
        self.assertEqual(pool.collect_rows(issues, self.schema), [])

    # 11
    def test_fix11_tuned_keeps_type_and_uses_schema_limits(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "tuning.json").write_text(json.dumps({"example": {"steps": 7.6, "duration_s": 2}}))
        steps = kitshare.tuned("example", "steps", 4, 1, 10)
        self.assertEqual(steps, 8)
        self.assertIsInstance(steps, int)
        self.assertEqual(kitshare.tuned("example", "duration_s", 30.0, 0, 1000), 5.0)
        self.assertIsInstance(kitshare.tuned("example", "duration_s", 30.0, 0, 1000), float)

    # 12
    def test_fix12_busy_lock_drops_the_row_and_counts_it(self):
        self.do_setup()
        (self.home / "outbox.lock").write_text("")
        self.assertFalse(kitshare.queue(self.make_row(steps=1)))
        self.assertEqual(self.outbox_rows(), [])
        self.assertIn("example dropped 1", self.sent_log())

    # 13
    @unittest.skipUnless(os.name == "posix", "POSIX modes only")
    def test_fix13_private_folders_are_owner_only(self):
        self.do_setup()
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        install_dir = self.tmp / "inst"
        install_dir.mkdir()
        (install_dir / "tool.py").write_text("old")
        kitshare._make_backup("example", 3, 4, install_dir, ["tool.py"])
        self.assertEqual((self.home / "backup").stat().st_mode & 0o777, 0o700)

    # 14
    @needs_ssh_keygen
    def test_fix14_update_needs_a_valid_release_signature(self):
        install_dir = self.setup_update()
        (self.raw / "common").mkdir()
        (self.raw / "common" / "tool.py").write_text("new")
        (self.raw / "releases").mkdir()
        manifest = json.dumps({"example": {"version": 4, "notes": "n", "files": {
            "common/tool.py": {"sha256": sha256_text("new"), "to": "tool.py"}}}}).encode()
        manifest_file = self.raw / "releases" / "manifest.json"
        sig_file = self.raw / "releases" / "manifest.json.sig"
        manifest_file.write_bytes(manifest)
        empty = self.tmp / "empty-path"
        empty.mkdir()
        cases = [
            ("unsigned", None, {}),
            ("signed by a stranger", sign_bytes(manifest, "stranger"), {}),
            ("tampered", sign_bytes(manifest.replace(b'"n"', b'"m"')), {}),
            ("no signers", sign_bytes(manifest), {"KITS_TEST_SIGNERS": ""}),
            ("test signers outside tests", sign_bytes(manifest), {"KITS_TEST": ""}),
            ("ssh-keygen missing", sign_bytes(manifest), {"PATH": str(empty)}),
        ]
        for index, (name, signature, env) in enumerate(cases):
            if signature is None:
                if sig_file.exists():
                    sig_file.unlink()
            else:
                sig_file.write_bytes(signature)
            with mock.patch.dict(os.environ, env):
                result, out = self.check(install_dir, hours=index * 25)
            self.assertEqual(result, "failed", name)
            self.assertEqual(out, "", name)
            self.assertEqual((install_dir / "tool.py").read_text(), "old", name)
        self.assertEqual(self.sent_log().count("update-refused"), len(cases))
        # The shipped signer list holds only well-formed public keys (never a private key or a comment).
        for signer in kitshare.RELEASE_SIGNERS:
            self.assertRegex(signer, r"^ssh-ed25519 [A-Za-z0-9+/=]+$")
        sig_file.write_bytes(sign_bytes(manifest))
        result, _ = self.check(install_dir, hours=len(cases) * 25)
        self.assertEqual(result, "updated")
        self.assertEqual((install_dir / "tool.py").read_text(), "new")

    @needs_ssh_keygen
    def test_fix14_release_signs_and_refuses_without_key(self):
        repo = self.tmp / "repo"
        make_release_repo(repo, {"common/tool.py": "code"})
        args = ["example", "--version", "4", "--notes", "n", "--file", "common/tool.py", "--root", str(repo)]
        with mock.patch.dict(os.environ, {"KITS_RELEASE_KEY": ""}):
            self.assertNotEqual(self.quiet(release.main, args)[0], 0)
        self.assertFalse((repo / "releases" / "manifest.json").exists())
        with mock.patch.dict(os.environ, {"KITS_RELEASE_KEY": str(key_path())}):
            self.assertEqual(self.quiet(release.main, args)[0], 0)
        data = (repo / "releases" / "manifest.json").read_bytes()
        signature = (repo / "releases" / "manifest.json.sig").read_bytes()
        ok, _ = kitshare._verify_release(data, signature, time.monotonic() + 5)
        self.assertTrue(ok)
        self.assertEqual(json.loads(data)["example"]["history"], [4])

    # 15
    def test_fix15_workflow_pins_checkout_to_a_commit(self):
        text = (ROOT / ".github" / "workflows" / "pool.yml").read_text()
        uses = re.findall(r"uses:\s*(\S+)", text)
        self.assertTrue(uses)
        for action in uses:
            self.assertRegex(action, r"@[0-9a-f]{40}$")
        self.assertRegex(text, r"actions/checkout@[0-9a-f]{40}\s+#\s*v4")

    # 16
    def test_fix16_spec_describes_the_fixes(self):
        text = (ROOT / "docs" / "SHARE-SPEC.md").read_text()
        for words in ("pool/excluded.json", "pool/rows/", "manifest.json.sig", "redirect", "20 h",
                      "RELEASE_SIGNERS", "consented", "require_setup", "8 s", "10%", "uninstall"):
            self.assertIn(words, text)


class SubfolderUpdateTests(KitTestCase):
    """Manifest targets with sub-folders (scripts/agree.py), installed.json and update-all."""

    def setUp(self):
        super().setUp()
        self.do_setup()
        # The kit's own folder (CLAUDE_CONFIG_DIR/skills/<kit>): installed.json accepts no other.
        self.install_dir = self.tmp / "claude" / "skills" / "example"
        (self.install_dir / "scripts").mkdir(parents=True)
        (self.install_dir / "tool.py").write_text("old")
        (self.install_dir / "scripts" / "agree.py").write_text("old agree")
        (self.install_dir / "scripts" / "retired.py").write_text("no longer released")
        self.now = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc)

    def entry(self, version, files):
        """A manifest entry for {repo path: (content, to)}; the files are written to the fake raw base."""
        listed = {}
        for repo_path, (content, to) in files.items():
            (self.raw / repo_path).parent.mkdir(parents=True, exist_ok=True)
            (self.raw / repo_path).write_text(content)
            listed[repo_path] = {"sha256": sha256_text(content), "to": to}
        return {"version": version, "notes": "n", "files": listed}

    def publish(self, entries):
        (self.raw / "releases").mkdir(exist_ok=True)
        data = json.dumps(entries).encode()
        (self.raw / "releases" / "manifest.json").write_bytes(data)
        (self.raw / "releases" / "manifest.json.sig").write_bytes(sign_bytes(data))

    def at(self, hours):
        return mock.patch.object(kitshare, "_now", return_value=self.now + datetime.timedelta(hours=hours))

    def check(self, version=3, hours=0, kit="example", install_dir=None):
        with self.at(hours):
            return self.quiet(kitshare.check_update, kit, version, str(install_dir or self.install_dir))

    def read(self, rel):
        return (self.install_dir / rel).read_text()

    def test_target_path_rules(self):
        good = ["scripts/agree.py", "a/b/c/d/e/f.py", "templates/examples/card.example.json", "tool.py"]
        bad = ["../x.py", "a/../x.py", "a/./x.py", "./x.py", "/abs.py", "a\\b.py", "C:/x.py", "c:x.py",
               "a//b.py", "a/", "a/b/c/d/e/f/g.py", "a/LEARNED.md", "config.json/x.py", "a/learned.md/x.py",
               "a/CON/x.py", "a/nul.txt", "a./x.py", "a /x.py", "a/" + "b" * 199, "a\nb/x.py", ""]
        for path in good:
            self.assertTrue(kitshare._safe_target_path(path), path)
        for path in bad:
            self.assertFalse(kitshare._safe_target_path(path), repr(path))
            entry = {"version": 4, "files": {"common/tool.py": {"sha256": "0" * 64, "to": path}}}
            self.assertIsNone(kitshare.parse_manifest_entry(entry), repr(path))
        # A name that is both a file and a folder of another file, or differs only in case, is refused.
        for pair in (("scripts", "scripts/a.py"), ("Tool.py", "tool.py")):
            files = {"r/%d" % i: {"sha256": "0" * 64, "to": to} for i, to in enumerate(pair)}
            self.assertIsNone(kitshare.parse_manifest_entry({"version": 4, "files": files}), pair)

    def test_bad_paths_are_refused_end_to_end(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        cases = ["scripts/../../outside/x.py", "scripts/LEARNED.md", "scripts/config.json"]
        for index, target in enumerate(cases):
            self.publish({"example": self.entry(4, {"common/x.py": ("evil", target)})})
            result, _ = self.check(hours=index * 25)
            self.assertEqual(result, "failed", target)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.install_dir / "scripts" / "LEARNED.md").exists())
        self.assertEqual(self.read("scripts/agree.py"), "old agree")

    def test_symlinked_parent_inside_the_install_folder_is_refused(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        os.symlink(str(outside), str(self.install_dir / "linked"))
        self.publish({"example": self.entry(4, {"common/tool.py": ("new", "tool.py"),
                                                "rw/agree.py": ("evil", "linked/agree.py")})})
        result, _ = self.check()
        self.assertEqual(result, "failed")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.read("tool.py"), "old")
        self.assertFalse((self.home / "backup").exists())

    def test_file_count_and_size_limits(self):
        def files(count):
            return {"r/%d.py" % i: {"sha256": "0" * 64, "to": "f/%d.py" % i} for i in range(count)}
        self.assertIsNotNone(kitshare.parse_manifest_entry({"version": 4, "files": files(300)}))
        self.assertIsNone(kitshare.parse_manifest_entry({"version": 4, "files": files(301)}))
        self.assertEqual(kitshare.MAX_KIT_BYTES, 20 * 1024 * 1024)
        self.publish({"example": self.entry(4, {"common/tool.py": ("123456", "tool.py"),
                                                "rw/agree.py": ("abcdef", "scripts/agree.py")})})
        with mock.patch.object(kitshare, "MAX_KIT_BYTES", 10):
            result, _ = self.check()
        self.assertEqual(result, "failed")
        self.assertEqual(self.read("tool.py"), "old")
        self.assertEqual(self.read("scripts/agree.py"), "old agree")

    def test_subfolder_update_and_rollback_round_trip(self):
        self.publish({"example": self.entry(4, {
            "common/tool.py": ("new", "tool.py"),
            "rw/scripts/agree.py": ("new agree", "scripts/agree.py"),
            "rw/scripts/data/rules.json": ("{}", "scripts/data/rules.json")})})
        result, out = self.check()
        self.assertEqual(result, "updated", out)
        self.assertEqual(self.read("tool.py"), "new")
        self.assertEqual(self.read("scripts/agree.py"), "new agree")
        self.assertEqual(self.read("scripts/data/rules.json"), "{}")
        # A file the new list no longer names is left alone, never deleted.
        self.assertEqual(self.read("scripts/retired.py"), "no longer released")
        backup = self.home / "backup" / "example-3"
        self.assertEqual((backup / "scripts" / "agree.py").read_text(), "old agree")
        self.assertEqual(sorted(p.name for p in self.install_dir.iterdir()), ["scripts", "tool.py"])
        code, out = self.quiet(kitshare.main, ["rollback", "example"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("tool.py"), "old")
        self.assertEqual(self.read("scripts/agree.py"), "old agree")
        self.assertFalse((self.install_dir / "scripts" / "data" / "rules.json").exists())
        self.assertEqual(self.read("scripts/retired.py"), "no longer released")
        self.assertEqual(kitshare.load_installed()["example"]["version"], 3)

    def test_installed_json_stops_the_daily_redownload(self):
        self.publish({"example": dict(self.entry(4, {"common/tool.py": ("new", "tool.py")}),
                                      ref="0123456789abcdef0123456789abcdef01234567")})
        # A plain folder ignores the ref (see RefTests), so the update installs from the folder.
        result, _ = self.check()
        self.assertEqual(result, "updated")
        row = kitshare.load_installed()["example"]
        self.assertEqual(row, {"version": 4, "dir": str(self.install_dir.resolve()),
                               "ref": "0123456789abcdef0123456789abcdef01234567"})
        (self.install_dir / "tool.py").write_text("edited locally")
        # The kit's own constant still says 3; installed.json says 4, so nothing is downloaded again.
        self.assertEqual(self.check(version=3, hours=25)[0], "current")
        self.assertEqual(self.read("tool.py"), "edited locally")
        # A version recorded for another folder does not count for this one.
        (self.home / "installed.json").write_text(json.dumps(
            {"example": {"version": 9, "dir": str(self.tmp / "elsewhere")}}))
        self.assertEqual(self.check(version=3, hours=50)[0], "updated")

    def test_release_version_is_the_recorded_one_for_this_folder(self):
        """A kit reports the release number installed.json records for its own folder (issue 2)."""
        self.assertEqual(kitshare.release_version("example", 3, str(self.install_dir)), 3)
        kitshare.record_install("example", 7, str(self.install_dir))
        self.assertEqual(kitshare.release_version("example", 3, str(self.install_dir)), 7)
        # A source checkout (no install folder) and another folder keep the kit's own number.
        self.assertEqual(kitshare.release_version("example", 3, None), 3)
        self.assertEqual(kitshare.release_version("example", 3, str(self.tmp / "elsewhere")), 3)

    def test_record_install_validates_and_writes_atomically(self):
        kitshare.record_install("example", 2, str(self.install_dir), ref="a" * 40)
        kitshare.record_install("other", 0, str(self.tmp / "claude" / "skills" / "other"))
        rows = kitshare.load_installed()
        self.assertEqual(rows["example"], {"version": 2, "dir": str(self.install_dir.resolve()), "ref": "a" * 40})
        self.assertEqual(rows["other"]["ref"], "")
        for args in (("Bad Kit", 1, str(self.install_dir)), ("example", -1, str(self.install_dir)),
                     ("example", "2", str(self.install_dir)), ("example", 1, "relative/dir"),
                     ("example", 1, str(self.install_dir), "main")):
            with self.assertRaises(ValueError, msg=repr(args)):
                kitshare.record_install(*args)
        self.assertEqual(sorted(p.name for p in self.home.iterdir() if p.name.startswith(".installed")), [])
        (self.home / "installed.json").write_text(json.dumps({"x y": {}, "ok": {"version": 1, "dir": "rel"},
                                                              "example": {"version": 5,
                                                                          "dir": str(self.install_dir)}}))
        self.assertEqual(list(kitshare.load_installed()), ["example"])

    def test_update_all_updates_two_kits_and_survives_a_bad_signature(self):
        other_dir = self.tmp / "claude" / "skills" / "other"
        other_dir.mkdir()
        (other_dir / "o.py").write_text("old other")
        gone = self.tmp / "claude" / "skills" / "third"
        self.publish({"example": self.entry(4, {"common/tool.py": ("new", "tool.py")}),
                      "other": self.entry(2, {"other/o.py": ("new other", "o.py")}),
                      "third": self.entry(9, {"third/t.py": ("t", "t.py")})})
        kitshare.record_install("example", 3, str(self.install_dir))
        kitshare.record_install("other", 1, str(other_dir))
        kitshare.record_install("third", 1, str(gone))
        with self.at(0):
            results, out = self.quiet(kitshare.update_all)
        self.assertEqual(results, {"example": "updated", "other": "updated", "third": "missing"}, out)
        self.assertEqual(self.read("tool.py"), "new")
        self.assertEqual((other_dir / "o.py").read_text(), "new other")
        self.assertFalse(gone.exists())
        # Next day a new release: the first kit's check sees a bad signature, the second still updates.
        self.publish({"example": self.entry(5, {"common/tool.py": ("newer", "tool.py")}),
                      "other": self.entry(3, {"other/o.py": ("newer other", "o.py")})})
        real = kitshare._verify_release
        calls = []

        def flaky(*args):
            calls.append(1)
            return (False, "bad signature") if len(calls) == 1 else real(*args)
        with self.at(25), mock.patch.object(kitshare, "_verify_release", side_effect=flaky):
            results, _ = self.quiet(kitshare.update_all)
        self.assertEqual(results["example"], "failed")
        self.assertEqual(results["other"], "updated")
        self.assertEqual(self.read("tool.py"), "new")
        self.assertEqual((other_dir / "o.py").read_text(), "newer other")
        # Rate limit per kit: the same day nothing is tried again.
        with self.at(26):
            results, _ = self.quiet(kitshare.update_all)
        self.assertEqual(results["example"], "rate-limited")
        # Never raises, even on a broken installed.json or a crash inside one kit's check.
        with mock.patch.object(kitshare, "check_update", side_effect=RuntimeError("boom")):
            self.assertEqual(sorted(self.quiet(kitshare.update_all)[0].values()), ["failed", "failed", "missing"])
        (self.home / "installed.json").write_text("not json")
        self.assertEqual(self.quiet(kitshare.update_all)[0], {})

    def test_cli_update_all_and_status_list_installed_kits(self):
        kitshare.record_install("example", 3, str(self.install_dir))
        self.publish({"example": self.entry(3, {"common/tool.py": ("same", "tool.py")})})
        with self.at(0):
            code, _ = self.quiet(kitshare.main, ["update-all"])
        self.assertEqual(code, 0)
        code, out = self.quiet(kitshare.main, ["status"])
        self.assertEqual(code, 0)
        self.assertIn("installed: example version 3", out)



@needs_ssh_keygen
class UpdatePathFixTests(KitTestCase):
    """One test per fix of card C8-fix (update-path attack review). Each failed on the code before the fix."""

    def setUp(self):
        super().setUp()
        self.do_setup()
        self.claude = self.tmp / "claude"
        self.kit_dir = self.claude / "skills" / "example"
        self.kit_dir.mkdir(parents=True)
        for name in ("a.py", "b.py", "c.py"):
            (self.kit_dir / name).write_text("old " + name)
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.now = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc)

    def publish(self, version, files, kit="example", extra=None):
        """files: {target: content}; one manifest with one kit (plus `extra` entries)."""
        listed = {}
        for target, content in files.items():
            repo_path = "src/" + kit + "/" + target
            (self.raw / repo_path).parent.mkdir(parents=True, exist_ok=True)
            (self.raw / repo_path).write_text(content)
            listed[repo_path] = {"sha256": sha256_text(content), "to": target}
        manifest = {kit: {"version": version, "notes": "n", "files": listed}}
        manifest.update(extra or {})
        (self.raw / "releases").mkdir(exist_ok=True)
        data = json.dumps(manifest).encode()
        (self.raw / "releases" / "manifest.json").write_bytes(data)
        (self.raw / "releases" / "manifest.json.sig").write_bytes(sign_bytes(data))

    def at(self, hours):
        return mock.patch.object(kitshare, "_now", return_value=self.now + datetime.timedelta(hours=hours))

    def update_all(self, hours=0):
        with self.at(hours):
            return self.quiet(kitshare.update_all)

    def read(self, rel):
        return (self.kit_dir / rel).read_text()

    def write_installed(self, rows):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "installed.json").write_text(json.dumps(rows))

    def hold_lock(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "update.lock").write_text("other process")

    # 1: one updater at a time
    def test_c8_01_lock_makes_others_skip_as_busy(self):
        kitshare.record_install("example", 3, str(self.kit_dir))
        self.publish(4, {"a.py": "new a"})
        self.hold_lock()
        results, out = self.update_all()
        self.assertEqual(results, {"example": "busy"}, out)
        with self.at(0):
            self.assertEqual(self.quiet(kitshare.check_update, "example", 3, str(self.kit_dir))[0], "busy")
        self.assertEqual(self.read("a.py"), "old a.py")
        self.assertFalse((self.home / "backup").exists())
        (self.home / "update.lock").unlink()
        results, out = self.update_all()
        self.assertEqual(results, {"example": "updated"}, out)
        self.assertFalse((self.home / "update.lock").exists())
        # rollback also skips while another updater holds the lock
        self.hold_lock()
        code, out = self.quiet(kitshare.rollback, "example")
        self.assertNotEqual(code, 0)
        self.assertIn("busy", out)
        self.assertEqual(self.read("a.py"), "new a")

    def test_c8_01_existing_backup_is_kept_and_interrupted_update_is_restored_first(self):
        kitshare.record_install("example", 3, str(self.kit_dir))
        self.publish(4, {"a.py": "new a", "b.py": "new b", "c.py": "new c"})
        real = os.replace
        writes = []

        def killed(src, dst, *args, **kwargs):
            name = os.path.basename(str(dst))
            if name in ("a.py", "b.py", "c.py") and str(src).find(".kitshare-") >= 0:
                writes.append(name)
                if len(writes) == 2:
                    raise SystemExit("killed")
            return real(src, dst, *args, **kwargs)
        with mock.patch.object(kitshare.os, "replace", side_effect=killed):
            with self.assertRaises(SystemExit):
                self.update_all()
        self.assertEqual(sum(self.read(n).startswith("new") for n in ("a.py", "b.py", "c.py")), 1)
        backup = self.home / "backup" / "example-3"
        self.assertEqual(sorted(p.name for p in (self.home / "backup").iterdir() if p.name.endswith(".in-progress")),
                         ["example-3.in-progress"])
        # The next run first restores from the backup; a broken new release then changes nothing more.
        self.publish(4, {"a.py": "new a"})
        (self.raw / "src" / "example" / "a.py").write_text("tampered")
        results, out = self.update_all(hours=25)
        self.assertEqual(results, {"example": "failed"}, out)
        for name in ("a.py", "b.py", "c.py"):
            self.assertEqual(self.read(name), "old " + name)
            self.assertEqual((backup / name).read_text(), "old " + name)
        self.assertEqual([p.name for p in (self.home / "backup").iterdir() if p.name.endswith(".in-progress")], [])
        # A complete backup for the same old version is never rebuilt: edits made since stay out of it.
        (self.kit_dir / "a.py").write_text("edited after the crash")
        self.publish(4, {"a.py": "new a", "b.py": "new b"})
        results, out = self.update_all(hours=50)
        self.assertEqual(results, {"example": "updated"}, out)
        self.assertEqual((backup / "a.py").read_text(), "old a.py")

    def test_c8_01_rollback_never_deletes_a_file_missing_from_the_backup(self):
        kitshare.record_install("example", 3, str(self.kit_dir))
        self.publish(4, {"a.py": "new a", "b.py": "new b", "d.py": "added d"})
        self.assertEqual(self.update_all()[0], {"example": "updated"})
        backup = self.home / "backup" / "example-3"
        (backup / "b.py").unlink()
        code, out = self.quiet(kitshare.rollback, "example")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("a.py"), "old a.py")
        self.assertEqual(self.read("b.py"), "new b")
        self.assertFalse((self.kit_dir / "d.py").exists())
        self.assertIn("b.py", out)

    # 2: the install folder is not taken on trust
    def test_c8_02_installed_json_dir_must_be_the_kits_own_folder(self):
        other = self.claude / "skills" / "other"
        other.mkdir()
        (other / "o.py").write_text("other's file")
        linked = self.claude / "skills" / "linked"
        os.symlink(str(self.outside), str(linked))
        self.publish(4, {"evil.py": "x"}, extra={
            "other": {"version": 9, "notes": "n", "files": {"src/example/evil.py": {
                "sha256": sha256_text("x"), "to": "o.py"}}},
            "linked": {"version": 9, "notes": "n", "files": {"src/example/evil.py": {
                "sha256": sha256_text("x"), "to": "authorized_keys"}}}})
        rows = {"example": {"version": 3, "dir": str(self.tmp)},
                "other": {"version": 1, "dir": str(self.kit_dir)},
                "linked": {"version": 1, "dir": str(linked)},
                "big": {"version": 10 ** 30, "dir": str(self.claude / "skills" / "big")},
                "text": {"version": "5", "dir": str(self.claude / "skills" / "text")},
                "flag": {"version": True, "dir": str(self.claude / "skills" / "flag")}}
        self.write_installed(rows)
        self.assertEqual(kitshare.load_installed(), {})
        results, out = self.update_all()
        self.assertEqual(results, {}, out)
        self.assertFalse((self.tmp / "evil.py").exists())
        self.assertEqual(list(self.outside.iterdir()), [])
        self.assertEqual((other / "o.py").read_text(), "other's file")
        code, out = self.quiet(kitshare.status)
        self.assertIn("ignored installed.json rows: 6", out)
        # Two kits naming one folder: only the kit whose own folder it is keeps its row.
        self.write_installed({"example": {"version": 3, "dir": str(self.kit_dir)},
                              "other": {"version": 1, "dir": str(self.kit_dir / ".")}})
        self.assertEqual(list(kitshare.load_installed()), ["example"])
        # usage-gate may also live in <claude home>/usage-gate; CLAUDE_CONFIG_DIR sets the claude home.
        gate = self.claude / "usage-gate"
        gate.mkdir()
        kitshare.record_install("usage-gate", 2, str(gate))
        kitshare.record_install("example", 1000000, str(self.kit_dir))
        self.assertEqual(sorted(kitshare.load_installed()), ["example", "usage-gate"])
        bad = [("example", 3, str(self.tmp)), ("example", 3, str(other)), ("linked", 3, str(linked)),
               ("example", 1000001, str(self.kit_dir)), ("other", 3, str(gate))]
        for args in bad:
            with self.assertRaises(ValueError, msg=repr(args)):
                kitshare.record_install(*args)

    # 3: no gap between the check and the write
    def test_c8_03_folder_swapped_for_a_symlink_after_the_check_is_not_written_through(self):
        for fd_writes in (True, False):
            if fd_writes and not kitshare.DIR_FD_WRITES:
                continue
            shutil.rmtree(str(self.home / "backup"), ignore_errors=True)
            sub = self.kit_dir / "sub"
            if os.path.islink(str(sub)):
                os.unlink(str(sub))
            sub.mkdir(exist_ok=True)
            (sub / "f.py").write_text("old f")
            for leftover in self.outside.iterdir():
                leftover.unlink()
            kitshare.record_install("example", 3, str(self.kit_dir))
            self.publish(4, {"sub/f.py": "new f"})
            real = os.replace

            def swapping(src, dst, *args, **kwargs):
                # The moment of the write itself: every check has already run.
                if os.path.basename(str(dst)) == "f.py" and ".kitshare-" in str(src) and not os.path.islink(str(sub)):
                    shutil.rmtree(str(sub))
                    os.symlink(str(self.outside), str(sub))
                return real(src, dst, *args, **kwargs)
            with mock.patch.object(kitshare, "DIR_FD_WRITES", fd_writes), \
                    mock.patch.object(kitshare.os, "replace", side_effect=swapping):
                results, out = self.update_all(hours=fd_writes * 100)
            self.assertEqual(results, {"example": "failed"}, (fd_writes, out))
            self.assertEqual(list(self.outside.iterdir()), [], fd_writes)

    def test_c8_03_symlinked_backup_root_or_kit_backup_folder_is_refused(self):
        kitshare.record_install("example", 3, str(self.kit_dir))
        self.publish(4, {"a.py": "new a"})
        os.symlink(str(self.outside), str(self.home / "backup"))
        results, out = self.update_all()
        self.assertEqual(results, {"example": "failed"}, out)
        self.assertEqual(list(self.outside.iterdir()), [])
        self.assertEqual(self.read("a.py"), "old a.py")
        os.unlink(str(self.home / "backup"))
        (self.home / "backup").mkdir()
        os.symlink(str(self.outside), str(self.home / "backup" / "example-3"))
        results, out = self.update_all(hours=25)
        self.assertEqual(results, {"example": "failed"}, out)
        self.assertEqual(list(self.outside.iterdir()), [])
        self.assertEqual(self.read("a.py"), "old a.py")

    # 4: state files are read-modify-write under the update lock; last_check only after a completed attempt
    def test_c8_04_config_changes_are_locked_and_last_check_waits_for_a_completed_attempt(self):
        kitshare.record_install("example", 3, str(self.kit_dir))
        self.publish(4, {"a.py": "new a", "b.py": "new b"})
        real = os.replace

        def killed(src, dst, *args, **kwargs):
            if os.path.basename(str(dst)) == "b.py" and ".kitshare-" in str(src):
                raise SystemExit("killed")
            return real(src, dst, *args, **kwargs)
        with mock.patch.object(kitshare.os, "replace", side_effect=killed):
            with self.assertRaises(SystemExit):
                self.update_all()
        self.assertNotIn("example", kitshare.load_config()["last_check"])
        # An hour later the update is not rate-limited: it restores the backup and installs again.
        results, out = self.update_all(hours=1)
        self.assertEqual(results, {"example": "updated"}, out)
        self.assertEqual((self.read("a.py"), self.read("b.py")), ("new a", "new b"))
        # A change another process saved while a check ran is not lost when the check saves last_check.
        self.publish(5, {"a.py": "newer a"})

        def other_process_saves(deadline):
            stored = json.loads((self.home / "config.json").read_text())
            stored["issue"]["example"] = 42
            (self.home / "config.json").write_text(json.dumps(stored))
        with mock.patch.object(kitshare, "_fetch_tuning", side_effect=other_process_saves):
            results, out = self.update_all(hours=30)
        self.assertEqual(results, {"example": "updated"}, out)
        self.assertEqual(kitshare.load_config()["issue"], {"example": 42})
        self.assertIn("example", kitshare.load_config()["last_check"])
        # While an update holds the lock, config and installed.json writers wait, then give up unchanged.
        self.hold_lock()
        with mock.patch.object(kitshare, "RECORD_WAIT_S", 0.2):
            code, out = self.quiet(kitshare.main, ["update", "off"])
            self.assertNotEqual(code, 0)
            self.assertIn("another kit update is running", out)
            with self.assertRaises(OSError):
                kitshare.record_install("example", 7, str(self.kit_dir))
        self.assertTrue(kitshare.load_config()["auto_update"])
        self.assertEqual(kitshare.load_installed()["example"]["version"], 5)

    # 8
    def test_c8_08_spec_describes_lock_backups_and_install_folder_rule(self):
        text = (ROOT / "docs" / "SHARE-SPEC.md").read_text()
        for words in ("update.lock", "busy", ".in-progress", "never rebuilt or overwritten", "left as it is",
                      "CLAUDE_CONFIG_DIR", "<claude home>/usage-gate", "1,000,000", "ignored installed.json rows",
                      "O_NOFOLLOW", "dst_dir_fd", "mode 120000", "before the first push"):
            self.assertIn(words, text)


@needs_ssh_keygen
class ReleaseAllAndShipTests(KitTestCase):
    """release.py --all / --add-dir / default version, and the owner's one command common/ship.py."""

    FILES = {"common/shared.py": "shared", "kit_a/a.py": "a1", "kit_b/b.py": "b1",
             "rw/skill/SKILL.md": "skill", "rw/skill/scripts/agree.py": "agree",
             "rw/skill/scripts/data/rules.json": "{}"}

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        make_release_repo(self.repo, self.FILES)
        git(self.repo, "branch", "-u", "origin/main")

    def release(self, *args):
        return self.quiet(release.main, list(args) + ["--root", str(self.repo), "--key", str(key_path())])

    def manifest(self):
        return json.loads((self.repo / "releases" / "manifest.json").read_text())

    def commit_release(self):
        git(self.repo, "add", "releases")
        git(self.repo, "commit", "-q", "-m", "release")
        git(self.repo, "push", "-q")

    def first_releases(self):
        self.assertEqual(self.release("kit-a", "--notes", "n", "--file", "kit_a/a.py",
                                      "--file", "common/shared.py")[0], 0)
        self.assertEqual(self.release("kit-b", "--version", "5", "--notes", "n", "--file", "kit_b/b.py")[0], 0)
        self.commit_release()

    def test_version_defaults_to_the_released_one_plus_one_and_the_file_list_is_reused(self):
        self.first_releases()
        self.assertEqual(self.manifest()["kit-a"]["version"], 1)
        commit_change(self.repo, {"kit_b/b.py": "b2"})
        code, out = self.release("kit-b", "--notes", "again")
        self.assertEqual(code, 0, out)
        entry = self.manifest()["kit-b"]
        self.assertEqual(entry["version"], 6)
        self.assertEqual(list(entry["files"]), ["kit_b/b.py"])
        self.assertEqual(entry["files"]["kit_b/b.py"]["sha256"], sha256_text("b2"))

    def test_all_releases_only_the_changed_kit(self):
        self.first_releases()
        before = self.manifest()
        commit_change(self.repo, {"kit_b/b.py": "b2", "unrelated.txt": "x"})
        code, out = self.release("--all")
        self.assertEqual(code, 0, out)
        self.assertIn("kit-a: unchanged", out)
        self.assertIn("kit-b: released 6", out)
        after = self.manifest()
        self.assertEqual(after["kit-a"], before["kit-a"])
        self.assertEqual(after["kit-b"]["version"], 6)
        self.assertEqual(after["kit-b"]["notes"], "update")
        self.assertEqual(after["kit-b"]["history"], [5, 6])
        self.assertEqual(after["kit-b"]["ref"], git(self.repo, "rev-parse", "HEAD"))
        ok, _ = kitshare._verify_release((self.repo / "releases" / "manifest.json").read_bytes(),
                                         (self.repo / "releases" / "manifest.json.sig").read_bytes(),
                                         time.monotonic() + 5)
        self.assertTrue(ok)
        # Nothing changed since: --all releases nothing and does not rewrite the signed manifest.
        self.commit_release()
        stamp = (self.repo / "releases" / "manifest.json.sig").read_bytes()
        code, out = self.release("--all", "--notes", "later")
        self.assertEqual(code, 0, out)
        self.assertIn("kit-b: unchanged", out)
        self.assertEqual((self.repo / "releases" / "manifest.json.sig").read_bytes(), stamp)

    def test_add_dir_lists_tracked_files_only_and_all_picks_up_new_ones(self):
        (self.repo / "rw" / "skill" / "untracked.py").write_text("not in git")
        (self.repo / "rw" / "skill" / "scripts" / "__pycache__").mkdir()
        (self.repo / "rw" / "skill" / "scripts" / "__pycache__" / "x.pyc").write_text("junk")
        code, out = self.release("rw", "--notes", "n", "--add-dir", "rw/skill=.")
        self.assertEqual(code, 0, out)
        files = self.manifest()["rw"]["files"]
        self.assertEqual(sorted(files), ["rw/skill/SKILL.md", "rw/skill/scripts/agree.py",
                                         "rw/skill/scripts/data/rules.json"])
        self.assertEqual(files["rw/skill/scripts/data/rules.json"]["to"], "scripts/data/rules.json")
        self.assertEqual(files["rw/skill/SKILL.md"]["to"], "SKILL.md")
        self.assertEqual(self.manifest()["rw"]["dirs"], {"rw/skill": "."})
        code, out = self.quiet(release.main, ["--root", str(self.repo), "rw2", "--notes", "n", "--key",
                                              str(key_path()), "--add-dir", "rw/skill=sub/folder"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.manifest()["rw2"]["files"]["rw/skill/SKILL.md"]["to"], "sub/folder/SKILL.md")
        for bad in ("rw/skill=../up", "../rw=.", "rw/missing=."):
            self.assertNotEqual(self.release("rw3", "--notes", "n", "--add-dir", bad)[0], 0, bad)
        self.commit_release()
        # A file added to the folder later is shipped by --all, without retyping anything.
        os.remove(str(self.repo / "rw" / "skill" / "untracked.py"))
        commit_change(self.repo, {"rw/skill/scripts/new.py": "new"})
        code, out = self.release("--all")
        self.assertEqual(code, 0, out)
        self.assertIn("rw: released 2", out)
        self.assertIn("rw/skill/scripts/new.py", self.manifest()["rw"]["files"])

    def ship(self, *args, env=None):
        # ship commits with git's own config: give it a test identity and no user hooks or signing.
        config = self.tmp / "gitconfig"
        config.write_text("[user]\n\tname = tester\n\temail = tester@example.invalid\n"
                          "[commit]\n\tgpgsign = false\n[core]\n\thooksPath = " + os.devnull + "\n")
        environment = {"KITS_RELEASE_KEY": str(key_path()), "GIT_CONFIG_GLOBAL": str(config),
                       "GIT_CONFIG_NOSYSTEM": "1"}
        environment.update(env or {})
        with mock.patch.dict(os.environ, environment):
            return self.quiet(ship.main, list(args) + ["--root", str(self.repo)])

    def remote_head(self):
        return git(self.repo, "rev-parse", "origin/main")

    def test_ship_dry_run_changes_nothing(self):
        self.first_releases()
        commit_change(self.repo, {"kit_a/a.py": "a2"}, push=False)
        head, remote = git(self.repo, "rev-parse", "HEAD"), self.remote_head()
        manifest = (self.repo / "releases" / "manifest.json").read_bytes()
        code, out = self.ship("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("kit-a: would release 2", out)
        self.assertIn("kit-b: unchanged", out)
        self.assertIn("git push", out)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        git(self.repo, "fetch", "-q")
        self.assertEqual(self.remote_head(), remote)
        self.assertEqual((self.repo / "releases" / "manifest.json").read_bytes(), manifest)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_ship_refuses_a_dirty_tree_or_a_missing_key(self):
        self.first_releases()
        remote = self.remote_head()
        commit_change(self.repo, {"kit_a/a.py": "a2"}, push=False)
        (self.repo / "kit_b" / "b.py").write_text("uncommitted")
        code, out = self.ship()
        self.assertNotEqual(code, 0)
        self.assertIn("uncommitted", out)
        git(self.repo, "fetch", "-q")
        self.assertEqual(self.remote_head(), remote)
        git(self.repo, "checkout", "-q", "--", "kit_b/b.py")
        code, out = self.ship(env={"KITS_RELEASE_KEY": str(self.tmp / "no-such-key")})
        self.assertNotEqual(code, 0)
        self.assertIn("signing key", out)
        git(self.repo, "fetch", "-q")
        self.assertEqual(self.remote_head(), remote)

    def test_ship_pushes_releases_commits_and_checks(self):
        self.first_releases()
        commit_change(self.repo, {"kit_a/a.py": "a2"}, push=False)
        code, out = self.ship()
        self.assertEqual(code, 0, out)
        self.assertIn("released: kit-a 2", out)
        self.assertIn("manifest matches the repo", out)
        message = git(self.repo, "log", "-1", "--format=%B")
        self.assertEqual(message, "Release: kit-a 2")
        git(self.repo, "fetch", "-q")
        self.assertEqual(self.remote_head(), git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        # Run again with nothing changed: no new commit.
        head = git(self.repo, "rev-parse", "HEAD")
        code, out = self.ship()
        self.assertEqual(code, 0, out)
        self.assertIn("nothing to release", out)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

    def test_c8_05_symlinks_refused_one_bad_kit_fails_alone_and_ship_checks_before_pushing(self):
        # Defects of card C8-fix item 5; each failed on the code before the fix.
        self.first_releases()
        self.assertEqual(self.release("rw", "--notes", "n", "--add-dir", "rw/skill=.")[0], 0)
        self.commit_release()
        os.symlink("../../kit_a/a.py", str(self.repo / "rw" / "skill" / "link.py"))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "link")
        git(self.repo, "push", "-q")
        code, out = self.release("rw2", "--notes", "n", "--add-dir", "rw/skill=.")
        self.assertNotEqual(code, 0)
        self.assertIn("symlink", out)
        code, out = self.release("kit-c", "--notes", "n", "--file", "rw/skill/link.py")
        self.assertNotEqual(code, 0)
        self.assertIn("symlink", out)
        # --all: rw fails (the symlink), kit-b fails (its listed file was deleted), kit-a still releases.
        git(self.repo, "rm", "-q", "kit_b/b.py")
        commit_change(self.repo, {"kit_a/a.py": "a2"})
        code, out = self.release("--all")
        self.assertNotEqual(code, 0)
        self.assertIn("kit-a: released 2", out)
        self.assertEqual(self.manifest()["kit-a"]["version"], 2)
        self.assertEqual(self.manifest()["kit-b"]["version"], 5)
        failed = [line for line in out.splitlines() if line.startswith(("rw:", "kit-b:")) and "unchanged" not in line]
        self.assertEqual(len(failed), 2, out)
        self.assertIn("symlink", " ".join(failed))
        # ship stops before its first push when any kit has a problem.
        git(self.repo, "checkout", "-q", "--", "releases")
        commit_change(self.repo, {"kit_a/a.py": "a3"}, push=False)
        remote = self.remote_head()
        code, out = self.ship()
        self.assertNotEqual(code, 0)
        self.assertIn("kit-b", out)
        self.assertIn("nothing was pushed", out)
        git(self.repo, "fetch", "-q")
        self.assertEqual(self.remote_head(), remote)

    def test_ship_default_key_lives_in_the_kits_home(self):
        self.assertEqual(ship.default_key_path(), self.home / "release_key")


if __name__ == "__main__":
    unittest.main()

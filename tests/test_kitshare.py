"""Tests for common/kitshare.py, common/pool.py and common/release.py (docs/SHARE-SPEC.md section 8).

Every test runs with its own KITS_HOME, a fake `gh` on PATH that records its arguments, and a fake
download base (KITS_RAW_BASE) that is a plain local folder. Nothing touches the network.
"""
import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
COMMON = ROOT / "common"
sys.path.insert(0, str(COMMON))

import kitshare  # noqa: E402
import pool  # noqa: E402
import release  # noqa: E402

SOURCES = [COMMON / "kitshare.py", COMMON / "pool.py", COMMON / "release.py"]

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
    if args[1] == "create":
        print(conf.get("create_url", "https://github.com/owner/repo/issues/7"))
    sys.exit(0)
if args[:1] == ["api"]:
    path = [a for a in args[1:] if a.startswith("repos/")][0]
    if "/comments" in path:
        name = "comments-" + path.split("/issues/")[1].split("/")[0] + ".txt"
    else:
        name = "issues.txt"
    target = os.path.join(conf["api_dir"], name)
    if os.path.exists(target):
        sys.stdout.write(open(target).read())
    sys.exit(0)
sys.exit(2)
'''


def sha256_text(text):
    return hashlib.sha256(text.encode()).hexdigest()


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
        gh = self.bin / "gh"
        gh.write_text("#!" + sys.executable + "\n" + FAKE_GH)
        gh.chmod(0o755)
        env = {
            "KITS_HOME": str(self.home),
            "KITS_RAW_BASE": str(self.raw),
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_GH_LOG": str(self.gh_log),
            "FAKE_GH_CONF": str(self.gh_conf),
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
        self.assertTrue(kitshare.load_config()["setup_done"])

    def make_row(self, **fields):
        return kitshare.make_row("example", 3, fields, project_key="project")

    def outbox_rows(self):
        path = self.home / "outbox.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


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
        self.assertFalse(kitshare.load_config()["setup_done"])

    def test_setup_refuses_without_gh_installed(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            result, out = self.quiet(kitshare.setup)
        self.assertNotEqual(result, 0)
        self.assertIn("gh auth login", out)
        self.assertFalse(kitshare.load_config()["setup_done"])

    def test_setup_prints_consent_and_never_reads_credentials(self):
        result, out = self.quiet(kitshare.setup)
        self.assertEqual(result, 0)
        for words in ("kitshare.py share off", "kitshare.py update off", "GitHub issue", "install"):
            self.assertIn(words, out)
        self.assertNotIn("FAKESECRET", out)
        calls = self.gh_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"][:2], ["auth", "status"])
        self.assertFalse(any("token" in arg.lower() for arg in calls[0]["argv"]))
        config = kitshare.load_config()
        self.assertTrue(config["setup_done"] and config["share"] and config["auto_update"])

    def test_sources_never_touch_credentials(self):
        for source in SOURCES:
            text = source.read_text()
            for banned in ("auth token", "--show-token", "hosts.yml", "GH_TOKEN", "getpass", "input("):
                self.assertNotIn(banned, text, f"{banned} in {source.name}")

    def test_rerun_setup_keeps_user_off_choice(self):
        self.do_setup()
        self.quiet(kitshare.main, ["share", "off"])
        self.do_setup()
        self.assertFalse(kitshare.load_config()["share"])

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
    def test_nothing_queued_before_setup_or_with_share_off(self):
        kitshare.queue(self.make_row(steps=1))
        self.assertEqual(self.outbox_rows(), [])
        self.do_setup()
        self.quiet(kitshare.main, ["share", "off"])
        kitshare.queue(self.make_row(steps=1))
        self.assertEqual(self.outbox_rows(), [])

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
        self.assertEqual(len(entries), pool.ROWS_PER_INSTALL_VERSION)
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
        summary = pool.summarize(entries, self.schema)
        version = summary["example"]["3"]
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
        result, _ = self.quiet(pool.main, ["--repo", "owner/repo", "--out", str(out_dir)])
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


class UpdateTests(KitTestCase):
    def setUp(self):
        super().setUp()
        self.do_setup()
        self.install_dir = self.tmp / "installed"
        self.install_dir.mkdir()
        (self.install_dir / "tool.py").write_text("old")
        (self.install_dir / "LEARNED.md").write_text("my lessons")
        self.now = datetime.datetime(2026, 12, 6, 10, tzinfo=datetime.timezone.utc)

    def publish(self, version, content, sha=None, to="tool.py", notes="better"):
        (self.raw / "common").mkdir(exist_ok=True)
        (self.raw / "common" / "tool.py").write_text(content)
        (self.raw / "releases").mkdir(exist_ok=True)
        manifest = {"example": {"version": version, "notes": notes, "files": {
            "common/tool.py": {"sha256": sha or sha256_text(content), "to": to}}}}
        (self.raw / "releases" / "manifest.json").write_text(json.dumps(manifest))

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
        targets = ("../escape.py", "LEARNED.md", "config.json", "/abs.py", "a/b.py", "..")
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
        config["setup_done"] = False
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


class ReleaseTests(KitTestCase):
    def test_release_writes_manifest_the_client_accepts(self):
        repo = self.tmp / "repo"
        (repo / "common").mkdir(parents=True)
        (repo / "common" / "tool.py").write_text("v4 code")
        args = ["example", "--version", "4", "--notes", "faster start", "--file", "common/tool.py=tool.py",
                "--root", str(repo)]
        result, _ = self.quiet(release.main, args)
        self.assertEqual(result, 0)
        manifest = json.loads((repo / "releases" / "manifest.json").read_text())
        entry = manifest["example"]
        self.assertEqual(entry["version"], 4)
        self.assertEqual(entry["files"]["common/tool.py"]["sha256"], sha256_text("v4 code"))
        self.assertEqual(self.quiet(release.main, ["--check", "--root", str(repo)])[0], 0)
        (repo / "common" / "tool.py").write_text("changed")
        self.assertNotEqual(self.quiet(release.main, ["--check", "--root", str(repo)])[0], 0)

        (repo / "common" / "tool.py").write_text("v4 code")
        with mock.patch.dict(os.environ, {"KITS_RAW_BASE": str(repo)}):
            self.do_setup()
            install_dir = self.tmp / "inst"
            install_dir.mkdir()
            result, _ = self.quiet(kitshare.check_update, "example", 3, str(install_dir))
        self.assertEqual(result, "updated")
        self.assertEqual((install_dir / "tool.py").read_text(), "v4 code")

    def test_release_refuses_bad_input(self):
        repo = self.tmp / "repo"
        (repo / "common").mkdir(parents=True)
        (repo / "common" / "tool.py").write_text("code")
        ok = ["example", "--version", "4", "--notes", "n", "--file", "common/tool.py", "--root", str(repo)]
        self.assertEqual(self.quiet(release.main, ok)[0], 0)
        bad_cases = [
            ["example", "--version", "4", "--notes", "n", "--file", "common/tool.py", "--root", str(repo)],
            ["example", "--version", "5", "--notes", "n", "--file", "../outside.py", "--root", str(repo)],
            ["example", "--version", "5", "--notes", "n", "--file", "common/tool.py=../x", "--root", str(repo)],
            ["example", "--version", "5", "--notes", "two\nlines", "--file", "common/tool.py", "--root", str(repo)],
            ["Bad Kit", "--version", "5", "--notes", "n", "--file", "common/tool.py", "--root", str(repo)],
        ]
        for args in bad_cases:
            result, _ = self.quiet(release.main, args)
            self.assertNotEqual(result, 0, args)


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
        self.assertIn("share: on", out)

    def test_cli_help(self):
        for name in ("kitshare.py", "pool.py", "release.py"):
            done = subprocess.run([sys.executable, str(COMMON / name), "--help"], capture_output=True,
                                  text=True, timeout=30)
            self.assertEqual(done.returncode, 0, name)
            self.assertIn("usage", done.stdout.lower())


if __name__ == "__main__":
    unittest.main()

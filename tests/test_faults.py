"""Tests for fault reports, install reports and hook healing in common/kitshare.py, and common/faults.py
(docs/SHARE-SPEC.md sections 6, 9 and 10). Temporary HOME and KITS_HOME, a fake `gh`, no network."""
import datetime
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kitshare as base  # noqa: E402

import faults  # noqa: E402  (test_kitshare put common/ on sys.path)
import kitshare  # noqa: E402

setUpModule = base.setUpModule
tearDownModule = base.tearDownModule

DAY1 = datetime.datetime(2026, 12, 22, 10, tzinfo=datetime.timezone.utc)
KIT_CODE = '''import json


def load(row):
    return row["version"]


def run(call):
    return call()


def fail(message):
    raise ValueError(message)
'''


class FaultCase(base.KitTestCase):
    """A handoff kit installed in a temporary ~/.claude, with its code loaded from there."""

    def setUp(self):
        super().setUp()
        self.user_home = self.tmp / "home-of-someone"
        self.kit_dir = self.user_home / ".claude" / "skills" / "handoff"
        self.kit_dir.mkdir(parents=True)
        self.project = self.user_home / "secretproject"
        self.project.mkdir()
        self.script = self.kit_dir / "hk.py"
        self.script.write_text(KIT_CODE)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.user_home), "USERPROFILE": str(self.user_home),
                                               "CLAUDE_CONFIG_DIR": str(self.user_home / ".claude")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(str(self.project))
        self.kit = {}
        code = compile(KIT_CODE, str(self.script), "exec")
        exec(code, self.kit)

    def ready(self):
        self.do_setup()
        kitshare.record_install("handoff", 13, str(self.kit_dir), "a" * 40)

    def at(self, days=0):
        return mock.patch.object(kitshare, "_now", return_value=DAY1 + datetime.timedelta(days=days))

    def crash(self, func, *args, command="boot", days=0):
        with self.at(days):
            try:
                func(*args)
            except BaseException:
                return kitshare.capture_fault("handoff", 5, command)
        self.fail("no exception")

    def crash_message(self, message, **kwargs):
        return self.crash(self.kit["fail"], message, **kwargs)

    def records(self):
        return [record for _, record in kitshare._saved_faults()]

    def posts(self, kind=None):
        calls = [c for c in self.gh_calls() if c["argv"][0] == "issue" and c["argv"][1] in ("create", "comment")]
        return [c for c in calls if kind in (None, c["argv"][1])]

    def older_consent(self):
        """A machine set up when only numbers were sent: its config has no consent_version."""
        config = json.loads((self.home / "config.json").read_text())
        del config["consent_version"]
        (self.home / "config.json").write_text(json.dumps(config))

    def report(self, days=0):
        with self.at(days):
            return self.quiet(kitshare.main, ["fault-report", "handoff"])

    def publish(self, files, version=13, ref="a" * 40):
        """A signed manifest whose handoff entry has these files: {target: content}."""
        listed = {}
        for target, content in files.items():
            repo_path = "skill/handoff/" + target
            (self.raw / repo_path).parent.mkdir(parents=True, exist_ok=True)
            (self.raw / repo_path).write_bytes(content.encode())     # bytes: no CRLF on Windows
            listed[repo_path] = {"sha256": hashlib.sha256(content.encode()).hexdigest(), "to": target}
        data = json.dumps({"handoff": {"version": version, "notes": "", "ref": ref, "files": listed}}).encode()
        (self.raw / "releases").mkdir(exist_ok=True)
        (self.raw / "releases" / "manifest.json").write_bytes(data)
        (self.raw / "releases" / "manifest.json.sig").write_bytes(base.sign_bytes(data))


class CaptureTests(FaultCase):
    def test_nothing_before_setup(self):
        self.assertEqual(self.crash_message("x"), "")
        self.assertFalse((self.home / "faults").exists())

    def test_record_and_hint(self):
        self.ready()
        hint = self.crash(self.kit["load"], {}, command="Boot now; rm")
        self.assertLessEqual(len(hint.splitlines()), 4)
        self.assertIn("fault-report handoff", hint)
        self.assertIn("Do not ask the user", hint)
        record, = self.records()
        self.assertEqual((record["kit"], record["version"], record["error"]), ("handoff", 13, "KeyError"))
        self.assertEqual(record["command"], "boot-now-rm")
        self.assertEqual(record["message"], "'version'")
        self.assertEqual(record["frames"], [{"file": "hk.py", "line": 5, "function": "load",
                                             "code": 'return row["version"]'}])
        self.assertEqual(record["dropped_frames"], 1)     # this test file
        self.assertRegex(record["python"], r"^3\.\d+$")

    def test_foreign_frames_are_dropped_and_counted(self):
        self.ready()

        def project_function():
            raise RuntimeError("no")
        self.crash(self.kit["run"], project_function)
        record, = self.records()
        self.assertEqual([f["function"] for f in record["frames"]], ["run"])
        self.assertEqual(record["dropped_frames"], 2)
        self.assertNotIn("project_function", json.dumps(record))

    def test_message_masking(self):
        self.ready()
        home, project = str(self.user_home), str(self.project)
        cases = {
            "open {}/Client X/plan.md: denied".format(home): "open ~/<masked>: denied",
            "in {}/notes/a.txt: denied".format(project): "in <cwd>/<masked>: denied",
            "home is " + home: "home is ~",
            "mail someone@example.org now": "mail <masked> now",
            "key " + "ab12" * 10 + " bad": "key <masked> bad",
            "key Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5 bad": "key <masked> bad",
            "get https://user:pw@host.example/x failed": "get <masked> failed",
            "see /srv/client/data: gone": "see <masked>: gone",
            "see D:\\Work Dir\\Client\\a.txt: gone": "see <masked>: gone",
            "bad docs/client-plan.md here": "bad <masked> here",
            "bad 'Client Merger Title' here": "bad '<masked>' here",
            "secretproject failed": "<masked> failed",
            "division by zero": "division by zero",
            "row has no 'version' in hk.py": "row has no 'version' in <masked>",
        }
        source = self.script.read_text()
        for message, expected in cases.items():
            self.assertEqual(kitshare._mask_message(message, [str(self.kit_dir)], source), expected)
        self.assertEqual(kitshare._mask_message("in {}/hk.py".format(self.kit_dir), [str(self.kit_dir)], "hk.py"),
                         "in <kit> hk.py")

    def test_long_message_is_cut_and_an_open_quote_stays_masked(self):
        self.ready()
        self.crash_message("word " * 1000)
        self.crash(self.kit["load"], {})
        self.assertLessEqual(max(len(r["message"]) for r in self.records()), 300)
        self.assertNotIn("client", kitshare._mask_message("bad value: 'client " + "x" * 9000))

    def test_masking_is_fast_on_hostile_text(self):
        for part in ("a", "a/", "a.b", "'a ", "/a ", "A1+/", "a@", "a.", "ab12", "~/", "\\\\"):
            started = time.monotonic()
            kitshare._mask_message(part * 4000)
            kitshare._mask_code(part * 4000)
            self.assertLess(time.monotonic() - started, 2.0, part)

    def test_same_fault_is_saved_once_a_day(self):
        self.ready()
        self.crash_message("a")
        self.crash_message("a")
        self.assertEqual([r["count"] for r in self.records()], [2])
        self.crash_message("a", days=1)
        self.assertEqual([r["count"] for r in self.records()], [2, 1])

    def test_never_raises_and_ignores_exits(self):
        self.ready()
        self.assertEqual(kitshare.capture_fault("handoff", 5, "boot", (None, None, None)), "")
        self.assertEqual(kitshare.capture_fault("../x", None, None, "junk"), "")
        self.assertEqual(kitshare.capture_fault("handoff", 5, "boot", (KeyboardInterrupt, None, None)), "")

        class Broken(Exception):
            def __str__(self):
                raise RuntimeError("no text")

        def broken():
            raise Broken()
        self.assertNotEqual(self.crash(broken), "")
        with mock.patch.object(kitshare, "_write_atomic", side_effect=OSError("disk full")):
            self.assertEqual(self.crash_message("a"), "")

    def test_saved_files_are_capped(self):
        self.ready()
        with mock.patch.object(kitshare, "MAX_FAULT_FILES", 3):
            for day in range(6):
                self.crash_message("a", days=day)
        self.assertEqual(len(self.records()), 3)


class FaultPostTests(FaultCase):
    TITLE = "[fault] handoff 13 {}: ValueError in boot".format(kitshare._fault_os())

    def make_distinct(self, number):
        path, = [p for p in (self.home / "faults").glob("fault-handoff-2026*.json")]
        os.replace(str(path), str(path.with_name("fault-handoff-x%d.json" % number)))

    def test_new_issue_then_nothing_left(self):
        self.ready()
        self.crash_message("a ```\n@someone")
        code, out = self.report()
        self.assertEqual(code, 0)
        self.assertIn("1 fault report(s) posted, 0 waiting", out)
        post, = self.posts()
        self.assertEqual(post["argv"][post["argv"].index("--title") + 1], self.TITLE)
        self.assertTrue(post["stdin"].startswith("Generated automatically"))
        self.assertEqual(post["stdin"].count("```"), 2)
        self.assertIn("raise ValueError(message)", post["stdin"])
        self.assertIn("no diff available", post["stdin"])
        self.report()
        self.assertEqual(len(self.posts()), 1)

    def test_open_issue_gets_a_comment(self):
        self.ready()
        self.crash_message("a")
        self.set_gh(open=[{"number": 40, "title": self.TITLE + " again"}, {"number": 41, "title": self.TITLE}])
        self.report()
        post, = self.posts()
        self.assertEqual(post["argv"][:3], ["issue", "comment", "41"])
        self.assertIn("times that day: 1", post["stdin"])

    def test_daily_caps_then_dropped(self):
        self.ready()
        for number in range(5):
            self.crash_message("a", command="cmd-%d" % number)
            # A different command is the same fault, so each gets its own file here.
            self.make_distinct(number)
        self.report()
        self.assertEqual(len(self.posts("create")), kitshare.NEW_FAULT_ISSUES_PER_DAY)
        self.assertEqual(kitshare._unsent_faults(), [])
        self.crash_message("a", command="cmd-9", days=1)
        self.report(days=1)
        self.assertEqual(len(self.posts("create")), kitshare.NEW_FAULT_ISSUES_PER_DAY + 1)

    def test_comment_cap(self):
        self.ready()
        self.set_gh(open=[{"number": 41, "title": self.TITLE}])
        for number in range(8):
            self.crash_message("a")
            self.make_distinct(number)
        self.report()
        self.assertEqual(len(self.posts("comment")), kitshare.FAULT_COMMENTS_PER_DAY)

    def test_gh_failing_keeps_the_fault(self):
        self.ready()
        self.crash_message("a")
        self.set_gh(fail=True)
        code, out = self.report()
        self.assertEqual(code, 0)
        self.assertIn("1 waiting", out)
        with mock.patch.dict(os.environ, {"PATH": str(self.tmp)}):
            self.assertEqual(self.report()[0], 0)
        self.assertEqual(len(kitshare._unsent_faults()), 1)

    def test_flush_and_update_all_post_unsent_faults(self):
        self.ready()
        self.crash_message("a")
        with self.at():
            self.quiet(kitshare.flush, background=False)
        self.assertEqual(len(self.posts("create")), 1)
        self.crash_message("a", days=1)
        with self.at(1):
            self.quiet(kitshare.main, ["update-all"])
        self.assertEqual(len(self.posts("create")), 2)

    @base.needs_ssh_keygen
    def test_diff_against_the_release(self):
        self.ready()
        self.publish({"hk.py": KIT_CODE, "SKILL.md": "public text\n"})
        self.crash_message("a")
        self.script.write_text(KIT_CODE.replace('row["version"]', 'row.get("version")  # ' + str(self.project) + "/x"))
        (self.kit_dir / "SKILL.md").write_text("my private wording\n")
        self.report()
        body = self.posts()[0]["stdin"]
        self.assertIn('-    return row["version"]', body)
        self.assertIn('+    return row.get("version")  # <cwd>/<masked>', body)
        self.assertNotIn("secretproject", body)
        self.assertNotIn("private wording", body)

    @base.needs_ssh_keygen
    def test_windows_line_ends_are_not_a_change(self):
        self.ready()
        self.publish({"hk.py": KIT_CODE, "SKILL.md": "one\ntwo\n"})
        self.script.write_bytes(KIT_CODE.replace("\n", "\r\n").encode())
        (self.kit_dir / "SKILL.md").write_bytes(b"one\r\ntwo\r\n")
        self.assertEqual(kitshare._kit_diff("handoff"), ("", "no diff: the installed kit files match the release"))

    @base.needs_ssh_keygen
    def test_fix_made_after_posting_is_added_once(self):
        self.ready()
        self.publish({"hk.py": KIT_CODE})
        self.crash_message("a")
        self.report()
        self.assertIn("match the release", self.posts()[0]["stdin"])
        self.script.write_text(KIT_CODE + "# fixed\n")
        self.set_gh(open=[{"number": 7, "title": self.TITLE}])
        self.report()
        self.report()
        comment, = self.posts("comment")
        self.assertIn("+# fixed", comment["stdin"])

    @base.needs_ssh_keygen
    def test_long_diff_is_cut_and_a_bad_signature_gives_no_diff(self):
        self.ready()
        self.publish({"hk.py": KIT_CODE})
        self.script.write_text("\n".join("line %d" % n for n in range(500)))
        diff, _ = kitshare._kit_diff("handoff")
        self.assertEqual(len(diff.splitlines()), kitshare.MAX_DIFF_LINES + 1)
        (self.raw / "releases" / "manifest.json.sig").write_text("junk")
        self.assertEqual(kitshare._kit_diff("handoff"), ("", "no diff available"))

    def test_setup_text_says_it(self):
        _, out = self.quiet(kitshare.setup)
        for words in ("Fault reports", "Install reports", "kit's own", "never include your project files"):
            self.assertIn(words, out)


class ConsentVersionTests(FaultCase):
    def test_setup_stores_the_version_and_an_older_config_counts_as_1(self):
        self.assertFalse(kitshare.text_reports_allowed())
        self.ready()
        self.assertEqual(kitshare.load_config()["consent_version"], 2)
        self.assertTrue(kitshare.text_reports_allowed())
        self.older_consent()
        self.assertFalse(kitshare.text_reports_allowed())
        self.assertEqual(kitshare.load_config()["consent_version"], 1)
        self.assertFalse(kitshare.text_reports_allowed())
        self.assertTrue(kitshare.require_setup()[0])
        self.assertIn("waiting until setup", self.quiet(kitshare.main, ["status"])[1])

    def test_fault_is_saved_but_waits(self):
        self.ready()
        self.older_consent()
        hint = self.crash_message("a")
        self.assertLessEqual(len(hint.splitlines()), 4)
        self.assertIn("setup", hint.splitlines()[-1])
        self.assertNotIn("fault-report", hint)
        code, out = self.report()
        self.assertEqual(code, 3)
        self.assertIn("setup", out)
        with self.at(), mock.patch.object(kitshare, "_spawn_detached") as spawn:
            self.quiet(kitshare.flush, background=False)
            self.quiet(kitshare.flush)
            self.quiet(kitshare.main, ["update-all"])
            self.quiet(kitshare.main, ["_send"])
            spawn.assert_not_called()
        self.assertEqual(kitshare.post_faults(), 0)
        self.assertEqual(self.posts(), [])
        with mock.patch.object(kitshare, "MAX_FAULT_FILES", 3):
            for day in range(1, 6):
                self.crash_message("a", days=day)
        self.assertEqual(len(self.records()), 3)

    def test_usage_rows_are_still_sent(self):
        self.ready()
        self.older_consent()
        self.crash_message("a")
        self.assertTrue(kitshare.queue(self.make_row(steps=1)))
        self.quiet(kitshare.flush, background=False)
        post, = self.posts()
        self.assertIn("[telemetry]", " ".join(post["argv"]))

    def test_new_setup_upgrades_only_the_version_and_the_fault_is_posted(self):
        self.ready()
        self.quiet(kitshare.main, ["update", "off"])
        self.older_consent()
        before = kitshare.load_config()
        self.crash_message("a")
        self.set_gh(auth_exit=1)
        self.quiet(kitshare.setup)
        self.assertFalse(kitshare.text_reports_allowed())
        self.set_gh()
        code, out = self.quiet(kitshare.main, ["setup"])
        self.assertEqual(code, 0)
        self.assertIn("Fault reports", out)
        self.assertEqual(kitshare.load_config(), dict(before, consent_version=2))
        with self.at():
            self.quiet(kitshare.flush, background=False)
        self.assertEqual(len(self.posts("create")), 1)

    def test_install_report_waits_too(self):
        self.ready()
        self.older_consent()
        steps = [{"name": "a", "ok": True, "detail": ""}]
        path = self.tmp / "steps.json"
        path.write_text(json.dumps(steps))
        code, out = self.quiet(kitshare.main, ["install-report", "--steps", str(path)])
        self.assertEqual(code, 3)
        self.assertIn("setup", out)
        self.assertFalse(kitshare.install_report(steps)[0])
        self.assertEqual(self.posts(), [])


class HealTests(FaultCase):
    def heal(self, days=0):
        with self.at(days), mock.patch.object(kitshare, "update_all", return_value={}):
            return self.quiet(kitshare.main, ["update-all"])

    def install(self, kit, script, code):
        folder = self.user_home / ".claude" / "skills" / kit
        folder.mkdir(parents=True, exist_ok=True)
        (folder / script).write_text(code)
        kitshare.record_install(kit, 1, str(folder))

    def test_runs_each_hook_installer_once_a_day_and_ignores_failures(self):
        self.do_setup()
        log = self.tmp / "heal.log"
        code = "import sys\nopen({!r}, 'a').write(' '.join(sys.argv[1:]) + ' {}\\n')\nprint('noise')\nsys.exit({})\n"
        self.install("handoff", "hk.py", code.format(str(log), "handoff", 1))
        self.install("orchestrate", "orc.py", code.format(str(log), "orchestrate", 0))
        self.install("research-workflow", "hk.py", code.format(str(log), "other", 0))
        for days in (0, 0, 1):
            result, out = self.heal(days)
            self.assertEqual((result, out), (0, ""))
        self.assertEqual(log.read_text().splitlines(), ["hook-install handoff", "hook-install orchestrate"] * 2)

    def test_missing_script_busy_update_and_other_claude_home_run_nothing(self):
        self.do_setup()
        self.install("orchestrate", "other.py", "")
        with mock.patch.object(kitshare, "_run_silently") as run:
            self.heal()
            self.install("orchestrate", "orc.py", "")
            with self.at(), mock.patch.object(kitshare, "update_all", return_value={"orchestrate": "busy"}):
                self.quiet(kitshare.main, ["update-all"])
            with mock.patch.object(Path, "home", return_value=self.tmp / "elsewhere"):
                self.heal()
            run.assert_not_called()
            self.heal()
            run.assert_called_once()

    def test_nothing_before_setup(self):
        self.install("orchestrate", "orc.py", "")
        with mock.patch.object(kitshare, "_run_silently") as run:
            self.heal()
            run.assert_not_called()


class InstallReportTests(FaultCase):
    def steps(self, detail="done"):
        return [{"name": "tests of hk", "ok": True, "detail": "ok"}, {"name": "hook; $(x)", "ok": False, "detail": detail}]

    def run_report(self, steps, days=0):
        path = self.tmp / "steps.json"
        path.write_text(steps if isinstance(steps, str) else json.dumps(steps))
        with self.at(days):
            return self.quiet(kitshare.main, ["install-report", "--steps", str(path)])

    def test_before_setup_exits_3(self):
        code, out = self.run_report(self.steps())
        self.assertEqual(code, 3)
        self.assertIn("setup", out)
        self.assertEqual(self.gh_calls(), [])

    def test_body_and_masking(self):
        self.ready()
        detail = "wrote {}/client.txt\nin {}/x\nmail me@example.org\ntoken {}\nplain result".format(
            self.user_home, self.project, "ab12" * 10)
        code, out = self.run_report(self.steps(detail))
        self.assertEqual(code, 0, out)
        post, = self.posts("create")
        title = post["argv"][post["argv"].index("--title") + 1]
        self.assertRegex(title, r"^\[install\] (mac|linux|windows|other) [a-z0-9_]+ py3\.\d+: 1/2 steps ok$")
        body = post["stdin"]
        self.assertTrue(body.startswith("Generated automatically"))
        for words in ("kit: handoff version 13 ref " + "a" * 40, "[ok] tests of hk", "[FAIL] hook x",
                      "wrote ~/<masked>", "in <cwd>/<masked>", "mail <masked>", "token <masked>", "plain result",
                      "python: 3."):
            self.assertIn(words, body)
        for words in ("client.txt", "example.org", "ab12ab12", str(self.user_home)):
            self.assertNotIn(words, body)

    @base.needs_ssh_keygen
    def test_changed_files_are_shown(self):
        self.ready()
        self.publish({"hk.py": KIT_CODE})
        self.script.write_text(KIT_CODE + "# changed here\n")
        self.run_report(self.steps())
        body = self.posts()[0]["stdin"]
        self.assertIn("files changed on this machine", body)
        self.assertIn("+# changed here", body)

    def test_same_day_comments_next_day_and_closed_open_a_new_issue(self):
        self.ready()
        self.run_report(self.steps())
        self.run_report(self.steps())
        self.assertEqual([c["argv"][1] for c in self.posts()], ["create", "comment"])
        self.assertEqual(self.posts()[1]["argv"][2], "7")
        self.set_gh(state="CLOSED")
        self.run_report(self.steps())
        self.set_gh()
        self.run_report(self.steps(), days=1)
        self.assertEqual(len(self.posts("create")), 3)

    def test_long_detail_is_cut_to_its_end(self):
        self.ready()
        self.run_report(self.steps("\n".join("row %d" % n for n in range(200))))
        body = self.posts()[0]["stdin"]
        self.assertIn("row 199", body)
        self.assertNotIn("row 100\n", body)

    def test_gh_failure_and_bad_input_are_quiet(self):
        self.ready()
        self.set_gh(fail=True)
        code, out = self.run_report(self.steps())
        self.assertEqual((code, len(out.splitlines())), (1, 1))
        self.assertEqual(self.run_report("{not json")[0], 2)
        self.assertEqual(self.run_report([{"name": 1}])[0], 1)
        self.assertFalse(kitshare.install_report(None)[0])


class FaultsToolTests(base.KitTestCase):
    def run_tool(self, *args):
        return self.quiet(faults.main, ["--repo", "owner/repo"] + list(args))

    def test_lists_newest_first(self):
        self.assertEqual(self.run_tool(), (0, "no open fault reports\n"))
        issues = [{"number": 1, "title": "[fault] a", "comments": 2, "updated": "2026-12-20T00:00:00Z"},
                  {"number": 2, "title": "[install] b\x1b[31m", "comments": 0, "updated": "2026-12-22T00:00:00Z"},
                  {"number": 3, "title": "[telemetry] c", "comments": 0, "updated": "2026-12-23T00:00:00Z"}]
        (self.api / "issues.txt").write_text("\n".join(map(json.dumps, issues)))
        code, out = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual([line.split()[0] for line in out.splitlines()], ["#2", "#1"])
        self.assertNotIn("\x1b", out)
        self.assertIn("2 comments, updated 2026-12-20", out)

    def test_show_warns_first(self):
        text = {"title": "[fault] a", "body": "line 1\nline 2\x1b[2J", "author": "alice", "created": "2026-12-20"}
        (self.api / "issues.txt").write_text(json.dumps(text))
        (self.api / "comments-5.txt").write_text(json.dumps(dict(text, body="a comment", author="bob")))
        code, out = self.run_tool("show", "5")
        self.assertEqual(code, 0)
        self.assertIn("UNTRUSTED", out.splitlines()[0])
        for words in ("line 1\nline 2", "a comment", "by bob"):
            self.assertIn(words, out)
        self.assertNotIn("\x1b", out)

    def test_gh_failure(self):
        self.set_gh(api_fail=["issues.txt"])
        self.assertEqual(self.run_tool()[0], 1)



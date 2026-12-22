"""Tests for the signals common/pool.py turns into `[auto]` issues (docs/SHARE-SPEC.md section 5).
Fixture rows, a fake `gh`, no network."""
import datetime
import json
import os
import re
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_kitshare as base  # noqa: E402

import kitshare  # noqa: E402
import pool  # noqa: E402

VERSIONS = {"handoff": [12, 13], "orchestrate": [7]}
DAY1 = datetime.datetime(2026, 12, 22, 3, tzinfo=datetime.timezone.utc)
MISS = "[auto] handoff 13: miss_wrong_fact reported"


class SignalCase(base.KitTestCase):
    def setUp(self):
        super().setUp()
        self.schema = kitshare.load_schema()

    def row(self, kit="handoff", version=13, **fields):
        row = {"v": 1, "kit": kit, "kit_version": version, "install": "a" * 12, "row": os.urandom(16).hex(),
               "day": "2026-12-20", "os": "linux", "repo": "0123abcd"}
        row.update(fields)
        self.assertEqual(kitshare.validate(row, self.schema), row)
        return ("alice", row)

    def names(self, entries, excluded=()):
        return [s["signal"] for s in pool.find_signals(entries, self.schema, VERSIONS, excluded)]

    def posts(self):
        return [c for c in self.gh_calls() if c["argv"][:2] in (["issue", "create"], ["issue", "comment"])]


class FindSignalsTests(SignalCase):
    def test_silent_below_the_limits(self):
        entries = [self.row(miss_wrong_fact=0, coldstart_right=7, coldstart_asked=8, first_fail_count=3),
                   self.row(coldstart_right=8, coldstart_asked=8),
                   self.row(version=12, miss_wrong_fact=4),
                   self.row("orchestrate", 7, hook_blocked=3, hook_timeouts=1, lint_fails=10, escalations=1),
                   self.row("orchestrate", 7, escalations=2)]
        self.assertEqual(self.names(entries), [])
        self.assertEqual(self.names([]), [])

    def test_handoff_signals(self):
        entries = [self.row(miss_wrong_fact=1, miss_stale_ref=2, coldstart_right=7, coldstart_asked=8,
                            first_fail_count=4) for _ in range(2)]
        self.assertEqual(self.names(entries), ["miss_stale_ref reported", "miss_wrong_fact reported",
                                               "cold start below 100%", "median first_fail_count above 3"])
        self.assertEqual(self.names(entries, excluded=["Alice"]), [])

    def test_orchestrate_signals(self):
        entries = [self.row("orchestrate", 7, hook_blocked=4, hook_timeouts=2, lint_fails=11, escalations=1)
                   for _ in range(3)]
        self.assertEqual(self.names(entries), ["median hook_blocked above 3", "median hook_timeouts above 1",
                                               "median lint_fails above 10", "escalations in 3 or more rows"])


class ReportSignalsTests(SignalCase):
    def report(self, misses, state, day=0):
        signals = pool.find_signals([self.row(miss_wrong_fact=misses)], self.schema, VERSIONS)
        with mock.patch.object(kitshare, "_now", return_value=DAY1 + datetime.timedelta(days=day)):
            return self.quiet(pool.report_signals, "owner/repo", signals, state)[0]

    def test_open_then_comment_only_on_new_numbers_once_a_day(self):
        state = self.report(1, {})
        post, = self.posts()
        self.assertEqual(post["argv"][post["argv"].index("--title") + 1], MISS)
        self.assertIn("value: 1", post["stdin"])
        self.assertNotIn("alice", post["stdin"])
        self.set_gh(open=[{"number": 9, "title": MISS}])
        state = self.report(2, state)               # same day
        state = self.report(1, state, day=1)        # same number
        self.assertEqual(len(self.posts()), 1)
        state = self.report(3, state, day=1)
        self.assertEqual(self.posts()[-1]["argv"][:3], ["issue", "comment", "9"])
        self.assertEqual(state[MISS], {"value": 3, "day": "2026-12-23"})

    def test_closed_issue_opens_again_only_when_worse(self):
        state = self.report(2, {})
        for misses in (2, 1):
            state = self.report(misses, state, day=1)
        self.assertEqual(len(self.posts()), 1)
        self.report(3, state, day=1)
        self.assertEqual([c["argv"][1] for c in self.posts()], ["create", "create"])

    def test_gh_failure_keeps_the_state(self):
        self.set_gh(fail=True)
        self.assertEqual(self.report(1, {}), {})

    def test_full_run_and_no_issues_flag(self):
        _, row = self.row(miss_wrong_fact=1)
        issue = {"number": 11, "title": "[telemetry] handoff " + "a" * 12, "author": "alice",
                 "body": "```json\n" + json.dumps(row) + "\n```"}
        (self.api / "issues.txt").write_text(json.dumps(issue) + "\n")
        manifest = self.tmp / "manifest.json"
        manifest.write_text(json.dumps({"handoff": {"version": 13, "history": [13], "files": {}}}))
        out_dir = self.tmp / "pool"
        args = ["--repo", "owner/repo", "--out", str(out_dir), "--manifest", str(manifest)]
        self.assertEqual(self.quiet(pool.main, args + ["--no-issues"])[0], 0)
        self.assertEqual(self.posts(), [])
        self.assertEqual(json.loads((out_dir / "signals.json").read_text()), {})
        self.assertEqual(self.quiet(pool.main, args)[0], 0)
        self.assertEqual(self.quiet(pool.main, args)[0], 0)
        self.assertEqual(len(self.posts()), 1)
        self.assertIn(MISS, json.loads((out_dir / "signals.json").read_text()))

    def test_workflow_permissions_and_state_file(self):
        text = (base.ROOT / ".github" / "workflows" / "pool.yml").read_text()
        self.assertRegex(text, r"(?m)^  issues: write$")
        self.assertIn("pool/signals.json", text)
        self.assertEqual(re.findall(r"\$\{\{(.*?)\}\}", text), [" github.token "])

"""Tests for orchestrate/skill/orc.py.

Every test runs in its own temporary git repository with an isolated KITS_HOME and git config, and a
fake free-disk figure, so nothing touches the real home folder, the network or the user's git setup.
Run: python3 -m unittest discover -s orchestrate/tests
"""

import contextlib
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent / "skill"
REPO = HERE.parent.parent
sys.path.insert(0, str(SKILL))
sys.path.insert(0, str(REPO / "common"))

import orc  # noqa: E402

ENV_KEYS = ("KITS_HOME", "ORC_FAKE_FREE_GB", "ORC_NOW", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM",
            "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "HOME",
            "PATH")


def run_git(cwd, *args):
    subprocess.run(["git"] + list(args), cwd=str(cwd), check=True, stdout=subprocess.PIPE,
                   stderr=subprocess.PIPE)


class OrcCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.saved_env = {key: os.environ.get(key) for key in ENV_KEYS}
        empty_config = self.tmp / "gitconfig"
        empty_config.write_text("[commit]\n\tgpgsign = false\n[init]\n\tdefaultBranch = main\n")
        os.environ.update({
            "KITS_HOME": str(self.tmp / "kits"),
            "ORC_FAKE_FREE_GB": "50",
            "GIT_CONFIG_GLOBAL": str(empty_config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "tester", "GIT_AUTHOR_EMAIL": "tester@example.invalid",
            "GIT_COMMITTER_NAME": "tester", "GIT_COMMITTER_EMAIL": "tester@example.invalid",
            "HOME": str(self.tmp / "home"),
        })
        os.environ.pop("ORC_NOW", None)
        (self.tmp / "home").mkdir()
        self.root = self.tmp / "proj"
        self.root.mkdir()
        run_git(self.root, "init", "-q", "-b", "main")
        (self.root / "README.md").write_text("toy\n")
        run_git(self.root, "add", "-A")
        run_git(self.root, "commit", "-q", "-m", "init")
        self.old_cwd = os.getcwd()
        os.chdir(str(self.root))
        orc._KITSHARE["loaded"] = False
        orc._KITSHARE["module"] = None

    def tearDown(self):
        os.chdir(self.old_cwd)
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    # -- helpers
    def orc(self, *argv):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = orc.main(list(argv))
        return code, buffer.getvalue()

    def tasks(self, tasks):
        (self.root / ".orc").mkdir(exist_ok=True)
        (self.root / ".orc" / "tasks.json").write_text(json.dumps(tasks))

    def config(self, data):
        (self.root / "orc.json").write_text(json.dumps(data))

    def plan(self):
        code, out = self.orc("plan")
        self.assertEqual(code, 0, out)
        return json.loads((self.root / ".orc" / "plan.json").read_text()), out

    def set_now(self, moment):
        os.environ["ORC_NOW"] = moment.isoformat()

    def good_card(self, task_id="t1", kind="build", touch=None):
        self.tasks([{"id": task_id, "title": "build the thing", "touch": touch or ["src/**"],
                     "kind": kind}])
        self.plan()
        code, out = self.orc("card", task_id, "--force")
        self.assertEqual(code, 0, out)
        path = self.root / ".orc" / "cards" / (task_id + ".md")
        text = path.read_text()
        text = text.replace("- TODO: sections only (path#Heading or path:10-40); what is already ruled out",
                            "- README.md#Top")
        text = text.replace("- TODO: real commands that prove the goal, including the reviewer's probes",
                            "- `python3 -c pass`")
        path.write_text(text)
        return path


class PlanTests(OrcCase):
    def test_overlapping_touch_globs_share_a_slice(self):
        self.tasks([
            {"id": "a", "title": "parser core", "touch": ["src/a.py"]},
            {"id": "b", "title": "parser extras", "touch": ["src/*.py"], "depends": ["a"]},
            {"id": "c", "title": "docs page", "touch": ["docs/x.md"]},
        ])
        plan, _out = self.plan()
        groups = sorted(sorted(entry["tasks"]) for entry in plan["slices"])
        self.assertEqual(groups, [["a", "b"], ["c"]])

    def test_same_area_shares_a_slice_and_text_only_suggests(self):
        self.tasks([
            {"id": "a", "title": "login form", "touch": ["web/login.js"], "area": "auth"},
            {"id": "b", "title": "token refresh", "touch": ["api/token.py"], "area": "auth"},
            {"id": "c", "title": "export monthly sales report", "touch": ["reports/pdf.py"]},
            {"id": "d", "title": "export monthly sales report csv", "touch": ["csvout/write.py"]},
        ])
        plan, out = self.plan()
        groups = sorted(sorted(entry["tasks"]) for entry in plan["slices"])
        self.assertEqual(groups, [["a", "b"], ["c"], ["d"]])
        self.assertIn("suggested: c + d", out)

    def test_slice_max_splits_into_sequential_slices(self):
        self.tasks([{"id": "t{}".format(i), "title": "step {}".format(i), "touch": ["core/**"]}
                    for i in range(4)])
        plan, _out = self.plan()
        self.assertEqual([entry["tasks"] for entry in plan["slices"]], [["t0", "t1", "t2"], ["t3"]])
        self.assertEqual([entry["wave"] for entry in plan["slices"]], [1, 2])

    def test_cycle_is_an_error_naming_the_tasks(self):
        self.tasks([
            {"id": "alpha", "title": "x", "touch": ["a.py"], "depends": ["beta"]},
            {"id": "beta", "title": "y", "touch": ["b.py"], "depends": ["alpha"]},
        ])
        code, out = self.orc("plan")
        self.assertEqual(code, 2)
        self.assertIn("cycle", out)
        self.assertIn("alpha", out)
        self.assertIn("beta", out)

    def test_slice_level_cycle_is_an_error(self):
        self.tasks([
            {"id": "a", "title": "x", "touch": ["shared.py"], "depends": ["b"]},
            {"id": "b", "title": "y", "touch": ["other.py"], "depends": ["c"]},
            {"id": "c", "title": "z", "touch": ["shared.py"]},
        ])
        code, out = self.orc("plan")
        self.assertEqual(code, 2)
        self.assertIn("cycle between slices", out)

    def three_disjoint(self):
        self.tasks([{"id": n, "title": n, "touch": [n + "/**"]} for n in ("one", "two", "three")])

    def test_parallel_limit_defaults_to_two(self):
        self.three_disjoint()
        _plan, out = self.plan()
        self.assertIn("parallel now: 2 (wave 1: 3 file-disjoint, max_parallel 2", out)

    def test_parallel_burst_and_config_and_disk(self):
        self.three_disjoint()
        code, out = self.orc("plan", "--burst", "3")
        self.assertIn("parallel now: 3", out)
        self.config({"max_parallel": 1})
        _plan, out = self.plan()
        self.assertIn("parallel now: 1", out)
        self.config({"max_parallel": 99})
        _plan, out = self.plan()
        self.assertIn("parallel now: 3", out.replace("max_parallel 4", ""))
        self.assertIn("max_parallel 4", out)  # hard limit
        os.environ["ORC_FAKE_FREE_GB"] = "1"
        _plan, out = self.plan()
        self.assertIn("parallel now: 0", out)
        self.assertIn("disk stop", out)

    def test_ui_design_routes_to_fable_and_implementation_to_opus(self):
        self.tasks([
            {"id": "design", "title": "screen design", "touch": ["ui/screen.css"], "kind": "ui_design"},
            {"id": "impl", "title": "build screen", "touch": ["ui/screen.css"], "depends": ["design"]},
            {"id": "wire", "title": "wire api", "touch": ["api/x.py"], "depends": ["design"]},
        ])
        plan, out = self.plan()
        by_task = {entry["tasks"][0]: entry for entry in plan["slices"]}
        self.assertEqual(by_task["design"]["model"], "fable")
        self.assertEqual(by_task["impl"]["model"], "opus")
        self.assertEqual(plan["tasks"]["wire"]["model"], "opus")
        self.assertIn("fable (ask owner)", out)

    def test_model_is_highest_need_and_lead_does_tiny_mechanical(self):
        self.tasks([
            {"id": "a", "title": "x", "touch": ["m/**"], "kind": "mechanical"},
            {"id": "b", "title": "y", "touch": ["m/b.py"], "kind": "judgement", "risk": "high"},
            {"id": "c", "title": "rename", "touch": ["c.txt"], "kind": "mechanical", "size": "s"},
        ])
        plan, out = self.plan()
        by_task = {tuple(entry["tasks"]): entry for entry in plan["slices"]}
        self.assertEqual(by_task[("a", "b")]["model"], "opus")
        self.assertEqual(by_task[("a", "b")]["review"], "strong diff review + proving reviewer")
        self.assertTrue(by_task[("c",)]["lead"])
        self.assertIn("lead: do it yourself", out)
        self.assertIn("saved 1 by grouping", out)

    def test_glob_overlap(self):
        self.assertTrue(orc.globs_overlap("src/**", "src/a/b.py"))
        self.assertTrue(orc.globs_overlap("**/*.py", "lib/x.py"))
        self.assertTrue(orc.globs_overlap("src/*.py", "src/a*.py"))
        self.assertFalse(orc.globs_overlap("src/*.py", "src/*.js"))
        self.assertFalse(orc.globs_overlap("src/*.py", "src/a/b.py"))
        self.assertFalse(orc.globs_overlap("docs/", "src/"))


class LintTests(OrcCase):
    def lint(self, path):
        return self.orc("lint", str(path))

    def test_filled_card_passes(self):
        path = self.good_card()
        code, out = self.lint(path)
        self.assertEqual(code, 0, out)

    def test_fresh_card_fails_on_todo(self):
        self.tasks([{"id": "t1", "title": "x", "touch": ["src/**"]}])
        self.plan()
        self.orc("card", "t1")
        code, out = self.orc("lint", "t1")
        self.assertEqual(code, 1)
        self.assertIn("missing field: Read (TODO left)", out)

    def mutate(self, old, new):
        path = self.good_card()
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new))
        code, out = self.lint(path)
        self.assertEqual(code, 1, out)
        return [line for line in out.splitlines() if line.startswith("FAIL")]

    def test_missing_field(self):
        lines = self.mutate("## Goal", "## Gaol")
        self.assertEqual(lines, ["FAIL t1: missing field: Goal"])

    def test_prose_in_touch(self):
        lines = self.mutate("- src/**", "- the source files and docs")
        self.assertEqual(len(lines), 1)
        self.assertIn("Touch holds prose", lines[0])

    def test_read_whole_large_file(self):
        (self.root / "big.md").write_text("x" * 9000)
        lines = self.mutate("- README.md#Top", "- big.md")
        self.assertEqual(len(lines), 1)
        self.assertIn("whole large file", lines[0])
        path = self.root / ".orc" / "cards" / "t1.md"
        path.write_text(path.read_text().replace("- big.md", "- big.md:1-40"))
        self.assertEqual(self.lint(path)[0], 0)

    def test_done_when_without_runnable_command(self):
        lines = self.mutate("- `python3 -c pass`", "- tests pass")
        self.assertEqual(len(lines), 1)
        self.assertIn("no runnable command", lines[0])
        lines = self.mutate("- `python3 -c pass`", "- `no-such-program-xyz --go`")
        self.assertIn("not runnable", lines[0])

    def test_no_stop_conditions(self):
        lines = self.mutate("## Stop conditions", "## Stopping")
        self.assertEqual(lines, ["FAIL t1: missing field: Stop conditions"])

    def test_no_report_shape(self):
        lines = self.mutate("## Report shape", "## Report")
        self.assertEqual(lines, ["FAIL t1: missing field: Report shape"])

    def test_model_not_allowed_for_kind(self):
        lines = self.mutate("## Model\nsonnet", "## Model\nhaiku")
        self.assertEqual(len(lines), 1)
        self.assertIn("not allowed for kind build", lines[0])

    def test_model_missing(self):
        lines = self.mutate("## Model\nsonnet", "## Model\n")
        self.assertEqual(lines, ["FAIL t1: missing field: Model"])


class AgentTests(OrcCase):
    def setUp(self):
        super().setUp()
        self.card = self.good_card()
        self.start = datetime.datetime(2026, 1, 1, 10, 0, 0)
        self.set_now(self.start)

    def register(self, name="b1", tokens=50000, state="done", card="t1"):
        self.orc("agent", "start", name, "--card", card, "--model", "sonnet")
        if state == "done":
            self.orc("agent", "done", name, "--tokens", str(tokens))
        elif state == "held":
            self.orc("agent", "hold", name, "--tokens", str(tokens))

    def pick(self, *extra):
        return self.orc("agent", "pick", "--card", "t1", *extra)[1]

    def test_reuse_when_all_rules_hold(self):
        self.register()
        self.set_now(self.start + datetime.timedelta(minutes=3))
        self.assertTrue(self.pick().startswith("reuse b1:"))

    def test_held_agent_is_reusable(self):
        self.register(state="held")
        self.assertTrue(self.pick().startswith("reuse b1:"))

    def test_fresh_when_no_agent_on_slice(self):
        self.assertTrue(self.pick().startswith("fresh: no agent holds slice"))

    def test_fresh_when_running(self):
        self.register(state="running")
        self.assertIn("fresh: b1 is running", self.pick())

    def test_fresh_when_tokens_over_limit_or_unknown(self):
        self.register(tokens=130000)
        self.assertIn("reuse limit", self.pick())
        self.orc("agent", "start", "b2", "--card", "t1", "--model", "sonnet")
        self.orc("agent", "done", "b2")
        self.assertIn("fresh:", self.pick())

    def test_fresh_when_cache_cold_and_fix_only_warns(self):
        self.register()
        self.set_now(self.start + datetime.timedelta(minutes=12))
        self.assertIn("fresh: b1 idle 12 min > cache window 5 min", self.pick())
        out = self.pick("--fix")
        self.assertTrue(out.startswith("reuse b1:"))
        self.assertIn("cache cold: resume costs a full re-read", out)

    def test_fix_does_not_relax_token_rule(self):
        self.register(tokens=150000)
        self.set_now(self.start + datetime.timedelta(minutes=12))
        self.assertTrue(self.pick("--fix").startswith("fresh:"))

    def test_list(self):
        self.register()
        code, out = self.orc("agent", "list")
        self.assertIn("b1  done  card t1  slice S1  sonnet  tokens 50000", out)


class RoundAndSpawnTests(OrcCase):
    def test_second_fail_escalates_third_refuses(self):
        self.good_card()
        code, out = self.orc("round", "t1", "fail")
        self.assertEqual(code, 0)
        code, out = self.orc("round", "t1", "fail", "--log", "fail.log")
        self.assertEqual(code, 0)
        self.assertIn("ESCALATE to opus with fail.log", out)
        code, out = self.orc("round", "t1", "fail")
        self.assertEqual(code, 3)
        self.assertIn("third fail on sonnet", out)

    def test_rounds_count_per_model(self):
        self.good_card()
        self.orc("round", "t1", "fail")
        self.orc("round", "t1", "fail")
        code, out = self.orc("round", "t1", "fail", "--model", "opus")
        self.assertEqual(code, 0)
        self.assertIn("fail 1 on opus", out)

    def test_spawn_check_needs_plan(self):
        code, out = self.orc("spawn-check", "--card", "x", "--model", "sonnet")
        self.assertEqual(code, 1)
        self.assertIn("no plan", out)

    def test_spawn_check_needs_fresh_lint(self):
        path = self.good_card()
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "sonnet")
        self.assertIn("not linted", out)
        self.orc("lint", "t1")
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "sonnet")
        self.assertEqual(code, 0, out)
        path.write_text(path.read_text() + "\n")
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "sonnet")
        self.assertEqual(code, 1)
        self.assertIn("not linted since its last edit", out)

    def test_spawn_check_model_below_card(self):
        self.good_card()
        self.orc("lint", "t1")
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "haiku")
        self.assertEqual(code, 1)
        self.assertIn("below the card's model sonnet", out)
        self.assertEqual(self.orc("spawn-check", "--card", "t1", "--model", "claude-opus-x")[0], 0)

    def test_spawn_check_refuses_model_with_two_fails(self):
        self.good_card()
        self.orc("lint", "t1")
        self.orc("round", "t1", "fail")
        self.orc("round", "t1", "fail")
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "sonnet")
        self.assertEqual(code, 1)
        self.assertIn("failed twice", out)

    def test_fable_token(self):
        self.good_card(kind="ui_design", touch=["ui/a.css"])
        path = self.root / ".orc" / "cards" / "t1.md"
        self.assertIn("## Model\nfable", path.read_text())
        self.orc("lint", "t1")
        start = datetime.datetime(2026, 1, 1, 9, 0, 0)
        self.set_now(start)
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "fable")
        self.assertEqual(code, 1)
        self.assertIn("owner's yes", out)
        self.orc("fable-ok", "t1")
        self.set_now(start + datetime.timedelta(minutes=29))
        self.assertEqual(self.orc("spawn-check", "--card", "t1", "--model", "fable")[0], 0)
        self.set_now(start + datetime.timedelta(minutes=31))
        self.assertEqual(self.orc("spawn-check", "--card", "t1", "--model", "fable")[0], 1)

    def test_fable_refused_for_non_ui_card(self):
        self.good_card()
        self.orc("lint", "t1")
        self.orc("fable-ok", "t1")
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "fable")
        self.assertEqual(code, 1)
        self.assertIn("only for ui_design", out)

    def test_spawn_check_refuses_stale_plan(self):
        self.good_card()
        self.orc("lint", "t1")
        self.tasks([{"id": "t1", "title": "changed", "touch": ["src/**"]}])
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "sonnet")
        self.assertIn("plan is older", out)


class DecideBacklogTests(OrcCase):
    def test_decide_and_backlog_are_numbered(self):
        self.orc("decide", "use sqlite")
        code, out = self.orc("decide", "two agents max")
        self.assertEqual(out.strip(), "D2 recorded")
        text = (self.root / ".orc" / "decisions.md").read_text()
        self.assertRegex(text, r"- D1 \(\d{4}-\d{2}-\d{2}\): use sqlite")
        self.orc("backlog", "add", "dark mode", "--size", "s")
        self.orc("backlog", "add", "export")
        code, out = self.orc("backlog", "list")
        self.assertEqual(len(out.strip().splitlines()), 2)
        self.assertIn("B2 [m]", out)

    def test_state_folder_ignores_itself(self):
        self.orc("decide", "x")
        self.assertEqual((self.root / ".orc" / ".gitignore").read_text(), "*\n")
        status = subprocess.run(["git", "status", "--porcelain"], cwd=str(self.root),
                                stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertEqual(status.strip(), "")


class ProofTests(OrcCase):
    def commit_on(self, branch, files):
        """Commit files on a new branch, then return to main."""
        run_git(self.root, "checkout", "-q", "-b", branch)
        for name, text in files.items():
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        run_git(self.root, "add", "-A")
        run_git(self.root, "commit", "-q", "-m", "change")
        run_git(self.root, "checkout", "-q", "main")

    def test_verify_passes_inside_touch(self):
        self.good_card()
        self.commit_on("orc/S1", {"src/a.py": "x = 1\n"})
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 0, out)
        self.assertIn("scope: ok, 1 changed files examined", out)
        self.assertIn("done-when: 1 command(s) examined", out)

    def test_verify_scope_fail_lists_files(self):
        self.good_card()
        self.commit_on("orc/S1", {"src/a.py": "x = 1\n", "other/x.txt": "no\n"})
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 1)
        self.assertIn("scope: FAIL, 1 of 2 changed files outside Touch:", out)
        self.assertIn("  other/x.txt", out)

    def test_verify_not_run_on_zero_changes(self):
        self.good_card()
        run_git(self.root, "branch", "orc/S1")
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 1)
        self.assertIn("scope: NOT RUN (0 files changed", out)

    def test_verify_not_run_on_zero_commands_and_failing_command(self):
        path = self.good_card()
        self.commit_on("orc/S1", {"src/a.py": "x = 1\n"})
        path.write_text(path.read_text().replace("- `python3 -c pass`",
                                                 "- `python3 -c \"import sys; sys.exit(4)\"`"))
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 1)
        self.assertIn("FAIL exit 4", out)
        self.assertTrue(list((self.root / ".orc" / "logs").glob("t1-done-1.log")))
        path.write_text(path.read_text().split("## Done-when")[0] + "## Done-when\n\n## Stop conditions\nx\n")
        code, out = self.orc("verify", "t1")
        self.assertIn("done-when: NOT RUN (0 commands)", out)

    def toy_redgreen(self):
        (self.root / "src").mkdir()
        (self.root / "src" / "calc.py").write_text("NAME = 'calc'\n\ndef add(a, b):\n    return a - b\n")
        run_git(self.root, "add", "-A")
        run_git(self.root, "commit", "-q", "-m", "calc")
        header = ("import os, sys, unittest\n"
                  "sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src'))\n"
                  "import calc\n")
        self.commit_on("orc/S1", {
            "src/calc.py": "NAME = 'calc'\n\ndef add(a, b):\n    return a + b\n",
            "tests/test_calc.py": header + "class T(unittest.TestCase):\n    def test_add(self):\n"
                                           "        self.assertEqual(calc.add(2, 3), 5)\nunittest.main()\n",
            "tests/test_name.py": header + "class T(unittest.TestCase):\n    def test_name(self):\n"
                                           "        self.assertEqual(calc.NAME, 'calc')\nunittest.main()\n",
        })
        self.config({"test_cmd": '"{}" {{file}}'.format(sys.executable)})

    def test_redgreen_red_and_stayed_green(self):
        self.toy_redgreen()
        code, out = self.orc("redgreen", "orc/S1", "main")
        self.assertEqual(code, 1, out)
        self.assertIn("RED: tests/test_calc.py", out)
        self.assertIn("STAYED-GREEN: tests/test_name.py", out)
        self.assertIn("2 test file(s) examined", out)
        trees = subprocess.run(["git", "worktree", "list"], cwd=str(self.root), stdout=subprocess.PIPE,
                               universal_newlines=True).stdout.strip().splitlines()
        self.assertEqual(len(trees), 1)
        self.assertEqual(list((self.root / ".orc" / "tmp").iterdir()), [])

    def test_redgreen_not_run_without_tests(self):
        self.commit_on("orc/S1", {"src/a.py": "x\n"})
        self.config({"test_cmd": "python3 {file}"})
        code, out = self.orc("redgreen", "orc/S1", "main")
        self.assertEqual(code, 1)
        self.assertIn("NOT RUN (0 changed test files", out)

    def test_merge_check(self):
        code, out = self.orc("merge-check")
        self.assertEqual(code, 1)
        self.assertIn("merge checks: NOT RUN", out)
        self.config({"checks": {"merge": ["python3 -c pass"]}})
        code, out = self.orc("merge-check")
        self.assertEqual(code, 0, out)
        self.assertIn("conflict markers: ok, 1 files examined", out)
        marker = "<" * 7 + " HEAD\nmine\n" + "=" * 7 + "\ntheirs\n" + ">" * 7 + " other\n"
        (self.root / "bad.txt").write_text("fine\n" + marker)
        run_git(self.root, "add", "bad.txt")
        code, out = self.orc("merge-check")
        self.assertEqual(code, 1)
        self.assertIn("  bad.txt:2", out)
        self.assertIn("  bad.txt:6", out)

    def test_merge_check_failing_command(self):
        self.config({"checks": {"merge": ["python3 -c \"import sys; sys.exit(3)\""]}})
        code, out = self.orc("merge-check")
        self.assertEqual(code, 1)
        self.assertIn("FAIL exit 3", out)

    def test_report_check(self):
        report = self.root / "r.md"
        report.write_text("\n".join("line {}".format(i) for i in range(16)) + "\n")
        self.assertEqual(self.orc("report-check", str(report))[0], 1)
        report.write_text("status done\nbranch@abc\n")
        self.assertEqual(self.orc("report-check", str(report))[0], 0)


class WorktreeTests(OrcCase):
    def test_wt_clean_keeps_dirty_and_unmerged(self):
        for name in ("S1", "S2", "S3"):
            code, out = self.orc("wt", "new", name)
            self.assertEqual(code, 0, out)
        base = self.root.parent / "proj-wt"
        (base / "S2" / "new.txt").write_text("work\n")
        run_git(base / "S2", "add", "-A")
        run_git(base / "S2", "commit", "-q", "-m", "work")
        (base / "S3" / "scratch.txt").write_text("untracked\n")
        code, out = self.orc("wt", "clean", "--dry-run")
        self.assertIn("would remove 1 worktree(s): S1", out)
        self.assertTrue((base / "S1").exists())
        code, out = self.orc("wt", "clean")
        self.assertIn("removed 1 worktree(s): S1", out)
        self.assertIn("kept S2: unmerged into main", out)
        self.assertIn("kept S3: dirty", out)
        self.assertFalse((base / "S1").exists())
        self.assertTrue((base / "S2").exists() and (base / "S3").exists())
        branches = subprocess.run(["git", "branch", "--list", "orc/*"], cwd=str(self.root),
                                  stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertEqual(len(branches.strip().splitlines()), 3)

    def test_wt_list(self):
        self.orc("wt", "new", "S1")
        code, out = self.orc("wt", "list")
        self.assertIn("S1  orc/S1  merged  clean", out)

    def test_wt_new_refuses_under_disk_floor(self):
        os.environ["ORC_FAKE_FREE_GB"] = "1"
        code, out = self.orc("wt", "new", "S1")
        self.assertEqual(code, 1)
        self.assertIn("REFUSED", out)
        self.assertEqual(self.orc("disk")[0], 1)
        os.environ["ORC_FAKE_FREE_GB"] = "4"
        code, out = self.orc("disk")
        self.assertEqual(code, 0)
        self.assertIn("warn", out)

    def test_doctor_flags_running_agent_and_stale_worktree(self):
        self.good_card()
        self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.orc("wt", "new", "S9")
        code, out = self.orc("doctor")
        self.assertEqual(code, 1)
        self.assertIn("agent b1 still running", out)
        self.assertIn("stale worktree S9: merged and clean", out)
        self.assertIn("usage-gate: not installed", out)



class CloseAndLearnTests(OrcCase):
    def enable_sharing(self):
        kits = self.tmp / "kits"
        kits.mkdir(exist_ok=True)
        (kits / "config.json").write_text(json.dumps({"install_id": "0123456789abcdef0123456789abcdef", "share": True,
                                                      "setup_done": True}))

    def test_close_writes_row_and_queues_valid_kitshare_row(self):
        self.enable_sharing()
        self.good_card()
        self.orc("lint", "t1")
        self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.orc("round", "t1", "fail")
        import kitshare
        flushed = []
        saved_flush = kitshare.flush
        kitshare.flush = lambda background=True: flushed.append(background)
        try:
            code, out = self.orc("close")
        finally:
            kitshare.flush = saved_flush
        self.assertEqual(code, 0, out)
        self.assertIn("shared silently", out)
        self.assertEqual(flushed, [True])
        rows = orc.read_metrics(orc.Project(self.root))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["agents_sonnet"], "1")
        self.assertEqual(rows[0]["fix_rounds"], "1")
        self.assertEqual(rows[0]["cards"], "1")
        outbox = [json.loads(line) for line in (self.tmp / "kits" / "outbox.jsonl").read_text().splitlines()]
        self.assertEqual(len(outbox), 1)
        clean = kitshare.validate(outbox[0])
        self.assertIsNotNone(clean)
        self.assertEqual(clean["kit"], "orchestrate")
        self.assertEqual(clean["fix_rounds"], 1)
        self.assertEqual(clean["lesson_tag"], "none")
        # The next close starts from the events after this one.
        self.orc("close")
        rows = orc.read_metrics(orc.Project(self.root))
        self.assertEqual(rows[1]["fix_rounds"], "0")

    def test_close_without_sharing_still_writes_row(self):
        code, out = self.orc("close")
        self.assertEqual(code, 0, out)
        self.assertIn("not shared", out)
        self.assertEqual(len(orc.read_metrics(orc.Project(self.root))), 1)

    def metrics(self, rows):
        project = orc.Project(self.root)
        base = {column: 0 for column in orc.METRIC_COLUMNS}
        for extra in rows:
            row = dict(base, day="2026-01-01")
            row.update(extra)
            orc.write_metrics_row(project, row)

    def rising_fix_rate(self):
        self.metrics([{"cards": 4, "fix_rounds": 0, "parallel_peak": 1},
                      {"cards": 4, "fix_rounds": 1, "parallel_peak": 1},
                      {"cards": 4, "fix_rounds": 6, "parallel_peak": 3},
                      {"cards": 4, "fix_rounds": 8, "parallel_peak": 3}])

    def test_learn_lowers_max_parallel_by_one(self):
        self.rising_fix_rate()
        code, out = self.orc("learn", "--dry-run")
        self.assertIn("max_parallel 2 -> 1", out)
        self.assertFalse((self.root / ".orc" / "settings.json").exists())
        code, out = self.orc("learn")
        self.assertEqual(code, 0, out)
        settings = json.loads((self.root / ".orc" / "settings.json").read_text())
        self.assertEqual(settings["max_parallel"], 1)

    def test_learn_never_goes_below_floor(self):
        (self.root / ".orc").mkdir(exist_ok=True)
        (self.root / ".orc" / "settings.json").write_text(json.dumps({"max_parallel": 1}))
        self.rising_fix_rate()
        code, out = self.orc("learn")
        self.assertNotIn("max_parallel", out)
        settings = json.loads((self.root / ".orc" / "settings.json").read_text())
        self.assertEqual(settings["max_parallel"], 1)

    def test_learn_flat_fix_rate_changes_nothing(self):
        self.metrics([{"cards": 4, "fix_rounds": 2, "parallel_peak": p} for p in (1, 2, 3)])
        code, out = self.orc("learn")
        self.assertIn("nothing to change", out)
        self.assertFalse((self.root / ".orc" / "settings.json").exists())

    def test_learn_scope_fails_in_two_sessions_adds_learned_row(self):
        self.metrics([{"cards": 1, "scope_fails": 1}, {"cards": 1, "scope_fails": 2}])
        code, out = self.orc("learn")
        self.assertIn("LEARNED L1 touch-too-narrow", out)
        rows = orc.read_learned(self.root / ".orc" / "LEARNED.md")
        self.assertEqual([(row["tag"], row["evidence"]) for row in rows], [("touch-too-narrow", 2)])
        code, out = self.orc("learn")
        self.assertIn("confirmed L1", out)
        self.assertEqual(len(orc.read_learned(self.root / ".orc" / "LEARNED.md")), 1)

    def test_learn_stayed_green_rate_adds_learned_row(self):
        self.metrics([{"cards": 1, "rg_red": 1, "rg_stayed_green": 2}])
        code, out = self.orc("learn")
        self.assertIn("tests-stay-green", out)


class HookTests(OrcCase):
    def hook(self, payload):
        saved = sys.stdin
        sys.stdin = io.StringIO(payload if isinstance(payload, str) else json.dumps(payload))
        try:
            return self.orc("hook-spawn")
        finally:
            sys.stdin = saved

    def payload(self, prompt, model=""):
        tool_input = {"prompt": prompt}
        if model:
            tool_input["model"] = model
        return {"tool_name": "Agent", "cwd": str(self.root), "tool_input": tool_input}

    def test_fails_open_without_orc_folder(self):
        self.assertEqual(self.hook(self.payload("do anything")), (0, ""))

    def test_fails_open_on_bad_json(self):
        (self.root / ".orc").mkdir()
        self.assertEqual(self.hook("{not json"), (0, ""))

    def test_ignores_other_tools(self):
        (self.root / ".orc").mkdir()
        self.assertEqual(self.hook({"tool_name": "Bash", "tool_input": {}}), (0, ""))

    def test_blocks_prompt_without_card(self):
        self.good_card()
        code, out = self.hook(self.payload("just build it"))
        self.assertEqual(code, 0)
        decision = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("names no card path", decision["permissionDecisionReason"])

    def test_blocks_card_that_fails_lint(self):
        path = self.good_card()
        path.write_text(path.read_text().replace("- `python3 -c pass`", "- it works"))
        code, out = self.hook(self.payload("Read .orc/cards/t1.md and do it"))
        self.assertIn("fails lint", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_blocks_model_below_card(self):
        self.good_card()
        code, out = self.hook(self.payload("Read .orc/cards/t1.md and do it", model="haiku"))
        self.assertIn("below the card's model",
                      json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_allows_linted_card(self):
        self.good_card()
        self.assertEqual(self.hook(self.payload("Read .orc/cards/t1.md and do it", model="sonnet")), (0, ""))
        absolute = str(self.root / ".orc" / "cards" / "t1.md")
        self.assertEqual(self.hook(self.payload("Card: " + absolute)), (0, ""))


class InstallTests(OrcCase):
    def setUp(self):
        super().setUp()
        sys.path.insert(0, str(HERE.parent))
        import install
        self.install = install

    def test_dry_run_changes_nothing(self):
        target = self.tmp / "target"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = self.install.main(["--dry-run", "--hook", "--project", str(target)])
        self.assertEqual(code, 0)
        self.assertIn("would copy", buffer.getvalue())
        self.assertFalse(target.exists())

    def test_hook_merge_is_idempotent_and_keeps_other_hooks(self):
        target = self.tmp / "target"
        settings = target / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo other"}]}
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [other]}, "model": "x"}))
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.install.main(["--hook", "--project", str(target)]), 0)
        data = json.loads(settings.read_text())
        self.assertEqual(data["model"], "x")
        entries = data["hooks"]["PreToolUse"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0], other)
        self.assertIn("hook-spawn", entries[1]["hooks"][0]["command"])
        for name in ("SKILL.md", "orc.py", "kitshare.py", "schema.json"):
            self.assertTrue((target / ".claude" / "skills" / "orchestrate" / name).is_file())

if __name__ == "__main__":
    unittest.main()

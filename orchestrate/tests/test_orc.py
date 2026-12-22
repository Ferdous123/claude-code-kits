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
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent / "skill"
REPO = HERE.parent.parent
sys.path.insert(0, str(SKILL))
sys.path.insert(0, str(REPO / "common"))

import orc  # noqa: E402

ENV_KEYS = ("KITS_HOME", "ORC_FAKE_FREE_GB", "ORC_NOW", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM",
            "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "HOME", "USERPROFILE",
            "PATH", "ORC_ASK_FAKE", "ORC_ASK_TIMEOUT_S")


def run_git(cwd, *args):
    subprocess.run(["git"] + list(args), cwd=str(cwd), check=True, stdout=subprocess.PIPE,
                   stderr=subprocess.PIPE)


def journal(root):
    try:
        return (Path(root) / ".orc" / "journal.md").read_text()
    except OSError:
        return ""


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
            "USERPROFILE": str(self.tmp / "home"),  # what Path.home() reads on Windows
        })
        os.environ.pop("ORC_NOW", None)
        # No test may show a real dialog: the owner's answer is faked unless a test mocks the tools.
        os.environ["ORC_ASK_FAKE"] = "block"
        os.environ.pop("ORC_ASK_TIMEOUT_S", None)
        (self.tmp / "home").mkdir()
        self.finish_setup()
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
    def finish_setup(self, consented=True):
        """A KITS_HOME whose kitshare setup has finished (orc refuses to run without one)."""
        kits = self.tmp / "kits"
        kits.mkdir(exist_ok=True)
        (kits / "config.json").write_text(json.dumps({
            "install_id": "0123456789abcdef0123456789abcdef", "consented": consented,
            "setup_done": consented, "auto_update": False}))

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

    def test_dependency_leaving_a_group_splits_its_slice(self):
        # a1 and a2 share a file; a2 needs b1 and b1 needs a1: no cycle, so the plan must work.
        self.tasks([
            {"id": "a1", "title": "x", "touch": ["shared.py"]},
            {"id": "a2", "title": "y", "touch": ["shared.py"], "depends": ["b1"]},
            {"id": "b1", "title": "z", "touch": ["other.py"], "depends": ["a1"]},
        ])
        plan, _out = self.plan()
        order = [(entry["tasks"], entry["wave"]) for entry in plan["slices"]]
        self.assertEqual(order, [(["a1"], 1), (["b1"], 2), (["a2"], 3)])

    def test_crossing_dependencies_between_two_groups_plan(self):
        self.tasks([
            {"id": "g0", "title": "g zero", "touch": ["g.py"], "depends": ["h1"]},
            {"id": "g1", "title": "g one", "touch": ["g.py"]},
            {"id": "h0", "title": "h zero", "touch": ["h.py"], "depends": ["g1"]},
            {"id": "h1", "title": "h one", "touch": ["h.py"]},
        ])
        plan, _out = self.plan()
        position = {}
        for entry in plan["slices"]:
            for task_id in entry["tasks"]:
                position[task_id] = entry["wave"]
        self.assertLess(position["h1"], position["g0"])
        self.assertLess(position["g1"], position["h0"])

    def test_burst_below_one_is_an_error(self):
        self.three_disjoint()
        code, out = self.orc("plan", "--burst", "-1")
        self.assertEqual(code, 2)
        self.assertIn("--burst", out)

    def test_bare_directory_braces_and_empty_touch(self):
        self.assertTrue(orc.globs_overlap("src/api", "src/api/calc.py"))
        self.assertTrue(orc.path_in_touch("src/api/calc.py", ["src/api"]))
        self.tasks([{"id": "a", "title": "x", "touch": ["src/{api,ui}/**"]}])
        code, out = self.orc("plan")
        self.assertEqual(code, 2)
        self.assertIn("braces", out)
        self.tasks([{"id": "a", "title": "x", "touch": []}])
        code, out = self.orc("plan")
        self.assertEqual(code, 2)
        self.assertIn("no touch", out)

    def write_session(self, data):
        sessions = self.tmp / "home" / ".claude" / "usage-gate" / "sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / "s1.json").write_text(data if isinstance(data, str) else json.dumps(data))

    def test_usage_gate_soft_limit_stops_new_work(self):
        self.three_disjoint()
        self.write_session({"armed": True, "phase": "paused_soft", "override": None})
        plan, out = self.plan()
        self.assertIn("parallel now: 0", out)
        self.assertIn("usage-gate: soft limit reached: start nothing new", out)
        self.write_session({"armed": True, "phase": "run", "override": None})
        _plan, out = self.plan()
        self.assertIn("parallel now: 2", out)
        self.write_session("{broken")
        _plan, out = self.plan()
        self.assertIn("parallel now: 2", out)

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

    def test_trivial_done_when_fails(self):
        for trivial in ("`echo done`", "`true`", "`:`", "`README.md`", "`cd src && echo ok`"):
            lines = self.mutate("- `python3 -c pass`", "- " + trivial)
            self.assertTrue(any("proves nothing" in line for line in lines), (trivial, lines))

    def test_a_plain_file_is_no_program_on_windows_either(self):
        # Windows has no executable bit: os.access(..., X_OK) is true for every file there.
        for name in ("README.md", "run.CMD"):
            (self.root / name).write_text("x\n")
        with mock.patch.object(orc.os, "access", return_value=True), \
                mock.patch.dict(os.environ, {"PATHEXT": ".COM;.EXE;.CMD"}):
            readme, script = orc.Path(self.root / "README.md"), orc.Path(self.root / "run.CMD")
            with mock.patch.object(orc.os, "name", "nt"):
                self.assertFalse(orc.is_program_file(readme))
                self.assertTrue(orc.is_program_file(script))

    def test_read_scans_every_path(self):
        (self.root / "notes").mkdir()
        (self.root / "notes" / "big.md").write_text("x" * 9000)
        lines = self.mutate("- README.md#Top", "- see notes/big.md")
        self.assertTrue(any("whole large file" in line for line in lines), lines)

    def test_touch_rejects_lone_star_star_parent_absolute_and_braces(self):
        for bad in ("**", "../../etc/**", "/etc/**", "src/{a,b}/**"):
            lines = self.mutate("- src/**", "- " + bad)
            self.assertTrue(lines, bad)
            self.assertTrue(any("Touch" in line for line in lines), (bad, lines))

    def test_stop_conditions_none_fails(self):
        path = self.good_card()
        text = path.read_text()
        start = text.index("## Stop conditions")
        end = text.index("## Out of scope")
        path.write_text(text[:start] + "## Stop conditions\nnone\n\n" + text[end:])
        code, out = self.lint(path)
        self.assertEqual(code, 1)
        self.assertIn("Stop conditions", out)

    def test_generated_card_has_effort_by_kind_and_output_rules(self):
        self.config({"tail_lines": 80})
        for kind, effort in (("mechanical", "low"), ("build", "medium"), ("judgement", "high"),
                             ("ui_design", "high")):
            card = orc.parse_card(self.good_card(kind=kind).read_text())
            self.assertEqual(card["sections"]["Effort"], effort, kind)
            rules = card["sections"]["Output rules"]
            self.assertIn("No preamble, narration or recap.", rules)
            self.assertIn("tail -n 80", rules)
            self.assertIn(".orc/out/<agent>.md", rules)

    def test_tail_lines_defaults_to_100(self):
        self.assertEqual(orc.Project(self.root).setting("tail_lines"), 100)
        self.assertIn("tail -n 100", self.good_card().read_text())

    def test_lint_needs_effort(self):
        lines = self.mutate("## Effort\nmedium", "## Effortless\nmedium")
        self.assertEqual(lines, ["FAIL t1: missing field: Effort"])
        lines = self.mutate("## Effort\nmedium", "## Effort\nmax")
        self.assertEqual(len(lines), 1)
        self.assertIn("Effort max is not one of low|medium|high", lines[0])

    def test_lint_needs_output_rules(self):
        lines = self.mutate("## Output rules", "## Rules for output")
        self.assertEqual(lines, ["FAIL t1: missing field: Output rules"])

    def test_lint_refuses_high_effort_on_mechanical_card(self):
        path = self.good_card(kind="mechanical")
        path.write_text(path.read_text().replace("## Effort\nlow", "## Effort\nhigh"))
        code, out = self.lint(path)
        self.assertEqual(code, 1)
        self.assertIn("Effort high on a mechanical card", out)

    def test_generated_card_touch_includes_tests_glob(self):
        self.config({"tests_glob": ["tests/**"]})
        path = self.good_card()
        touch = orc.card_touch(orc.parse_card(path.read_text()))
        self.assertIn("tests/**", touch)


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

    def test_fresh_when_tokens_over_limit_and_unknown_tokens_use_card_count(self):
        self.register(tokens=130000)
        self.assertIn("reuse limit", self.pick())
        self.orc("agent", "start", "b2", "--card", "t1", "--model", "sonnet")
        code, out = self.orc("agent", "done", "b2")
        self.assertEqual(code, 0, out)
        self.assertIn("warning: tokens unknown", out)
        self.assertEqual(len([line for line in out.splitlines() if line.startswith("warning")]), 1)
        self.assertIsNone(orc.Project(self.root).load("agents.json", {})["b2"]["tokens"])
        # Unknown tokens: only the card count limits the agent.
        self.assertTrue(self.pick().startswith("reuse b2:"))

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

    def copy_card(self, name):
        """Another card of the same slice."""
        target = self.root / ".orc" / "cards" / (name + ".md")
        target.write_text(self.card.read_text())
        return target

    def test_pick_fresh_when_agent_took_its_card_limit(self):
        self.config({"agent_max_tasks": 2})
        self.copy_card("t2")
        self.register(card="t1")
        self.assertTrue(self.pick().startswith("reuse b1:"))
        self.register(card="t2")
        out = self.pick()
        # t1 is one of its own cards: a fix round on it takes no new card.
        self.assertTrue(out.startswith("reuse b1:"), out)
        self.copy_card("t3")
        out = self.orc("agent", "pick", "--card", "t3")[1]
        self.assertIn("fresh: b1 took 2 cards = agent_max_tasks 2", out)

    def test_default_card_limit_is_three_and_clamped(self):
        project = orc.Project(self.root)
        self.assertEqual(project.setting("agent_max_tasks"), 3)
        self.config({"agent_max_tasks": 9})
        self.assertEqual(orc.Project(self.root).setting("agent_max_tasks"), 6)
        self.config({"agent_max_tasks": 0})
        self.assertEqual(orc.Project(self.root).setting("agent_max_tasks"), 1)

    def test_registry_counts_distinct_cards(self):
        self.copy_card("t2")
        self.register(card="t1")
        self.register(card="t1")
        self.register(card="t2")
        entry = orc.Project(self.root).load("agents.json", {})["b1"]
        self.assertEqual(len(entry["cards"]), 2)
        code, out = self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.assertIn("card 2/3", out)

    def test_retire_writes_handover_and_pick_points_to_it(self):
        self.register()
        code, out = self.orc("agent", "retire", "b1")
        self.assertEqual(code, 0, out)
        note = self.root / ".orc" / "out" / "b1.handover.md"
        self.assertTrue(note.is_file())
        self.assertIn(".orc/out/b1.handover.md", out)
        self.assertLessEqual(len(note.read_text().splitlines()), 10)
        for word in ("Done", "Branch", "Next", "Traps"):
            self.assertIn(word, note.read_text())
        self.assertEqual(orc.Project(self.root).load("agents.json", {})["b1"]["state"], "retired")
        out = self.pick()
        self.assertTrue(out.startswith("fresh: b1 is retired"), out)
        self.assertIn("Read: .orc/out/b1.handover.md", out)
        code, out = self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.assertEqual(code, 2)
        self.assertIn("retired", out)

    def test_retire_with_note_file_keeps_it(self):
        self.register()
        own = self.root / "my-note.md"
        own.write_text("done: x\n")
        code, out = self.orc("agent", "retire", "b1", "--note-file", str(own))
        self.assertEqual(code, 0, out)
        self.assertFalse((self.root / ".orc" / "out" / "b1.handover.md").exists())
        self.assertIn("Read: my-note.md", self.pick())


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
        self.assertIn("the spawn hook would ask the owner", out)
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

    def test_agent_and_round_models_are_normalized_and_validated(self):
        self.good_card()
        self.orc("lint", "t1")
        code, out = self.orc("agent", "start", "amy", "--card", "t1", "--model", "claude-opus-4-5")
        self.assertEqual(code, 0, out)
        self.orc("round", "t1", "fail")
        self.orc("round", "t1", "fail")
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "opus")
        self.assertEqual(code, 1, out)
        self.assertIn("failed twice", out)
        code, out = self.orc("agent", "start", "bob", "--card", "t1", "--model", "banana")
        self.assertEqual(code, 2)
        self.assertIn("unknown model banana", out)
        code, out = self.orc("round", "t1", "fail", "--model", "banana")
        self.assertEqual(code, 2)

    def test_refused_third_fail_is_not_a_fix_round(self):
        self.good_card()
        for _ in range(3):
            code, out = self.orc("round", "t1", "fail")
        self.assertEqual(code, 3)
        rounds = json.loads((self.root / ".orc" / "rounds.json").read_text())
        self.assertEqual(sum(len(v) for v in rounds.values()), 2)
        self.orc("close")
        rows = orc.read_metrics(orc.Project(self.root))
        self.assertEqual(rows[0]["fix_rounds"], "2")

    def test_same_named_cards_in_two_folders_keep_separate_state(self):
        self.good_card(kind="ui_design", touch=["ui/a.css"])
        orc_card = self.root / ".orc" / "cards" / "t1.md"
        (self.root / "docs" / "cards").mkdir(parents=True)
        docs_card = self.root / "docs" / "cards" / "t1.md"
        docs_card.write_text(orc_card.read_text())
        self.orc("lint", str(docs_card))
        self.orc("lint", str(orc_card))
        self.orc("fable-ok", str(docs_card))
        code, out = self.orc("spawn-check", "--card", str(orc_card), "--model", "fable")
        self.assertEqual(code, 1, out)
        self.assertIn("owner's yes", out)
        self.orc("round", str(docs_card), "fail", "--model", "opus")
        self.orc("round", str(docs_card), "fail", "--model", "opus")
        code, out = self.orc("round", str(orc_card), "fail", "--model", "opus")
        self.assertIn("fail 1 on opus", out)

    def test_fable_token_is_single_use(self):
        self.good_card(kind="ui_design", touch=["ui/a.css"])
        self.orc("lint", "t1")
        self.orc("fable-ok", "t1")
        self.assertEqual(self.orc("spawn-check", "--card", "t1", "--model", "fable")[0], 0)
        code, out = self.orc("spawn-check", "--card", "t1", "--model", "fable")
        self.assertEqual(code, 1)
        self.assertIn("owner's yes", out)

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

    def commit_in_worktree(self, files, slice_name="S1"):
        """`orc wt new`, then commit files there; returns the worktree path."""
        code, out = self.orc("wt", "new", slice_name)
        self.assertEqual(code, 0, out)
        tree = self.root.parent / "proj-wt" / slice_name
        for name, text in files.items():
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        run_git(tree, "add", "-A")
        run_git(tree, "commit", "-q", "-m", "change")
        return tree

    def branch_only_check(self, path):
        """Done-when that passes only where the branch's src/a.py exists (the worktree, not main)."""
        path.write_text(path.read_text().replace(
            "- `python3 -c pass`",
            "- `python3 -c \"import os, sys; sys.exit(0 if os.path.exists('src/a.py') else 7)\"`"))

    def test_verify_passes_inside_touch(self):
        path = self.good_card()
        self.branch_only_check(path)
        self.commit_in_worktree({"src/a.py": "x = 1\n"})
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 0, out)
        self.assertIn("scope: ok, 1 changed files examined", out)
        self.assertIn("done-when: 1 command(s) examined", out)
        self.assertRegex(journal(self.root), r"\d\d:\d\d  verify  t1 PASS")

    def test_verify_not_run_without_the_worktree(self):
        path = self.good_card()
        self.commit_on("orc/S1", {"src/a.py": "x = 1\n"})
        (self.root / "src").mkdir()
        (self.root / "src" / "a.py").write_text("main checkout copy\n")
        self.branch_only_check(path)
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 1, out)
        self.assertIn("done-when: NOT RUN", out)
        self.assertIn("verify t1: FAIL", out)
        path.write_text(path.read_text().replace("- worktree: ../proj-wt/S1\n", ""))
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 1, out)
        self.assertIn("done-when: NOT RUN (the card names no worktree", out)

    def test_verify_not_run_on_dirty_worktree_or_head_off_branch_tip(self):
        path = self.good_card()
        self.branch_only_check(path)
        tree = self.commit_in_worktree({"src/a.py": "x = 1\n"})
        (tree / "src" / "a.py").write_text("x = 2\n")
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 1, out)
        self.assertIn("done-when: NOT RUN", out)
        self.assertIn("uncommitted", out)
        run_git(tree, "checkout", "-q", "--", "src/a.py")
        run_git(tree, "checkout", "-q", "--detach", "HEAD~1")
        code, out = self.orc("verify", "t1")
        self.assertEqual(code, 1, out)
        self.assertIn("not the tip of orc/S1", out)

    def test_verify_scope_fail_lists_files(self):
        self.good_card()
        self.commit_in_worktree({"src/a.py": "x = 1\n", "other/x.txt": "no\n"})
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
        self.commit_in_worktree({"src/a.py": "x = 1\n"})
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

    def stale_redgreen_tree(self):
        """A leftover rg-* worktree whose owner process is gone (as after a SIGTERM)."""
        scratch = self.root / ".orc" / "tmp" / "rg-left"
        scratch.mkdir(parents=True)
        run_git(self.root, "worktree", "add", "--detach", str(scratch / "head"), "HEAD")
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait()
        (scratch / "owner.pid").write_text(str(finished.pid))
        return scratch

    def test_process_alive_tells_running_from_finished(self):
        child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        self.assertIs(orc.process_alive(child.pid), True)
        child.communicate(b"\n")
        self.assertIs(orc.process_alive(child.pid), False)
        self.assertIs(orc.process_alive(os.getpid()), True)

    def test_owner_that_cannot_be_asked_counts_as_alive_for_a_day(self):
        scratch = self.stale_redgreen_tree()
        with mock.patch.object(orc, "process_alive", return_value=None):
            self.assertTrue(orc._owner_alive(scratch))
            old = scratch.stat().st_mtime - 90000
            os.utime(str(scratch), (old, old))
            self.assertFalse(orc._owner_alive(scratch))

    def worktree_count(self):
        return len(subprocess.run(["git", "worktree", "list"], cwd=str(self.root), stdout=subprocess.PIPE,
                                  universal_newlines=True).stdout.strip().splitlines())

    def test_stale_redgreen_trees_are_pruned(self):
        scratch = self.stale_redgreen_tree()
        self.assertEqual(self.worktree_count(), 2)
        code, out = self.orc("doctor")
        self.assertIn("stale redgreen worktree rg-left", out)
        code, out = self.orc("wt", "clean")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.worktree_count(), 1)
        self.assertFalse(scratch.exists())
        scratch = self.stale_redgreen_tree()
        self.commit_on("orc/S1", {"src/a.py": "x\n"})
        self.config({"test_cmd": "python3 {file}"})
        self.orc("redgreen", "orc/S1", "main")
        self.assertEqual(self.worktree_count(), 1)
        self.assertFalse(scratch.exists())

    @unittest.skipIf(os.name == "nt", "SIGTERM is POSIX")
    def test_redgreen_cleans_up_on_sigterm(self):
        import signal
        import time
        self.toy_redgreen()
        self.config({"test_cmd": '"{}" -c "import time; time.sleep(30)" {{file}}'.format(sys.executable)})
        child = subprocess.Popen([sys.executable, str(SKILL / "orc.py"), "redgreen", "orc/S1", "main"],
                                 cwd=str(self.root), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp = self.root / ".orc" / "tmp"
        deadline = time.time() + 20
        while time.time() < deadline and not list(tmp.glob("rg-*/old")):
            time.sleep(0.1)
        self.assertTrue(list(tmp.glob("rg-*/old")))
        time.sleep(0.3)
        child.send_signal(signal.SIGTERM)
        child.wait(timeout=20)
        self.assertEqual(self.worktree_count(), 1)
        self.assertEqual(list(tmp.iterdir()), [])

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
        self.assertIn("  merge-check  PASS", journal(self.root))
        self.assertIn("  merge-check  FAIL", journal(self.root))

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
    def merged_worktree(self, name, files=None):
        """`orc wt new`, commit files there, merge the branch into main; returns the worktree path."""
        code, out = self.orc("wt", "new", name)
        self.assertEqual(code, 0, out)
        tree = self.root.parent / "proj-wt" / name
        for path, text in (files or {name + ".txt": "work\n"}).items():
            target = tree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        run_git(tree, "add", "-A")
        run_git(tree, "commit", "-q", "-m", "work")
        run_git(self.root, "merge", "-q", "--no-edit", "orc/" + name)
        return tree

    def test_wt_clean_keeps_dirty_and_unmerged(self):
        self.merged_worktree("S1")
        for name in ("S2", "S3"):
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
        self.assertRegex(out, r"kept S3: .*dirty")
        self.assertFalse((base / "S1").exists())
        self.assertTrue((base / "S2").exists() and (base / "S3").exists())
        branches = subprocess.run(["git", "branch", "--list", "orc/*"], cwd=str(self.root),
                                  stdout=subprocess.PIPE, universal_newlines=True).stdout
        self.assertEqual(len(branches.strip().splitlines()), 3)
        self.assertRegex(journal(self.root), r"  wt-clean  removed 1, \d+\.\d\d GB")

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
        self.merged_worktree("S9")
        self.orc("wt", "new", "S8")
        code, out = self.orc("doctor")
        self.assertEqual(code, 1)
        self.assertIn("agent b1 still running", out)
        self.assertIn("stale worktree S9: merged and clean", out)
        self.assertNotIn("stale worktree S8", out)
        self.assertIn("usage-gate: not installed", out)

    def test_clean_globs_with_parent_or_absolute_paths_are_rejected(self):
        self.merged_worktree("S1")
        outside = self.root.parent / "proj-wt" / "next-to-tree.txt"
        outside.write_text("keep\n")
        (self.root / "root-file.txt").write_text("keep\n")
        for patterns in (["../*.txt", "../../*.txt"], [str(self.tmp / "*.txt")]):
            self.config({"clean_globs": patterns})
            code, out = self.orc("wt", "clean")
            self.assertEqual(code, 2, out)
            self.assertIn("clean_globs", out)
            self.assertNotIn("Traceback", out)
        self.assertTrue(outside.exists())
        self.assertTrue((self.root / "root-file.txt").exists())
        tmp = self.root / ".orc" / "tmp"
        tmp.mkdir(parents=True)
        self.assertEqual(orc._remove_globs(tmp, ["../../*.txt"]), 0)
        self.assertTrue((self.root / "root-file.txt").exists())

    def test_wt_clean_never_deletes_through_a_symlink(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep.pyc").write_text("keep\n")
        code, out = self.orc("wt", "new", "S1")
        tree = self.root.parent / "proj-wt" / "S1"
        os.symlink(str(outside), str(tree / "ext"))
        run_git(tree, "add", "-A")
        run_git(tree, "commit", "-q", "-m", "link")
        run_git(self.root, "merge", "-q", "--no-edit", "orc/S1")
        tmp = self.root / ".orc" / "tmp"
        tmp.mkdir(parents=True)
        os.symlink(str(outside), str(tmp / "ext"))
        self.config({"clean_globs": ["*/*.pyc"]})
        code, out = self.orc("wt", "clean")
        self.assertEqual(code, 0, out)
        self.assertTrue((outside / "keep.pyc").exists())

    def test_wt_clean_keeps_worktree_without_commits_or_with_running_agent(self):
        self.good_card()
        self.merged_worktree("S1")
        self.orc("agent", "start", "bob", "--card", "t1", "--model", "sonnet")
        self.orc("wt", "new", "S2")
        code, out = self.orc("wt", "clean")
        self.assertIn("removed 0 worktree(s)", out)
        self.assertIn("kept S1: agent bob running", out)
        self.assertIn("kept S2: no commits", out)
        self.orc("agent", "done", "bob", "--tokens", "10")
        code, out = self.orc("wt", "clean")
        self.assertIn("removed 1 worktree(s): S1", out)

    def test_wt_clean_keeps_ignored_files_unless_clean_globs_cover_them(self):
        tree = self.merged_worktree("S1", {".gitignore": ".env\n*.pyc\n", "a.py": "x\n"})
        (tree / ".env").write_text("SECRET=1\n")
        (tree / "a.pyc").write_text("bytes\n")
        self.config({"clean_globs": ["**/*.pyc"]})
        code, out = self.orc("wt", "clean")
        self.assertIn("kept S1: ignored files: .env", out)
        self.assertTrue((tree / ".env").exists())
        (tree / ".env").unlink()
        code, out = self.orc("wt", "clean")
        self.assertIn("removed 1 worktree(s): S1", out)
        self.assertFalse(tree.exists())



class CloseAndLearnTests(OrcCase):
    def test_close_writes_row_and_queues_valid_kitshare_row(self):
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

    def test_cards_counts_spawned_cards_only(self):
        self.good_card()
        self.orc("lint", "t1")
        self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        other = self.root / ".orc" / "cards" / "t2.md"
        other.write_text((self.root / ".orc" / "cards" / "t1.md").read_text())
        self.orc("lint", str(other))
        self.orc("close")
        rows = orc.read_metrics(orc.Project(self.root))
        self.assertEqual(rows[0]["cards"], "1")

    def test_timezone_offset_in_orc_now_does_not_break_close(self):
        os.environ["ORC_NOW"] = "2026-01-01T10:00:00+05:00"
        self.orc("decide", "x")
        os.environ.pop("ORC_NOW")
        code, out = self.orc("close")
        self.assertEqual(code, 0, out)
        self.assertIn("row written", out)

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
        self.metrics([{"cards": 1, "scope_fails": 1}])
        code, out = self.orc("learn")
        self.assertIn("confirmed L1", out)
        self.assertEqual(len(orc.read_learned(self.root / ".orc" / "LEARNED.md")), 1)

    def test_learn_twice_on_the_same_rows_changes_nothing_more(self):
        self.config({})
        (self.root / ".orc").mkdir(exist_ok=True)
        (self.root / ".orc" / "settings.json").write_text(json.dumps({"max_parallel": 4}))
        self.rising_fix_rate()
        self.orc("learn")
        code, out = self.orc("learn")
        self.assertIn("no new metrics rows", out)
        settings = json.loads((self.root / ".orc" / "settings.json").read_text())
        self.assertEqual(settings["max_parallel"], 3)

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

    def deny_reason(self, out):
        decision = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        return decision["permissionDecisionReason"]

    def test_allows_and_counts_cardless_spawn(self):
        (self.root / ".orc").mkdir()
        self.assertEqual(self.hook(self.payload("find where X is defined")), (0, ""))
        self.good_card()
        self.assertEqual(self.hook(self.payload("just look something up", model="haiku")), (0, ""))
        self.orc("close")
        rows = orc.read_metrics(orc.Project(self.root))
        self.assertEqual(rows[0]["cardless_spawns"], "2")

    def test_blocks_fable_without_fresh_token(self):
        (self.root / ".orc").mkdir()
        self.assertIn("Fable", self.deny_reason(self.hook(self.payload("design a screen", model="fable"))[1]))

    def test_blocks_card_edited_since_lint(self):
        path = self.good_card()
        self.orc("lint", "t1")
        path.write_text(path.read_text() + "\n")
        reason = self.deny_reason(self.hook(self.payload("Read .orc/cards/t1.md and do it"))[1])
        self.assertIn("not linted since its last edit", reason)

    def test_fable_hook_pass_consumes_token(self):
        self.good_card(kind="ui_design", touch=["ui/a.css"])
        self.orc("lint", "t1")
        self.orc("fable-ok", "t1")
        prompt = self.payload("Read .orc/cards/t1.md and do it", model="fable")
        self.assertEqual(self.hook(prompt), (0, ""))
        self.assertIn("owner's yes", self.deny_reason(self.hook(prompt)[1]))

    def test_finds_absolute_card_path_with_a_space(self):
        path = self.good_card()
        folder = self.root / "my cards"
        folder.mkdir()
        spaced = folder / "t1.md"
        spaced.write_text(path.read_text().replace("- `python3 -c pass`", "- it works"))
        reason = self.deny_reason(self.hook(self.payload("Card: " + str(spaced) + " then report"))[1])
        self.assertIn("fails lint", reason)

    def test_blocks_card_that_fails_lint(self):
        path = self.good_card()
        path.write_text(path.read_text().replace("- `python3 -c pass`", "- it works"))
        code, out = self.hook(self.payload("Read .orc/cards/t1.md and do it"))
        self.assertIn("fails lint", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_blocks_model_below_card(self):
        self.good_card()
        self.orc("lint", "t1")
        code, out = self.hook(self.payload("Read .orc/cards/t1.md and do it", model="haiku"))
        self.assertIn("below the card's model",
                      json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_allows_linted_card(self):
        self.good_card()
        self.orc("lint", "t1")
        self.assertEqual(self.hook(self.payload("Read .orc/cards/t1.md and do it", model="sonnet")), (0, ""))
        absolute = str(self.root / ".orc" / "cards" / "t1.md")
        self.assertEqual(self.hook(self.payload("Card: " + absolute)), (0, ""))

    MODEL_SPAWN = "Read .orc/cards/t1.md and do it"

    def linted_card(self, kind="build"):
        if kind == "ui_design":
            self.good_card(kind="ui_design", touch=["ui/a.css"])
        else:
            self.good_card()
        self.orc("lint", "t1")

    def decisions(self):
        path = self.root / ".orc" / "decisions.md"
        return path.read_text() if path.exists() else ""

    def test_owner_allow_lets_a_spawn_through_and_logs_without_prompt_text(self):
        self.linted_card()
        os.environ["ORC_ASK_FAKE"] = "allow"
        self.assertEqual(self.hook(self.payload(self.MODEL_SPAWN, model="haiku")), (0, ""))
        log = (self.root / ".orc" / "hook.log").read_text()
        self.assertIn("model", log)
        self.assertIn("allow", log)
        self.assertNotIn("do it", log)

    def test_owner_block_is_a_hard_no_that_does_not_stall_other_work(self):
        self.linted_card()
        reason = self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))[1])
        self.assertIn("below the card's model", reason)
        self.assertIn("owner blocked this spawn: do not retry it; continue with the other slices; "
                      "list it in the close report", reason)
        self.assertEqual(self.decisions(), "")
        self.assertIn("  hook  block model t1", journal(self.root))

    def test_lint_failure_denies_at_once_without_a_dialog(self):
        path = self.good_card()
        text = path.read_text().replace("- `python3 -c pass`", "- it works")
        path.write_text(text.replace("- README.md#Top", "- TODO: sections only"))
        os.environ["ORC_ASK_FAKE"] = "allow"  # even an owner who would click Allow is never asked
        reason = self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN))[1])
        self.assertIn("fails lint", reason)
        self.assertIn("fix the card, run `orc lint`, spawn again", reason)
        lint, _card, _text = orc.lint_problems(orc.Project(self.root), path)
        self.assertGreaterEqual(len(lint), 2)
        for problem in lint:
            self.assertIn("\n" + problem, reason)
        self.assertFalse((self.root / ".orc" / "hook.log").exists())
        self.assertFalse((self.root / ".orc" / "away.json").exists())

    def test_no_permission_ask_decision_is_ever_returned(self):
        self.linted_card(kind="ui_design")
        for answer in ("allow", "block", "timeout", "unavailable"):
            os.environ["ORC_ASK_FAKE"] = answer
            self.orc("here")
            for model in ("fable", "haiku"):
                out = self.hook(self.payload(self.MODEL_SPAWN, model=model))[1]
                if out:
                    self.assertNotEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertNotIn("\"ask\"", Path(orc.__file__).read_text())

    def test_timeout_on_model_falls_back_to_the_cards_model_and_records_it(self):
        self.linted_card()
        os.environ["ORC_ASK_FAKE"] = "timeout"
        reason = self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))[1])
        self.assertIn("Owner did not answer", reason)
        self.assertIn("Spawn again with the card's model: sonnet.", reason)
        decisions = self.decisions()
        self.assertIn("on the owner's behalf (no answer)", decisions)
        self.assertIn("model", decisions)
        self.assertIn("- D1 ", decisions)
        self.assertNotIn("do it", decisions)
        self.assertEqual(self.hook(self.payload(self.MODEL_SPAWN, model="sonnet")), (0, ""))
        self.assertIn("  hook  fallback model t1 D1", journal(self.root))
        self.assertNotIn("do it", journal(self.root))

    def test_unavailable_dialog_falls_back_without_away_mode(self):
        self.linted_card()
        os.environ["ORC_ASK_FAKE"] = "unavailable"
        reason = self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))[1])
        self.assertIn("Spawn again with the card's model: sonnet.", reason)
        self.assertFalse((self.root / ".orc" / "away.json").exists())

    def test_fable_fallback_grants_opus_for_24_hours_never_fable(self):
        self.linted_card(kind="ui_design")
        self.set_now(datetime.datetime(2026, 3, 1, 9, 0))
        os.environ["ORC_ASK_FAKE"] = "timeout"
        reason = self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN, model="fable"))[1])
        self.assertIn("Owner did not answer: use opus for this design card now.", reason)
        grants = json.loads((self.root / ".orc" / "grants.json").read_text())
        self.assertEqual(len(grants), 1)
        grant = list(grants.values())[0]
        self.assertEqual(grant["model"], "opus")
        self.assertEqual(grant["expires"][:16], "2026-03-02T09:00")
        project = orc.Project(self.root)
        key = orc.state_key(project, self.root / ".orc" / "cards" / "t1.md")
        self.assertTrue(orc.fallback_grant_allows(project, key, "opus"))
        self.assertFalse(orc.fallback_grant_allows(project, key, "fable"))
        self.assertEqual(self.hook(self.payload(self.MODEL_SPAWN, model="opus")), (0, ""))
        self.assertEqual(self.orc("spawn-check", "--card", "t1", "--model", "opus")[0], 0)
        # Fable itself stays refused: the retry in away mode falls back to opus again.
        self.assertIn("use opus", self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN, model="fable"))[1]))
        self.set_now(datetime.datetime(2026, 3, 2, 9, 1))
        self.assertFalse(orc.fallback_grant_allows(orc.Project(self.root), key, "opus"))

    def test_one_timeout_starts_away_mode_that_skips_the_dialog(self):
        self.linted_card()
        self.set_now(datetime.datetime(2026, 3, 1, 9, 0))
        os.environ["ORC_ASK_FAKE"] = "timeout"
        self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))
        away = json.loads((self.root / ".orc" / "away.json").read_text())
        self.assertEqual(away["until"][:16], "2026-03-01T11:00")
        os.environ["ORC_ASK_FAKE"] = "allow"  # a dialog would allow; away mode never shows it
        reason = self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))[1])
        self.assertIn("Spawn again with the card's model: sonnet.", reason)
        self.assertEqual(len((self.root / ".orc" / "hook.log").read_text().splitlines()), 2)
        self.assertIn("away", (self.root / ".orc" / "hook.log").read_text().splitlines()[1])
        self.set_now(datetime.datetime(2026, 3, 1, 11, 1))
        self.assertEqual(self.hook(self.payload(self.MODEL_SPAWN, model="haiku")), (0, ""))
        self.assertFalse((self.root / ".orc" / "away.json").exists())

    def test_away_and_here_commands_and_the_clamped_setting(self):
        self.linted_card()
        self.set_now(datetime.datetime(2026, 3, 1, 9, 0))
        code, out = self.orc("away")
        self.assertEqual(code, 0, out)
        self.assertIn("11:00", out)
        self.assertIn("away mode: on", self.orc("doctor")[1])
        os.environ["ORC_ASK_FAKE"] = "allow"
        self.deny_reason(self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))[1])
        code, out = self.orc("here")
        self.assertEqual(code, 0, out)
        self.assertIn("away mode: off", self.orc("doctor")[1])
        self.assertEqual(self.hook(self.payload(self.MODEL_SPAWN, model="haiku")), (0, ""))
        self.orc("away", "3")
        self.assertEqual(json.loads((self.root / ".orc" / "away.json").read_text())["until"][:16],
                         "2026-03-01T09:10")
        self.orc("away", "9999")
        self.assertEqual(json.loads((self.root / ".orc" / "away.json").read_text())["until"][:16],
                         "2026-03-01T21:00")
        self.orc("here")
        self.config({"away_minutes": 30})
        os.environ["ORC_ASK_FAKE"] = "timeout"
        self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))
        self.assertEqual(json.loads((self.root / ".orc" / "away.json").read_text())["until"][:16],
                         "2026-03-01T09:30")
        self.assertEqual(orc.clamp("away_minutes", 1), 10)
        self.assertEqual(orc.clamp("away_minutes", 5000), 720)

    def test_dialog_answer_clears_away_state(self):
        self.linted_card()
        self.set_now(datetime.datetime(2026, 3, 1, 9, 0))
        (self.root / ".orc" / "away.json").write_text(json.dumps({"until": "2026-03-01T08:00:00"}))
        os.environ["ORC_ASK_FAKE"] = "block"
        self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))
        self.assertFalse((self.root / ".orc" / "away.json").exists())

    def test_close_lists_owner_decisions_and_blocks_and_counts_them(self):
        self.linted_card()
        self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))  # block
        os.environ["ORC_ASK_FAKE"] = "timeout"
        self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))  # fallback, away starts
        self.hook(self.payload(self.MODEL_SPAWN, model="haiku"))  # away skip
        code, out = self.orc("close")
        self.assertEqual(code, 0, out)
        after = out.split("FOR THE OWNER:", 1)[1]
        self.assertIn("D1", after)
        self.assertIn("D2", after)
        self.assertIn("on the owner's behalf (no answer)", after)
        self.assertIn("blocked", after)
        self.assertIn("spawn on t1", after)
        self.assertNotIn("do it", after)
        row = orc.read_metrics(orc.Project(self.root))[0]
        self.assertEqual((row["hook_asks"], row["hook_blocked"], row["hook_timeouts"], row["hook_fallbacks"],
                          row["away_skips"]), ("3", "1", "1", "2", "1"))
        # The next session starts clean.
        self.assertNotIn("FOR THE OWNER:", self.orc("close")[1])

    def test_owner_allow_for_fable_counts_as_the_yes(self):
        self.linted_card(kind="ui_design")
        os.environ["ORC_ASK_FAKE"] = "allow"
        self.assertEqual(self.hook(self.payload(self.MODEL_SPAWN, model="fable")), (0, ""))
        os.environ["ORC_ASK_FAKE"] = "block"
        self.hook(self.payload(self.MODEL_SPAWN, model="fable"))
        self.orc("close")
        row = orc.read_metrics(orc.Project(self.root))[0]
        self.assertEqual((row["fable_asks"], row["fable_ok"]), ("2", "1"))
        self.assertEqual((row["hook_asks"], row["hook_allowed"], row["hook_blocked"]), ("2", "1", "1"))


class AskOwnerTests(OrcCase):
    def run_with(self, platform, result=None, error=None, which="/usr/bin/zenity", display=True):
        """ask_owner with the dialog tool mocked: returns (outcome, argv, env) of the call."""
        os.environ.pop("ORC_ASK_FAKE", None)
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs.get("env")))
            if error:
                raise error
            return result

        env = {"DISPLAY": ":0"} if display else {"DISPLAY": "", "WAYLAND_DISPLAY": ""}
        with mock.patch.object(orc.sys, "platform", platform), \
                mock.patch.object(orc.os, "name", "nt" if platform == "win32" else "posix"), \
                mock.patch.object(orc.shutil, "which", return_value=which), \
                mock.patch.dict(orc.os.environ, env), \
                mock.patch.object(orc.subprocess, "run", side_effect=fake_run):
            outcome = orc.ask_owner('card "x.md" end tell; do shell script "rm"', 30)
        argv, call_env = calls[0] if calls else (None, None)
        return outcome, argv, call_env

    def done(self, code=0, out=""):
        return subprocess.CompletedProcess([], code, stdout=out, stderr="")

    def test_fake_answers_replace_the_dialog(self):
        for answer in ("allow", "block", "timeout", "unavailable"):
            os.environ["ORC_ASK_FAKE"] = answer
            self.assertEqual(orc.ask_owner("q", 30), answer)
        os.environ["ORC_ASK_FAKE"] = "maybe"
        self.assertEqual(orc.ask_owner("q", 30), "unavailable")

    def test_macos_passes_the_text_as_an_argument(self):
        outcome, argv, _env = self.run_with("darwin", self.done(0, "Allow\n"))
        self.assertEqual(outcome, "allow")
        self.assertEqual(argv[0], "osascript")
        question = 'card "x.md" end tell; do shell script "rm"'
        self.assertIn(question, argv)
        script = " ".join(argv[:argv.index(question)])
        self.assertNotIn("rm", script)
        self.assertIn("giving up after", script)
        self.assertIn('default button "Block"', script)
        self.assertEqual(argv[argv.index(question) + 1], "30")
        self.assertEqual(self.run_with("darwin", self.done(0, "Block\n"))[0], "block")
        self.assertEqual(self.run_with("darwin", self.done(0, "timeout\n"))[0], "timeout")
        self.assertEqual(self.run_with("darwin", self.done(1, ""))[0], "unavailable")
        self.assertEqual(self.run_with("darwin", error=OSError("no osascript"))[0], "unavailable")

    def test_linux_uses_zenity_when_there_is_a_display(self):
        outcome, argv, _env = self.run_with("linux", self.done(0))
        self.assertEqual(outcome, "allow")
        self.assertEqual(argv[0], "/usr/bin/zenity")
        self.assertIn("--timeout", argv)
        self.assertIn('card "x.md" end tell; do shell script "rm"', argv)
        self.assertEqual(self.run_with("linux", self.done(1))[0], "block")
        self.assertEqual(self.run_with("linux", self.done(5))[0], "timeout")
        self.assertEqual(self.run_with("linux", self.done(255))[0], "unavailable")
        self.assertEqual(self.run_with("linux", self.done(0), which=None), ("unavailable", None, None))
        self.assertEqual(self.run_with("linux", self.done(0), display=False), ("unavailable", None, None))

    def test_windows_passes_the_text_through_the_environment(self):
        outcome, argv, env = self.run_with("win32", self.done(0, "6\r\n"))
        self.assertEqual(outcome, "allow")
        self.assertNotIn("rm", " ".join(argv))
        self.assertIn("Popup", " ".join(argv))
        self.assertTrue(env["ORC_ASK_TEXT"].startswith('card "x.md" end tell; do shell script "rm"'))
        self.assertIn("Yes = Allow", env["ORC_ASK_TEXT"])
        self.assertEqual(env["ORC_ASK_SECONDS"], "30")
        self.assertEqual(self.run_with("win32", self.done(0, "7"))[0], "block")
        self.assertEqual(self.run_with("win32", self.done(0, "-1"))[0], "timeout")
        self.assertEqual(self.run_with("win32", self.done(1, ""))[0], "unavailable")

    def test_timeout_setting_env_then_config_then_default_clamped(self):
        project = orc.Project(self.root)
        self.assertEqual(orc.ask_timeout_s(project), 600)
        self.config({"ask_timeout_s": 3})
        self.assertEqual(orc.ask_timeout_s(orc.Project(self.root)), 5)
        os.environ["ORC_ASK_TIMEOUT_S"] = "99999"
        self.assertEqual(orc.ask_timeout_s(orc.Project(self.root)), 640)
        os.environ["ORC_ASK_TIMEOUT_S"] = "45"
        self.assertEqual(orc.ask_timeout_s(orc.Project(self.root)), 45)


class SetupGateTests(OrcCase):
    def test_refuses_every_command_until_setup_finished(self):
        self.finish_setup(consented=False)
        for argv in (("plan",), ("decide", "x"), ("wt", "list"), ("close",)):
            code, out = self.orc(*argv)
            self.assertEqual(code, 3, argv)
            self.assertIn("setup", out)
        self.assertFalse((self.root / ".orc" / "decisions.md").exists())

    def test_doctor_and_version_run_without_setup(self):
        self.finish_setup(consented=False)
        code, out = self.orc("version")
        self.assertEqual(code, 0)
        self.assertIn("orc", out)
        code, out = self.orc("doctor")
        self.assertNotEqual(code, 3)
        self.assertIn("kitshare: setup not done", out)

    def test_missing_kitshare_or_schema_is_a_refusal(self):
        orc._KITSHARE["loaded"] = True
        orc._KITSHARE["module"] = None
        code, out = self.orc("decide", "x")
        self.assertEqual(code, 3)
        self.assertIn("reinstall the kit", out)
        orc._KITSHARE["loaded"] = False
        module = orc.kitshare_module()
        saved = module.SCHEMA_PATH
        module.SCHEMA_PATH = self.tmp / "no-schema.json"
        try:
            code, out = self.orc("decide", "x")
        finally:
            module.SCHEMA_PATH = saved
        self.assertEqual(code, 3)
        self.assertIn("reinstall the kit", out)

    def test_hook_refuses_without_setup(self):
        self.finish_setup(consented=False)
        (self.root / ".orc").mkdir()
        saved = sys.stdin
        sys.stdin = io.StringIO(json.dumps({"tool_name": "Agent", "cwd": str(self.root),
                                            "tool_input": {"prompt": "x"}}))
        try:
            code, _out = self.orc("hook-spawn")
        finally:
            sys.stdin = saved
        self.assertEqual(code, 3)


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
        self.assertEqual(entries[1]["hooks"][0]["timeout"], 660)
        for name in ("SKILL.md", "orc.py", "kitshare.py", "schema.json", "OUTPUT_RULES.md"):
            self.assertTrue((target / ".claude" / "skills" / "orchestrate" / name).is_file())

    def test_session_hook_is_added_next_to_the_spawn_hook_and_survives_reruns(self):
        target = self.tmp / "target"
        settings = target / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        other = {"matcher": "startup", "hooks": [{"type": "command", "command": "echo hi"}]}
        settings.write_text(json.dumps({"hooks": {"SessionStart": [other]}}))
        for _ in range(3):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.install.main(["--hook", "--project", str(target)]), 0)
        hooks = json.loads(settings.read_text())["hooks"]
        self.assertEqual(len(hooks["PreToolUse"]), 1)
        self.assertIn("hook-spawn", hooks["PreToolUse"][0]["hooks"][0]["command"])
        self.assertEqual(len(hooks["SessionStart"]), 2)
        self.assertEqual(hooks["SessionStart"][0], other)
        ours = hooks["SessionStart"][1]
        self.assertEqual(ours["matcher"], "startup|resume|clear|compact")
        self.assertEqual(ours["hooks"][0]["timeout"], 10)
        self.assertRegex(ours["hooks"][0]["command"], r'^python3? ".*/orc\.py" hook-session$')

    def test_settings_with_unexpected_hook_shapes_are_refused_unchanged(self):
        # Card C8-fix item 7: these crashed with a traceback before the fix.
        target = self.tmp / "target"
        settings = target / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        shapes = ['{"hooks": []}', '{"hooks": {"SessionStart": {"x": 1}}}',
                  '{"hooks": {"SessionStart": [{"hooks": "str"}]}}', '{"hooks": {"PreToolUse": ["text"]}}',
                  '{"hooks": {"PreToolUse": [{"hooks": [7]}]}}']
        for text in shapes:
            settings.write_text(text)
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                try:
                    code = self.install.main(["--hook", "--project", str(target)])
                except SystemExit as stop:
                    code = stop.code
                    buffer.write(str(stop.code))
            self.assertNotEqual(code, 0, text)
            self.assertNotIn("Traceback", buffer.getvalue())
            self.assertIn("nothing changed", buffer.getvalue(), text)
            self.assertEqual(len(buffer.getvalue().strip().splitlines()), 1, buffer.getvalue())
            self.assertEqual(settings.read_text(), text)

    def test_session_hook_is_updated_in_place(self):
        target = self.tmp / "target"
        settings = target / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        old = {"matcher": "startup", "hooks": [
            {"type": "command", "command": 'python3 "/old/orc.py" hook-session', "timeout": 3}]}
        settings.write_text(json.dumps({"hooks": {"SessionStart": [old]}}))
        with contextlib.redirect_stdout(io.StringIO()):
            self.install.main(["--hook", "--project", str(target)])
        entries = json.loads(settings.read_text())["hooks"]["SessionStart"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["matcher"], "startup|resume|clear|compact")
        self.assertEqual(entries[0]["hooks"][0]["timeout"], 10)
        self.assertNotIn("/old/", entries[0]["hooks"][0]["command"])

    def test_hook_update_adds_the_timeout_in_place(self):
        target = self.tmp / "target"
        settings = target / ".claude" / "settings.json"
        settings.parent.mkdir(parents=True)
        other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo other"}]}
        old = {"matcher": "Agent|Task", "hooks": [
            {"type": "command", "command": 'python3 "/old/orc.py" hook-spawn'}]}
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [old, other]}}))
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(self.install.main(["--hook", "--project", str(target)]), 0)
        entries = json.loads(settings.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[1], other)
        hook = entries[0]["hooks"][0]
        self.assertEqual(hook["timeout"], 660)
        self.assertNotIn("/old/", hook["command"])


class JournalTests(OrcCase):
    def setUp(self):
        super().setUp()
        self.set_now(datetime.datetime(2026, 1, 1, 10, 5))

    def entries(self):
        return [line for line in journal(self.root).splitlines() if line and not line.startswith("#")]

    def test_note_adds_a_line_under_a_date_heading(self):
        code, out = self.orc("note", "chose plan B for the parser")
        self.assertEqual(code, 0, out)
        self.orc("note", "second")
        self.set_now(datetime.datetime(2026, 1, 2, 9, 0))
        self.orc("note", "next day")
        lines = journal(self.root).splitlines()
        self.assertEqual(lines.count("## 2026-01-01"), 1)
        self.assertEqual(lines.count("## 2026-01-02"), 1)
        self.assertIn("10:05  note  chose plan B for the parser", lines)
        self.assertIn("09:00  note  next day", lines)
        self.assertLess(lines.index("10:05  note  second"), lines.index("## 2026-01-02"))

    def test_note_refuses_long_text_and_newlines(self):
        code, out = self.orc("note", "x" * 101)
        self.assertEqual(code, 2)
        self.assertIn("100", out)
        code, out = self.orc("note", "two\nlines")
        self.assertEqual(code, 2)
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.orc("note", "x" * 100)[0], 0)

    def test_commands_journal_their_own_lines_without_free_text(self):
        card = self.good_card()
        self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.orc("agent", "done", "b1", "--tokens", "4000")
        self.orc("round", "t1", "fail")
        self.orc("round", "t1", "fail")
        self.orc("round", "t1", "pass", "--model", "opus")
        self.orc("decide", "the owner said keep the secret plan")
        self.orc("agent", "retire", "b1")
        self.orc("close")
        text = journal(self.root)
        for expected in ("10:05  plan  waves 1, slices 1, parallel 1",
                         "10:05  agent-start  b1 t1 sonnet card 1/3",
                         "10:05  agent-done  b1 t1 tokens 4000",
                         "10:05  round  t1 fail on sonnet (1)",
                         "10:05  escalate  t1 sonnet -> opus",
                         "10:05  round  t1 pass on opus",
                         "10:05  decide  D1",
                         "10:05  agent-retire  b1 after 1 card(s)",
                         "10:05  close  "):
            self.assertIn(expected, text)
        self.assertNotIn("secret", text)
        self.assertNotIn(str(card), text)
        for line in self.entries():
            self.assertRegex(line, r"^\d\d:\d\d  [a-z-]+  ")
            self.assertLessEqual(len(line.split("  ", 2)[2]), 100)

    def test_agent_done_without_tokens_journals_unknown(self):
        self.good_card()
        self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.orc("agent", "done", "b1")
        self.assertIn("agent-done  b1 t1 tokens unknown", journal(self.root))


class StatusTests(OrcCase):
    def setUp(self):
        super().setUp()
        self.set_now(datetime.datetime(2026, 1, 1, 10, 0))
        self.tasks([{"id": "a", "title": "parser", "touch": ["src/a/**"]},
                    {"id": "b", "title": "docs", "touch": ["docs/b/**"]},
                    {"id": "c", "title": "late", "touch": ["src/c/**"], "depends": ["a"]}])
        self.plan()

    def status(self, *extra):
        code, out = self.orc("status", *extra)
        self.assertEqual(code, 0, out)
        return out.splitlines()

    def test_goal_and_board(self):
        code, out = self.orc("goal", "ship the parser by Friday")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.orc("goal", "two\nlines")[0], 2)
        self.orc("card", "a")
        path = self.root / ".orc" / "cards" / "a.md"
        path.write_text(path.read_text().replace(
            "- TODO: sections only (path#Heading or path:10-40); what is already ruled out", "- README.md#Top"))
        self.orc("agent", "start", "b1", "--card", "a", "--model", "sonnet")
        self.orc("round", "a", "fail")
        lines = self.status()
        self.assertLessEqual(len(lines), 12)
        text = "\n".join(lines)
        self.assertEqual(lines[0], "goal: ship the parser by Friday")
        self.assertIn("wave 1 of 2", text)
        self.assertRegex(text, r"slices: .*running 1 \(S\d\)")
        self.assertRegex(text, r"todo 2")
        self.assertIn("agents running: b1 sonnet 1/3", text)
        self.assertIn("open rounds: 1 (a)", text)
        self.assertIn("for the owner: 0 decision(s), 0 blocked spawn(s)", text)
        self.assertIn("away mode: off", text)
        self.assertIn("disk: 50.0 GB free", text)

    def test_board_without_goal_says_how_to_set_it(self):
        lines = self.status()
        self.assertTrue(lines[0].startswith("goal: not set"), lines[0])

    def test_since_adds_journal_lines_capped_at_20(self):
        for minute in range(30):
            self.set_now(datetime.datetime(2026, 1, 1, 10, minute))
            self.orc("note", "n{}".format(minute))
        self.set_now(datetime.datetime(2026, 1, 1, 10, 30))
        lines = self.status("--since", "10:27")
        self.assertIn("10:27  note  n27", lines)
        self.assertIn("10:29  note  n29", lines)
        self.assertNotIn("10:26  note  n26", lines)
        lines = self.status("--since", "5")
        self.assertIn("10:25  note  n25", lines)
        self.assertNotIn("10:24  note  n24", lines)
        lines = self.status("--since", "10:00")
        # 31 lines since 10:00: the plan line and 30 notes.
        entries = [line for line in lines if line[:2].isdigit() and line[2] == ":"]
        self.assertEqual(len(entries), 20)
        self.assertEqual(lines[-1], "... 11 more in .orc/journal.md")

    def test_since_rejects_bad_value(self):
        self.assertEqual(self.orc("status", "--since", "noon")[0], 2)


class SayCheckTests(OrcCase):
    def say(self, text):
        saved = sys.stdin
        sys.stdin = io.StringIO(text)
        try:
            return self.orc("say-check")
        finally:
            sys.stdin = saved

    def test_short_plain_reply_passes(self):
        code, out = self.say("Merged S1; 129 tests pass.\nOpen: S2 review.\nDecision: none.\n")
        self.assertEqual(code, 0, out)

    def test_each_rule_fails_with_one_reason(self):
        cases = {
            "\n".join("line {}".format(n) for n in range(6)): "6 non-empty lines > 5",
            "x" * 601: "601 characters > 600",
            "Result: done\n| a | b |\n": "table row",
            "Sure, merged S1.": "banned opener: Sure",
            "Let me check the tests.": "banned opener: Let me",
            "I\u2019ll merge it now.": "banned opener: I'll",
            "First, the tests pass.": "banned opener: First,",
            "Merged S1.\nHope this helps!": "banned closer: hope this helps",
            "Merged S1. Let me know if anything else is needed.": "banned closer: let me know",
        }
        for text, reason in cases.items():
            code, out = self.say(text)
            self.assertEqual(code, 1, (text, out))
            self.assertEqual(out.strip(), "say-check: FAIL: " + reason, text)

    def test_rules_file_and_code_agree(self):
        rules = (SKILL / "OUTPUT_RULES.md").read_text()
        self.assertEqual(orc.SAY_MAX_LINES, 5)
        self.assertIn("Five lines at most", rules)
        # Only the numbered lines under "## Rules" are rules; the "Why" list above them is not.
        rules = rules.split("## Rules", 1)[1]
        opener_rule = next(line for line in rules.splitlines() if line.startswith("1. "))
        import re
        for quoted in re.findall(r'"([^"]+)"', opener_rule):
            self.assertTrue(any(quoted.startswith(opener) for opener in orc.SAY_OPENERS), quoted)
        closer_rule = next(line for line in rules.splitlines() if line.startswith("6. "))
        for quoted in re.findall(r'"([^"]+)"', closer_rule):
            self.assertIn(quoted, orc.SAY_CLOSERS)
        self.assertIn("no tables", rules.lower())


class DoctorAndCloseTests(OrcCase):
    def test_doctor_warns_on_long_claude_md(self):
        (self.root / "CLAUDE.md").write_text("rule\n" * 201)
        code, out = self.orc("doctor")
        self.assertEqual(code, 1)
        self.assertIn("CLAUDE.md: 201 lines > 200", out)
        (self.root / "CLAUDE.md").write_text("rule\n" * 200)
        self.assertNotIn("CLAUDE.md", self.orc("doctor")[1])

    def test_doctor_shows_journal_size_and_agents_at_their_limit(self):
        self.config({"agent_max_tasks": 1})
        self.good_card()
        self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.orc("agent", "done", "b1", "--tokens", "100")
        self.orc("note", "one")
        code, out = self.orc("doctor")
        self.assertRegex(out, r"journal: \d+ lines \(\.orc/journal\.md\)")
        self.assertIn("agent b1 at its card limit (1/1), not retired: `orc agent retire b1`", out)
        self.orc("agent", "retire", "b1")
        self.assertNotIn("at its card limit", self.orc("doctor")[1])

    def test_close_metrics_and_board(self):
        self.copy = self.good_card()
        other = self.root / ".orc" / "cards" / "t2.md"
        other.write_text(self.copy.read_text())
        self.orc("goal", "finish the parser")
        self.orc("agent", "start", "b1", "--card", "t1", "--model", "sonnet")
        self.orc("agent", "start", "b1", "--card", "t2", "--model", "sonnet")
        self.orc("agent", "start", "b2", "--card", "t1", "--model", "sonnet")
        self.orc("agent", "retire", "b1")
        self.orc("note", "first")
        self.orc("note", "second")
        code, out = self.orc("close")
        self.assertEqual(code, 0, out)
        self.assertIn("goal: finish the parser", out)
        self.assertIn("journal: .orc/journal.md", out)
        self.assertNotIn("agents h/s/o/f", out)
        row = orc.read_metrics(orc.Project(self.root))[0]
        self.assertEqual(row["agents_retired"], "1")
        self.assertEqual(row["agent_cards_max"], "2")
        self.assertEqual(row["notes"], "2")
        self.assertEqual(row["agent_max_tasks"], "3")
        # plan, 3 agent starts, retire, 2 notes (close itself is journaled after the row).
        self.assertEqual(row["journal_lines"], "7")


class SessionHookTests(OrcCase):
    def session(self, payload=None):
        saved = sys.stdin
        sys.stdin = io.StringIO(json.dumps(payload or {"cwd": str(self.root)}))
        try:
            return self.orc("hook-session")
        finally:
            sys.stdin = saved

    def test_prints_the_rules_in_any_project(self):
        code, out = self.session()
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), (SKILL / "OUTPUT_RULES.md").read_text().strip())
        self.assertFalse((self.root / ".orc").exists())

    def test_prints_and_reads_utf8_whatever_the_system_code_page_is(self):
        # A Windows code page (cp1252) refuses characters of the rules file; PYTHONIOENCODING stands in for it.
        (self.root / "caf\u00e9").mkdir()
        payload = json.dumps({"cwd": str(self.root / "caf\u00e9")}, ensure_ascii=False).encode("utf-8")
        for page in ("cp1252", "ascii"):
            done = subprocess.run([sys.executable, str(SKILL / "orc.py"), "hook-session"], input=payload,
                                  env=dict(os.environ, PYTHONIOENCODING=page), cwd=str(self.root),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual((done.returncode, done.stderr), (0, b""))
            rules = (SKILL / "OUTPUT_RULES.md").read_text(encoding="utf-8").strip()
            self.assertEqual(done.stdout.decode("utf-8").replace("\r\n", "\n").strip(), rules)

    def test_runs_before_setup_and_ignores_bad_stdin(self):
        self.finish_setup(consented=False)
        saved = sys.stdin
        sys.stdin = io.StringIO("not json")
        try:
            code, out = self.orc("hook-session")
        finally:
            sys.stdin = saved
        self.assertEqual(code, 0)
        self.assertIn("Output rules", out)

    def test_off_switch_file_silences_it(self):
        (self.tmp / "kits" / "output-rules-off").write_text("")
        self.assertEqual(self.session(), (0, ""))

    def test_missing_rules_file_prints_nothing(self):
        with mock.patch.object(orc, "OUTPUT_RULES_PATH", self.tmp / "missing.md"):
            self.assertEqual(self.session(), (0, ""))

    def test_project_with_orc_gets_goal_and_status_lines(self):
        self.good_card()
        self.orc("goal", "ship it")
        code, out = self.session()
        self.assertEqual(code, 0)
        rules = (SKILL / "OUTPUT_RULES.md").read_text().strip()
        self.assertTrue(out.startswith(rules))
        extra = out[len(rules):].strip().splitlines()
        self.assertLessEqual(len(extra), 6)
        self.assertEqual(extra[0], "goal: ship it")

    def test_any_error_prints_nothing_and_exits_zero(self):
        with mock.patch.object(orc, "session_text", side_effect=RuntimeError("boom")):
            with mock.patch.object(orc, "kitshare_module", return_value=None):
                self.assertEqual(self.session(), (0, ""))

    def test_repo_checkout_starts_no_update(self):
        # Only an installed copy (kitshare.py beside orc.py) starts update-all; a checkout never does.
        real_popen = subprocess.Popen
        with mock.patch.object(orc.subprocess, "Popen", side_effect=real_popen) as popen:
            self.assertEqual(self.session()[0], 0)
        self.assertFalse([c for c in popen.call_args_list if "update-all" in c[0][0]])

    def test_installed_copy_starts_update_all_in_the_background_and_returns_fast(self):
        installed = self.tmp / "home" / "skills" / "orchestrate"
        installed.mkdir(parents=True)
        for name in ("orc.py", "OUTPUT_RULES.md"):
            shutil.copy2(str(SKILL / name), str(installed / name))
        mark = self.tmp / "child.txt"
        # A fake, slow kitshare.py: it records its arguments, then keeps running for 3 seconds.
        (installed / "kitshare.py").write_text(
            "import os, sys, time\n"
            "if __name__ == '__main__':\n"
            "    open(os.environ['FAKE_CHILD_MARK'], 'w').write(' '.join(sys.argv[1:]))\n"
            "    time.sleep(3)\n")
        env = dict(os.environ, FAKE_CHILD_MARK=str(mark))
        started = datetime.datetime.now()
        done = subprocess.run([sys.executable, str(installed / "orc.py"), "hook-session"], input="{}",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                              env=env, cwd=str(self.root), timeout=20)
        elapsed = (datetime.datetime.now() - started).total_seconds()
        self.assertEqual(done.returncode, 0)
        self.assertLess(elapsed, 2.0)
        self.assertIn("Output rules", done.stdout)
        self.assertEqual(done.stderr, "")
        for _ in range(50):
            if mark.exists() and mark.read_text():
                break
            subprocess.run([sys.executable, "-c", "import time; time.sleep(0.1)"])
        self.assertEqual(mark.read_text(), "update-all")

    def test_a_failing_spawn_is_ignored(self):
        with mock.patch.object(orc, "HERE", self.tmp), \
                mock.patch.object(orc.subprocess, "Popen", side_effect=OSError("no python")):
            (self.tmp / "kitshare.py").write_text("")
            code, out = self.session()
        self.assertEqual(code, 0)
        self.assertIn("Output rules", out)


class StubKitshare:
    """Stands in for kitshare: records every capture_fault call, so no test depends on the real one."""

    def __init__(self, text="saved as fault 1"):
        self.text = text
        self.calls = []

    def release_version(self, kit, own, folder):
        return 9

    def capture_fault(self, kit, version, command, exc_info=None):
        self.calls.append((kit, version, command, exc_info[0].__name__))
        return self.text


class FaultCaptureTests(OrcCase):
    """An unexpected exception is saved through kitshare; expected errors and hooks behave as before."""

    def run_main(self, argv, stub, stdin="{}"):
        """Run orc.main with a stub kitshare. Return (code, stdout, stderr)."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(orc, "kitshare_module", return_value=stub), \
                mock.patch.object(orc, "setup_gate", return_value=(True, "")), \
                mock.patch.object(orc, "daily_start"), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = orc.main(argv)
        return code, out.getvalue(), err.getvalue()

    def failing(self, error):
        return mock.patch.dict(orc.COMMANDS, {"disk": mock.Mock(side_effect=error)})

    def test_unexpected_error_is_saved_and_exits_70(self):
        stub = StubKitshare()
        with self.failing(RuntimeError("secret detail")):
            code, out, err = self.run_main(["disk"], stub)
        self.assertEqual((code, out), (70, ""))
        self.assertEqual(err, "orc: internal error (RuntimeError)\nsaved as fault 1\n")
        self.assertEqual(stub.calls, [("orchestrate", 9, "disk", "RuntimeError")])

    def test_debug_switch_prints_the_traceback(self):
        with self.failing(RuntimeError("detail")), mock.patch.dict(os.environ, {"HK_DEBUG": "1"}):
            self.assertIn("Traceback", self.run_main(["disk"], StubKitshare())[2])

    def test_missing_or_failing_capture_changes_nothing(self):
        broken = StubKitshare()
        broken.capture_fault = mock.Mock(side_effect=OSError("disk"))
        with self.failing(KeyError("x")):
            for stub in (None, object(), broken, StubKitshare("")):
                code, _, err = self.run_main(["disk"], stub)
                self.assertEqual((code, err), (70, "orc: internal error (KeyError)\n"))

    def test_expected_errors_are_not_saved(self):
        stub = StubKitshare()
        with self.failing(orc.OrcError("no plan")):
            self.assertEqual(self.run_main(["disk"], stub), (2, "error: no plan\n", ""))
        for error in (BrokenPipeError(), KeyboardInterrupt(), SystemExit(5)):
            with self.failing(error), self.assertRaises(type(error)):
                self.run_main(["disk"], stub)
        self.assertEqual(stub.calls, [])

    def test_hooks_save_silently_and_exit_0(self):
        payload = json.dumps({"tool_name": "Agent", "tool_input": {"prompt": "x"}, "cwd": str(self.root)})
        for name, target in (("hook-session", "session_text"), ("hook-spawn", "find_root")):
            stub = StubKitshare()
            with mock.patch.object(orc, target, side_effect=RuntimeError("x")):
                self.assertEqual(self.run_main([name], stub, payload), (0, "", ""))
            self.assertEqual(stub.calls, [("orchestrate", 9, name, "RuntimeError")])
            with mock.patch.object(orc, target, side_effect=orc.OrcError("x")):
                self.assertEqual(self.run_main([name], stub, payload), (0, "", ""))
            self.assertEqual(len(stub.calls), 1)

    def test_a_failing_status_board_is_saved_and_the_rules_still_print(self):
        (self.root / ".orc").mkdir()
        stub = StubKitshare()
        with mock.patch.object(orc, "status_lines", side_effect=RuntimeError("x")):
            code, out, err = self.run_main(["hook-session"], stub, json.dumps({"cwd": str(self.root)}))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Output rules", out)
        self.assertEqual(stub.calls, [("orchestrate", 9, "hook-session", "RuntimeError")])


class HookInstallTests(OrcCase):
    """`orc hook-install`: the installed copy writes its own two settings entries."""

    def setUp(self):
        super().setUp()
        self.target = self.tmp / "target"
        self.settings = self.target / ".claude" / "settings.json"
        self.settings.parent.mkdir(parents=True)

    def test_adds_both_hooks_keeps_others_and_is_idempotent(self):
        other = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo other"}]}
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [other]}, "model": "x"}))
        code, out = self.orc("hook-install", "--project", str(self.target))
        self.assertEqual(code, 0, out)
        self.assertEqual(len(out.strip().splitlines()), 2, out)
        self.assertEqual(out.count("hook added"), 2)
        data = json.loads(self.settings.read_text())
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["hooks"]["PreToolUse"][0], other)
        python = "python" if os.name == "nt" else "python3"
        script = (SKILL / "orc.py").as_posix()
        self.assertEqual(data["hooks"]["PreToolUse"][1], {"matcher": "Agent|Task", "hooks": [
            {"type": "command", "command": '{} "{}" hook-spawn'.format(python, script), "timeout": 660}]})
        self.assertEqual(data["hooks"]["SessionStart"], [{"matcher": "startup|resume|clear|compact", "hooks": [
            {"type": "command", "command": '{} "{}" hook-session'.format(python, script), "timeout": 10}]}])
        before = self.settings.read_text()
        code, out = self.orc("hook-install", "--project", str(self.target))
        self.assertEqual((code, out.count("hook already present")), (0, 2))
        self.assertEqual(self.settings.read_text(), before)

    def test_default_is_the_home_folder_and_it_runs_before_setup(self):
        self.finish_setup(consented=False)
        with mock.patch.object(orc.Path, "home", return_value=self.tmp / "home"):
            code, out = self.orc("hook-install")
        self.assertEqual(code, 0, out)
        data = json.loads((self.tmp / "home" / ".claude" / "settings.json").read_text())
        self.assertEqual(sorted(data["hooks"]), ["PreToolUse", "SessionStart"])

    def test_malformed_settings_are_refused_unchanged(self):
        for text in ("{not json", "[]", '{"hooks": []}', '{"hooks": {"SessionStart": [{"hooks": "str"}]}}'):
            self.settings.write_text(text)
            code, out = self.orc("hook-install", "--project", str(self.target))
            self.assertEqual(code, 2, text)
            self.assertIn("nothing changed", out)
            self.assertEqual(self.settings.read_text(), text)

    def test_a_copy_installed_by_install_py_sees_its_own_hooks_as_present(self):
        sys.path.insert(0, str(HERE.parent))
        import install
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(install.main(["--hook", "--project", str(self.target)]), 0)
        script = self.target / ".claude" / "skills" / "orchestrate" / "orc.py"
        done = subprocess.run([sys.executable, str(script), "hook-install", "--project", str(self.target)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                              cwd=str(self.root))
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(done.stdout.count("hook already present"), 2, done.stdout)


class SchemaTests(unittest.TestCase):
    def test_every_numeric_metric_column_is_in_the_shared_schema(self):
        schema = json.loads((REPO / "common" / "schema.json").read_text())
        fields = schema["kits"]["orchestrate"]["fields"]
        for column in orc.METRIC_COLUMNS:
            if column != "day":
                self.assertIn(column, fields)
        for column in ("hook_fallbacks", "away_skips"):
            self.assertEqual(fields[column]["type"], "int")


class VersionTests(OrcCase):
    def test_version_is_four(self):
        self.assertEqual(orc.VERSION, 4)
        self.assertIn("orc 4", self.orc("version")[1])


if __name__ == "__main__":
    unittest.main()

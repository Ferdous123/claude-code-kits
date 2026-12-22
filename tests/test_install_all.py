"""Tests for install_all.py and the installed-version records the kit installers write.

Every test uses a temporary HOME and KITS_HOME, so nothing touches the real ~/.claude, and no network.
Run: python3 -m unittest discover -s tests -p "test_install_all.py"
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "common"))

import install_all  # noqa: E402
import kitshare  # noqa: E402

KITS = ["handoff", "orchestrate", "usage-gate", "research-workflow"]


def manifest():
    return json.loads((ROOT / "releases" / "manifest.json").read_text())


def tracked(folder):
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--", folder], stdout=subprocess.PIPE,
                         universal_newlines=True, check=True).stdout
    return sorted(line[len(folder):] for line in out.splitlines() if line)


class InstallAllCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.kits_home = self.tmp / "kits"
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "KITS_HOME": str(self.kits_home),
               "USAGE_GATE_NO_KEYCHAIN": "1"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The real check fetches from the upstream; tests name the state instead (and stay off the network).
        self.state = mock.patch.object(install_all, "checkout_state", return_value=("abc1234", 0))
        self.state.start()
        self.addCleanup(self.state.stop)

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = install_all.main(list(argv))
        return code, out.getvalue()

    def installed(self):
        path = self.kits_home / "installed.json"
        return json.loads(path.read_text()) if path.exists() else {}


class DryRunAndSkipTests(InstallAllCase):
    def test_dry_run_prints_the_plan_in_order_and_changes_nothing(self):
        code, out = self.run_main("--dry-run")
        self.assertEqual(code, 0, out)
        positions = [out.index(marker) for marker in
                     ("install.py", "orchestrate/install.py --hook", "usage-gate/install.py",
                      "research-workflow/skill/")]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("would", out)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertFalse(self.kits_home.exists())

    def test_a_checkout_behind_its_upstream_stops_unless_allowed(self):
        """Issue 6: a stale checkout would install old kits, so it stops; --allow-stale goes on."""
        self.state.stop()
        with mock.patch.object(install_all, "checkout_state", return_value=("abc1234", 81)):
            code, out = self.run_main("--dry-run")
            self.assertEqual(code, 2)
            self.assertIn("81 commit(s) behind", out)
            self.assertIn("git pull --ff-only", out)
            code, out = self.run_main("--dry-run", "--allow-stale")
            self.assertEqual(code, 0)
            self.assertIn("installing from commit abc1234 (81 behind upstream)", out)
        self.state.start()
        self.assertFalse((self.home / ".claude").exists())

    def test_warns_when_another_skill_claims_the_research_phrases(self):
        """Issue 7: a skill with the same trigger phrases is named in a warning; without one, no warning."""
        code, out = self.run_main("--dry-run")
        self.assertNotIn("warning: research-workflow", out)
        other = self.home / ".claude" / "skills" / "gap-miner"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("---\nname: gap-miner\ndescription: Literature review and "
                                        "research gap mining.\n---\n")
        plain = self.home / ".claude" / "skills" / "plain"
        plain.mkdir()
        (plain / "SKILL.md").write_text("---\nname: plain\ndescription: Formats tables.\n---\n")
        code, out = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("warning: research-workflow answers to some of the same requests as: gap-miner.", out)
        code, out = self.run_main("--dry-run", "--skip", "research-workflow")
        self.assertNotIn("warning: research-workflow", out)

    def test_report_runs_every_check_and_hands_the_steps_to_kitshare(self):
        """--report runs each check, marks a failing one, and passes all steps to `kitshare install-report`."""
        seen = {}

        def fake_step(name, command, cwd):
            return {"name": name, "ok": "orchestrate" not in name, "detail": "out of " + name}

        def fake_run(command):
            seen["command"] = command
            seen["steps"] = json.loads(Path(command[-1]).read_text())
            return 0, "report posted\n"

        with mock.patch.object(install_all, "run_report_step", side_effect=fake_step), \
                mock.patch.object(install_all, "run_command", side_effect=fake_run):
            code, out = self.run_main("--report", "--quick")
        self.assertEqual(code, 1)  # one step failed
        self.assertEqual(seen["command"][-3:-1], ["install-report", "--steps"])
        names = [step["name"] for step in seen["steps"]]
        self.assertEqual(names[0], "hooks in settings.json")
        self.assertIn("live self-test (hooks in a real session)", names)
        self.assertNotIn("tests: handoff", names)  # --quick leaves the long suites out
        self.assertIn("FAIL  tests: orchestrate", out)
        self.assertIn("FAIL", out)
        self.assertIn("failed: ", out)
        self.assertIn("never push it", out)
        self.assertFalse(Path(seen["command"][-1]).exists())  # the temporary steps file is removed

    def test_skip_leaves_kits_out(self):
        code, out = self.run_main("--dry-run", "--skip", "usage-gate,research-workflow")
        self.assertEqual(code, 0, out)
        self.assertNotIn("usage-gate/install.py", out)
        self.assertNotIn("research-workflow/skill/", out)
        self.assertIn("orchestrate/install.py --hook", out)
        code, out = self.run_main("--skip", "usage-gate,research-workflow")
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(self.installed()), ["handoff", "orchestrate"])
        self.assertFalse((self.home / ".claude" / "usage-gate").exists())
        self.assertFalse((self.home / ".claude" / "skills" / "research-workflow").exists())
        self.assertNotIn("usage-gate hooks", out)
        code, out = self.run_main("--dry-run", "--skip", "nonsense")
        self.assertEqual(code, 2)
        self.assertIn("nonsense", out)

    def test_stops_at_the_first_failure_showing_its_output(self):
        calls = []

        def fake_run(command):
            calls.append(" ".join(command))
            if "orchestrate" in " ".join(command):
                return 1, "orchestrate installer exploded\n"
            return 0, ""
        with mock.patch.object(install_all, "run_command", side_effect=fake_run):
            code, out = self.run_main()
        self.assertNotEqual(code, 0)
        self.assertIn("orchestrate installer exploded", out)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("usage-gate", " ".join(calls))
        self.assertFalse((self.home / ".claude" / "skills" / "research-workflow").exists())
        self.assertEqual(list(self.installed()), ["handoff"])
        self.assertNotIn("update themselves", out)

    def test_uses_no_network(self):
        text = (ROOT / "install_all.py").read_text()
        for banned in ("urllib", "socket", "http.client", "kitshare.py update", "check_update", "shell=True"):
            self.assertNotIn(banned, text)


class FullInstallTests(InstallAllCase):
    def test_installs_every_kit_records_versions_and_prints_the_ending(self):
        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        claude = self.home / ".claude"
        for name in ("SKILL.md", "hk.py", "kitshare.py", "schema.json"):
            self.assertTrue((claude / "skills" / "handoff" / name).is_file(), name)
        for name in ("orc.py", "OUTPUT_RULES.md", "kitshare.py"):
            self.assertTrue((claude / "skills" / "orchestrate" / name).is_file(), name)
        self.assertTrue((claude / "usage-gate" / "gate.py").is_file())
        rw = claude / "skills" / "research-workflow"
        copied = sorted(p.relative_to(rw).as_posix() for p in rw.rglob("*") if p.is_file())
        self.assertEqual(copied, tracked("research-workflow/skill/"))
        self.assertTrue((rw / "scripts" / "data" / "zone_rules.json").is_file())
        hooks = json.loads((claude / "settings.json").read_text())["hooks"]
        commands = json.dumps(hooks)
        self.assertIn("hook-session", commands)
        self.assertIn("hook-spawn", commands)
        self.assertIn("usage-gate/gate.py", commands)
        released = manifest()
        rows = self.installed()
        self.assertEqual(sorted(rows), sorted(KITS))
        for kit in KITS:
            entry = released.get(kit, {})
            self.assertEqual(rows[kit]["version"], entry.get("version", 0), kit)
            self.assertEqual(rows[kit]["ref"], entry.get("ref", ""), kit)
        self.assertEqual(rows["research-workflow"]["dir"], str(rw.resolve()))
        self.assertEqual(rows["usage-gate"]["dir"], str((claude / "usage-gate").resolve()))
        self.assertIn(install_all.SETUP_COMMAND, out)  # `python` and no `~` on Windows
        self.assertIn("SessionStart", out)
        self.assertIn("PreToolUse", out)
        self.assertIn("usage-gate hooks", out)
        self.assertIn("update themselves", out)
        # Running it again changes nothing that matters and still succeeds.
        code, out = self.run_main()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.installed(), rows)


class InstallersRecordTests(InstallAllCase):
    def test_each_installer_alone_records_its_version(self):
        released = manifest()
        for script, kit in (("install.py", "handoff"), ("orchestrate/install.py", "orchestrate"),
                            ("usage-gate/install.py", "usage-gate")):
            done = subprocess.run([sys.executable, str(ROOT / script)], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(done.returncode, 0, done.stdout)
            row = self.installed()[kit]
            self.assertEqual(row["version"], released.get(kit, {}).get("version", 0), kit)
        self.assertEqual(sorted(self.installed()), ["handoff", "orchestrate", "usage-gate"])

    def test_project_installs_and_dry_runs_record_nothing(self):
        project = self.tmp / "proj"
        for argv in ([str(ROOT / "install.py"), "--project", str(project)],
                     [str(ROOT / "orchestrate" / "install.py"), "--project", str(project)],
                     [str(ROOT / "orchestrate" / "install.py"), "--dry-run"]):
            done = subprocess.run([sys.executable] + argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  universal_newlines=True)
            self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(self.installed(), {})

    def test_released_version_reads_the_clone_manifest(self):
        path = self.tmp / "manifest.json"
        path.write_text(json.dumps({"handoff": {"version": 7, "ref": "a" * 40}, "bad": {"version": "x"}}))
        self.assertEqual(kitshare.released_version("handoff", path), (7, "a" * 40))
        self.assertEqual(kitshare.released_version("bad", path), (0, ""))
        self.assertEqual(kitshare.released_version("missing", path), (0, ""))
        self.assertEqual(kitshare.released_version("handoff", self.tmp / "none.json"), (0, ""))


class ResearchWorkflowCopyTests(InstallAllCase):
    """Card C8-fix item 6: research-workflow is copied from git-tracked files only; without git, secrets
    and hidden files stay behind. These failed before the fix."""

    def make_source(self, root):
        skill = root / "research-workflow" / "skill"
        for rel in ("SKILL.md", "scripts/a.py", ".env", ".env.local", "sub/.envrc", ".hidden/x.md",
                    "k.key", "c.pem", "scripts/__pycache__/a.cpython.pyc"):
            (skill / rel).parent.mkdir(parents=True, exist_ok=True)
            (skill / rel).write_text("x")
        return skill

    def copied(self, dest):
        return sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file())

    def test_zip_download_skips_hidden_and_secret_files_and_says_so(self):
        source = self.tmp / "zip"
        self.make_source(source)
        dest = self.tmp / "dest"
        with mock.patch.object(install_all, "REPO", source):
            code, out = install_all.copy_research_workflow(dest)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.copied(dest), ["SKILL.md", "scripts/a.py"])
        self.assertEqual(len([line for line in out.splitlines() if "not a git checkout" in line]), 1, out)

    def test_git_checkout_copies_tracked_files_only(self):
        source = self.tmp / "clone"
        skill = self.make_source(source)
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        dest = self.tmp / "dest"
        with mock.patch.object(install_all, "REPO", source):
            code, out = install_all.copy_research_workflow(dest)
        self.assertNotEqual(code, 0, out)
        self.assertFalse(dest.exists())
        subprocess.run(["git", "-C", str(source), "add", "--", str(skill / "SKILL.md")], check=True)
        with mock.patch.object(install_all, "REPO", source):
            code, out = install_all.copy_research_workflow(dest)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.copied(dest), ["SKILL.md"])
        self.assertNotIn("not a git checkout", out)

    def test_usage_gate_installer_never_reaches_the_keychain_in_tests(self):
        self.assertEqual(os.environ.get("USAGE_GATE_NO_KEYCHAIN"), "1")
        done = subprocess.run([sys.executable, str(ROOT / "usage-gate" / "install.py")], stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("no keychain here", done.stdout)


if __name__ == "__main__":
    unittest.main()

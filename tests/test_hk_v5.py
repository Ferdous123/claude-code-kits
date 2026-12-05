"""Tests for hk.py version 5 (card C2). Standard library only.

Part 1 plants the audit's mutation cases (section E) and the checker holes (section B):
each must fail on the v4 code and pass on v5. Parts 2 and 3 cover the new commands.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import unittest

from test_hk import (HK, HookCase, ROW1, TEST_ENV, hk)


QUESTION_ROW = "|---|---|---|"


class V5Case(HookCase):
    """Helpers shared by the v5 tests."""

    def hk_ok(self, *args):
        """Run hk and fail the test unless it exits 0. Return stdout."""
        code, out, err = self.p.hk(*args)
        self.assertEqual(code, 0, out + err)
        return out

    def metrics_rows(self):
        """Return the metrics rows as dicts (the header gives the keys)."""
        lines = self.p.read("docs/HK_METRICS.tsv").strip().split("\n")
        header = lines[0].split("\t")
        return [dict(zip(header, line.split("\t"))) for line in lines[1:]]

    def archive_current(self, name="2026-12-01.md"):
        """Copy the working handoff into the archive folder (as a new handoff would)."""
        self.p.write("docs/handoffs/" + name, self.p.read("docs/HANDOFF.md"))

    def add_question(self, row):
        """Add one row to the (empty) Questions table."""
        self.p.replace("docs/HANDOFF.md", "| # | Question | Blocks |\n" + QUESTION_ROW,
                       "| # | Question | Blocks |\n" + QUESTION_ROW + "\n" + row)

    def add_state_line(self, line):
        """Add a free line to the State section after the Main line."""
        text = self.p.read("docs/HANDOFF.md")
        text = re.sub(r"(Main: main @ \S+ check:\S+)", lambda m: m.group(1) + "\n" + line, text, 1)
        self.p.write("docs/HANDOFF.md", text)

    def parked_tip(self):
        """Return the remote tip of feature-x."""
        return self.p.git("rev-parse", "origin/feature-x")

    def merge_feature_x(self):
        """Merge feature-x into main, push, and point State at the new head."""
        self.p.git("merge", "-q", "--no-edit", "--no-ff", "feature-x")
        self.p.push()
        self.point_state_at_head()


# ------------------------------------------------------------------ part 1, section E

class TestMutationCases(V5Case):
    """Audit section E: every case was red on v4."""

    def test_e1_leftover_clean_row_then_failing_run_is_reported(self):
        """E1: a clean check row left after the last record does not hide a later failure."""
        self.assertOk()
        self.hk_ok("record")
        self.p.commit_push("metrics row")
        self.assertOk()  # the leftover clean row of the previous handoff
        self.archive_current()
        self.p.replace("docs/HANDOFF.md", "| docs/arch.md |", "| docs/missing.md |")
        self.p.commit_push("broken read first")
        code, out = self.p.check()
        self.assertEqual(code, 1, out)
        self.p.replace("docs/HANDOFF.md", "| docs/missing.md |", "| docs/arch.md |")
        self.p.replace("docs/HANDOFF.md", "Mac only.", "Mac only, still.")
        self.p.commit_push("fixed")
        self.assertOk()
        out = self.hk_ok("record")
        row = self.metrics_rows()[-1]
        self.assertIn("C7", row["first_fails"].split(","), out)

    def test_e2_check_that_died_is_recorded_as_error(self):
        """E2: hk check against an unreachable remote, then record: ERROR, never '-'."""
        self.p.git("remote", "set-url", "origin", os.path.join(self.tmp, "gone.git"))
        code, out, err = self.p.hk("check")
        self.assertEqual(code, 2, out + err)
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["first_fails"], "ERROR")

    def test_e2_no_check_run_is_recorded_as_unrun(self):
        """E2: record with no check run since the last record writes 'unrun'."""
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["first_fails"], "unrun")

    def test_e3_remote_branch_ahead_without_parked_row_fails_c10(self):
        """E3: a remote branch with commits not in the tip and no Parked row fails C10."""
        self.p.git("checkout", "-q", "-b", "extra")
        self.p.write("extra.txt", "x\n")
        self.p.commit("extra work")
        self.p.git("push", "-q", "origin", "extra")
        self.p.git("checkout", "-q", "main")
        out = self.assertFails("C10")
        self.assertIn("extra", out)

    def test_e3_parked_tip_already_merged_fails_c10(self):
        """E3: a Parked tip that is an ancestor of the tip fails C10."""
        self.merge_feature_x()
        out = self.assertFails("C10")
        self.assertIn("already merged", out)

    def test_e4_unpushed_commits_on_another_branch_fail_c2(self):
        """E4: commits on a local branch that no remote branch holds fail C2."""
        self.p.git("checkout", "-q", "-b", "wip")
        self.p.write("wip.txt", "x\n")
        self.p.commit("wip")
        self.p.git("checkout", "-q", "main")
        out = self.assertFails("C2")
        self.assertIn("wip", out)

    def test_e4_commit_on_detached_worktree_head_fails_c2(self):
        """E4: a commit on a detached HEAD in another worktree fails C2."""
        wt = os.path.join(self.tmp, "detached")
        self.p.git("worktree", "add", "-q", "--detach", wt, "main")
        with open(os.path.join(wt, "d.txt"), "w") as fh:
            fh.write("x\n")
        self.p.git_in(wt, "add", "d.txt")
        self.p.git_in(wt, "commit", "-q", "-m", "detached work")
        out = self.assertFails("C2")
        self.assertIn("detached", out)

    def test_e5_missing_worktree_folder_fails_c1(self):
        """E5: a worktree whose folder was deleted fails C1 instead of counting 0 changes."""
        wt = os.path.join(self.tmp, "gone-wt")
        self.p.git("worktree", "add", "-q", "--detach", wt, "main")
        shutil.rmtree(wt)
        out = self.assertFails("C1")
        self.assertIn("missing", out)

    def test_e6_parked_pass_claim_needs_a_ledger_row(self):
        """E6: a Parked Verified cell saying pass / N tests needs a pass row for that tip."""
        self.p.replace("docs/HANDOFF.md", "| unit | e2e |", "| check.sh pass (433 tests) | e2e |")
        self.p.commit_push("claim")
        out = self.assertFails("C10")
        self.assertIn("no pass row", out)

    def test_e6_exists_live_needs_a_deploy_row(self):
        """E6: an Exists status 'live' needs a deploy ledger row for its evidence commit."""
        self.p.replace("docs/HANDOFF.md", "| core | verified |", "| core | live |")
        self.p.commit_push("claim live")
        out = self.assertFails("C9")
        self.assertIn("deploy", out)

    def test_e7_question_blocks_a_missing_next_row_fails(self):
        """E7: Questions.Blocks naming a Next row that does not exist fails C16."""
        self.add_question("| 1 | Which DB? | Next row 4 |")
        self.p.commit_push("question")
        out = self.assertFails("C16")
        self.assertIn("row 4", out)

    def test_e7_merged_line_with_unmerged_commit_fails(self):
        """E7: a State 'Merged …:' line naming a commit that is not an ancestor fails C17."""
        self.add_state_line("Merged feature-x: %s" % self.parked_tip()[:7])
        self.p.commit_push("false merged line")
        out = self.assertFails("C17")
        self.assertIn(self.parked_tip()[:7], out)


# ------------------------------------------------------------------ part 1, section B

class TestCheckerHoles(V5Case):
    """Audit section B: the holes that let faults through."""

    def test_b3_not_run_state_is_never_plain_ok(self):
        """B3: check:not-run ends in HANDOFF OK RED, not a plain HANDOFF OK."""
        self.point_state_at_head()
        code, out = self.p.check()
        self.assertEqual(code, 0, out)
        self.assertRegex(out.strip().split("\n")[-1], r"^HANDOFF OK RED ")

    def test_b3_red_verdict_reaches_the_metrics_row(self):
        """B3: the last verdict is written to the metrics row."""
        self.point_state_at_head()
        self.p.check()
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["last_verdict"], "RED")

    def test_b7_plain_sha_evidence_must_touch_the_paths(self):
        """B7: plain-sha evidence whose commit did not touch the Paths fails C9."""
        self.p.replace("docs/HANDOFF.md", "`check:%s`" % self.p.s1, "`%s`" % self.p.s2)
        self.p.commit_push("unrelated evidence")
        out = self.assertFails("C9")
        self.assertIn("does not touch", out)

    def test_b7_empty_paths_fail(self):
        """B7: an Exists row with no Paths fails C9 (no staleness test is possible)."""
        self.p.replace("docs/HANDOFF.md", "| `src/**` |", "|  |")
        self.p.commit_push("no paths")
        out = self.assertFails("C9")
        self.assertIn("Paths empty", out)

    def test_b8_pass_row_command_must_match_checks_full(self):
        """B8: the pass row behind check:pass must have run the configured full command."""
        self.p.write("hk.json", json.dumps({"checks": {"full": "./check.sh"},
                                            "doc_paths": ["docs/", "hk.json"]}))
        self.p.commit_push("config")
        out = self.assertFails("C5")
        self.assertIn("command", out)

    def test_b8_hand_written_row_without_log_fails(self):
        """B8: a pass row from this machine with no log file of its hash fails C5."""
        fields = [hk.now_utc(), "testbox", self.p.s1, "0", "full", "0", "1.0", "abcdefabcdef", "x"]
        fields.append(hk.row_sha_of(fields))
        ledger = self.p.read("docs/CHECKS.tsv")
        good = [l for l in ledger.split("\n") if "\tfull\t" in l][0]
        self.p.write("docs/CHECKS.tsv", ledger.replace(good, "\t".join(fields)))
        self.p.commit_push("hand row")
        out = self.assertFails("C5")
        self.assertIn("log", out)

    def test_b9_model_must_be_a_model(self):
        """B9: a Model cell such as 'lead' fails C6."""
        self.p.replace("docs/HANDOFF.md", ROW1, ROW1.replace("smallest", "lead"))
        self.p.commit_push("lead")
        self.assertFails("C6")

    def test_b9_row_numbers_must_count_from_one(self):
        """B9: a '#' cell such as '1b' fails C6."""
        self.cite(ROW1, "| 1b | Side step | - | middle | later |")
        self.p.commit_push("1b")
        self.assertFails("C6")

    def test_b9_later_row_needs_brief_or_dash(self):
        """B9: from row 2 on the Brief cell is a brief or an explicit '-'."""
        self.cite(ROW1, "| 2 | Later | | middle | later |")
        self.p.commit_push("empty brief")
        self.assertFails("C6")
        self.p.replace("docs/HANDOFF.md", "| 2 | Later | |", "| 2 | Later | - |")
        self.p.commit_push("dash")
        self.assertOk()

    def test_b9_later_row_brief_that_does_not_parse_fails(self):
        """B9: a later-row brief that does not parse now fails C6 (it was only a WARN)."""
        self.p.write("docs/briefs/old.md", "# Old plan\nno fields here\n")
        self.cite(ROW1, "| 2 | Old step | `docs/briefs/old.md` | middle | later |")
        self.p.commit_push("legacy later row")
        self.assertFails("C6")

    def test_b9_row_1_brief_on_a_merged_branch_fails(self):
        """B9: a row-1 brief whose branch is already merged into the tip fails C6."""
        self.p.git("checkout", "-q", "-b", "task-1")
        self.p.write("docs/task.txt", "x\n")
        self.p.commit("task work")
        self.p.git("push", "-q", "origin", "task-1")
        self.p.git("checkout", "-q", "main")
        self.p.git("merge", "-q", "--no-edit", "--no-ff", "task-1")
        self.p.push()
        out = self.assertFails("C6")
        self.assertIn("already merged", out)

    def test_b10_missing_context_map_fails_unless_opted_out(self):
        """B10: no context map is NOT RUN (a FAIL) unless hk.json lists C11 in zero_ok."""
        os.remove(self.p.path("docs/CONTEXT_MAP.md"))
        self.p.commit_push("no map")
        out = self.assertFails("C11")
        self.assertIn("NOT RUN", out)
        self.p.write("hk.json", json.dumps({"zero_ok": ["C11"], "doc_paths": ["docs/", "hk.json"]}))
        self.p.commit_push("opt out")
        self.assertOk()

    def test_b10_empty_exists_table_fails(self):
        """B10: an empty Exists table is NOT RUN, a FAIL."""
        text = self.p.read("docs/HANDOFF.md")
        text = re.sub(r"\| core \| verified [^\n]*\n", "", text)
        self.p.write("docs/HANDOFF.md", text)
        self.p.commit_push("no exists")
        out = self.assertFails("C9")
        self.assertIn("NOT RUN", out)

    def test_examined_counts_are_printed(self):
        """Every check prints how many items it examined."""
        out = self.assertOk()
        line = [l for l in out.split("\n") if l.startswith("EXAMINED ")][0]
        for number in range(1, 19):
            self.assertRegex(line, r"\bC%d=\d+" % number)

    def test_fail_lines_end_with_a_fix_hint(self):
        """Every FAIL line ends with a one-line fix hint."""
        self.p.write("scratch.txt", "x\n")
        out = self.assertFails("C1")
        for line in out.split("\n"):
            if line.startswith("FAIL "):
                self.assertIn(" | fix: ", line)

    def test_b12_no_fetch_is_marked_in_the_verdict(self):
        """B12: --no-fetch says so in the verdict line."""
        code, out, _ = self.p.hk("check", "--no-fetch")
        self.assertEqual(code, 0, out)
        self.assertIn("NO-FETCH", out.strip().split("\n")[-1])

    def test_b12_local_path_remote_warns_in_the_verdict(self):
        """B12: a remote that is a folder on this machine is a WARN on the verdict line."""
        env = dict(TEST_ENV)
        env.pop("HK_LOCAL_REMOTE_OK", None)
        proc = subprocess.run([sys.executable, HK, "check"], cwd=self.p.work, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out = proc.stdout.decode("utf-8", "replace")
        self.assertEqual(proc.returncode, 0, out)
        self.assertIn("WARN local-remote", out.strip().split("\n")[-1])

    def test_b13_email_in_handoff_fails_c14(self):
        """B13: an email address in the handoff fails C14."""
        self.p.replace("docs/HANDOFF.md", "Mac only.", "Mac only, account someone@example.org.")
        self.p.commit_push("email")
        self.assertFails("C14")

    def test_stale_step_1_warns(self):
        """A Next row 1 unchanged across 3 handoffs is a WARN."""
        self.archive_current("2026-11-01.md")
        self.archive_current("2026-11-02.md")
        self.p.commit_push("archives")
        out = self.assertOk()
        self.assertIn("WARN stale step 1", out)

    def test_overwritten_never_archived_handoff_fails_c18(self):
        """The archive must hold the previously recorded handoff."""
        self.hk_ok("record")
        self.p.commit_push("metrics")
        self.p.replace("docs/HANDOFF.md", "Mac only.", "Mac and PC.")
        self.p.commit_push("new handoff, old one lost")
        self.assertFails("C18")
        old = self.p.git("show", "%s:docs/HANDOFF.md" % self.p.s2)
        self.p.write("docs/handoffs/2026-12-01.md", old + "\n")
        self.p.commit_push("archived")
        self.assertOk()


class TestSessionsWithoutHandoff(V5Case):
    """Boot rows and the report of work done without a handoff."""

    def test_boot_records_a_boot_row(self):
        """hk boot appends a row to .hk/boots.tsv."""
        self.hk_ok("boot")
        rows = [l for l in self.p.read(".hk/boots.tsv").split("\n") if l.strip()]
        self.assertEqual(len(rows), 2)  # header + one row
        self.assertIn(self.p.s2, rows[1])

    def test_record_reports_work_commits_and_unrecorded_handoffs(self):
        """record prints the work commits since the last handoff and handoffs with no metrics row."""
        self.p.write("src/more.py", "x = 1\n")
        self.p.commit_push("work without handoff")
        out = self.hk_ok("record")
        self.assertIn("work commits since handoff: 1", out)
        self.assertIn("handoffs without metrics row: 2", out)


if __name__ == "__main__":
    unittest.main()

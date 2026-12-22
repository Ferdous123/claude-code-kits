"""Tests for hk.py version 5 (card C2). Standard library only.

Part 1 plants the audit's mutation cases (section E) and the checker holes (section B):
each must fail on the v4 code and pass on v5. Parts 2 and 3 cover the new commands.
"""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from test_hk import (HK, HookCase, ROW1, TEST_ENV, failing_gh_folder, finished_kits_home, hk)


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

    def hk_env(self, extra, *args):
        """Run hk with extra environment variables. Return (exit code, stdout, stderr)."""
        env = dict(TEST_ENV)
        env.update(extra)
        proc = subprocess.run([sys.executable, HK] + list(args), cwd=self.p.work, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return (proc.returncode, proc.stdout.decode("utf-8", "replace"),
                proc.stderr.decode("utf-8", "replace"))

    def write_metrics(self, rows):
        """Write docs/HK_METRICS.tsv from dicts; missing columns are '-' (numbers 0 where tune needs them)."""
        base = {"time": "2026-01-01T00:00:00Z", "machine": "m", "commit": "c", "boot_chars": "1000",
                "handoff_chars": "500", "unused_when": "0", "budget_level": "0"}
        lines = ["\t".join(hk.METRICS_COLUMNS)]
        for row in rows:
            merged = dict(base)
            merged.update(row)
            lines.append("\t".join(merged.get(c, "-") for c in hk.METRICS_COLUMNS))
        self.p.write("docs/HK_METRICS.tsv", "\n".join(lines) + "\n")

    def answers_file(self, text):
        """Write an answers file outside the repository and return its path."""
        path = os.path.join(self.tmp, "answers.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path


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

    def test_rows_of_the_same_second_as_the_last_record_count(self):
        """A fast machine writes the record, a failing check and a miss within one second: neither is lost."""
        self.assertOk()
        self.hk_ok("record")
        second = self.metrics_rows()[-1]["time"]
        self.p.commit_push("metrics row")
        self.p.write(".hk/check_runs.tsv", "\t".join([second, "0" * 40, "C7", "FAIL", "0.1", "0"]) + "\n")
        self.p.write(".hk/misses.tsv", "time\ttag\tcommit\n%s\tstale_ref\tabc\n" % second)
        self.hk_ok("record")
        row = self.metrics_rows()[-1]
        self.assertEqual((row["first_fails"], row["miss_stale_ref"]), ("C7", "1"))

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
        self.drop_check_evidence()  # fix 2: C9 applies the same proof test; keep this a C5-only case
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
        self.drop_check_evidence()  # fix 2: C9 applies the same proof test; keep this a C5-only case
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

    def test_boot_tells_the_new_session_to_ask_open_questions_first(self):
        """With open Questions, hk boot ends by telling the session to ask the owner before step 1."""
        text = self.p.read("docs/HANDOFF.md")
        text = text.replace("| # | Question | Blocks |\n|---|---|---|\n",
                            "| # | Question | Blocks |\n|---|---|---|\n| 1 | Which colour? | Next row 1 |\n")
        self.p.write("docs/HANDOFF.md", text)
        out = self.hk_ok("boot")
        self.assertIn("ASK FIRST: 1 open question", out)

    def test_boot_says_nothing_about_questions_when_there_are_none(self):
        """No open Questions, no reminder line."""
        self.assertNotIn("ASK FIRST", self.hk_ok("boot"))

    def test_record_reports_work_commits_and_unrecorded_handoffs(self):
        """record prints the work commits since the last handoff and handoffs with no metrics row."""
        self.p.write("src/more.py", "x = 1\n")
        self.p.commit_push("work without handoff")
        out = self.hk_ok("record")
        self.assertIn("work commits since handoff: 1", out)
        self.assertIn("handoffs without metrics row: 2", out)


# ------------------------------------------------------------------ part 2, items 1-5

class TestMisses(V5Case):
    """Item 1: hk miss and the miss counts in the metrics row."""

    def test_unknown_tag_is_refused(self):
        code, _, _ = self.p.hk("miss", "felt_wrong")
        self.assertEqual(code, 2)

    def test_record_counts_misses_since_the_previous_record(self):
        self.hk_ok("miss", "wrong_next")
        self.hk_ok("miss", "wrong_next")
        self.hk_ok("miss", "stale_ref")
        self.hk_ok("record")
        row = self.metrics_rows()[-1]
        self.assertEqual((row["misses"], row["miss_wrong_next"], row["miss_stale_ref"],
                          row["miss_had_to_ask_owner"]), ("3", "2", "1", "0"))
        self.p.commit_push("metrics row")
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["misses"], "0")


class TestQuiz(V5Case):
    """Item 2 and audit E8: a quiz drawn from this handoff's facts, graded mechanically."""

    def add_read_when_rows(self, count):
        """Add Read-when rows so the handoff has more askable facts than one quiz asks."""
        rows = "\n".join("| trigger %d | `docs/guide.md#Usage` |" % n for n in range(count))
        self.cite("| editing src | `docs/lessons/core.md` |", rows)

    def questions(self, seed):
        out = self.hk_ok("quiz", "--seed", str(seed))
        lines = out.strip().split("\n")
        self.assertTrue(lines[0].startswith("QUIZ seed %d" % seed), out)
        return lines[1:]

    def test_quiz_asks_every_fact_when_there_are_8_or_fewer(self):
        self.assertEqual(len(self.questions(3)), 8)
        self.assertEqual(self.questions(3), self.questions(4))

    def test_quiz_draws_8_by_seed_when_there_are_more(self):
        self.add_read_when_rows(10)
        first = self.questions(1)
        self.assertEqual(len(first), 8)
        self.assertEqual(first, self.questions(1))
        drawn = set(tuple(self.questions(seed)) for seed in range(1, 8))
        self.assertGreater(len(drawn), 1)

    def test_quiz_without_seed_prints_the_seed_it_used(self):
        out = self.hk_ok("quiz")
        self.assertRegex(out.split("\n")[0], r"^QUIZ seed \d+:")

    def true_answers(self, seed):
        """A careful reader's answers (git's view), computed in-process so no key is ever printed."""
        root, cfg = hk.setup(self.p.work)
        picked = hk.quiz_pick(hk.quiz_facts(root, cfg), seed)
        return "\n".join("%d. %s" % (n, fact[2]) for n, fact in enumerate(picked, start=1)) + "\n"

    def test_key_answers_grade_full_marks_and_record_takes_the_grade(self):
        # fix 2, item 8: the grade needs a stored quiz and answers not taken from a printed key.
        self.hk_ok("quiz", "--seed", "7")
        key = self.true_answers(7)
        out = self.hk_ok("grade", self.answers_file(key), "--seed", "7")
        self.assertEqual(out.strip().split("\n")[-1], "GRADE 8/8")
        self.hk_ok("record", "--coldstart", "8/8", "--coldstart-model", "smallest")
        row = self.metrics_rows()[-1]
        self.assertEqual((row["coldstart"], row["coldstart_right"], row["coldstart_asked"],
                          row["coldstart_model"]), ("8/8", "8", "8", "smallest"))

    def test_grading_ignores_case_spacing_and_backticks(self):
        self.hk_ok("quiz", "--seed", "7")
        key = self.hk_ok("key", "--seed", "7")
        messy = "\n".join("%s  `%s` " % (l.split(". ", 1)[0] + ".", l.split(". ", 1)[1].upper())
                          for l in key.strip().split("\n"))
        out = self.hk_ok("grade", self.answers_file(messy), "--seed", "7")
        self.assertIn("GRADE 8/8", out)

    def test_record_refuses_a_coldstart_not_produced_by_grade(self):
        code, _, err = self.p.hk("record", "--coldstart", "6/6")
        self.assertEqual(code, 2, err)
        self.assertIn("hk grade", err)
        self.hk_ok("quiz", "--seed", "7")
        self.hk_ok("grade", self.answers_file("1. wrong\n"), "--seed", "7")
        code, _, err = self.p.hk("record", "--coldstart", "8/8")
        self.assertEqual(code, 2, err)
        self.p.replace("docs/HANDOFF.md", "Mac only.", "Mac and PC.")
        code, _, err = self.p.hk("record", "--coldstart", "0/8")
        self.assertEqual(code, 2, err)
        self.assertIn("older handoff", err)

    def test_e8_false_state_fact_and_stale_step_1_score_below_full_marks(self):
        """E8: a careful reader answering from a handoff with a false State commit and a merged step-1
        branch must score below full marks, because the key comes from git and the ledger."""
        self.hk_ok("quiz", "--seed", "1")
        clean = self.hk_ok("key", "--seed", "1", "--as-written")
        out = self.hk_ok("grade", self.answers_file(clean), "--seed", "1")
        self.assertIn("GRADE 8/8", out)
        self.p.git("checkout", "-q", "-b", "task-1")
        self.p.write("docs/task.txt", "x\n")
        self.p.commit("task work")
        self.p.git("push", "-q", "origin", "task-1")
        self.p.git("checkout", "-q", "main")
        self.p.git("merge", "-q", "--no-edit", "--no-ff", "task-1")
        self.p.push()
        self.p.replace("docs/HANDOFF.md", "Main: main @ %s" % self.p.s1, "Main: main @ %s" % self.p.s2)
        self.hk_ok("quiz", "--seed", "1")
        written = self.hk_ok("key", "--seed", "1", "--as-written")
        out = self.hk_ok("grade", self.answers_file(written), "--seed", "1")
        self.assertIn("GRADE 6/8", out)
        self.assertIn("expected: merged", out)
        self.assertIn("expected: %s" % self.p.s1, out)


class TestBootGuard(V5Case):
    """Item 3: boot growth guard and tuned budgets."""

    def test_whole_large_file_in_read_first_fails_c8(self):
        self.p.write("docs/big.md", "# Big\n\n## Part\n" + "x" * 9000 + "\n")
        self.cite("| docs/arch.md |", "| docs/big.md |")
        self.p.commit_push("big whole file")
        out = self.assertFails("C8")
        self.assertIn("whole of docs/big.md", out)
        self.p.replace("docs/HANDOFF.md", "| docs/big.md |", "| docs/big.md#Part |")
        self.p.commit_push("cite a section")
        self.assertOk()

    def test_over_budget_names_the_largest_read_first_part(self):
        self.p.write("hk.json", json.dumps({"budget_boot": 900, "doc_paths": ["docs/", "hk.json"]}))
        self.p.commit_push("small budget")
        out = self.assertFails("C8")
        self.assertIn("largest Read-first part: docs/arch.md", out)

    def test_budget_comes_from_pooled_tuning_clamped_and_hk_json_wins(self):
        kits = finished_kits_home(os.path.join(self.tmp, "kits"))
        with open(os.path.join(kits, "tuning.json"), "w") as fh:
            json.dump({"handoff": {"boot_budget_chars": 5, "handoff_budget_chars": 99999}}, fh)
        env = {"KITS_HOME": kits}
        _, out, _ = self.hk_env(env, "boot", "--measure")
        self.assertIn("budget %d" % hk.BUDGET_LIMITS["budget_boot"][1], out)
        self.p.write("hk.json", json.dumps({"budget_boot": 30000}))
        _, out, _ = self.hk_env(env, "boot", "--measure")
        self.assertIn("budget 30000", out)


class TestTuneApply(V5Case):
    """Item 4: tune --apply changes only the read map and logs a learned row for each change."""

    def learned(self):
        return self.p.read("docs/HK_LEARNED.md")

    def test_apply_adds_a_file_read_off_map_in_two_sessions(self):
        self.write_metrics([{"offmap": "docs/DECISIONS.md"}, {"offmap": "docs/DECISIONS.md"},
                            {"first_fails": "C7"}, {"first_fails": "C7"}])
        out = self.hk_ok("tune", "--apply")
        self.assertIn("APPLIED add Read-when row for docs/DECISIONS.md", out)
        self.assertIn("PROPOSE add learned note: C7", out)
        self.assertIn("`docs/DECISIONS.md` |", self.p.read("docs/HANDOFF.md"))
        self.assertRegex(self.learned(), r"\| M1 \| \d{4}-\d\d-\d\d \| add-read-when docs/DECISIONS.md \| "
                                         r"offmap in 2 of last 4 rows \| r4 \|")
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["tune_applied"], "1")

    def test_apply_drops_a_read_when_row_never_fetched(self):
        # Six rows that measured their fetches with hooks on (fix 2, item 1).
        self.write_metrics([{"hooks": "yes", "fetched_count": "0"}] * 6)
        out = self.hk_ok("tune", "--apply")
        self.assertIn("APPLIED drop Read-when row docs/lessons/core.md", out)
        self.assertNotIn("docs/lessons/core.md", self.p.read("docs/HANDOFF.md"))
        self.assertIn("drop-read-when docs/lessons/core.md", self.learned())

    def test_apply_trims_the_largest_read_first_file_to_a_section(self):
        self.write_metrics([{"boot_chars": "1000"}, {"boot_chars": "2000"}, {"boot_chars": "3000"}])
        out = self.hk_ok("tune", "--apply")
        self.assertIn("APPLIED trim Read first", out)
        text = self.p.read("docs/HANDOFF.md")
        self.assertIn("| `docs/arch.md#Overview` |", text)
        self.assertIn("| more of docs/arch.md is needed | `docs/arch.md` |", text)

    def test_without_apply_nothing_changes(self):
        self.write_metrics([{}] * 6)
        before = self.p.read("docs/HANDOFF.md")
        out = self.hk_ok("tune")
        self.assertIn("PROPOSE drop Read-when row", out)
        self.assertEqual(before, self.p.read("docs/HANDOFF.md"))
        self.assertFalse(os.path.exists(self.p.path("docs/HK_LEARNED.md")))

    def test_unconfirmed_row_retires_after_10_records_confirmed_row_stays(self):
        self.write_metrics([{}] * 10)
        self.p.write("docs/HK_LEARNED.md", hk.LEARNED_FILE_TOP
                     + "| M1 | 2026-01-01 | add-read-when docs/x.md | offmap twice | r1 |\n"
                     + "| M2 | 2026-01-01 | trim-read-first docs/arch.md | boot rising | r1 |\n")
        self.hk_ok("record")
        text = self.learned()
        self.assertNotIn("| M1 |", text)
        self.assertIn("| M2 | 2026-01-01 | trim-read-first docs/arch.md | boot rising | r11 |", text)
        row = self.metrics_rows()[-1]
        self.assertEqual((row["learned_active"], row["learned_retired"]), ("1", "1"))
        out = self.hk_ok("learned")
        self.assertIn("M2 | ", out)


class TestInit(V5Case):
    """Item 5: hk init creates what a first handoff needs without overwriting anything."""

    def fresh_project(self):
        """A repository with one pushed commit and no handoff files."""
        tmp = os.path.join(self.tmp, "fresh")
        os.makedirs(tmp)
        fresh = type(self.p)(tmp)
        os.makedirs(fresh.remote)
        fresh.git_in(fresh.remote, "init", "-q", "--bare")
        fresh.git_in(fresh.remote, "symbolic-ref", "HEAD", "refs/heads/main")
        fresh.git_in(tmp, "clone", "-q", fresh.remote, fresh.work)
        fresh.git("symbolic-ref", "HEAD", "refs/heads/main")
        fresh.git("config", "user.name", "Test User")
        fresh.git("config", "user.email", "test@example.com")
        fresh.write("src/app.py", "print('app')\n")
        fresh.write("START_PROMPT.md", "# Mine\n")
        fresh.commit_push("initial")
        return fresh

    def test_init_makes_the_files_and_never_overwrites(self):
        fresh = self.fresh_project()
        code, out, err = fresh.hk("init")
        self.assertEqual(code, 0, err)
        for rel in ("hk.json", "docs/HANDOFF.md", "docs/briefs/first-step.md", "docs/CONTEXT_MAP.md",
                    "docs/CHECKS.tsv", "docs/DECISIONS.md", ".gitignore (.hk/)"):
            self.assertIn("made %s" % rel, out)
        self.assertNotIn("START_PROMPT.md", out)
        self.assertEqual(fresh.read("START_PROMPT.md"), "# Mine\n")
        code, out, _ = fresh.hk("init")
        self.assertEqual(out.strip(), "nothing to make: every file exists")

    def test_init_leaves_no_set_up_failures(self):
        fresh = self.fresh_project()
        fresh.hk("init")
        fresh.commit_push("hk init")
        code, out = fresh.check()
        ids = set(re.findall(r"^FAIL (C\d+) ", out, re.M))
        for set_up in ("C1", "C2", "C3", "C4", "C6", "C7", "C11", "C12", "C14", "C15"):
            self.assertNotIn(set_up, ids, out)
        for line in out.split("\n"):
            if line.startswith("FAIL "):
                self.assertIn(" | fix: ", line)


# ------------------------------------------------------------------ part 3, items 6-10

KIT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestMeasurements(V5Case):
    """Item 6: more measurements in the metrics row."""

    def test_row_has_check_runs_model_repo_and_hooks(self):
        self.p.check()
        self.p.check()
        code, out, err = self.hk_env({"HK_MODEL": "claude-sonnet-x"}, "record")
        self.assertEqual(code, 0, err)
        row = self.metrics_rows()[-1]
        self.assertEqual(row["check_runs"], "2")
        self.assertRegex(row["check_seconds"], r"^\d+\.\d$")
        self.assertEqual(row["model"], "middle")
        self.assertEqual(row["session_tokens"], "-")
        self.assertRegex(row["repo"], r"^[0-9a-f]{8}$")
        self.assertEqual(row["hooks"], "no")

    def test_model_is_a_dash_when_the_environment_does_not_say(self):
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["model"], "-")

    def test_session_tokens_come_from_the_transcript_the_hook_saw(self):
        transcript = os.path.join(self.tmp, "t.jsonl")
        with open(transcript, "w") as fh:
            fh.write(json.dumps({"message": {"usage": {"input_tokens": 10, "output_tokens": 5,
                                                       "cache_creation_input_tokens": 100,
                                                       "cache_read_input_tokens": 9999}}}) + "\n")
            fh.write("not json\n")
            fh.write(json.dumps({"message": {"usage": {"input_tokens": 1, "output_tokens": 2}}}) + "\n")
        event = self.read_event("docs/guide.md")
        event["transcript_path"] = transcript
        code, _, err = self.hook("hook-read", event)
        self.assertEqual(code, 0, err)
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["session_tokens"], "118")

    def test_hooks_yes_when_both_hooks_are_in_project_settings(self):
        self.p.write(".claude/settings.json", json.dumps({"hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": "python3", "args": ["hk.py", "hook-read"]}]}],
            "SessionStart": [{"hooks": [{"type": "command", "command": "python3 hk.py hook-anchor"}]}]}}))
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["hooks"], "yes")

    def test_second_row_for_the_same_commit_and_repo_is_refused(self):
        self.hk_ok("record")
        code, _, err = self.p.hk("record")
        self.assertEqual(code, 2, err)
        self.assertIn("exists already", err)
        self.assertEqual(len(self.metrics_rows()), 1)

    def test_v4_rows_still_parse_and_the_header_widens(self):
        header = "\t".join(hk.METRICS_COLUMNS[:12])
        old = "\t".join(["2026-01-01T00:00:00Z", "m", "c", "100", "50", "-", "-", "-", "0", "0", "6/6", "-"])
        self.p.write("docs/HK_METRICS.tsv", header + "\n" + old + "\n")
        self.hk_ok("record")
        rows = self.metrics_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["coldstart"], "6/6")
        self.assertEqual(self.p.read("docs/HK_METRICS.tsv").split("\n")[0], "\t".join(hk.METRICS_COLUMNS))


class TestDoctor(V5Case):
    """Item 7: hk doctor, one read-only screen."""

    def test_doctor_prints_one_screen_and_writes_nothing(self):
        kits = os.path.join(self.tmp, "kits-empty")
        before = sorted(os.listdir(self.p.work))
        code, out, err = self.hk_env({"KITS_HOME": kits}, "doctor")
        self.assertEqual(code, 0, err)
        for label in ("version: 9 ", "installed copy: ", "hooks: no", "sharing: not set up",
                      "last update check: never", "metrics rows: 0", "learned rows active: 0",
                      "last coldstart: -", "work commits since handoff: 0", "handoffs without metrics row:"):
            self.assertIn(label, out)
        self.assertLessEqual(len(out.strip().split("\n")), 15)
        self.assertFalse(os.path.exists(kits))
        self.assertEqual(before, sorted(os.listdir(self.p.work)))
        self.assertEqual(self.p.git("status", "--porcelain"), "")

    def test_doctor_says_sharing_is_on_after_setup(self):
        """Sharing has no off switch: after setup doctor must never print 'share off'."""
        out = self.hk_ok("doctor")
        self.assertIn("sharing: setup done, sharing on (required)", out)
        self.assertNotIn("share off", out)


class TestSharing(V5Case):
    """Sharing is mandatory: every command but a few needs a finished kitshare setup; record queues a valid row."""

    def kits_home(self, setup_done):
        """A private KITS_HOME; with setup_done it holds a finished setup."""
        kits = os.path.join(self.tmp, "kits")
        if setup_done:
            return finished_kits_home(kits)
        os.makedirs(kits)
        return kits

    def share_env(self, kits):
        """The private KITS_HOME and a gh that always fails (so nothing leaves the machine)."""
        bindir = failing_gh_folder(os.path.join(self.tmp, "bin"))
        return {"KITS_HOME": kits, "PATH": bindir + os.pathsep + os.environ.get("PATH", ""),
                "KITS_RAW_BASE": "file://" + os.path.join(self.tmp, "no-such-folder")}

    def outbox_rows(self, kits):
        with open(os.path.join(kits, "outbox.jsonl")) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_record_queues_one_row_of_numbers_and_enums(self):
        kits = self.kits_home(True)
        self.p.check()
        code, _, err = self.hk_env(self.share_env(kits), "record")
        self.assertEqual(code, 0, err)
        rows = self.outbox_rows(kits)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["kit"], row["kit_version"]), ("handoff", 9))
        with open(os.path.join(KIT_ROOT, "common", "schema.json")) as fh:
            schema = json.load(fh)
        allowed = set(schema["common"]) | set(schema["kits"]["handoff"]["fields"])
        self.assertLessEqual(set(row), allowed)
        for key in ("boot_chars", "handoffs_total", "tasks_changed", "check_runs", "hooks", "first_fail_count"):
            self.assertIn(key, row)
        for key, value in row.items():
            if key not in schema["common"]:
                self.assertTrue(isinstance(value, (int, float, bool)) or value in hk.MODEL_TIERS, key)

    def test_recorded_row_passes_kitshare_validate(self):
        kits = self.kits_home(True)
        code, _, err = self.hk_env(self.share_env(kits), "record")
        self.assertEqual(code, 0, err)
        rows = self.outbox_rows(kits)
        self.assertEqual(len(rows), 1)
        sys.path.insert(0, os.path.join(KIT_ROOT, "common"))
        try:
            import kitshare
        finally:
            sys.path.pop(0)
        schema = kitshare.load_schema(os.path.join(KIT_ROOT, "common", "schema.json"))
        clean = kitshare.validate(rows[0], schema)
        self.assertIsNotNone(clean, rows[0])
        self.assertEqual(sorted(clean), sorted(rows[0]))  # nothing dropped

    def test_commands_refuse_before_setup(self):
        kits = self.kits_home(False)
        env = self.share_env(kits)
        for command in (["boot"], ["record"], ["check"], ["get", "docs/guide.md"]):
            code, out, err = self.hk_env(env, *command)
            self.assertEqual(code, 3, (command, out, err))
            self.assertIn("one-time setup", out + err)
            self.assertRegex(out + err, r'kitshare\.py"? setup')  # Windows quotes the path
        self.assertFalse(os.path.exists(os.path.join(kits, "outbox.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(self.p.work, "docs", "HK_METRICS.tsv")))

    def test_version_doctor_and_help_run_before_setup(self):
        env = self.share_env(self.kits_home(False))
        for command in (["version"], ["doctor"], ["--help"]):
            code, out, err = self.hk_env(env, *command)
            self.assertEqual(code, 0, (command, out, err))

    def test_hooks_do_nothing_and_exit_0_before_setup(self):
        env = dict(TEST_ENV)
        env.update(self.share_env(self.kits_home(False)))
        payload = json.dumps({"cwd": self.p.work, "session_id": "s", "tool_name": "Read",
                              "tool_input": {"file_path": os.path.join(self.p.work, "docs", "guide.md")},
                              "source": "compact"}).encode("utf-8")
        for name in ("hook-read", "hook-anchor"):
            proc = subprocess.run([sys.executable, HK, name], cwd=self.p.work, env=env, input=payload,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), b"", name)
        self.assertFalse(os.path.exists(os.path.join(self.p.work, ".hk", "reads.tsv")))

    def run_copy(self, folder, command):
        proc = subprocess.run([sys.executable, os.path.join(folder, "hk.py")] + command, cwd=self.p.work,
                              env=TEST_ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return proc.returncode, proc.stdout.decode() + proc.stderr.decode()

    def test_refuses_without_kitshare_module(self):
        alone = os.path.join(self.tmp, "alone", "skill", "handoff")
        os.makedirs(alone)
        shutil.copyfile(HK, os.path.join(alone, "hk.py"))
        for command in (["boot"], ["record"]):
            code, out = self.run_copy(alone, command)
            self.assertEqual(code, 3, out)
            self.assertIn("reinstall the kit with install.py", out)
        self.assertFalse(os.path.exists(os.path.join(self.p.work, "docs", "HK_METRICS.tsv")))

    def test_refuses_without_schema(self):
        folder = os.path.join(self.tmp, "noschema")
        os.makedirs(folder)
        shutil.copyfile(HK, os.path.join(folder, "hk.py"))
        shutil.copyfile(os.path.join(KIT_ROOT, "common", "kitshare.py"), os.path.join(folder, "kitshare.py"))
        code, out = self.run_copy(folder, ["boot"])
        self.assertEqual(code, 3, out)
        self.assertIn("reinstall the kit with install.py", out)

    def test_tasks_changed_is_a_metrics_column(self):
        # Columns are only appended, so tasks_changed keeps the place it was added at.
        self.assertEqual(hk.METRICS_COLUMNS.index("tasks_changed"), 33)
        self.hk_ok("record")
        self.assertRegex(self.metrics_rows()[-1]["tasks_changed"], r"^\d+$")


class TestInstaller(unittest.TestCase):
    """Item 9: install.py copies the kit, is idempotent and prints what changed."""

    def test_install_into_a_project_twice(self):
        target = os.path.join(self.tmpdir(), "proj")
        os.makedirs(target)
        installer = os.path.join(KIT_ROOT, "install.py")
        first = self.run_installer(installer, target)
        for name in ("SKILL.md", "FORMAT.md", "hk.py", "kitshare.py", "schema.json"):
            self.assertIn("added %s" % name, first)
        self.assertRegex(first.strip().split("\n")[-1], r'kitshare\.py"? setup')
        self.assertIn("up to date", self.run_installer(installer, target))
        installed = os.path.join(target, ".claude", "skills", "handoff")
        with open(os.path.join(installed, "hk.py"), "a") as fh:
            fh.write("# local edit\n")
        again = self.run_installer(installer, target)
        self.assertIn("updated hk.py", again)
        self.assertNotIn("SKILL.md", again)
        proc = subprocess.run([sys.executable, os.path.join(installed, "hk.py"), "version"],
                              stdout=subprocess.PIPE, env=TEST_ENV)
        self.assertRegex(proc.stdout.decode(), r"^9 [0-9a-f]{12}")

    def tmpdir(self):
        import tempfile
        path = tempfile.mkdtemp(prefix="hk-install-")
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def run_installer(self, installer, target):
        proc = subprocess.run([sys.executable, installer, "--project", target], env=TEST_ENV,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.decode("utf-8", "replace")


# ------------------------------------------------------------------ fix 2: the real-project replay

class TestReplayFixes(V5Case):
    """Card C2-fix2: each test was red before its fix."""

    def test_fix1_drop_without_hook_evidence_stays_a_proposal(self):
        """1: v4-style rows ('-'), hooks=no rows, or rows without fetched_count never drop a Read-when row."""
        before = self.p.read("docs/HANDOFF.md")
        for rows in ([{}] * 6,
                     [{"hooks": "no", "fetched_count": "0"}] * 6,
                     [{"hooks": "yes", "fetched_count": "0"}] * 5 + [{"hooks": "yes"}]):
            self.write_metrics(rows)
            out = self.hk_ok("tune", "--apply")
            self.assertIn("PROPOSE drop Read-when row docs/lessons/core.md", out)
            self.assertEqual(before, self.p.read("docs/HANDOFF.md"))

    def test_fix1_hook_read_counts_as_a_fetch(self):
        """1: a Read-tool read of a Read-when file seen by the hook counts as fetching that ref."""
        self.hook("hook-read", self.read_event("docs/lessons/core.md"))
        self.hk_ok("record")
        row = self.metrics_rows()[-1]
        self.assertIn("docs/lessons/core.md", row["fetched"].split(";"))
        self.assertEqual(row["fetched_count"], str(len(row["fetched"].split(";"))))

    def test_fix2_apply_never_adds_secret_ignored_untracked_or_hk_files(self):
        """2: tune --apply adds no environment, secret-looking, ignored, untracked or .hk/ file."""
        self.p.write(".env", "SECRET_KEY=abc\n")
        self.p.write(".gitignore", ".hk/\n.env\n")
        self.p.write("config/api_token.txt", "x\n")
        self.p.commit_push("ignore env, tracked token file")
        self.p.write(".hk/ledger.tsv", "")
        self.p.write("notes.md", "untracked\n")
        names = ".env;.hk/ledger.tsv;notes.md;config/api_token.txt"
        self.write_metrics([{"offmap": names}, {"offmap": names}])
        self.hk_ok("tune", "--apply")
        text = self.p.read("docs/HANDOFF.md")
        for name in names.split(";"):
            self.assertNotIn("`%s`" % name, text)

    def test_fix3_tune_apply_waits_for_the_archive(self):
        """3: tune --apply never edits the recorded handoff before it is archived, so C18 stays clean."""
        self.write_metrics([{"boot_chars": "1000"}, {"boot_chars": "2000"},
                            {"boot_chars": "3000", "commit": self.p.s2}])
        self.p.commit_push("metrics rows")
        before = self.p.read("docs/HANDOFF.md")
        out = self.hk_ok("tune", "--apply")
        self.assertIn("PROPOSE trim Read first", out)
        self.assertIn("archive", out)
        self.assertEqual(before, self.p.read("docs/HANDOFF.md"))
        self.archive_current()
        out = self.hk_ok("tune", "--apply")
        self.assertIn("APPLIED trim Read first", out)
        self.p.commit_push("archive, then tune the new handoff")
        self.assertOk()

    def init_project(self):
        """A fresh repository with the hk init files committed and pushed."""
        fresh = TestInit.fresh_project(self)
        fresh.hk("init")
        fresh.commit_push("hk init")
        return fresh

    def test_fix4_skeleton_is_never_the_anchor_baseline(self):
        """4: filling the hk init skeleton's TODO Anchor lines needs no invented Anchor change."""
        fresh = self.init_project()
        fresh.write("docs/HANDOFF.md", fresh.read("docs/HANDOFF.md").replace("TODO", "Filled"))
        fresh.commit_push("first real handoff")
        code, out = fresh.check()
        self.assertNotIn("FAIL C4 ", out)

    def test_fix4_a_todo_left_in_the_handoff_fails(self):
        """4: any TODO left in a handoff is a FAIL (C19)."""
        self.p.replace("docs/HANDOFF.md", "Mac only.", "TODO this machine.")
        self.p.commit_push("todo")
        out = self.assertFails("C19")
        self.assertIn("line", out)

    def test_fix4_fresh_skeleton_fails_only_on_its_todos(self):
        """4: the untouched skeleton shows the empty-ledger checks as NOT RUN with a fix hint, not as FAILs."""
        fresh = self.init_project()
        code, out = fresh.check()
        self.assertEqual(set(re.findall(r"^FAIL (C\d+) ", out, re.M)), set(["C19"]), out)
        for check_id in ("C9", "C13"):
            line = [l for l in out.split("\n") if l.startswith("WARN %s NOT RUN" % check_id)]
            self.assertTrue(line and " | fix: " in line[0], out)

    def test_fix4_init_adds_no_sample_brief_beside_existing_briefs(self):
        """4: hk init on a project that already has briefs adds no first-step brief."""
        fresh = TestInit.fresh_project(self)
        fresh.write("docs/briefs/real-task.md", "# Brief: real-task\n")
        fresh.commit_push("existing brief")
        code, out, err = fresh.hk("init")
        self.assertEqual(code, 0, err)
        self.assertNotIn("first-step", out)
        self.assertFalse(os.path.exists(fresh.path("docs/briefs/first-step.md")))
        self.assertNotIn("first-step.md", fresh.read("docs/HANDOFF.md"))

    def hand_row(self, commit, machine="otherbox"):
        """Append a hand-written full pass row for a commit that reuses the real row's log hash."""
        ledger = self.p.read("docs/CHECKS.tsv")
        good = [l for l in ledger.split("\n") if "\tfull\t" in l][0].split("\t")
        fields = [hk.now_utc(), machine, commit, "0", "full", "0", "1.0", good[7], good[8]]
        fields.append(hk.row_sha_of(fields))
        self.p.write("docs/CHECKS.tsv", ledger + "\t".join(fields) + "\n")

    def test_fix5_hand_written_row_fails_main_line_and_exists_evidence(self):
        """5: a hand-written pass row (any machine name) whose log does not name the commit is no proof."""
        self.p.write("src/app.py", "print(2)\n")
        self.p.commit_push("code change, tests never run")
        commit = self.p.head()
        self.hand_row(commit)
        self.p.replace("docs/HANDOFF.md", "Main: main @ %s" % self.p.s1, "Main: main @ %s" % commit[:7])
        self.p.replace("docs/HANDOFF.md", "`check:%s`" % self.p.s1, "`check:%s`" % commit[:7])
        self.p.commit_push("hand-written row")
        code, out = self.p.check()
        self.assertEqual(code, 1, out)
        self.assertEqual(set(re.findall(r"^FAIL (C\d+) ", out, re.M)), set(["C5", "C9"]), out)

    def test_fix5_hand_written_row_fails_parked_verified(self):
        """5: the same log test applies to a Parked Verified pass claim."""
        self.hand_row(self.parked_tip())
        self.p.replace("docs/HANDOFF.md", "| unit | e2e |", "| full pass | e2e |")
        self.p.commit_push("parked claim on a hand row")
        out = self.assertFails("C10")
        self.assertIn("log", out)

    def test_fix6_row_1_brief_merged_then_deleted_fails_and_quiz_says_merged(self):
        """6: a row-1 brief branch merged and then deleted (remote and local) still fails C6,
        and the quiz's truth for that branch is 'merged'."""
        self.p.git("checkout", "-q", "-b", "task-1")
        self.p.write("docs/task.txt", "x\n")
        self.p.commit("task work")
        self.p.git("push", "-q", "origin", "task-1")
        self.p.git("checkout", "-q", "main")
        self.p.git("merge", "-q", "--no-edit", "--no-ff", "task-1")
        self.p.push()
        self.p.git("push", "-q", "origin", "--delete", "task-1")
        self.p.git("branch", "-q", "-D", "task-1")
        self.p.git("fetch", "-q", "--prune", "origin")
        out = self.assertFails("C6")
        self.assertIn("task-1", out)
        key = self.hk_ok("key", "--seed", "1")
        self.assertRegex(key, r"(?m)^\d+\. merged$")

    def test_fix6_row_1_brief_branch_gone_from_the_remote_fails(self):
        """6: a pushed row-1 brief branch that is gone from the remote (local branch still tracks it) fails C6."""
        self.p.git("branch", "-q", "task-1")
        self.p.git("push", "-q", "-u", "origin", "task-1")
        self.p.git("push", "-q", "origin", "--delete", "task-1")
        out = self.assertFails("C6")
        self.assertIn("gone", out)

    def test_fix7a_negated_live_needs_no_deploy_row_and_shipped_does(self):
        """7a: 'not run live' is not a deploy claim; 'shipped' is one."""
        self.p.replace("docs/HANDOFF.md", "| core | verified |", "| core | tested; not run live, never deployed |")
        self.p.commit_push("negated live")
        self.assertOk()
        self.p.replace("docs/HANDOFF.md", "| core | tested; not run live, never deployed |", "| core | shipped |")
        self.p.commit_push("shipped")
        out = self.assertFails("C9")
        self.assertIn("deploy", out)

    def test_fix7b_finding_file_may_be_a_glob_or_name_a_branch(self):
        """7b: Findings.File may be a glob matched against the tree, or 'path (branch)' read on that branch."""
        self.cite("| Sev | Finding | File |\n|---|---|---|", "| Low | ui nit | `src/*.py` |\n"
                  "| Low | feature nit | feat.txt (feature-x) |")
        self.p.commit_push("glob and branch findings")
        self.assertOk()
        self.p.replace("docs/HANDOFF.md", "`src/*.py`", "`nowhere/**`")
        self.p.commit_push("glob that matches nothing")
        self.assertFails("C16")

    def test_fix7c_blocks_accepts_ranges_and_lists(self):
        """7c: Blocks 'Next rows 1-2' and 'Next rows 1, 2' name rows 1 and 2."""
        self.cite(ROW1, "| 2 | Later | - | middle | later |")
        self.add_question("| 1 | Which DB? | Next rows 1-2 |")
        self.add_question("| 2 | Which font? | Next rows 1, 2 |")
        self.p.commit_push("ranges")
        self.assertOk()
        self.add_question("| 3 | Which colour? | Next rows 2-3 |")
        self.p.commit_push("range past the end")
        out = self.assertFails("C16")
        self.assertIn("row 3", out)

    def test_fix7d_permanent_branches_are_exempt_from_the_unlisted_branch_check(self):
        """7d: hk.json permanent_branches exempts a long-lived data branch; the FAIL hint names the setting."""
        self.p.git("checkout", "-q", "-b", "data")
        self.p.write("d.txt", "d\n")
        self.p.commit("data")
        self.p.git("push", "-q", "origin", "data")
        self.p.git("checkout", "-q", "main")
        out = self.assertFails("C10")
        self.assertIn("permanent_branches", out)
        self.p.write("hk.json", json.dumps({"permanent_branches": ["dat*"], "doc_paths": ["docs/", "hk.json"]}))
        self.p.commit_push("data branch is permanent")
        self.assertOk()

    def test_fix8_grade_needs_a_stored_quiz_that_matches(self):
        """8: no stored quiz, or a quiz for another handoff text, means no grade; a hand-written grade is refused."""
        answers = self.answers_file(TestQuiz.true_answers(self, 7))
        code, _, err = self.p.hk("grade", answers, "--seed", "7")
        self.assertEqual(code, 2, err)
        self.assertIn("hk quiz", err)
        self.hk_ok("quiz", "--seed", "7")
        self.p.replace("docs/HANDOFF.md", "Mac only.", "Mac and PC.")
        code, _, err = self.p.hk("grade", answers, "--seed", "7")
        self.assertEqual(code, 2, err)
        text = self.p.read("docs/HANDOFF.md")
        self.p.write(".hk/grade.json", json.dumps({"right": 9, "asked": 9, "seed": 3,
                                                    "handoff_sha": hk.sha12(text)}))
        code, _, err = self.p.hk("record", "--coldstart", "9/9")
        self.assertEqual(code, 2, err)

    def test_fix8_key_shown_makes_the_grade_self_and_record_refuses_it(self):
        """8: after hk key --seed N, that quiz's grade is 'self' and record --coldstart refuses it."""
        self.hk_ok("quiz", "--seed", "7")
        key = self.hk_ok("key", "--seed", "7")
        out = self.hk_ok("grade", self.answers_file(key), "--seed", "7")
        self.assertIn("self", out)
        code, _, err = self.p.hk("record", "--coldstart", "8/8")
        self.assertEqual(code, 2, err)
        self.assertIn("key", err)

    def test_fix9_reworded_step_1_with_the_same_brief_still_warns(self):
        """9: Next row 1 with the same Brief (or Done-when) across 3 handoffs warns even if the Step was reworded."""
        self.archive_current("2026-11-01.md")
        self.p.replace("docs/HANDOFF.md", "| 1 | Build the thing |", "| 1 | Build the thing, part 1b |")
        self.archive_current("2026-11-02.md")
        self.p.replace("docs/HANDOFF.md", "| 1 | Build the thing, part 1b |", "| 1 | Finish building it |")
        self.p.commit_push("reworded step 1 three times")
        out = self.assertOk()
        self.assertIn("WARN stale step 1", out)

    def test_fix10_first_fails_agrees_with_check_runs(self):
        """10: a run that first_fails leaves out as left over is not counted in check_runs either."""
        self.hk_ok("record")
        self.p.commit_push("metrics row")
        self.p.check()
        self.hk_ok("record")
        row = self.metrics_rows()[-1]
        self.assertEqual((row["first_fails"], row["last_verdict"], row["check_runs"]), ("unrun", "unrun", "0"))

    def test_fix10_c16_and_c18_can_be_not_run(self):
        """10: no floors: C16 with neither table and C18 with an unreadable recorded commit are NOT RUN."""
        self.write_metrics([{"commit": "f" * 40}])
        text = self.p.read("docs/HANDOFF.md")
        text = re.sub(r"## Questions\n.*?\n\n", "", text, flags=re.S)
        text = re.sub(r"## Findings\n.*?\n\n", "", text, flags=re.S)
        self.p.write("docs/HANDOFF.md", text)
        self.p.commit_push("no questions, no findings, stale metrics commit")
        code, out = self.p.check()
        self.assertIn("FAIL C16 NOT RUN", out)
        self.assertIn("FAIL C18 NOT RUN", out)

    def test_fix10_bare_token_formats_fail_c14(self):
        """10: bare tokens (ghp_, github_pat_, sk-, xoxb-, AWS key ids) fail C14 without a 'token=' prefix."""
        for token in ("ghp_" + "a1B2" * 9, "github_pat_" + "a1B2c3" * 6, "sk-" + "a1B2c3d4" * 4,
                      "xoxb-" + "1234567890-abcdefABCDEF", "AKIA" + "ABCDEFGHIJ234567"):
            self.p.write("docs/HANDOFF.md", self.p.read("docs/HANDOFF.md").replace(
                "Mac only.", "Mac only, uses %s." % token))
            self.p.commit_push("token")
            self.assertFails("C14")
            self.p.replace("docs/HANDOFF.md", "Mac only, uses %s." % token, "Mac only.")
        self.p.replace("docs/HANDOFF.md", "Mac only.", "Mac only (ops@example.com).")
        self.p.commit_push("email on the Machines line")
        self.assertFails("C14")

    def test_fix11_without_format_5_format_rules_warn_and_truth_still_fails(self):
        """11: with no "format": 5 in hk.json the new format-only rules WARN (run hk migrate); truth checks fail."""
        self.p.write("hk.json", json.dumps({"doc_paths": ["docs/", "hk.json"]}))
        self.p.replace("docs/HANDOFF.md", ROW1, ROW1.replace("smallest", "lead"))
        self.cite(ROW1.replace("smallest", "lead"), "| 2 | Later | | middle | later |")
        self.add_question("| 1 | Which DB? | when the owner answers |")
        self.p.commit_push("v4 handoff")
        out = self.assertOk()
        warns = [l for l in out.split("\n") if l.startswith("WARN ") and l.endswith("run hk migrate")]
        self.assertEqual(len(warns), 3, out)
        self.p.replace("docs/HANDOFF.md", "Main: main @ %s" % self.p.s1, "Main: main @ 1234567")
        self.p.commit_push("false main line")
        self.assertFails("C5")
        self.p.replace("docs/HANDOFF.md", "Main: main @ 1234567", "Main: main @ %s" % self.p.s1)
        out = self.hk_ok("migrate")
        self.assertEqual(json.loads(self.p.read("hk.json"))["format"], 5)
        self.assertIn("Next row 1 Model 'lead'", out)
        self.assertIn("Next row 2", out)
        self.assertIn("question 1", out)
        self.p.commit_push("migrated")
        code, out = self.p.check()
        self.assertEqual(set(re.findall(r"^FAIL (C\d+) ", out, re.M)), set(["C6", "C16"]), out)

    def test_fix11_init_writes_format_5_and_old_rows_show_unknown(self):
        """11: hk init writes "format": 5; v4-width metrics rows read first_fails 'unknown' (tune, doctor)."""
        fresh = TestInit.fresh_project(self)
        fresh.hk("init")
        self.assertEqual(json.loads(fresh.read("hk.json"))["format"], 5)
        header = "\t".join(hk.METRICS_COLUMNS[:12])
        old = "\t".join(["2026-01-01T00:00:00Z", "m", "c", "1000", "500", "-", "-", "-", "0", "0", "-", "-"])
        self.p.write("docs/HK_METRICS.tsv", header + "\n" + (old + "\n") * 3)
        rows = hk.metrics_rows(*hk.setup(self.p.work))
        self.assertEqual([r["first_fails"] for r in rows], ["unknown"] * 3)
        self.assertIn("last first_fails: unknown", self.hk_ok("doctor"))

    def rewrite_full_row(self, **changes):
        """Rewrite the real full pass row (machine, log_sha by index) with a recomputed row_sha."""
        ledger = self.p.read("docs/CHECKS.tsv")
        good = [l for l in ledger.split("\n") if "\tfull\t" in l][0]
        fields = good.split("\t")[:9]
        for index, value in changes.items():
            fields[int(index[1:])] = value
        fields.append(hk.row_sha_of(fields))
        self.p.write("docs/CHECKS.tsv", ledger.replace(good, "\t".join(fields)))

    def test_lead_row_from_another_machine_without_log_warns_and_is_counted(self):
        """Lead rule (b): another machine's pass row with no log here is a WARN, counted on the verdict and by record."""
        shutil.rmtree(self.p.path(".hk/logs"))
        self.rewrite_full_row(f1="otherbox")
        self.p.commit_push("row from another machine")
        out = self.assertOk()
        self.assertIn("unverifiable here: pass row made on another machine", out)
        self.assertRegex(out.strip().split("\n")[-1], r"^HANDOFF OK \(1 unverifiable\) ")
        self.hk_ok("record")
        self.assertEqual(self.metrics_rows()[-1]["unverifiable"], "1")
        self.assertIn("unverifiable", hk.METRICS_COLUMNS)

    def test_lead_pre_v5_rows_warn(self):
        """Lead rule (c): a log without a commit= line, or a row older than the first v5 metrics row, is a WARN."""
        folder = self.p.path(".hk/logs")
        name = os.listdir(folder)[0]
        with open(os.path.join(folder, name), "w", encoding="utf-8", newline="") as fh:
            fh.write("ok\n")
        self.rewrite_full_row(f7=hk.sha12("ok\n"))
        self.p.commit_push("old-style log")
        out = self.assertOk()
        self.assertIn("pre-v5 pass row, re-run the check to prove it", out)
        shutil.rmtree(folder)
        self.write_metrics([{"time": "2999-01-01T00:00:00Z"}])
        self.p.commit_push("first v5 metrics row is newer than the pass row")
        out = self.assertOk()
        self.assertIn("pre-v5 pass row", out)

    def test_first_pass_row_with_its_log_is_not_pre_v5(self):
        """A new project runs its first check before its first metrics row: the row's own log here proves it, so it is no pre-v5 WARN."""
        self.write_metrics([{"time": "2999-01-01T00:00:00Z"}])
        self.p.commit_push("first v5 metrics row is newer than the pass row, log still here")
        out = self.assertOk()
        self.assertNotIn("pre-v5", out)
        self.assertRegex(out.strip().split("\n")[-1], r"^HANDOFF OK main@")


class StubKitshare:
    """Stands in for kitshare: records every capture_fault call, so no test depends on the real one."""

    def __init__(self, text="saved as fault 1"):
        self.text = text
        self.calls = []

    def release_version(self, kit, own, folder):
        return 12

    def capture_fault(self, kit, version, command, exc_info=None):
        self.calls.append((kit, version, command, exc_info[0].__name__))
        return self.text


class TestFaultCapture(unittest.TestCase):
    """An unexpected exception is saved through kitshare; expected errors and hooks behave as before."""

    def run_main(self, argv, error, stub, func="cmd_facts", env=None):
        """Run hk.main in this process with one command replaced by a raising one. Return (code, out, err)."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(hk, "kitshare_module", return_value=stub), \
                mock.patch.object(hk, "share_setup", return_value=(True, "")), \
                mock.patch.object(hk, func, side_effect=error), \
                mock.patch.dict(os.environ, env or {}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = hk.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_unexpected_error_is_saved_and_exits_70(self):
        stub = StubKitshare()
        code, out, err = self.run_main(["facts"], RuntimeError("secret detail"), stub)
        self.assertEqual((code, out), (70, ""))
        self.assertEqual(err, "hk: internal error (RuntimeError)\nsaved as fault 1\n")
        self.assertEqual(stub.calls, [("handoff", 12, "facts", "RuntimeError")])

    def test_debug_switch_prints_the_traceback(self):
        _, _, err = self.run_main(["facts"], RuntimeError("detail"), StubKitshare(), env={"HK_DEBUG": "1"})
        self.assertIn("Traceback", err)

    def test_missing_or_failing_capture_changes_nothing(self):
        broken = StubKitshare()
        broken.capture_fault = mock.Mock(side_effect=OSError("disk"))
        for stub in (None, object(), broken, StubKitshare("")):
            code, _, err = self.run_main(["facts"], KeyError("x"), stub)
            self.assertEqual((code, err), (70, "hk: internal error (KeyError)\n"))

    def test_expected_errors_are_not_saved(self):
        stub = StubKitshare()
        code, _, err = self.run_main(["facts"], hk.HkError("bad ref"), stub)
        self.assertEqual((code, err), (2, "hk: bad ref\n"))
        for error in (BrokenPipeError(), KeyboardInterrupt(), SystemExit(5)):
            with self.assertRaises(type(error)):
                self.run_main(["facts"], error, stub)
        self.assertEqual(stub.calls, [])

    def test_hooks_save_silently_and_exit_0(self):
        for name in ("hook-read", "hook-anchor", "hook-start"):
            stub = StubKitshare()
            func = "run_" + name.replace("-", "_")
            with mock.patch.object(hk, "read_hook_input", return_value={}):
                self.assertEqual(self.run_main([name], RuntimeError("x"), stub, func), (0, "", ""))
                self.assertEqual(stub.calls, [("handoff", 12, name, "RuntimeError")])
                # An expected refusal (for example a repository without a commit) is no fault.
                self.assertEqual(self.run_main([name], hk.HkError("x"), stub, func), (0, "", ""))
            self.assertEqual(len(stub.calls), 1)


FAKE_CLAUDE = """
import json, os, subprocess, sys, time
mode = os.environ["FAKE_CLAUDE"]
with open(sys.argv[sys.argv.index("--settings") + 1]) as fh:
    allow = json.load(fh)["permissions"]["allow"]
with open(os.environ["FAKE_CLAUDE_LOG"], "w") as fh:
    json.dump({"argv": sys.argv[1:], "allow": allow, "session_vars": [k for k in os.environ if k in (
        "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SIMPLE")], "cwd": os.getcwd()}, fh)
if mode == "hang":
    time.sleep(60)
with open(os.path.join(".claude", "settings.json")) as fh:
    hooks = json.load(fh)["hooks"]
def run(event, name, payload):
    for entry in hooks[event]:
        for hook in entry["hooks"]:
            if hook["args"][-1] == name:
                payload.update(cwd=os.getcwd(), session_id="live", hook_event_name=event)
                return subprocess.run([hook["command"]] + hook["args"], input=json.dumps(payload).encode(),
                                      stdout=subprocess.PIPE).stdout.decode()
told = run("SessionStart", "hook-start", {"source": "startup"})
if mode != "noboot":
    line = [l.strip() for l in told.split("\\n") if l.strip().endswith(" boot")][0]
    script = line.split('"')[1]
    subprocess.run([sys.executable, script, "boot"], stdout=subprocess.DEVNULL, check=True)
if mode != "noread":
    run("PreToolUse", "hook-read", {"tool_name": "Read", "tool_input": {"file_path": os.path.abspath("notes.txt")}})
print("pelican")
sys.exit(4 if mode == "noread" else 0)
"""


class TestSelftest(unittest.TestCase):
    """hk selftest with a fake `claude` first on PATH that does what a real session's hooks would do."""

    def setUp(self):
        """Make the fake claude and an empty folder for the temporary projects."""
        self.tmp = tempfile.mkdtemp(prefix="hk selftest ")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        self.projects = os.path.join(self.tmp, "projects")
        self.log = os.path.join(self.tmp, "claude.json")
        os.makedirs(self.bin)
        os.makedirs(self.projects)
        fake = os.path.join(self.bin, "fake_claude.py")
        self.put(fake, FAKE_CLAUDE)
        self.put(os.path.join(self.bin, "claude"), '#!/bin/sh\nexec "%s" "%s" "$@"\n' % (sys.executable, fake))
        self.put(os.path.join(self.bin, "claude.cmd"), '@"%s" "%s" %%*\n' % (sys.executable, fake))

    def put(self, path, text):
        """Write an executable file."""
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o755)

    def selftest(self, mode, *args, **env):
        """Run hk selftest with the fake claude in one mode. Return (exit code, stdout, stderr)."""
        full = dict(TEST_ENV, FAKE_CLAUDE=mode, FAKE_CLAUDE_LOG=self.log, CLAUDECODE="1", CLAUDE_CODE_SIMPLE="1",
                    CLAUDE_CODE_SESSION_ID="outer", PATH=self.bin + os.pathsep + TEST_ENV["PATH"],
                    TMPDIR=self.projects, TEMP=self.projects, TMP=self.projects)
        full.update(env)
        proc = subprocess.run([sys.executable, HK, "selftest"] + list(args), cwd=self.tmp, env=full,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")

    def test_pass_prints_every_check_and_removes_the_project(self):
        code, out, err = self.selftest("ok")
        self.assertEqual((code, err), (0, ""), out)
        lines = out.strip().split("\n")
        self.assertEqual([line.split(":")[0] for line in lines[:-1]], ["ok hook-read", "ok hook-start", "ok hook-anchor"])
        self.assertEqual(lines[-1], "SELFTEST 3/3")
        self.assertEqual(os.listdir(self.projects), [])

    def test_claude_gets_print_mode_a_cheap_model_and_only_two_allowed_tools(self):
        self.selftest("ok", "--model", "sonnet")
        with open(self.log) as fh:
            seen = json.load(fh)
        argv = seen["argv"]
        self.assertEqual(argv[0], "-p")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        allowed = seen["allow"]
        self.assertEqual(allowed[0], "Read")
        self.assertRegex(allowed[1], r'^Bash\(python3? ".*/hk\.py" boot\)$')
        for rule in allowed[1:]:
            self.assertRegex(rule, r'^(Bash|PowerShell)\(python3? "?[^"]*/hk\.py"? boot\)$')
        # A `claude.cmd` passes its arguments through cmd: none of them may hold a quote.
        self.assertFalse([word for word in argv if '"' in word])
        self.assertFalse([word for word in argv if "dangerously" in word or "bypass" in word])
        # The outer session's identity must not leak: CLAUDE_CODE_SIMPLE=1 would switch the hooks off.
        self.assertEqual(seen["session_vars"], [])
        self.selftest("ok")
        with open(self.log) as fh:
            argv = json.load(fh)["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")

    def test_missing_read_row_or_boot_row_fails(self):
        code, out, _ = self.selftest("noread")
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL hook-read", out)
        self.assertIn("ok hook-start", out)
        self.assertIn("claude exit 4", out)
        self.assertIn("pelican", out)
        self.assertEqual(out.strip().split("\n")[-1], "SELFTEST 2/3")
        code, out, _ = self.selftest("noboot")
        self.assertEqual(code, 1, out)
        self.assertIn("FAIL hook-start", out)
        self.assertIn("ok hook-read", out)

    def test_a_hanging_claude_is_stopped(self):
        code, out, _ = self.selftest("hang", "--timeout", "2")
        self.assertEqual(code, 1, out)
        self.assertIn("claude stopped after 2 s", out)
        self.assertEqual(out.strip().split("\n")[-1], "SELFTEST 1/3")

    @unittest.skipIf(os.name == "nt", "process groups are POSIX; Windows uses taskkill /T")
    def test_stopping_also_stops_what_the_child_started(self):
        code = ("import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
                "print(p.pid, flush=True); time.sleep(60)")
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True)
        grandchild = int(proc.stdout.readline())
        hk.stop_process_tree(proc)
        proc.wait(timeout=10)
        proc.stdout.close()
        for _ in range(100):
            state = subprocess.run(["ps", "-o", "stat=", "-p", str(grandchild)], stdout=subprocess.PIPE).stdout.strip()
            if not state or state.startswith(b"Z"):
                return
            time.sleep(0.1)
        self.fail("the grandchild still runs")

    def test_keep_leaves_the_project_and_names_it(self):
        code, out, _ = self.selftest("ok", "--keep")
        self.assertEqual(code, 0, out)
        left = os.listdir(self.projects)
        self.assertEqual(len(left), 1)
        self.assertIn(left[0], out)
        self.assertTrue(os.path.isfile(os.path.join(self.projects, left[0], "project", ".hk", "reads.tsv")))

    def test_missing_claude_is_a_skip_not_a_pass(self):
        out = io.StringIO()
        with mock.patch.object(hk.shutil, "which", return_value=None), \
                mock.patch.object(hk, "share_setup", return_value=(True, "")), contextlib.redirect_stdout(out):
            self.assertEqual(hk.main(["selftest"]), 3)
        self.assertEqual(out.getvalue(), "SELFTEST SKIP: claude not found\n")

    def test_without_the_setup_it_says_so_and_exits_3(self):
        code, out, _ = self.selftest("ok", KITS_HOME=os.path.join(self.tmp, "no-kits"))
        self.assertEqual(code, 3)
        self.assertIn("setup", out)
        self.assertFalse(os.path.exists(self.log))


if __name__ == "__main__":
    unittest.main()

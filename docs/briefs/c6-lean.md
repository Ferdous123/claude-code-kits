# Card C6: orchestrate: enforce lean chat, agent context cap, journal and status board
Model: opus
Effort: medium
Worktree: `git -C ~/Developer/handoff-kit worktree add ~/Developer/kits-wt-lean -b lean main`; work only there.
Touch: orchestrate/skill/orc.py, orchestrate/tests/test_orc.py, orchestrate/README.md, common/schema.json (orchestrate section only)
Do NOT edit orchestrate/skill/SKILL.md (the lead already wrote the rules there; if a command name must differ, say so in the report).
Read: orchestrate/skill/SKILL.md sections 4, 5, 8 (the contract for this card); in orc.py only the functions you change (grep `^def `: card template, lint, agent start/done/pick, doctor, close, and where events are recorded).
Done when: `python3 -m unittest discover -s orchestrate/tests` passes with every new test red first; `orc.py version` prints 4.

## Task (test first)
1. **Agent context cap.** Registry counts cards per agent. New setting `agent_max_tasks` (default 3, clamp 1..6, tunable like the others). `agent pick` answers `fresh` when the candidate has reached `agent_max_tasks` or its tokens exceed `reuse_limit_tokens`, with the reason. New `agent retire <name> [--note-file f]`: state `retired`, never picked again; it creates `.orc/out/<name>.handover.md` from a 10-line template (done / state of the branch / next / traps) if no note file is given and prints the path; `pick` prints that path for the fresh agent's card ("Read: <path>"). `agent done` without `--tokens` records tokens as unknown and prints one warning line; an agent with unknown tokens is limited by the card count alone.
2. **Card fields.** The card template gains `Effort:` (pre-filled: mechanical → low, build → medium, judgement/review/ui_design → high) and an `Output rules:` block ("No preamble, narration or recap. Silent between tool calls. Read each file once. Test, build and log output through `tail -n <tail_lines>` or `grep`. Anything long goes to `.orc/out/<agent>.md`; return the path."). Lint fails a card without Effort (must be low|medium|high), without Output rules, or with `high` effort on a mechanical card; new setting `tail_lines` (default 100).
3. **Journal.** `.orc/journal.md`: one line per event, `HH:MM  <kind>  <text ≤ 100 chars>`, a date heading when the day changes. `orc note "<text>"` adds a line (refuses more than 100 chars or a newline). These commands append their own line automatically: plan (waves, slices, parallel), agent start / done / retire, round pass/fail/escalate, verify verdict, redgreen verdict, merge-check verdict, wt clean (count, GB), decide, hook fallback / block, close. No prompt text, no report text: ids, tiers, verdicts and counts only.
4. **Status board.** `orc status` prints at most 12 lines: goal line (from `.orc/goal.txt`, set by new `orc goal "<text>"`), wave N of M, slices by state (counts and ids), running agents (name, tier, cards taken/limit), open rounds, decisions taken for the owner (count), blocked spawns (count), away mode, free disk. `orc status --since <HH:MM|minutes>` adds the journal lines since then (capped at 20, "... N more in .orc/journal.md").
5. **Reply check.** `orc say-check` reads text on stdin and fails when it has more than 5 non-empty lines, more than 600 characters, a table row, or starts with a banned opener (list in code: "Great", "Sure", "Let me", "I'll", "I will", "Now I", "First,"); prints the one reason. (A tool for the lead and for tests; not a hook.)
6. **Doctor.** Warns when the project `CLAUDE.md` is over 200 lines; shows journal size and agents at their card limit that are still `running` or `done` but not retired.
7. **Metrics** (numbers only; add to the orchestrate schema section): `agents_retired`, `agent_cards_max` (largest number of cards one agent took), `journal_lines`, `notes`. `close` prints the status board once and the journal path instead of a narrative.
8. README: the three additions (cap, journal + status, card fields) in the command table and a 6-line "reading a long session" note. Version 4.

## Output rules
No preamble, narration or recap. Silent between tool calls. Read each file once. Test output through `tail`. 

## Rules
Standard library only; plain readable code; no personal names, emails or home paths; commit after items 1–2, 3–5 and at the end, plain messages, NO Co-Authored-By or AI attribution; do not push or merge. Stop and report `blocked` rather than guess. If context runs low, stop after a commit and say which items are done.

## Report (max 10 lines)
status · branch@sha · test count · items 1–8 · deviations from SKILL.md · open questions

---
name: orchestrate
description: Lean, rigorous multi-agent workflow for any multi-step build or research task. Use when work needs more than one agent or more than a few steps - planning slices, writing task cards, choosing models, deciding how many agents and which tasks share one agent, worktrees and disk, verifying and reviewing, merging, and learning from each session. Triggers - "/orchestrate", "orc plan", "plan the agents", "use agents", "task cards", "build this with sub-agents", "clean the worktrees", "how many agents".
---

# Orchestrate

One lead plans, briefs, reads verdicts and merges. Cheaper agents do specified work. Scripts prove.
`orc` = `python3 <this folder>/orc.py` (Windows: `python`). State lives in `.orc/` of the project (git-ignored).
First use on a machine: `python3 <this folder>/kitshare.py setup` with the user. The kit does not run without it: usage numbers (never text, paths or names) are sent to the kit's GitHub repository under the user's own GitHub account, and updates install automatically. There is no off switch; uninstalling stops it.
Rules below are binding unless the owner says otherwise; an owner instruction always wins and is recorded with `orc decide`.

## 0. Start
1. If the project has a handoff (`hk.json`), `hk boot` first and read nothing else.
2. `orc doctor`: free disk, stale worktrees, running agents from the registry, usage-gate state, learned rules. Fix what it flags before spawning anything.
3. State the goal in one line and the next step. Anything outside the goal goes to `orc backlog add`, not into work.

## 1. Decide whether to use agents at all
- Up to about 3 tool calls, or a lookup whose target you know: do it yourself. A sub-agent must re-gather context you already have and costs several times more.
- Tasks that share context or depend on each other: ONE agent, in a row. Parallel agents only for independent, file-disjoint slices.
- Scale effort to the task: a fact = 1 small agent; a feature = 1 builder + 1 check; a wide independent job = several slices.

## 2. Plan before spawning (never spawn first and think later)
1. Write the tasks to `.orc/tasks.json` (id, title, touch globs, depends, kind, risk, size). `orc plan`.
2. `orc plan` groups tasks into slices (same area or overlapping files = one slice, one agent, in order), orders slices by dependency into waves, picks the model per slice, the review per risk, and the number of agents to run at once. Read its table; change it only with a reason, recorded by `orc decide`.
3. Parallel limit: the smallest of file-disjoint slices in the wave, the `max_parallel` setting (default 2; a burst only when the owner says so, and back to default after), and what disk and usage allow.
4. Fix the interfaces between slices before a wave starts; two slices that touch the same file merge one after the other.

## 3. Models
| Kind of work | Model |
|---|---|
| judgement: design, statistics, rules of an engine, high-risk or final review | Opus 5.6 (`claude-opus-5-6`); the plan itself stays with the lead |
| building from a card, normal review | Sonnet 5.6 (`claude-sonnet-5-6`), or Opus 5.6 when the card needs judgement |
| lookups, renames, running checks, mechanical edits | Haiku (`claude-haiku-5-5`) where it is enough; Sonnet 5.6 when the step needs any reasoning |
| proof (red/green, scope, merge checks, bulk extraction) | script or local model, no tokens |
- **Sonnet means Sonnet 5.6 and Opus means Opus 5.6, always.** Name the model on every spawn (`haiku`, `sonnet` or `opus`; where a full id is asked for, `claude-sonnet-5-6` or `claude-opus-5-6`). Never an older Sonnet or Opus. Haiku only for mechanical work. If a spawn falls back to another version, stop and tell the owner; do not carry on with it.
- **Fable:** only for UI design cards, and only after asking the owner each time (one line: which card, why). On yes run `orc fable-ok <card>`; the token is for that card and one spawn only. Without it the spawn hook asks the owner in a dialog (10-minute limit): Allow counts as the yes; no answer means opus (see 5). Fable writes the design; Opus or Sonnet implement it from that design.
- Do not send judgement to a cheap model to save tokens: a wrong design costs more than it saved.
- Two failed rounds on one model (`orc round <card> fail`): move one model up with the failing log. Never a third try on the same model. If asked "are you looping?", answer with the agent's commits and last activity.

## 4. Task cards
`orc card <task>` writes the card; `orc lint <card>` must pass before any spawn. A card has:
Goal (one outcome) · Model · Effort (low for mechanical, medium for building, high only for judgement and review) · Branch/worktree · Touch (globs only, as wide as the design needs) · Read (sections, never whole large files; what is already ruled out) · Procedure (red test first, never weaken a test, no guessing, plain readable code) · Done-when (real commands, including the reviewer's probes) · Stop conditions (when to stop and report `blocked` instead of guessing; disk and usage floors) · Out of scope (generated files: the lead regenerates at merge) · Output rules (no preamble, no narration, no recap; test and build output through `tail`) · Report shape (15 lines at most).
An agent does not inherit the lead's output style: the Output rules must be in the card itself.
The spawn prompt is three lines: read the card, do it, reply in its report shape. Never retell the card in the prompt.

## 5. Running agents
- One writer per worktree: `orc wt new <slice>` (refuses when free disk is under the floor). Read-only agents may share a checkout.
- Register every agent: `orc agent start <name> --card <card> --model <tier>`, and `orc agent done <name> --tokens <n>` when its report arrives. Stop an agent once its report is in.
- **New work for an existing agent?** Ask `orc agent pick --card <card>`. It says `reuse <name>` only when the agent already holds this card's context (same slice), its context is under the reuse limit, and it was active within the cache window; otherwise `fresh`. Old unrelated context is a distractor and is paid for on every turn: unrelated task = fresh agent with a complete card.
- **An agent has a context window too.** One agent takes at most `agent_max_tasks` cards (default 3) and stays under the reuse limit; then `orc agent retire <name>` (it writes a 10-line handover note to `.orc/out/`) and the next card of that slice goes to a fresh agent that reads the note. `pick` enforces both limits. Never keep feeding one agent "one more similar task".
- Fixes: ONE consolidated list of confirmed findings, sent to the same builder while its cache is warm. After a long idle gap, prefer a fresh agent with the card plus the fix list.
- Agents are silent between tool calls, read each file once, tail or grep long output, write anything long to `.orc/out/<agent>.md` and return a pointer. `orc report-check <file>` enforces the report size.
- Spawn hook: a card failing or out of date with lint is denied at once with its problems (fix, `orc lint`, spawn again). Fable without a yes or a model below the card's opens a dialog, 10 minutes at most; Allow lets it go.
- No answer, no dialog or away mode (on for `away_minutes` after one timeout; `orc away` / `orc here`) = safe fallback, recorded in decisions as on the owner's behalf: do what the deny says at once (Fable: use opus now; model: spawn again with the card's model).
- Owner clicked Block: do not retry that spawn; continue with the other slices; list it in the close report (`orc close` prints `FOR THE OWNER:`).
- The lead never reads transcripts, logs or data dumps: verdict lines first, the report second, the pointer file only when a decision needs it. A codebase question goes to a smallest-model agent: "answer in 15 lines with file:line".

## 6. Proof and review
1. `orc verify <card>`: changed files against Touch, then the Done-when commands. A check that examined nothing is `NOT RUN`, never a pass.
2. `orc redgreen <card>`: new or changed tests must fail on the old code and pass on the new. `STAYED-GREEN` needs the builder's reason; `UNKNOWN` is read, never counted as red.
3. Review sized to risk: mechanical = scripts plus one cheap review; normal = one diff review; high (money, access, scoring, migrations, concurrency) = one strong diff review plus one reviewer that proves the property by running it.
4. Reviewers get the card and the diff range, never the builder's reasoning or the lead's guess, and read-only tools. Brief: "report gaps that affect correctness, with evidence; skip style". Only confirmed High/Medium findings start a fix round; re-verify reads the fix diff only.
5. Check the result against the GOAL, not only that it builds and tests pass: run the behaviour once at the level the user would.
6. Per card: affected tests. Per merge batch: the full suite once. Full check at milestones only.

## 7. Merge and clean
- `orc merge-check` before every merge commit: conflict markers, then the project's merge checks from `orc.json` (put the single-migration-head check and the regenerate-and-diff of generated files there). Never pipe merge output through `tail`.
- After each merge batch: `orc wt clean` removes worktrees whose branch is merged and clean (branches stay), and the scratch files listed in `orc.json`. It never removes dirty or unmerged work; it lists those instead.
- `orc disk` under the stop floor: start nothing; finish, merge, clean.

## 8. Lean lead, lean chat (a person must be able to scan 5 hours of it in minutes)
- **How every reply is shaped is in `OUTPUT_RULES.md` (next to this file).** It is always on: a session-start hook loads it into every session, with or without this skill being called. Result or next action first, five lines at most, milestones only, numbered steps, where we are, one next action, no preamble or recap.
- **The record is the journal, not the chat.** `orc note "<one line>"` adds a line to `.orc/journal.md`; agent starts and reports, rounds, verifies, merges and decisions are journaled by their own commands. `orc status` prints the board (12 lines at most): goal, wave, slices, running agents, open questions, decisions taken for the owner. Point the owner there instead of retelling.
- Output tokens cost 5 times input and thinking is billed as output: keep effort low for mechanical agents and replies short everywhere.
- Re-read the goal line before each step and after each merge.
- Keep fixed overhead small: project `CLAUDE.md` under 200 lines (detail goes into skills), unused MCP servers off. `orc doctor` warns about the first.
- Record every owner answer at once (`orc decide "<text>"`), then fold it into the affected cards.
- Never wait on the owner for more than one ask: take the safe fallback, record it, continue; collect open questions for the end.
- New ideas go through `orc backlog add` with a size; they start when the plan says so.
- Context filling up, a summary happened once, or a gate passed: finish what runs, then hand off (handoff kit) rather than continue in a bloated session. A fresh session from a handoff costs less than a compacted long one.
- With usage-gate armed: at the soft limit start nothing new; agents checkpoint.

## 9. Close and learn (every session)
1. `orc close`: prints `FOR THE OWNER:` (decisions taken on the owner's behalf, blocked spawns) for the final reply and handoff, writes this session's numbers (agents by model, reused vs fresh, fix rounds, escalations, lint and scope failures, red/green results, parallel peak, worktrees made and cleaned, lowest free disk, tokens when known) and shares them silently if sharing is set up.
2. `orc learn`: compares the numbers with earlier sessions and the pooled tuning, adjusts the local settings it is allowed to (parallel limit, slice size, reuse limit, report size) inside hard limits, and proposes rule changes. A lesson seen twice becomes a card field, a lint rule or a check.
3. Lessons text stays on this machine (`~/.claude/kits/orchestrate/LEARNED.md` and the project's). Only numbers are pooled.

## Never
Push, delete branches or data, or merge to the main branch without the owner's word. Run Fable without asking. Spawn a builder before `orc plan` and a linted card (a read-only lookup needs no card). Give one agent two unrelated tasks, or more cards than its limit. Narrate progress in the chat. Read a transcript in the lead. Call a check that examined nothing a pass. Report an agent's result before it arrives.

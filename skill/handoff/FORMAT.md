# Formats `hk` reads

Open this only when writing one of these files. `hk check` enforces all of it.

## Refs

Wherever a file is cited:

| Form | Means |
|---|---|
| `path` | the whole file |
| `path#Heading text` | one section: the heading with exactly that text (case-insensitive, numbering such as `4.` included), or the single heading that starts with it; it runs to the next heading of the same or a higher level |
| `path@tail:N` | the last N lines |
| `branch:path…` | any of the above, read from that branch on the remote (for files that exist only on a parked branch) |

Paths are relative to the repository root. No absolute paths, no `..`, no leading `-`. One exception: an absolute path listed in `hk.json` `external_refs` (a process guide kept outside the repository) may be cited in Read first and Read when. It is read from the local disk; on a machine where the file is absent `hk boot`, `hk pack` and `hk check` print a WARN and go on.

## `docs/HANDOFF.md`

Level-2 headings with exactly these names. The first eight are printed by `hk boot`; the last five are fetched on demand, so put bulk there.

```
# Handoff

## Anchor
Goal: <one sentence>
Milestone: <name>
Ends when: <evidence that ends the milestone>
Workflow: <one line>
Out of scope: <one line>
Decides: <who>

## State
Main: <branch> @ <sha> check:<pass|fail|not-run>
Anchor change: <decision id>     (only when Goal, Workflow, Out of scope or Decides changed)
Running: <job, machine, where its output goes>     (zero or more; detached jobs the next session must know; not counted in the 10)
<up to 10 more lines>

## Next
| # | Step | Brief | Model | Done when |

## Questions
| # | Question | Blocks |

## How to work
<bullets>

## Read first
| Ref |

## Read when
| Trigger | Ref |

## Never read
| Path |

## Exists
| Piece | Status | Evidence | Paths |

## Parked
| Branch | Tip | Verified | Not verified | Next |

## Findings
| Sev | Finding | File |

## Decisions
<free>

## Machines
<free>
```

Rules the checker applies:

- **Size.** The file stays under `budget_handoff` characters; `hk boot` output stays under `budget_boot`.
- **Anchor.** Goal, Workflow, Out of scope and Decides must equal the previous handoff's, unless State has `Anchor change: <id>` and that id is in the decision log. Milestone and Ends when may change when a gate passes.
- **State.** `<sha>` is the commit the main check ran on. Only documentation paths (`doc_paths`: folders ending in `/`, or single files such as `.gitignore`) may change between it and the pushed tip. `check:pass` needs a ledger pass row for that commit with the label in `main_check`, and that row's log must be in `.hk/logs` on the checking machine with the commit on its first line (`hk run` writes it). A row from another machine whose log is not here, or a row written before version 5, is a WARN, counted on the verdict line as `HANDOFF OK (N unverifiable)`.
- **Next.** At least one row, numbered 1, 2, 3 … Row 1 names a brief in the brief format, on a branch not yet merged (not an ancestor of the tip, not named by a merge commit on the tip, and not pushed and then deleted from the remote), and a model. Later rows name a brief or write `-` in Brief; a Model is a tier or a model name (or `-` after row 1).
- **Read first, Read when.** Every ref must resolve in the pushed state. A file cited here may be opened even if it sits under a Never-read folder. A Read-first ref to a file over 8000 characters must cite a `#Section` or `@tail:N`.
- **Exists.** At least one row. Status is a word tied to an artefact, never `done`; `live`, `deployed`, `shipped`, `released` or `in production` needs a ledger row with a deploy, live, release, ship or prod label for the evidence commit; after `not`, `never` or `no` in the same clause (`not run live`) it is no claim. Evidence is `<sha>` (a commit on the remote that changed one of the Paths) or `check:<sha>` (and the ledger holds a `main_check` pass row for it, with its log, as for State). Paths is a non-empty comma-separated list of globs the piece covers; if any of them changed after the evidence commit, the row fails as *changed since verified*.
- **Parked.** Every remote branch with commits not in the integration tip has a row. The branch exists on the remote, is not already merged, and Tip (7 or more hex characters) is the start of its tip there. A Verified cell saying `pass` or `N tests` needs a `main_check` pass row for that tip, with its log. A long-lived branch that is never merged (a data branch) goes in `hk.json` `permanent_branches` instead.
- **Questions, Findings, State.** Blocks names existing Next rows: `Next row N`, `Next rows 3-4`, `Next rows 1, 2`, or `-`. Findings.File is a path, a glob matched against the tree, or `path (branch)` read on that remote branch. A State line `Merged …: <sha>, <sha>` names only ancestors of the tip.
- **Archive.** Before a new handoff replaces the one the last metrics row recorded, copy it to `docs/handoffs/<date>.md`. `hk tune --apply` applies nothing until that copy exists.
- **No TODO.** A handoff holds no `TODO` (C19). The untouched `hk init` skeleton fails only on its TODOs: its empty Exists table and ledger show as `WARN … NOT RUN`, which fail once the handoff is edited.
- **Globs.** `folder/**` covers everything under the folder; anything else is matched with shell-style wildcards on the whole path.

## Brief (`docs/briefs/…`)

```
# Brief: <id>
Model: <smallest|middle|strongest or a model name>
Branch: <branch>
Base: <commit or ref>       (optional; scope is measured from it)
Touch: <glob>, <glob>
Done when: `<command>` `<second command>`
Read: <ref>; <ref>          (optional; added to what the context map gives)

## Task
<free>
```

`hk pack` hands this to the agent with its reading. `hk verify` checks that the branch changed only files matching Touch, then runs each Done-when command in order.

- `## Task` must be the first `##` section; any other first heading is an error that names it.
- Every Touch item must be a glob (no spaces or quotes); prose in Touch fails with the item named.
- `hk verify` measures scope from `Base:` if given, else from the commit where the branch left the integration branch; when the branch later merged the integration branch, only its own commits count, so merged-in files are not SCOPE FAIL.

## `docs/CONTEXT_MAP.md`

One table. It rarely changes; the handoff's read-map feedback step adds rows.

```
| Paths | Read | Lessons |
| src/ingest/** | docs/guide/03_INGEST.md#4. Queue; docs/guide/06_SECURITY.md#2. Uploads | ingest |
```

Paths: globs, comma-separated. Read: refs separated by `;`. Lessons: area names; each loads `docs/lessons/<area>.md`.

## Ledger (`docs/CHECKS.tsv`)

Written only by `hk run <label> --record -- <command>`. Never edit it: each row carries a hash of its own fields, and a row that does not recompute fails the check. A row counts as a pass only if the tree was clean when the command started.

## `hk.json` (repository root, all keys optional)

| Key | Default |
|---|---|
| `remote`, `branch` | `origin`; `dev` if the remote has it, else the remote's default branch |
| `handoff`, `context_map`, `ledger` | `docs/HANDOFF.md`, `docs/CONTEXT_MAP.md`, `docs/CHECKS.tsv` |
| `briefs_dir`, `decisions`, `lessons_dir` | `docs/briefs`, `docs/DECISIONS.md`, `docs/lessons` |
| `doc_paths` | `["docs/", "START_PROMPT.md"]` |
| `budget_handoff`, `budget_boot`, `read_budget` | 12000, 40000, 400000 characters |
| `main_check` | `full` |
| `procedure` | none. A file, or `{"path": ..., "lines": "21-29"}` (absolute or repo-relative); appended to every `hk pack` |
| `checks` | `{}`. Label to command, e.g. `{"full": "./check.sh"}`; `hk run full` with no `--` command runs it. `hk run` with no command and no entry exits non-zero |
| `machines_check` | none. A command run before `hk run`; if it fails, `hk run` refuses to start and prints why |
| `external_refs` | `[]`. Absolute paths that Read first / Read when may cite (see Refs) |
| `budget_ref`, `budget_pack` | 0 (off). `hk pack` WARNs for each ref above `budget_ref` characters (cite `file#section` instead) and FAILs (exit 1) when the pack is above `budget_pack` |
| `format` | none. `5` once the handoff follows this format (`hk init` and `hk migrate` write it). Without it, and with an `hk.json` written before version 5, the version 5 format-only rules (Brief in rows 2+, Model a tier, Blocks syntax) are WARNs ending `run hk migrate`; every truth check still fails |
| `permanent_branches` | `[]`. Globs of long-lived remote branches that are never merged (a logger's data branch); the unlisted-branch check skips them |
| `inline_ref_max` | 0 (off). `hk pack` lists a ref whose content is above this many characters (size, how to read a section, its headings) instead of inlining it, so whole source files or big plans named in Read do not bloat packs |

`hk facts` also lists the last 10 rows of `.hk/jobs.tsv` (free tab-separated rows for detached jobs) beside the State `Running:` lines.

## Hooks

Never written by hand. Once per machine: `hk hook-install` (the installers run it: `install.py --hook`, `install_all.py`). It adds three entries to the user's `~/.claude/settings.json`, pointing at the installed `hk.py`, keeps every other hook, and changes nothing when run again; `--project <dir>` writes `<dir>/.claude/settings.json` instead. `hk doctor` shows `hooks: yes` afterwards; a session that is already open picks them up after a restart.

| Event | Matcher | Runs |
|---|---|---|
| `PreToolUse` | `Read\|Grep\|Glob` | `hk hook-read` |
| `SessionStart` | `compact` | `hk hook-anchor` |
| `SessionStart` | `startup\|clear` | `hk hook-start` |

The hooks run in every project; the first two do nothing in one that has neither `hk.json` nor a handoff file. The third makes sessions start and end by themselves: in a project with a handoff it tells the new session to run `hk boot` first, says when work commits are newer than the handoff (the last session ended without one), and sets the rule to hand off at the end without being asked; in a project without a handoff, and outside git, it prints nothing (a project's first handoff starts when the owner ends a session with `/handoff`). The first refuses Never-read paths, logs what is read, and tells the main session when its read budget is used up. The second prints the Anchor and the next step again after the conversation has been summarised. The budget notice only adds context; it never approves a read. Before the kitshare setup both hooks do nothing and exit 0.

`hk selftest [--model <name>] [--timeout <s>] [--keep]` proves it live: a short headless `claude` session in a temporary project (a few tokens, default model `haiku`), judged only from the files the hooks and the boot leave behind.
It prints `ok` or `FAIL` per hook and `SELFTEST n/n`; exit 0 all passed, 1 a check failed, 3 not run (`claude` not found or the kitshare setup not done).

## Sharing (required)

Setup is required: run `python3 <skill folder>/kitshare.py setup` once per machine with the user. Until then every `hk` command except `--help`, `version` and `doctor` prints the setup command and exits 3; a missing `kitshare.py` or `schema.json` gives the same refusal (reinstall the kit with `install.py`). What is sent: `hk record` queues the numbers and closed choices of its metrics row (the `handoff` section of `schema.json`; never text, paths or names), sent as public GitHub issues under the user's own GitHub account (the account name and post time are public). There is no off switch; uninstalling the kit is the only way to stop it. Updates install automatically at `hk boot` and only after their signature checks out; `kitshare.py update off` stops updates, not sharing.

## Self-tuning files

Written by `hk record` and read by `hk tune`; do not edit the metrics by hand.

- `docs/HK_METRICS.tsv`: one row per handoff and commit (a second row for the same commit is refused). Columns, only ever appended (older rows read missing cells as `-`): `time machine commit boot_chars handoff_chars first_fails offmap fetched unused_when budget_level coldstart learned_ids last_verdict misses miss_missing_state miss_wrong_next miss_stale_ref miss_missing_rule miss_wrong_fact miss_had_to_ask_owner coldstart_right coldstart_asked coldstart_model learned_active learned_retired tune_proposed tune_applied check_runs check_seconds model session_tokens repo hooks tasks_changed fetched_count unverifiable`. `first_fails` is `unrun` when no check ran and `ERROR` when one died; `model` and `session_tokens` are `-` when the environment does not say.
- Learned files: `docs/HK_LEARNED.md` (this project), `~/.claude/kits/handoff/LEARNED.md` (this user) and `LEARNED.md` beside `hk.py`: one table `| Id | Added | Note | Evidence | Last seen |`, at most 20 rows and 2 000 characters each. A note about a check has an Id starting with that check (`C7-headings`). Rows written by `hk tune --apply` have Ids `M1`, `M2` …, Note `add-read-when <ref>`, `drop-read-when <ref>` or `trim-read-first <ref>`, the proposal's evidence, and Last seen `r<record number>`; `hk record` renews Last seen when the session confirms the change and retires the row after 10 records without confirmation. Every row needs its evidence; the text never leaves the machine.
- Local session files in `.hk/`: `check_runs.tsv`, `misses.tsv`, `boots.tsv`, `grade.json`, `tune.json`, `transcript.txt` (the transcript path the read hook received).

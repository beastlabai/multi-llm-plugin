# Dispatcher and result protocol

Read when changing CLI parsing, mode registration, utility commands, exit codes, or the machine-readable result line.

Back to the [development guide](../../skills/multi-llm/AGENTS.md). These notes retain detailed contracts and regression history from that guide. Paths beginning with `docs/`, `packaging/`, or `plans/` are repository-relative; other implementation paths are relative to `skills/multi-llm/`. Dated incidents explain the rules; verify version-specific claims against current code.

## Contents

- [Entrypoint and result protocol](#entrypoint-and-result-protocol)
- [Result schemas](#result-schemas)
- [Mode registry](#mode-registry)
- [Shared CLI parser](#shared-cli-parser)
- [Repository-root path resolution](#repository-root-path-resolution)
- [Utility commands](#utility-commands)
- [Import safety](#import-safety)
- [Import layers](#import-layers)
- [uv project selection](#uv-project-selection)
- [Shared flags](#shared-flags)
- [Mode and help updates](#mode-and-help-updates)

## Entrypoint and result protocol

**`multi_llm.py` is the single entrypoint.** Every mode is `uv run --project <skill-dir> -- python <skill-dir>/multi_llm.py <mode> [<positional>…] [--host <id>] [mode flags…]`, so a host
shim resolves one path once and routes nothing itself. `<mode>` is a bare word and
must be `argv[1]`; unknown/missing is exit 3 listing the valid modes. Positionals are
normalized into the flags the target already parses (plan modes
`<plan>`→`--plan-file`; `ask`
`<plan> <question>`→`--plan-file` + `--question`, falling back to a
dispatcher-written `--question-file` past `MAX_ARGV_QUESTION_CHARS`); an extra positional is exit
3.

Everything after the positionals is forwarded **verbatim as a Python list** to that mode's
`main(argv) -> int`, imported lazily and called **in-process — never `subprocess`**
(one `uv` resolution per invocation, a plan path with a space survives by
construction, `shlex` never runs on this path). `multi_llm.py <mode> --help` prints the
target parser's help. Exit codes are uniform and never remapped: `0` done,
`1` unexpected error, `2` nothing to do / phase already
complete, `3` needs a human. **What a phase *found* is never an exit code** —
findings are artifacts and bracketed stdout markers, so a review that completed is
`0` however serious its findings are.

`review-code` used to return `1` when it found HIGH-importance issues,
which claimed an error that never happened: it stopped `full` at
`review-code`, one phase before `apply-code-fixes` (the phase that fixes what the
review just found), and put `state: "error"` on the result line of a successful run. It now
prints `[HIGH_PRIORITY_ISSUES] <n>` and returns `0`; `--fail-on-high` is the
opt-in for a standalone CI gate and is exit `3`, never `1`.
Every invocation ends with exactly one machine-readable stdout line, `MULTI_LLM_RESULT: {"mode","phase","state","exit","artifacts":[…],"next":…}`, emitted
even on a crash (`next` is `null` when no follow-up is owed).
**Optional** keys join them. `schemas/result_line.schema.json` declares every key
([Result schemas](#result-schemas)).

**JSON output** (`--output-format json` on the three apply phases, `status --json`): the mode's
own stdout is one JSON document, and through `multi_llm.py` the result line still follows it as
the last stdout line, so a consumer takes the text before the last `MULTI_LLM_RESULT:` marker
(`out.rsplit(marker, 1)[0]`); run the orchestrator script directly for a stdout that is the
document alone. The result line stays on stdout because every host reads it there and nowhere
else (`cli_common.parse_result_line`; the opencode plugin never searches stderr for it). What
moves is everything else: the dispatcher's `[NEXT_COMMAND]` block, and in an apply phase
(`ApplyOrchestratorBase._run_json`) its markers, `[AUTO_RESOLVED]` lines, judging and executor
progress, all to stderr. An apply run that ends with no payload of its own (a `--dry-run`, an
error, a stop, a detach handshake, a host-driven revalidation) prints a fresh
`{"status", "phase", "exit_code", "plan_file", "message"?}` object instead, never an earlier
run's output file, and the exit code is unchanged. `status` is `error`, `needs_human`,
`nothing_to_do`, `detached`, `revalidation_pending` or `stopped`, or `dry_run`, which also carries
the selection under the output file's own keys (`to_apply`, `needs_human_review`,
`skipped_items`, `summary`) and the batches without prompts; a dry run applies no bulk approval,
so `to_apply` is what the review selected, before `--approve-*`.

`consolidation_recommended` (`{valid_groups, threshold, command}`), present only on a review phase that crossed
`CONSOLIDATION_RECOMMENDED_THRESHOLD` — written to `{phase}/.status.json` at the same site, carried through
`detach.classify_run` and re-emitted (with one rendered line) by `status --view run`, because
the `[CONSOLIDATION_RECOMMENDED]` marker is a bare `print` and a detached caller never reads
the log: measured 2026-09-16, a 29-group run printed the marker and the session model told the user
no consolidation had been recommended. Deliberately **not** `next` —
`--consolidate` is one of the dispatcher's `mechanical_continuations`, which the opencode plugin
auto-follows without asking, and following a recommendation would run a phase nobody requested.

Two more ride that line on the poll path, both recorded by `status` when the caller
named exactly one run (one view plus
`--phase`/`--question`/`--run-id`): `progress` — the
watched run's own `.status.json` `progress` object, carried through **whole and
unreworded** (a test pins that no key is added to it) — and **`progress_lines`**, its sibling:
the same run *already rendered*, an array of opaque human-readable strings a host may print
verbatim.

In order, each present only when it applies: the fan-out roster, the current-state line (the
ticker's `[PROGRESS]` while a slot is live, the human view's `progress:` once
every slot is terminal) and `just finished:` (what crossed into terminal during this call's
own `--wait`). `detach.launch` records the roster line the same way, so a
`--detach`ed fan-out names its models on the first result line a supervising host can
read rather than a poll later.

Opaque strings rather than named fields on purpose — the consumer's rule stays pure identity, "show
every supplied line I have not shown", and cannot grow an opinion about which line is which — and a
sibling rather than a key inside `progress`, which stays what the status file wrote. It
exists for the OpenCode **package** route, the one route with no agent in its poll loop
(`src/index.mjs`'s `execute` supervises the run itself and the model makes one
blocking tool call), and that file composes no sentence of its own: the wording is composed in
Python by the renderers that already own it and relayed verbatim. Empty entries are dropped, so an
invocation with nothing to show grows no key.

`answer_origins` (`{answered, file, stdout, fallback, accepted, unrecorded, kept, warn_all_fallback}`) is ask's: present on every ask run that reaches its
closing report (all zeros and `false` on a zero-answer run) and on no other mode,
written to the question dir's `.status.json` in the same `update_status` call as
`state`, carried by `detach`'s run view and re-recorded for a pinned
`status --view run` — the route `validation_counts` takes.

Its integers are the `answered: …` counts line's, read from each answer's
`origin_<model>.txt` record, and `warn_all_fallback` is the `[WARN]`'s own
predicate (every file-capable answer was recovered from stdout), so a host that reads only the
result line sees the condition; it never moves `state` or the exit
(plans/ask-answer-recovery-and-false-success.md D7.2).

`high_priority_groups` (`{count}`) takes that route as well, for a terminal run whose
checkpoint `state` is `complete`, the one point the count is written: a detached
`review-code --fail-on-high` held at exit 3 reads as completed to a host only with a positive
count on the poll's line (`modes.REVIEW_GATE`). The `state` outlives the run that wrote it, so
`claim_run` drops the count when the next run starts: a retry refused before it completes
(an edited plan, exit 3) never relays the earlier review's count as its own. It drops
`validation_counts` with it (`status_file.RUN_SCOPED_KEYS`), whose relay has no `state`
condition at all: a run's counts are its own report's, so a refused retry or a validation
hand-off relays none. `answer_origins` needs no entry there, since a detached ask's first
write after the claim replaces the whole checkpoint.

**`user_next_step`** is the workflow's next phase as the command the *user* types
(plans/next-phase-command.md): `{"phase", "command", "optional_before": [{"phase", "command", "why"}], "complete": false}` (`optional_before` omitted when empty,
and every rendering puts the primary first; since fix round 16 it also carries
`manual_tasks`/`manual_tasks_note`, as below, whenever implement deferred tasks the user
still owes — Codex racing run 6's 06r/07 named T009 from the notice but never its closing command —
and `modes.TOOL_USER_NEXT_STEP_LINE` and every route's relay rule say to give them on any result; every block
renders them, after a command block's commands too — fix round 17), or `{"phase": null, "command": null, "complete": true}` once
no required phase is left (every answer ends with `markdown` since fix round 22: the
step as the report's closing section, each command fenced alone, which the tool and file routes copy
as it is — `next_phase.render_next_step_markdown`; `manual_tasks_note` is then the sentence leading into
`manual_tasks_command`, printed natively as `[MANUAL_TASK_COMMAND]`, which the Stop hook holds the
report to) (plus `manual_tasks: [{id, title}]` when implement deferred tasks the user still owes — a task
skipped because it depends on one also carries `waits_on`, that manual task, and its
`[MANUAL_TASK]` line and `status`'s trailer say implement runs it once that one
is recorded done (`next_phase.waits_on_note`, `StateManager.deferral_root`, fix round 17) — and beside it
`manual_tasks_note`, the one line saying how to record them done — `--implement <plan> --resume --human-task <id>=done` in the
host's spelling, printed as `[MANUAL_TASK_NOTE]` and on `status`'s manual-tasks
line, fix round 14; such a `done` completes a manual task under every strategy, and
a resume that dispatches nothing keeps implement's completion date on both legs — read from
`state.json`'s `skipped` statuses and the `task_titles` implement
records, never from tasks.md, scoped to the decomposition implement ran last
(`implement_task_ids`) and to deferrals — a pause-and-ask "Skip" and its dependents are not owed;
additive, 2026-10-05; the native leg's emit writes those statuses itself through the executor's own
`human_task_plan.persist_human_task_plan`, and a manual task of a completed implement with no answer on record at all
is owed too, via `implement_human_task_ids` — fix round 7) — a complete workflow is an answer, so the
key is present then and **absent always means "no answer"** (not a workflow phase, the gate found
the phase unfinished, a failed run, or an excluded invocation), never "complete".

One builder, `utils/next_phase.next_phase_commands`, makes it from `get_workflow_status`'s `phases`
map and the host's `next_command` template; the command is the mode flag, the plan path
exactly as its source supplied it and, only when that phase is recorded `in_progress`,
`--resume` — never `--models`/`--quick`/`--yes`.

`multi_llm.main` sets it for a workflow-phase mode on exit `0` or
`2` (a re-run of a finished phase is the caller who most needs it) and for
`full` on exit `0`, only when the finished phase is on record
(completed, skipped, or `in_progress`: exit 0 at a `[…_PENDING]` marker or the
native first call of an apply phase is not a finished phase), never beside a non-null
`next` (which is what excludes a real `--detach` launch or
`--if-not-running` re-attach: `detach.launch`, or a review launcher's entry gate
(`detach.take_for_launch`), records the run's poll command as `next`), never on `1`/`3`, never for a
write-phase invocation without `--exec-subagents` (it hands its batch loop to the invoker and
records the phase `in_progress` at emit time — `StateManager.mark_phase_started`, since 2026-10-05;
the builder would answer `--resume` for the phase being run), except the apply phases'
closing `--mark-completed` call, which records the phase completed and carries the key like any
finished phase (2026-10-05); implement's closing step is `util finalize-tracking --mark-completed`, a util that carries
none, so that leg's answer comes from the report step's `util next-command` (2026-10-01: there is
no `--detach` test, so a `--detach` invocation that launches nothing — the
completed-phase guard's exit 2, which returns before `maybe_detach` and which the tool
routes hit on every re-run because they always append `--detach` — carries the key like
any foreground exit).

A builder failure omits the key and the block, prints one stderr line and never moves the exit code.
Deliberately **not** `next`, for the reason `consolidation_recommended` is not: a tool
route auto-follows `next`, and following this would start a paid phase nobody asked
for. Beside the key, the emitter prints the `[NEXT_COMMAND]` block (see
[runtime](runtime.md#detach-boundary-and-worker-lifecycle)) above the result line — on stderr when the invocation asked for JSON output
(`--output-format json`, `status --json`).

## Result schemas

The three machine-readable outputs have draft-07 JSON Schemas under `skills/multi-llm/schemas/`:

- `schemas/result_line.schema.json`: the `MULTI_LLM_RESULT` payload (`cli_common.ResultContext.payload`).
- `schemas/status_file.schema.json`: `{phase}/.status.json` (`utils/status_file.py`). Its `definitions`
  are shared: `run`, `progress`, one fan-out slot, and the objects that ride both the checkpoint and the
  line (`consolidation_recommended`, `high_priority_groups`, `validation_counts`, `validation_context`,
  `answer_origins`, `step_results`). The other two schemas `$ref` them by file name.
- `schemas/status_json.schema.json`: the document `status --json` prints before its result line: an
  `{error}` object, the workflow view alone (`--view workflow`), or `{workflow?, runs, …}` with one run
  view per phase dir (`detach.classify_run`).

**Strictness follows lifetime.** The result line and `status --json` are written and read by one
plugin version within one invocation, so their top level is closed (`additionalProperties: false`)
and an unknown key there is drift. `.status.json` outlives the version that wrote it: a plan dir keeps
its checkpoints across plugin updates, and a legacy checkpoint can hold a `null` the current writer
would remove instead. So every object in that file stays open. Nested objects are open everywhere,
because their writers add keys over time; a reader ignores keys it does not know.

**Nothing validates at run time.** A schema check in the dispatcher could only turn the line every host
depends on into a crash, or into a warning no host reads. The tests hold the schemas to the code:

- `tests/test_result_contract.py` produces each output from real code paths (a dispatcher refusal, a
  crash, a missing plan, a range refusal, a detached launch, a live fan-out poll, partial, failed and
  runner-refused runs, a finished review relaying its counts, `doctor`) and validates what comes out.
  It also reads the emitters' source through `tests/contract_inventory.py`, an AST walk that follows
  dict literals and `**` spreads, `dict(...)` (nested ones too), local dicts filled in place
  (`d[k] = v`, `.update()`, `.setdefault()`, `|=`, also inside a skill function the dict is handed
  to), module constants used as keys, helper functions' returns, and a parameter to what every call
  of its function passes. Every key a writer can produce must be declared, and every declared key
  must have a writer. Whatever the walk cannot follow is reported with its line, never skipped, and
  the function it sits in (`status_file.update_status`, which merges into the document it read from
  disk) must be on that test's `PASS_THROUGH` list, naming the enforced check that covers its keys.
  `doctor --json`'s report is not one of the three outputs and has no schema; its result line does.
- `tests/contract_audit.py` is an opt-in pytest plugin. It validates every result line, checkpoint write
  and run view a test selection produces, and reports without failing, because several suites write
  hostile checkpoints on purpose:
  `PYTHONPATH=skills/multi-llm MULTI_LLM_CONTRACT_AUDIT=<file.jsonl> uv run --project skills/multi-llm -- pytest <tests> -p tests.contract_audit`.

To add a key, declare it (type and meaning) in the schema in the same change as its writer; the
inventory test names the file and line of an undeclared one. A new result `state` word, run state,
fan-out slot state or run-view verdict also goes into the matching `enum`, which the tests compare
with the code's constants. The prose contracts stay where they are: this page for the result line,
and `utils/status_file.py`'s docstring with [runtime](runtime.md#status-file-schema) for the
checkpoint. A host program (the opencode plugin's `src/index.mjs`, the Codex MCP server) may validate
against these schemas; like any reader, it must ignore keys it does not know.

## Mode registry

**`modes.py` is the one owner of the mode table** — mode words, the closed alias table
(`review`→`review-plan`, `code-review`→`review-code`,
`tasks`→`generate-tasks`; no prefix or fuzzy matching), positionals, lazy
dispatch targets, phase names, core instruction files, and which modes are user-facing.
`SKILL.md`'s `argument-hint`, `multi_llm.py --help` and `check_workflow_prerequisites.py`'s
`--mode`/`--phase` choices are all **rendered** from it; adding a mode is
a row, and `tests/test_instruction_portability.py` fails if the dispatcher and `argument-hint` disagree. Note
the one place mode word ≠ phase name: mode `review-code`, phase `code-review`.

**`sequence` is the composite column** (2026-10-09): the mode words a mode runs, in
order — `full`'s eight (a literal, which `tests/test_mode_sequence.py` holds to the
`is_workflow_phase` rows and to `FullWorkflow.steps()`), `improve-plan`'s and
`improve-code`'s two, empty elsewhere — and no reader uses the words raw:
`is_composite`, `sequence_phases` (phase words, `review-code` →
`code-review`; a word that resolves to none raises) and `last_phase`;
`utils/detach.py` maps each phase through `output_handler.PHASE_DIRECTORIES` for its dir
(`apply-code-fixes` → `apply-fixes/`), and `packaging/common/surface._writes_worktree` gives a composite
`writes_worktree` when **any** of its phases writes.

`runs_workflow` now means only "the whole workflow" (`full`), read where that
is the point (the `suggested_next` fallback of a finished `full`, which has no
single next phase); a reader meaning "a mode that runs other modes" reads `is_composite`.

## Shared CLI parser

**`utils/cli_common.py`** owns the cross-cutting argparse **parent** (`--host`,
`--yes`/`-y`/`--non-interactive`,
`--interactive`/`-i`, `--detach`, `--if-not-running`,
`--max-detached N`, `--exec-subagents`, `--skip-prerequisites`, plus the suppressed
`--internal-worker`/`--internal-run-id` re-entry flags), included by every
`*_orchestrator.py` parser plus `check_workflow_prerequisites.py` and `init_config.py`, so a direct
invocation accepts the same flags with the same semantics.

It also owns skill-dir resolution — `os.path.abspath`, **symlinks preserved, never
`realpath`** (`link-skill.sh` symlinks the plugin cache at a dev checkout;
resolving would move `uv run --project` off the `pyproject.toml` the host loaded) — plus
the printed-command builders, the `MULTI_LLM_RESULT` emitter and the per-invocation record (mode
word + normalized argv) a detached child re-executes. It also owns `--dry-run-subagents` (D3l:
render every command, start no child; a review fan-out prints its reviewer plan instead of calling
its reviewers, [review results](review-results.md#a-dry-runs-reviewer-plan), and an improve composite
or `full` previews one step, [workflows](workflows.md#a-dry-run-previews-one-step)). `--exec-subagents` is implemented for the read/analyze
phases **and** the four write phases (see [write scheduling](write-scheduler.md)); `--detach` covers
every long-running mode (see [runtime](runtime.md#detach-boundary-and-worker-lifecycle)).

## Repository-root path resolution

**A command typed in a subdirectory of the repository runs from its root** (fix round 26, live run
11: Claude Code ran `generate-tasks plans/racing-game.md --reaggregate` from inside the phase folder and got
`Plan file not found`).

Before a mode's target or a `util` command runs, `multi_llm._run_from_repository_root` looks at its
relative input paths (a mode's `--plan-file`, `--question-file`,
`--tasks-file`, `--files-from`; a util's `--plan-file`,
`--state-file`, `--phase-dir`, `--output-dir`, `--tasks-file`,
`--output-file`, `--project-root` and the path positional of `next-command`,
`check-tasks` and `backup`), and the paths it creates (review-plan's
`--out-dir`, implement's and `util write-prompt`'s `--output`, fix round
27: one need not exist yet, but it keeps the command where it is when it or the first folder it
names exists from the cwd, and outputs alone never move it): when none of them names anything from
the cwd and each names something inside the root `git_utils.pin_repo_root` pins for the cwd (never
through a `..` or a link out of it, never while `GIT_DIR` and the
like redirect git), the whole command runs from that root, the paths still spelled as typed, with
one `multi-llm: running from the repository root …` stderr line; `main` moves back to the caller's cwd on its
way out.

A path that names something from the cwd, a mixed spelling, or one missing from the root too runs as
typed. Both tool servers name such a plan by the root's file for their polls and abort once the
launch's result line says the command ran there (`ran_from_root`, set only when it moved;
`plan_from_root` / `planFromRoot`, fix round 27: their own walk to the nearest
`.git` named the root's plan where the dispatcher refused to move, under
`GIT_DIR`, a planted `core.worktree` or a planted nested
`.git`), while the launch still carries the plan as typed.

## Utility commands

**`util` namespace, not a user-facing surface**: `multi_llm.py util metrics|prior-changes|report|decisions|update-tasks|prereq|finalize-tracking|backup|restore-batch|runs|report-check|next-command|check-reply|check-tasks|write-prompt|batch-done|improve-steps|resume-state|instructions …` routes the
utility scripts the same in-process `main(argv)` way, flags forwarded verbatim. Excluded
from `argument-hint` and from `--help`'s mode list, documented only under
`multi_llm.py util --help`, and — like the reserved hidden `--internal-*` prefix — never
rendered into a `MULTI_LLM_RESULT.next` value. `util instructions <mode>` prints a mode's core
instruction file with every skill-dir placeholder replaced by the running skill dir, so the text a
host agent reads carries no unexpanded token; `--to-file` writes that text to a file and prints its
`[CORE_FILE]` line instead, and `--page <i>` prints one bounded page of it between a `[CORE_PAGE]`
header and a `[CORE_PAGE_END]` line ([host integration](hosts.md#host-neutral-instruction-core) says
which shim uses which form, and the paged completeness rule). `util resume-state <mode> <plan>` is a review core's resume step: read-only,
it prints one `[RESUME_STATE]` line (case, action, models, batches, flags, ownership) from the files
the orchestrators' own guards read, and `references/resume-detection.md`'s case list is rendered from
its table (`tests/tools/render_resume_cases.py`). Only `state.json`'s completion (the primary guard)
answers `report`; no file date is read. A task file is this round's when it records the `round_id`
`.status.json` records ([round identity](review-results.md#round-identity)), or, for a file from
before round ids, when `.status.json` reads `validation_pending`. Validation files of another round
answer a `--force` re-run marked `ownership=stale`, and files nothing ties to that run the same
re-run marked `ownership=uncertain`: it may re-run work but never reports an earlier round's
verdicts as this one's.

`util finalize-tracking` also inserts the implementation summary's back-reference into the plan when
`--plan-file`/`--summary-file-relative` are passed (it replaced an inline
`python -c` in `instructions/implement.md`, which was a second skill-dir substitution site and
a block of code for an agent to retype). `util next-command <plan> [--after <mode>] [--host <id>]` is the Claude Code report step's one
lookup (plans/next-phase-command.md §2.2(3)): on that host the last dispatcher call of a phase is
often a util step that cannot know which phase finished, so the report runs this read-only,
sub-second call and copies its `[NEXT_COMMAND]` block.

It prints the block and sets `user_next_step` on its own result line; `--after`
names the mode the user ran and only sets where the walk starts (the gate stays off, so it answers
from whatever `state.json` holds — which is why the instructions run it after the phase's
completion write, and never while a `next` is owed); without `--after`
it answers plain `suggested_next`. The plan positional is resolved only to find
`state.json` and printed as received. A failed lookup is exit 3 with one stderr line and
no block, and the report then prints no command.

When it answers implement `--resume`, this lookup alone also prints
`[NEXT_COMMAND_ANSWERS_WHY]`/`[NEXT_COMMAND_ANSWERS]` (`user_next_step.answers`, `next_phase.implement_answers`): one
resume carrying `=done` for each check that holds tasks and `=skip`
for each failed task, the native stop's combined answer (fix round 14), then each answer alone, the
same list and whys the tool routes' `resume_answers` give (`stop_answers.native_stop_answers` over
`compose_stop_answers`, the executor stop's own composer, fix round 20; fix round 21: a failed task
`util batch-done --partial` recorded half-applied, `HALF_APPLIED_PREFIX`, gets none, and one recorded
`said applied, no file changed` gets `skip` before `done`, as the executor
answers a partial application and an unlanded reply); `util report-check` holds the report to
each like the other commands.

Above them it prints `[TESTS_NOT_RUN]` when no `driver.verify_command` is set and a code task is
recorded completed (`verification_lines.native_stop_unverified_line`, the executor stop's line, which the native leg never
printed — fix round 18); the report gives its text, and the Stop hook does not check it.

Fix round 24: below the block it prints the answer's `markdown` between
`[NEXT_STEP_MARKDOWN]` and `[NEXT_STEP_MARKDOWN_END]` (a stopped implement's under
`resume_lead`), which SKILL.md says to copy as it is and in which `report_check.find_blocks`
reads no marker line; `--blocked` carries the same section as `user_resume.markdown`
(`render_resume_markdown`), which both servers lift to `resume_markdown` with
`needs_human_message.resume_markdown` in place of the resume and answers clauses; a text line of it whose first
character could open a block is escaped (`markdown_text`).

Since fix round 22 it also prints `[NEXT_COMMAND_WHY]` above that resume (`user_next_step.why`,
`stop_answers.native_resume_why`): what the plain resume does on an unchanged tree, from the stop's facts
(`compose_resume_why`), which the executor stop records as `resume_why`,
`--blocked` hands the tool routes (`user_resume.why` → `resume_why` and
the `needs_human_message.resume_why` clause) and `status` prints under `resume with:`.

Fix round 23: it ends with what the resume keeps (`keeps the N tasks already done` since fix round 24, a kept
check task having applied nothing, and the half-applied clause status used to append), so status and
the tool routes say it word for word; it is cut at a word to `manual_tasks.MAX_RECORDED_WHY_CHARS`, as each
answer's why is; a check is said to stay unrun only when the resume keeps it (a verdict
`tree_fingerprint` equal to the tree the stop leaves, a `task_check_trees` stamp or
`executor_check_stamp`, or `not_rerun`), else it runs again; every task id
`rerunnable_checks`/`decomposition_graph`/`held_back_by_checks` read off `state.json`
is `T###` (`_IMPLEMENT_TASK_ID` ends in `\Z`), every why and
note the block and `markdown` print is one `plain_line`, and a stop's recorded
answers are relayed only in the shapes the plugin composes (`next_phase.recorded_answer_flags`,
`recorded_why`).

Every command answer (not only `--after implement`'s, fix round 17: `next_phase_commands`'
`command_answer` is the one writer) also prints the deferred manual tasks
(`[MANUAL_TASK]`) and `[MANUAL_TASK_NOTE]` below the commands, carried as
`user_next_step.manual_tasks`/`manual_tasks_note`, as the native emit prints the note under its deferred
list (the task JSON's `manual_tasks_note`) and both legs' summary.md end `## Manual Tasks (Deferred)`
with it; the note's command answers only the manual tasks themselves (`manual_close_ids`,
`StateManager.manual_tasks_to_close`), never a code task skipped with one, which implement refuses (fix round 16).
`util report-check` is the Claude Code plugin's `Stop` hook check (see
[host result delivery](host-reporting.md#claude-code-headless-transcripts)).

`util check-reply --tasks-file <phase>/validation_tasks.json [--task-id ID]` is what a native host runs right after writing each validation batch's reply
(parses, status vocabulary, covers exactly the task's `group_ids`; `[REPLY_INVALID]`
= re-ask the subagent once, never hand-repair — the 2026-10-01 Claude Code run lost a closing
`]` on 3 of 14 Sonnet batches; since fix round 24 the validation reply lists
`metadata` first and `groups` last, ending `}]}`, because
every lost `]` was the one before `"metadata"`; since fix round 26 it
also says to check each `group_hash` before printing and to print the object once, and a
reply holding several objects is named as such and still re-asked, never cut down to one — live run
11's draft had two hashes swapped, then a corrected second object; fix round 27: the count looks
past a `{` in the prose between them).

`util check-tasks <tasks.md>` is the advisory graph check apply-task-suggestions runs after its last batch
(`validate_generated_tasks` plus a task listed before a dependency), on the graph `implement`
parses: both read dependencies through `task_decomposer.declared_dependencies` alone — a `**Dependencies**:` /
`**Depends on**:` / `- Depends on:` line, never the narrative — and on that line only
the ids before the first `(`, `—`, `;` or
`:` (`T001 (see Step 2)` declared `T2`), a leading
`None`/`N/A` declares none whatever follows, `T001-T003`
is the range, an empty label reads the id-only bullets under it, and a bare number is an id only in
a Step-numbered document (adversarial review, 2026-10-02); the executor leg prints the same findings
as `[CONSISTENCY_WARNING]` and in `summary.md`, and (fix round 14) hands them, with every
item it left unapplied and why, to the result as `progress.notes` (`ApplyPhaseReport.run_notes`):
the run's own `notice`, `status`'s `note:` lines and
`progress_lines`, and a terminal poll's `notice`, so a host relays them beside
the counts.

`util write-prompt --phase-dir <phase> --task-id <id>` (2026-10-05) is the native write leg's per-batch prompt: the four write
phases' emit path now materializes the executor's own `{phase}/write_tasks.json`
(`[WRITE_TASKS_FILE]`), and this binds one task's prompt through the scheduler's two module-level
seams — `batch_prompt.bind_prior_changes` (late, from the **plan dir's** `prior_changes.jsonl` as it is at
that moment, phase-scoped) and `with_result_contract` — writes it to `{phase}/prompts/<id>.prompt.txt` and
prints `[WRITE_PROMPT] <path>` / `[WRITE_PROMPT_LINES] <n>` / `[WRITE_PROMPT_CONTEXT] …`
(`--stdout` prints the text alone); `tests/test_write_prompt.py` pins it byte-identical to
`WriteBatchScheduler`'s dispatch text for the same state. For apply-suggestions and
apply-task-suggestions it also takes the batch's pre-batch snapshot, bound to the batch and kept
when the same batch is bound again (`prepare_batch_snapshot`, 2026-11-08), and prints
`[WRITE_SNAPSHOT] <path>` / `[WRITE_ARTIFACT] <path>` after the three markers (on stderr under
`--stdout`), which the host's diff step reads (no command restores from it); the rules are in
[write safety](write-safety.md#write-safety-controls).

The executor leg keeps the same file (fix round 16, run 6 #10b: T007's prompt with the accepted
findings was in no artifact on either tool route): `BatchPromptBuilder.keep_dispatched_prompt` writes each dispatch's
prompt to `{phase}/prompts/<id>.prompt.txt` (`dispatched_prompt_path`) just before the child starts, overwritten
by a later dispatch as a `--resume` rebinds the native one, and an attempt that sends
something else (a report re-ask, rule 9's re-send) to `<id>.attempt-<n>.prompt.txt`, which the task's next
first attempt clears; never for a task refused before dispatch, unredacted like the native file
(plan and task text, prior-changes summaries, accepted findings, all already on disk), inside the
phase dir the sweep never attributes to a runner, and checkable against the audit line's
`prompt_sha256`.

Both legs write these files without following a link (fix round 17: a jailed repo-wide batch, or a
native host's subagent, can replace the phase dir or `prompts` with a link out of the
repository): `utils/prompt_files.py` reaches the phase dir from the repository root one
`O_DIRECTORY|O_NOFOLLOW` component at a time, the scheduler pins its identity before any batch runs
and `util write-prompt` at the start of the call, and every prompt and `.tree.json`
record is created, renamed into place and unlinked relative to the folder's descriptor, so a link at
a file's name is replaced, never written through.

An earlier batch the log does not hold yet — recorded by `util batch-done` but not appended, or
not finished — draws one `[WRITE_PROMPT_ORDER]` stderr line naming it (advisory, the prompt is still
written, so a `--resume` is never refused; fix round 7). The host hands the subagent
only "read that file and follow it" and reads the closing JSON object's `summary` for
the prior-changes append, whose `--output-dir` is now the plan dir on every native
instruction (it used to be the phase dir, a second log the executor never read). Measured
2026-10-04: with the `{prior_changes_context}` token left to the host, every Task subagent spent 3-6
calls guessing the JSON shape, and two skipped the context or read `tasks.md` instead.

**`util batch-done --phase-dir <phase> --task-id <id> --status completed|failed` is that leg's per-batch progress record** (fix round 6, 2026-10-05): run
right after the host verified a batch and before its prior-changes append, it writes the same
`task_status[<id>]` the scheduler writes plus, for the apply kinds, `processed_<phase dir word>` for
every `expected_ids` member (the scheduler writes that too since fix round 22) (a raw
read-modify-write of `state.json` through `state_manager`'s module-level helpers,
never a `StateManager` over the plan the batch just edited, held under
`metrics.state_file_lock` — `<state dir>/.state.lock`, which `util metrics record|start|finish`,
`util finalize-tracking` and every `StateManager.save()` hold too, so parallel same-batch records no longer drop each other's
`task_status`; a lock not free in 120 s is exit 1 with nothing written, fix round 8); the
apply base's `--resume` (step 23) drops a group recorded there unless
`failed`, implement's drops a `completed` task, and both native emit paths
refuse a `--resume` (exit 3, `[RESUME_REFUSED]`, `batch_done.unrecorded_logged_batches`) that would
re-emit a batch the phase's prior-changes log already names and no record says finished — before it,
a native `--resume` printed `[resume] 0 already processed` and re-emitted every batch under the
same `prior_changes_id` (reviewer repro).

**`state.json` exists from a phase's first run** (2026-10-05): the review orchestrators'
completed-phase guard saves the fresh `StateManager` at pre-flight (`review_orchestrator_base._ensure_state_file`,
and `code_review_orchestrator`'s guard), because the instructions run `util metrics start --state-file {plan}/state.json` between the
fan-out and the validation subagents and nothing wrote the file before the phase completed — on a
plan's first phase it failed "state file not found" and the host shrugged it off (racing re-run,
2026-10-04).

## Import safety

**Import must be side-effect free.** Every dispatch target keeps argparse and all work inside
`main(argv)`, with `if __name__ == "__main__": sys.exit(main(sys.argv[1:]))` — no module-level argparse, no module-level
`sys.argv` read, no I/O at import. Two targets can run in one interpreter, and
`tests/test_instruction_portability.py` enforces it (AST guard + a one-process import probe). Direct invocation of
`*_orchestrator.py` stays **supported but unadvertised** (the test suite and
`--internal-*` re-entry rely on it); the instruction core and shims name only
`multi_llm.py`.

**Every `utils/` module imports as part of the package.** A module imports its siblings relatively
(`from .x import y`), with no `try`/`except ImportError` second spelling, and names the module
that defines a name: `utils/__init__.py` re-exports nothing, so importing a leaf loads only what
that leaf needs. `tests/test_utils_imports.py` imports every `utils` module first in its own fresh
interpreter and keeps `utils.text_clip` and `utils.report_check` free of the provider stack and
YAML. Run a utility as `multi_llm.py util <name>`; a module with an entry point also runs as
`python -m utils.<name>` from the skill directory. The nine modules that developers run by path
(`python utils/check_reply.py`, `env_vars`, `metrics` and a few more) open with a guard that, before
any package import, puts the skill root on `sys.path`, found from the file's real location as Python
finds `sys.path[0]` (so a symlink to the file or to the skill directory works), and calls the package
module's `main` with `sys.argv` untouched, so help and errors keep the program name typed.
`tests/test_utils_entry_points.py` runs each spelling. `utils/landlock_exec.py` is the exception: the
jail wrapper runs by path in a stdlib-only `-I -S` interpreter and imports nothing from the
package, so `landlock_dispatch` loads it under either spelling
([process primitives](runtime.md#process-primitives)).

**A function-level import needs a reason, stated beside it.** Import at module top unless the
import closes a load-time cycle (an adapter importing `llm_client`, which loads the adapters), is
an optional dependency (`tomllib` on 3.10, `_winapi`), points up a layer through an edge
`tests/test_import_layers.py` lists in `KNOWN_UPWARD`, or keeps a light module light: the modules
`tests/test_utils_imports.py` lists in `LIGHT_LEAVES` and `LIGHT_SCRIPTS` (the hook commands,
`doctor`, the `status` and `next-command` paths, the light `util` commands and front doors) load
neither the provider stack nor YAML. What a short-lived command loads when it *runs* counts too:
a stopped composite's `status --view run` (which imports `improve_workflow` to spell the
continuation) and each commit front door's `--help` load no project module beyond their set in
`READER_PATHS`, so the review engine, the write path's reporting and the range and brief modules
stay inside the functions that use them. The reason is a comment on the import's line or directly
above it (adjacent imports share one; an import opening a `try` body or an `except` handler may
use that header's comment), and `test_every_function_level_import_says_why` fails on an import
inside a function that has none. A module every load imports at the top (not under a
run-time `if`, a `try` that handles exceptions, or `if TYPE_CHECKING:`) is not imported again
inside a function, anywhere in the skill (`test_no_skill_module_imports_a_module_twice`). When a test
patches a name on its owner (`monkeypatch.setattr(subagent_tasks, "prompt_budget_utf16", ...)`), a
module-top `from x import name` copy would not see the patch: import the module and read
`x.name` at the call instead. A name a module only forwards through its `__getattr__` (`git_utils`,
`write_batch_scheduler`, `providers.base`) is imported from its owner.

**Module-level caches live in one registry.** Because one interpreter runs several targets, a cache
at module scope is shared by every phase of a run on purpose (the sandbox probe's once-per-process
budget, [status.md](status.md)). Declare one with `utils/process_state.process_cache("<module>.<name>")`
(pass `set` or `list` for those kinds), never as a bare `{}`. A cache the module guards with a lock
passes it as `lock=`; one whose workers fill it under per-key locks also passes `busy=`, read under
that lock and True while one of them is held. Nothing on a run path resets it; `tests/conftest.py`
calls `process_state.reset_all()` around every test, which empties each registered container in
place, under its lock. A cache whose lock stays held, or whose `busy` stays True, for `LOCK_WAIT_S`
is left as it was, and the reset raises `CacheBusyError` naming the cache and the thread in its
module's code: a test left a worker running. So a registered cache is cleared, never rebound, by its
module and by tests alike (`.clear()`, `lines[:] = [...]` or `patch.dict`). `tests/test_process_state.py` covers module level, module-level `if`/`try`/`with`
blocks and class bodies (`<module>.<Class>.<attr>`), not instance attributes or `lru_cache`. It fails
on an unregistered cache-named container (`CACHE_WORDS`), on any other empty container in `utils/` that
is not in `NOT_REGISTERED` with its reason, on a rebinding, and on a cache used under a module lock it
was not registered with. Two checks over the modules loaded in a fresh interpreter catch what syntax
cannot see, such as a factory's return value.

## Import layers

`tests/test_import_layers.py` assigns every skill module to one of seven layers (`LAYERS`: L0 core,
L1 state, L2 providers, L3 execution, L4 domain, L5 orchestrators, L6 CLI) and fails on an import
that points to a higher layer. An edge counts wherever the import sits, inside a function too, and
the spellings of one module are one module: `from .x`, `from utils.x`, `import utils.x` and a
dual-import shim's bare `from x`. `from package import name` follows Python's lookup: a name the
package's `__init__` binds wins and resolves through every re-export and alias to the module that
defines it, and only an unbound name means the submodule, so `from utils import name` points past
the barrel. Dynamic imports count too: calls of `importlib.import_module`, `__import__` and
`routes._skill_module` (or an alias of one) are read from the syntax tree, so comments and
strings never make an edge. A call with literal arguments is an edge, relative ones such as
`import_module(".x", package="utils")` and `__import__("x", globals(), None, [...], 1)` included.
`if TYPE_CHECKING:` blocks and the package `__init__` that Python runs implicitly do not count. The
whole graph is parsed with `ast` in under a second.

`KNOWN_UPWARD` in the same file lists the upward edges that existed when the map was drawn (29),
each with the names that cross it and where they belong; none remain, so it is empty. It only
shrinks:

- **A new upward edge** fails with the importer, the target, every import site and the names that
  cross. Move those names down to the importer's layer or lower and let the old module re-import
  them, or pass the value in as an argument. A moved name that tests patch with
  `monkeypatch.setattr(<old module>, ...)` stops reaching its callers, so grep `tests/` and update
  those patches with the move. Add the edge to `KNOWN_UPWARD`, with a reason, only when it is
  deliberate.
- **A moved name keeps a read-only alias** in the module it left when a reader still spells it
  there; the old module's own code reads the owner. `tests/test_layer_moves.py` lists every alias
  (`MOVED`, and `MOVED_WHOLE` for `finalize_tracking.py`, whose body is `utils/tracking.py`),
  checks that each reads as the owner's object, and fails any test that writes one: patch the owner.
  A name that moved with no alias is in `RETIRED` (a slot the run rebinds, such as
  `run_record._ACTIVE`, of which an alias would be a stale copy, or a name that moved up a layer);
  the same guard fails a test that writes its old spelling.
- **Passing a value in** replaces an upward import when the code that needs it sits above the
  importer: `run_registry.sweep` takes `detach`'s close-out and kill from `utils/run_sweep.py`, and
  `detach` applies a commit front door's stage through the applier a worker's entry hands it
  (`commit_front_door.hand_worker_the_stage_applier`, called by `multi_llm.main` and by the
  orchestrators the front doors run, which a worker can also be started through directly).
- **A stale entry**, whose import is gone or no longer points upward, fails until it is deleted.
- **A new module** fails until it has a layer; the message gives the range its imports and importers
  allow. Choose by role: moving an existing module to another layer is a design change, reviewed
  like one.
- **A computed dynamic import**, whose module name is a variable (the dispatch tables), or a loader
  used as a value (`load = importlib.import_module`), fails until `COMPUTED_IMPORTS` lists it. The
  key is the importer and the call as `ast.unparse` prints it; the entry names every module the call
  can load (names or `*` patterns) and why the name is computed, and those modules then count as
  the importer's edges. Prefer a literal name when the set is fixed. An entry whose call is gone,
  or that names no module, fails until it is fixed.
- **A wildcard import** of a skill module (`from utils import *`) fails: name the imports, so each
  edge points at the module that defines the name.

## uv project selection

Use `--project` not `--directory` with `uv run` (path duplication
bug)

## Shared flags

Never redefine a cross-cutting flag locally: `--host`,
`--yes`/`-y`/`--non-interactive`,
`--interactive`/`-i`, `--detach`, `--exec-subagents`,
`--skip-prerequisites` come from `cli_common.build_parent_parser()`. Adding one to an orchestrator parser that
already includes the parent raises `argparse.ArgumentError` at import of the parser, not at first use.

`--scope-policy {expand,preserve}` is not a parent flag (`ask`, `status` and the utilities take
none) but is still declared once: every applicable parser calls
`cli_common.add_scope_policy_argument(parser, role=…)` (`SCOPE_POLICY_MODES` lists the modes; the
commit doors forward it to the parser they front). Its default is `None`, *omitted*, never
`expand`: resolution tells a new run from a continuation. The replay list, retry commands, a
detached worker's argv, a composite's row-14 continuation and `[IMPROVE_RERUN]` carry a typed
value verbatim. A next-phase command (`user_next_step`) carries none, like every other selector:
the next phase is either a continuation that inherits its review round's or its run's recorded
policy, or a new review round whose policy is the user's new choice (`expand` when omitted).

## Mode and help updates

A new mode is a row in `modes.py`, never an edit in twelve places — but the
`argument-hint` **trailer** (everything after the mode alternation) is a literal, so a mode
that introduces a new *flag* still needs that constant updated. Regenerate `tests/golden/*_help.txt`
whenever the shared parent's help text changes.

The executor, scheduler and provider-base compatibility exports are frozen in
`tests/facade_exports.json`. New private owner definitions do not become exports.
Ownership and patch guards read the live definitions, independently of that list.
`tests/facade_consumers.json` records existing executor/scheduler consumer debts;
new or stale entries fail with the owner import to use. Provider-base remains a
supported public adapter/read API and has no consumer ban.

`make typecheck-python` runs the locked mypy over scheduler/report interfaces,
typed callbacks and the shared review lane. It also extracts the actual review
constructor bodies into a temporary checked adapter, with names imported from
their owners, so unchecked orchestrator code cannot hide bad callback wiring.
Negative fixtures must fail with the expected diagnostic categories. The script
uses a single `utils.*` module mapping and leaves its cache ignored.

`make test-contracts` enables strict output auditing on its explicit producer
selection. Violations are recorded before reporting, so production catches cannot
hide them; teardown reports and session status fail independently. Expectations
name an exact artifact, JSON path and constraint, and unused expectations fail.
Workers return their own evidence; missing evidence fails the controller. Child
process output must be handed to `audit_subprocess_output` explicitly. Exploratory
`MULTI_LLM_CONTRACT_AUDIT` runs remain warning-only with PID-specific JSONL files.


### Checked internal interfaces

`make typecheck-python` checks the module list in `mypy.ini`, the actual scheduler
constructor, and extracted review slot/fanout construction functions against
real imported collaborators. `SchedulerState`, concrete policy/audit types and
the generic `callbacks.late` wrapper preserve lookup at invocation time.
`NullState` supports that same state protocol. Negative fixtures verify callback
keywords, arity, return types, state methods and task/result variants. The
checked-surface ratchet prohibits new `Any`, unchecked callable signatures and
broad ignores; its baseline names existing legacy annotations rather than
silencing whole modules. Imported legacy implementations remain outside this
incremental gate, while their signatures participate in checked calls.

`task_types` owns kind/role/context/status literals and immutable validated read
and write task records. `task_dispatch_contract` is the checked boundary used by
the batch dispatcher. JSON is schema-validated before narrowing; constructors
refuse `extra` fields that replace required fields. Classified writes carry a
verdict rule and required evidence; outcome/status come from the single verdict
table. The old verdict imports remain explicit compatibility exports.

`make test-contracts` strictly audits normal result, status, run-view and state
producers with independent local Draft7 schemas. It requires observations of
each declared producer, fails empty selections and infrastructure errors, and
aggregates worker evidence. Intentional corruptions require exact scoped
expectations including artifact, JSON path and validator. Setup/call/teardown
and joined child-thread observations retain their scope. The opt-in warning
telemetry remains separate; production result emission is unchanged.

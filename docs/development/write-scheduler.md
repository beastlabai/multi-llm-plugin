# Write scheduling and batch outcomes

Read when changing write scheduling, retries, partial application, declined items, counts, prior-batch context, or result parsing.

Back to the [development guide](../../skills/multi-llm/AGENTS.md). These notes retain detailed contracts and regression history from that guide. Paths beginning with `docs/`, `packaging/`, or `plans/` are repository-relative; other implementation paths are relative to `skills/multi-llm/`. Dated incidents explain the rules; verify version-specific claims against current code.

## Contents

- [Where the scheduler's helpers live](#where-the-schedulers-helpers-live)
- [Write scheduler contract](#write-scheduler-contract)
- [The verdict table](#the-verdict-table)
- [Retry after edits](#retry-after-edits)
- [Declined items and partial applications](#declined-items-and-partial-applications)
- [One record writer for both legs](#one-record-writer-for-both-legs)
- [A batch's records](#a-batchs-records)
- [Dispatch counts](#dispatch-counts)
- [Prior-batch context](#prior-batch-context)
- [Prompt order](#prompt-order)
- [Write reply extraction](#write-reply-extraction)
- [Scope policy at the write seam](#scope-policy-at-the-write-seam)
- [The host summary](#the-host-summary)
- [Suppressions a batch added](#suppressions-a-batch-added)

## Where the scheduler's helpers live

**`utils/write_batch_scheduler.py` is the loop; what both legs share, and the parts of the loop
that stand on their own, live in twenty modules below it.** The scheduler holds `WriteBatchScheduler`,
`SchedulerResult`, `run_write_phase` and the constants and helpers only the loop reads. The helpers
that the executor's loop, `util write-prompt`, `util batch-done`, implement's native handoff and
`status` all call live in the first seven modules, lowest first; `write_context` holds what the
collaborators share, and the last twelve are the scheduler's collaborators (below the table). Each imports only the ones before it, and none
imports the scheduler:

| Module | What it owns |
|--------|--------------|
| `utils/commit_write_guard.py` | The commit write policy's write legs: what a batch of a commit review's apply is re-checked against before dispatch (`commit_guard_of`, `commit_recheck_failing`, `commit_stale_split`). |
| `utils/check_records.py` | Check findings and a code batch's own check: the `[CHECK_FINDINGS]` and `[BATCH_CHECK_*]` lines, `rerunnable_checks`, `decomposition_graph` and the dependents a check with findings holds back, the accepted and repeated findings (`split_accepted_findings`, `repeated_findings_for`), and the id shape of implement's own tasks. |
| `utils/verification_lines.py` | The tests line: `unverified_line` and its native twins, `implement_checks_ran`, `verify_command_candidate`. |
| `utils/human_task_plan.py` | The failure strategies, `HumanTaskPlan` and its resolution from `--human-task` answers (`resolve_human_task_plan`), the manual gates (`plan_manual_gates`) and the labels an answered task is recorded under. |
| `utils/stop_answers.py` | A stop's answers and the resume's why on both legs (`compose_stop_answers`, `native_stop_answers`, `compose_resume_why`, `native_resume_why`) and its headline (`fit_stop_headline`). |
| `utils/batch_prompt.py` | The dispatched prompt: `bind_prior_changes`, `with_result_contract` and the contract texts it appends, where a dispatched prompt is kept, and the code write kinds. |
| `utils/write_outcomes.py` | The partial-application and resume rules around the verdict table, pure over `TaskOutcome`: the outcome of a dispatch the table never saw (`classify_attempt`, `partial_when_bytes_moved`), whether a `--human-task <batch>=skip` answer can keep a stopped batch (`check_partial_skips`, `partial_skip_refusal`), and what a stop's plain `--resume` does (`resume_why` over a `ResumeContext`). The scheduler reads what is on disk and passes it in, lazily. |
| `utils/write_context.py` | `RunContext`, the frozen record of one run a collaborator may read (kind, phase, folders, repository root, anchor, tasks, the run's `StateManager`, write policy, audit log, log, summary file, dry run), and `Refusals`, the tasks the run refused before any runner started and why, a field of the run's result (`result.refusals`). |
| `utils/write_verify.py` | `VerifyStep`: whether a task of the phase applied an edit still owed a check (`phase_has_applied_batches`), `driver.verify_command` after the last batch (`run`, `verification_message`), the "nothing ran the tests" line on a stop (`note_unverified_on_stop`), and `tracked_files` after each batch and at the end (`record_batch_tracking`, `finalize_tracking`, `touched_files`). Stateless. `VerifyCommand`, the command's runner: its own process group or Job Object, the bounded output tail, the kill of the whole tree on a timeout and the note its verdict words, naming the command's processes left outside its group (`run`, `kill_tree`, `left_the_group`, `left_outside`, `env`, `_verify_timeout_note`, the `VERIFY_*` bounds; [When the verify command times out](#write-scheduler-contract)). |
| `utils/write_sweep.py` | `ContainmentSweep`, the post-run containment sweep and its rollback store (D3l, [write safety](write-safety.md)): each dispatch's census, retained bytes and declared set (`begin`), the undeclared writes it closes with (`undeclared_writes`), the read-only peek (`moved_since_dispatch`), the audit rows of the paths it observed (`observed_with_undeclared`), the store's closing line and discard; `UndeclaredWrites` and the sweep's budgets (`SWEEP_MAX_FILES`, `SWEEP_RETAIN_MAX_BYTES`). Its state and lock are its own. |
| `utils/write_eta.py` | `EtaLines`, the executor leg's `[ETA]` lines ([Dispatch counts](#dispatch-counts)): the baseline before the first dispatch (`start`), the tasks a line counts (`task_ids`, `progress`), each task's metric and line (`record`), what the run leaves (`left_out`) and the one closing line of every ending (`close`, `abort_line`, `finish`). Its counted sets are its own; the dispatch walk and the batch bookkeeping set them under `_effects_lock`. |
| `utils/write_reports.py` | `WriteReports`, what the run leaves to read: the `write_subagents` mirror and its in-flight patch (`mirror_status`, `publish_in_flight`), `write_batch_report.json` with the executor's per-dispatch report (`write_report`, `WRITE_BATCH_REPORT_FILENAME`), `summary.md` (`write_summary`) and its reference in the plan, and the mirror of a refusal that ended the run (`record_refusal`). Read-only over the result; the mirror's writers never raise. |
| `utils/write_stop.py` | `StopAccount`, how a stop is worded and recorded on the result: a failed batch (`record_stop`, `stop_message`), a refusal (`refusal_message`), a check's hold (`record_check_block`, `check_block_message`), a manual gate (`manual_gate`, `record_manual_gate`), the stop's headline, its `--human-task` answers and its resume reason (`stop_answers`, `stop_resume_why`), and a refused `--human-task <batch>=skip` answer (`record_answer_refusal`). Stateless. |
| `utils/batch_prompt_builder.py` | `BatchPromptBuilder`, the prompt each dispatch is sent (`dispatched_prompt`), the scope refusal, the result contract and the known checks it lists, and the copy of the prompt kept beside the native leg's (`keep_dispatched_prompt`, the pinned phase dir). |
| `utils/write_commit_leg.py` | `CommitGuardLeg`, the commit write policy's leg (plans/review-commits.md §2.7): the guard's protected set and context plan as the policy's exact-path deny layer (`protect`), each batch's pre-dispatch re-check and the batches it stopped (`recheck`, `stale`), the watched paths read before a dispatch and compared after it (`watch_begin`, `watch_after`, `restore_watched`, `protected_unclassified`), and the re-pin after a completed batch (`repin`). A no-op without a guard. |
| `utils/write_check_holds.py` | `CheckHolds`, what implement's checks hold back: a check's dependents (`dependents_of`), the tasks a check with findings holds in this run or an earlier one (`check_holds`, `block_dependents_of_checks`, `hold_on_recorded_checks`), whether a resumed check runs again (`check_findings_rerun`, `unchanged_since_failure`, `tree_fingerprint`, `restamp_check_trees`), and the `[CHECK_FINDINGS]` and `[BATCH_CHECK_*]` lines (`check_findings_lines`, `check_findings_fate`, `batch_check_lines`). Stateless: a hold is on the result. |
| `utils/write_resume.py` | `ResumeEvidence`, what an earlier run left: whether a result counts as done (`done_evidence`, `result_counts_as_done`, `sibling_results`, `retire_foreign_result`), the inputs binding (`task_fingerprint`, `record_fingerprint`, `WRITE_FINGERPRINT_FILENAME`), the earlier report's rows of this review cycle (`earlier_report_rows`, `review_completed_at`, `REVIEW_PHASE_BY_WRITE_KIND`), the `--human-task <batch>=skip` answers it can keep (`check_partial_skips`, `partial_skip_evidence`, `kept_at_request`, `refused_skips`), and the `resume: kept` line (`report_resume_tally`, `resume_kept_rows`, `resume_answered_ids`). Writes only its inputs binding. |
| `utils/write_grant.py` | `WriteGrant`, what the phase does with its one grant (plan step 3, F1 "How a dispatch receives its grant"): the target and the request made at construction (`checked_write_target`, `build_jail_request`), the pre-dispatch check that a task declares exactly the grant (`grant_mismatch`), the runner preflight under the request and the rung it recorded (`preflight`, `recorded_rung`, `announce_rung`), the replaced-target check (`target_replacement`, `record_replaced_target`, `replaced_target_unclassified`), the jail's denials as the verdict reads them (`jail_facts`, `jail_scope_sentence`, `in_grant`) and the warn-only `[GIT_CONFIG_CHANGED]` line (`warn_git_metadata_changed`). Its per-dispatch records (`target_identity_before`, `jail_notes`, `jail_denials`, `jail_failed`, `replaced_targets`) are its own. |
| `utils/write_snapshots.py` | `PreBatchSnapshots`, each dispatch's mandatory pre-batch snapshot, its rollback point (D3h): taken, or reused from the batch's first dispatch on a resume (`take`, `reusable`; another batch's or a previous review cycle's is set aside, never deleted), and, once per admitted group before any of its snapshots, whether a repo-wide phase's snapshots, rollback store and audit log must live outside the phase dir (`decide_rollback_storage`). The snapshots it took (`taken`) and which were reused (`reused`, read by the classification) are its own. |
| `utils/write_dry_run.py` | `DryRunReport`, `--dry-run-subagents`' report (D3l): the phase's batches walked as the loop would, each task's runner, rendered argv with the prompt replaced by its hash (`redact.redact_argv`), prompt transport, co-schedule group, preflight under the grant and recorded rung, and the write policy's verdict, then the ceilings, written to `subagent_dry_run.json` (`write`). Starts no child and writes nothing else. |

**The scheduler re-exports every moved name for reading only** (`write_batch_scheduler._MOVED`, the
contract `git_utils` and `run_status` already follow): `write_batch_scheduler.X` returns the owner's
current object, and a patch of `write_batch_scheduler.X` reaches no code. The scheduler and the
helper modules read a moved name through its owner at each call (`_check_records.decomposition_graph`),
never a copy, so one patch of the owner reaches them all. Patch the owner:
`tests/test_write_batch_scheduler_moved_names.py` fails a test that patches a moved name on the
scheduler, and holds the layering. `tests/test_import_layers.py` puts all of them at L3, and
`utils/batch_ledger.py` beside them ([A batch's records](#a-batchs-records)), and
`utils/batch_suppressions.py`, which reads both legs' record of a batch for the suppression scan
([Suppressions a batch added](#suppressions-a-batch-added)).

**The scheduler composes its collaborators; it does not share `self` with them** (WRITE-5). It
builds one `RunContext` in `__init__` and hands it to each collaborator it owns: `self._verify`
(`VerifyStep`), `self._verify_command` (`VerifyCommand`), `self._stop` (`StopAccount`),
`self._eta` (`EtaLines`), `self._sweep` (`ContainmentSweep`), `self._reports` (`WriteReports`),
`self._prompts` (`BatchPromptBuilder`), `self._commit` (`CommitGuardLeg`), `self._checks`
(`CheckHolds`), `self._evidence` (`ResumeEvidence`), `self._grant` (`WriteGrant`),
`self._snapshots` (`PreBatchSnapshots`) and `self._dry_run_report` (`DryRunReport`). The context holds the scheduler's own
objects, not copies. Five rules hold across the split:

- **One writer of `state.json`.** `ctx.state` is the run's one `StateManager`. A collaborator
  writes through it under the lock the scheduler hands it (`VerifyStep` and `StopAccount` get
  `_effects_lock`; `_record_batch_effects` calls `EtaLines` under it) and never reloads it;
  `_finalize` still owns `_reload_state` after `finalize_tracking`. The apply guard is the live
  dict inside it: `CommitGuardLeg` mutates it under `_effects_lock` and saves it back as the
  scheduler did (`commit_apply.save_guard`, under `state_file_lock`), so the state's next save
  writes the same decision. `ResumeEvidence` writes only its own inputs binding beside the results,
  through its folder held below the plan's directory, as the scheduler's rewrites of a result it
  persisted are (write-safety.md's [plan output containment](write-safety.md#plan-output-containment)).
- **The order of the effects is the loop's.** The collaborators are called from the same places,
  in the same order, as the methods they replace: `_record_batch_effects`, `_dispatch_one`'s
  `finally` (`ContainmentSweep.abandon`), `_finalize` and `_end_run` are unchanged around them.
- **The sweep's lock is the sweep's.** Census registration and closing stay atomic under it;
  the scheduler reads in-flight dispatches through `in_flight()`, `has_census()` and
  `clear_in_flight()`, never its dictionaries.
- **What the collaborator calls back is named.** Each collaborator gets the methods it calls
  as constructor arguments (`VerifyStep`: `VerifyCommand.run`, `_unverified_text`,
  `_task_by_id` and `StopAccount.set_stop_headline`; `CommitGuardLeg`: `_refused`, which records
  a batch its re-check stopped; `ResumeEvidence`: `CommitGuardLeg.guard`; `PreBatchSnapshots`:
  `_runner_for`; `DryRunReport`: `_batch_runners_and_ceiling`, `_render_argv` and
  `_ceiling_record`), callables bound at each call
  (`WriteBatchScheduler._late`, which takes a dotted name such as `"_stop.accounting"` for
  another collaborator's), so an instance or class patch of the method still applies; and
  `ctx.log` reaches the scheduler's current `log`, so `_dispatch_walk`'s quieted log quiets them
  too. `WriteReports` reads the sweep's in-flight dispatches and the `[ETA]` counts through those
  collaborators.
- **What a run refused is on its result.** `result.refusals` (`write_context.Refusals`) holds the
  tasks refused before dispatch and the write-policy paths and rules that refused them; the
  scheduler writes it where it refuses a task (`_refuse_before_dispatch`, the pre-dispatch policy
  check in `_dispatch_one`), and the stop, the `[ETA]` lines, the summary and the mirror read it
  from the result, never from the scheduler. A method that words one outcome
  (`StopAccount.failure_sentence`, `_started_a_runner`) takes the record as an argument.

A test drives the sweep on the collaborator (`scheduler._sweep.census()`, `.retain`,
`.blob_path`, `.moved_since_dispatch`, `.discard_store`), and a patch belongs there too
(`scheduler._sweep`, `write_sweep.ContainmentSweep`, `write_sweep.SWEEP_MAX_FILES`): the
collaborator's own calls never pass through the scheduler, which keeps no forwarder for them. `_begin_sweep` and
`_undeclared_writes` stay the scheduler's seams: `_begin_sweep` publishes the dispatch in flight
after the census, and `_classify` calls `_undeclared_writes`, which
`tests/test_write_verdict_table.py` stands in for (over a real `WriteGrant` and
`PreBatchSnapshots`, the target's inode and the jail's path resolution traced on the grant).
`PreBatchSnapshots` reads the preflight through the run's `WriteGrant` and an earlier run's
results through its `ResumeEvidence`, and `DryRunReport` the preflight and the prompt through
the `WriteGrant` and `BatchPromptBuilder`: the objects themselves, so a class or instance patch
of either reaches them. A batch kept at the user's request is read by
`ResumeEvidence.kept_outcome`, which writes nothing, and recorded by the scheduler's
`_keep_at_request`, a step of a dispatch (the audit's completion line, the verdict stamp, the
batch's effects, in that order); `_stop_on_manual_gate`, which calls the collaborators, stays on
the scheduler too. A test
calls a moved method on its collaborator (`scheduler._reports.mirror_status(result)`, `scheduler._verify_command.run(...)`,
`scheduler._evidence.task_fingerprint(task)`, `scheduler._snapshots.take(task)`), a class patch
goes on the collaborator's class (`write_check_holds.CheckHolds.tree_fingerprint`,
`write_grant.WriteGrant.recorded_rung`), and a patch of a function it calls on the module that
calls it (`write_grant.preflight_runner`): no collaborator has a forwarder on the scheduler.

**The scheduler is built from one `SchedulerOptions`** (WRITE-5), a frozen keyword-only dataclass
whose fields are the constructor's options and their documentation. The two orchestrators that
drive a write phase build one and pass it (`WriteBatchScheduler(options)`); a test may pass the
same fields as keywords, which builds the same record (`scheduler.options`), never both at once. A
test stand-in for the scheduler takes the options object.

**A run without a state holds a `NullState`** (`write_context.NullState`, WRITE-11), never `None`.
Only a unit test leaves `state` unset; a real phase always has a `StateManager`. The null object
writes nothing and reads as a missing state did: no `state.json` dict (`state`) or file
(`state_file`), no task status, no phase started or completed, `get` gives the default (so the
`check_records` readers find nothing on record), and it has none of the metric methods (so
`EtaLines` prints no `[ETA]` line). The scheduler and its collaborators call it instead of asking
whether there is a state. Two readers still ask, through `write_context.has_state`, because a
missing state there is not an empty one: `CheckHolds.unchanged_since_failure` goes by the result
file alone when there is no status to go by, and `StopAccount.manual_gate` has no record to gate
on. A reader the native leg shares, which reads `state.json` on disk when it is handed `None`
(`bind_prior_changes`, `known_check_commands`, the known checks' reports), is handed `None` for a
run without one (`write_context.manager_or_none`). `VerifyStep.finalize_tracking` runs only with a
state file to census. `tests/test_scheduler_null_state.py` holds the null object to the
`StateManager`'s signatures and each reader to what `None` gave.

## Write scheduler contract

**The write half is a *scheduler*, not a dispatcher (D3f/D3g/D3h/D3l/D3n).** `utils/write_batch_scheduler.py`
drives the four write kinds (`apply_suggestions`, `apply_task_suggestions`, `apply_code_fixes`,
`implement`, added to `subagent_tasks.KINDS` and the schema alongside the six read
kinds), under `--exec-subagents` *and* — through its one dispatch seam,
`WriteBatchScheduler(dispatcher=...)`, defaulting to `_dispatch_executor` — under the
simulated native invoker the equivalence tests inject (`tests/harness/native_invoker.py`), so
both paths schedule identically. No shipped path passes a dispatcher.

One loop: batches in ascending `batch_index` with each batch's verification **completed and
recorded before the next dispatch**; `{prior_changes_context}` bound **late, in Python, per dispatch**
from the log on disk (the literal token reaching a runner is a refused dispatch, and the hash-bound
task file is never rewritten — `implement` prompts carry the token too since F6
(2026-09-16): the dependency section named only a preceding task's *title*, so a verified one-line
summary per finished task now reaches the next task's dispatch the same way an apply batch's does,
rather than the bare titles alone); the render is also scoped to the dispatching phase now (N8,
2026-09-16): `prior_changes.render(output_dir, phase=self.phase)` prefers that phase's own entries when trimming to the entry
cap/`MAX_CHARS`, because the log is one file shared by every write phase a plan has ever
run and an unscoped tail let two of implement's eleven visible slots go to `apply-task-suggestions`'
older batches instead of implement's own; unlike that token, `apply_task_suggestions_orchestrator.py`'s batch prompts
used to also embed a **frozen** `tasks_content[:3000]` excerpt of tasks.md, identical across all
batches since every prompt is materialized up front — by the last few batches of an 11-batch run it
showed a dependency-graph edge an earlier batch had already changed, so it is gone (F7, 2026-09-16):
each prompt just tells the runner to read the live file first, which step 1 of its own instructions
already said; the write-batch **result contract** bound at the same seam on both invokers, around the batch
prompt ([prompt order](#prompt-order); `BatchPromptBuilder.with_result_contract`: the `write_batch_result.schema.json` shape plus every `expected_ids` member
spelled out in prompt order, because the prompt never names them and an omitted id reads as a
partial application) — the batchers' prompts end in the prose "Return Format" the native markdown
flow compresses into a summary line, and measured 2026-09-15 a real runner applied a batch, reported
it exactly as asked, and was recorded `unparseable_result` four attempts running; a resumed batch
**reuses** its pre-batch snapshot (`PreBatchSnapshots.reusable`, same declared set and, when the manifest
records them, the same `expected_ids` — after a selection change an apply id names other
items, and the snapshot it holds is set aside as `pre_batch/<id>.items-<sha8>`, never deleted, while the
new batch takes its own — and moved back into the slot when those items return to the id
(`TaskSnapshot.reinstate`; a re-selected item used to re-snapshot the post-edit bytes) — never across
review cycles: a slot or set-aside copy whose manifest `taken_at` predates the review
this phase applies (`ResumeEvidence.review_completed_at`, the `earlier_rows` cutoff; the stamp is kept
across re-saves) is a previous cycle's rollback point, set aside and never reused, since restoring
from it would roll that cycle's applied edit back too (2026-10-03); a renumbered batch whose items
already landed is skipped on the earlier result's verdict stamp, which names its
`expected_ids`, `task_id` and `inputs_fingerprint` (`ResumeEvidence.sibling_results`,
judged with the index it ran as), and a dispatch reusing a positional result name keeps another
batch's result beside it as `apply_batch_N.items-<sha8>.json` first (`ResumeEvidence.retire_foreign_result`; adversarial
review, 2026-10-02)) so the rollback point stays the bytes from before the batch's *first* dispatch
rather than the previous run's half-applied edits — measured 2026-09-15, four resumed runs each
re-snapshotted the last run's partial edits and `util restore-batch` could no longer reach the
pre-batch file — and `apply-task-suggestions` keeps `tasks-backup.md` across a resume for the
same reason; the human-task strategy resolved **once** (`--force-strategy` →
`state.json` on resume → `--yes`'s `skip-dependents`) then applied as
a graph walk (`skip-dependents` = transitive BFS over `depends_on`,
`skip-continue` = `record_dependency_override` per unblocked task, `pause-and-ask` = exit 3
naming both `--human-task <id>=done|skip`); `prior_changes.append` → `state.record_metric` →
`update_task_status` → one log line per batch **in that order** (the append must land before batch
N+1 substitutes, or the injected context lags a batch; every other `self.log` inside the
loop is exceptional, so that line is what makes a long run's log readable) —
`state.json`'s `task_status` is one flat map shared by all four write kinds, so
`implement`'s own `T###` ids sit beside
`apply-batch-N`/`apply-fix-batch-N`/`apply-task-batch-N`; a reader wanting implement's
task progress calls `state_manager.implementation_task_statuses()`, which filters to the `T###` shape, never
the raw `get_all_task_statuses()` (F4: `check_workflow_prerequisites` used to sum the whole map, so a run that
had only executed apply-suggestions batches read as completed implement tasks, and one failed apply
batch flipped `implement` to `in_progress` before any task existed); and
**finalization is part of the contract** — `driver.verify_command` (F4: the repo's own check, run
once with cwd at the pinned root before anything is marked completed, for the two code kinds only;
unset is *logged*, not silent, and a non-zero exit reverts nothing but costs the run its completion
at exit 3, recorded as `verification: {command, source, exit_code, duration_seconds, output_tail}` on `SchedulerResult`, in `write_batch_report.json`,
in the `.status.json` write mirror and as a `Verification` line in both summaries —
the command and its config layer are logged **before** it starts as well as after, which is what
`docs/configuration.md`'s safety section promises of the one config key that executes; it is spawned
with `Popen` in its own process group and a timeout kills that whole group through
`process_control.kill_tree` (what it reports when the kill cannot confirm that: "When the verify
command times out", below), because `subprocess.run`'s timeout SIGKILLs only
`/bin/sh` and left the real `pnpm`/`node` running while
the phase reported `exited 124` (F4/F3b, 2026-09-17), and its capture goes to a temp file
read back to the last `VERIFY_OUTPUT_CAP_BYTES` rather than buffering a whole build in memory, under
the environment `providers.child_env.build_child_env` composes for a spawn rather than a bare
`os.environ` — before it, seven code fixes were applied to one file and the phase
completed without any check, the runners' volunteered `node --check` being their initiative
and not the phase's guarantee) + `metrics.finish` + `mark_phase_completed` +
`finalize_tracking` + `state.reload()` + the implementation summary (with its
`## Manual Tasks (Deferred)` / `## Dependency Override Warnings` / `## Cancelled` sections) +
`insert_implementation_summary_reference`.

**When the verify command times out.** `VerifyCommand.kill_tree` hands the command
to `process_control.kill_tree` as an owned child (`child=proc`, no start time; runtime.md's
[process primitives](runtime.md#process-primitives), "An owned child's kill"), and keeps the rule
the executor's timeout kill keeps for its runner (`process_control.unconfirmed_kill`): only
`killed` and `gone` confirm the command stopped. A `survived` that is only the command's own zombie
becomes `killed` once `process_control.own_child_stopped` confirms its exit and an empty group.
Every other outcome (`survived`, `unresolved`, `skipped`, `None` for a kill that raised, after which
the command still gets a kill through its job or its `Popen`, or any other word) is returned as it
is and logged as a `[write-subagents] warning:` that names the pid and group and says it may still
be running. In a detached worker that records its launches (the command starts through
`process_control.popen_tree`), `detach.note_left_running` also writes `run.cleanup` `incomplete`
with that pid, so `status`, `status --sweep` and an abort see it ("When not everything is confirmed
stopped" in the same runtime.md section); the warning says so when it did. The exit code is
`VERIFY_EXIT_TIMEOUT` (124) for every verdict, and the output ends with a note from
`_verify_timeout_note` that carries the verdict into `verification.output_tail`: `killed after Ns:
SIGTERM then SIGKILL` for `killed` alone, "had already stopped" for `gone`, and for the rest the pid
and "may still be running", never a kill. The signals sent are `kill_tree`'s; this only reports
them. The verdict speaks for the command's process group alone: a child that left it (`setsid`, a
daemon's double fork) is not in the group, and the group kill never reaches it (fable review F11,
2026-11-10: a `setsid sleep` survived a `killed` note that said the whole group was killed). So
before the kill `VerifyCommand.run` lists the command's descendants outside its group
(`left_the_group`, through `process_control.descendants`, which follows parent links and so must run
while the command is alive), and after it keeps those still running (`left_outside`, through
`process_control.probe`: the same pid and start time, or one it cannot tell apart). Each is named in the note, whatever the verdict
("N process(es) the command started outside its process group are out of the group kill's reach and
still run: pid P (process group G)"), and in a `[write-subagents] warning:` that says nothing records
them for `status --abort`. They are not signalled: a process that left the group on purpose is not
the group kill's to end, and the user decides. What this cannot see: a descendant whose parent
exited before the timeout belongs to init by then, and Windows lists none (the command's Job
Object holds its whole tree). `tests/test_write_verify_kill_verdict.py` pins each verdict and the
child outside the group.

A run that dispatched every batch and produced none of those is a **failed** run.
**`state.json` has exactly one writer per run, and it is the scheduler's
`StateManager`** (F3/F4, 2026-09-16). Since STATE-7 (2026-11-08) `StateManager.save()` re-reads
the file under `metrics.state_file_lock` and applies only what the manager changed since it last
read or wrote it, so a record another writer (a file-level helper, a second phase of the same
plan) made meanwhile survives. The merge builds a candidate document and leaves the manager's
`state` alone; `state` adopts the candidate (top-level maps and lists updated in place, so a
reference a caller holds stays live) only once the write succeeded. A failed write leaves
`state`, the baseline and the journal as they were, and a retry merges afresh. A file still
holding exactly the text the manager last read or wrote has nothing to merge, and is not parsed.
The state lock is innermost: `save()` takes nothing while holding it. One deadline,
`STATE_LOCK_TIMEOUT_S` (120 s) from entry, bounds the wait for another thread of the process
(the thread lock is process-wide, so a thread saving another plan counts) and then for another
process; past it `StateLockTimeout` is raised with nothing written and the changes kept in
memory. A caller that saves a record it must not lose (the dirty-tree baseline) lets that error
propagate rather than saving a fallback. One writer per run is still the rule; the merge is the
backstop, not the design.

**How a save knows its own changes.** Two sources, for every unit below:

- *The journal.* Each `StateManager` mutator records the unit it wrote (the table's "Journaled
  by" column). A domain module that writes its own record with a raw-dict helper journals it
  through the generic `StateManager.journal_entry(key, entry_id)`, which takes an entry-merged
  map only: the scope-policy writers live beside their records in `scope_policy`, `scope_apply`
  and `scope_policy_runs`, so `state_manager` (L1) imports no domain module
  ([import layers](dispatcher.md#import-layers)). A journaled unit is the saver's even when its
  value equals what the saver loaded: a retry that records the same failure with the same
  reason, a `--human-task` answer repeated after another writer consumed it, a scope record
  repeated within the second its timestamp keeps, a clear of `metrics_left_out` this manager
  never saw filled. Each is a
  write, and what another writer recorded meanwhile does not win over it. A mutator that
  writes nothing (`close_scope_run` on a closed record, `attach_scope_baseline` on a round that
  has one, `finish_metrics_phase` with nothing to close) journals nothing. A save, `reload()`
  and `record_commit_range()` (which reloads) empty the journal.
- *The value comparison*, the fallback for code that edits `StateManager.state` directly or
  through a raw-dict helper: a unit whose value differs from the file as the manager last read
  or wrote it is the manager's change, and such a write that repeats the loaded value is
  invisible to it. Every writer family whose repeated write means something has a journaled
  mutator; the direct writers left are safe without one: the scheduler's per-task check maps
  and `known_checks`' batch reports go with the journaled `update_task_status` of the same
  task; a start-over's or `--task` rerun's clears of a task's check maps
  (`state_manager.clear_task_verdict`, over `TASK_VERDICT_KEYS`) go with a fresh
  `implement_task_reset_at` stamp; processed-item records (`record_batch_items_in_state`) and
  `metrics` entries carry a full-precision timestamp; `move_check_repeats_in_state`, a
  `--force` drop of a phase completion and `stage_scope_files_record`'s pop of
  `review_scope_files` change what the manager just read; the commit guard an apply writes into
  the pinned range is new, or the saved one reused as it is; `record_metric`'s
  `named_out` note is derived from the progress entry it sits in; and the scheduler's
  `set("tracked_files", …)` saves only a recomputed list that changed, the entries it carries
  over unchanged being no write of their own. The file-level writers (`util batch-done`,
  `util write-prompt`, `finalize_tracking`, `commit_apply.save_guard`, the `metrics` CLI) are
  not managers: they re-read the file under the lock and write it back, with no stale view.

**Merge units.** The merge never mixes the two writers' fields inside one record. The saver's
changes are its own, whole, whatever the other writer did to them; every other unit is the
file's:

| Unit | Keys | Journaled by | Merged |
|------|------|--------------|--------|
| A task's record | its entry in `task_status`, `task_status_reasons`, the check maps (`task_check_findings`, `task_batch_check`, `task_own_text`, `task_own_check_note`, `task_batch_check_accepted`, `task_batch_check_repeats`, `task_check_trees`), `implement_task_reset_at`, `human_task_decisions`, `dependency_overrides` and `apply_fix_batch_checks`; its membership of `task_own_check_ran` | `update_task_status`, `record_dependency_override`, `record_human_task_answers` (each task it answers) | by task id, the record whole |
| A phase's record | its entries in `phases_completed`, `phases_started`, `phases_skipped` | `mark_phase_completed`, `mark_phase_started`, `mark_phase_skipped`, `reopen_phase` | by phase |
| An entry's record | one entry of `processed_<phase>`, `human_decisions_<phase>`, `human_decision_verdicts_<phase>`, `metrics_progress`, `metrics_left_out`, `metrics_set_aside`, `scope_policy` (by review phase), `scope_policy_runs` (by mode) | `mark_item_processed`, `record_human_decision`, `record_judge_verdicts` (each verdict); `start_metrics_phase`, `set_metrics_total`, `set_metrics_left_out`, `set_metrics_set_aside`, `finish_metrics_phase` (what it closed); through `journal_entry`: `scope_policy.record_scope_round`, `scope_policy.attach_scope_baseline`, `scope_policy.record_scope_apply_policy`, `scope_apply.record_scope_deferrals`, `scope_apply.record_scope_completion`, `scope_policy_runs.record_scope_run_start`, `scope_policy_runs.close_scope_run` | by entry id, the entry whole: never a fragment (`{"details": {"leg": …}}` with no status, which `processed_record_counts` would read as done) |
| The decomposition | `task_titles`, `implement_task_ids`, `implement_human_task_ids`, `implement_task_depends_on` | `record_task_titles`, `set` of one of its keys | together |
| The plan-change record | `plan_hash`, `plan_changed` | the load's plan-change check, `clear_plan_changed_flag`, `refresh_plan_hash`, `set` of either key | together, so a hash travels with its own flag. An edit only the saver's load detected gives way to a file that records the hash it detected: whoever wrote that saw the same plan, and the flag beside it (raised or consumed) stands |
| `metrics` | one list per phase | (value comparison) | entry by entry: `record_metric_in_state` only appends or replaces an entry in place, so an entry the saver replaced replaces the file's when the file still holds the original, and every other entry it added goes in by `record_metric_in_state`'s identity rule (`metrics.merge_recorded_metric`): a second record of one event `(phase, run_id, label, batch_index)` collapses into the file's, with its `[METRICS_DUPLICATE]` or `[METRICS_CONFLICT]` line, instead of counting one batch twice, even where both writers' lists came out equal (two records of one event within one tick of Windows' ~16 ms clock carry one timestamp). A list of another shape is the saver's |
| `tracked_files` | one list | `track_file` (its path) | entry by entry, by path; a list that is not one entry per path is the saver's |
| `state_resets` | one stamp per reset key | the clears (below) | by key |
| The debt of scoped batch checks | `apply_fix_scoped_check` | `set` (`scoped_checks.record_owed`, a new `token` each write); `discharge_scoped_check(token)` | a settlement drops it only while the file still holds the token it checked, so a debt recorded since stays; two writers that recorded batches against one command keep both batch lists (the saver's other fields, its `review_completed_at` included); otherwise one value (`_merge_owed_record`). The merged document is then held to it: apply-code-fixes' completion is never written beside it, and when the saver stamped that completion (`("completed", phase)` in its journal) the rest is written and `ScopedCheckOwedError` raised (checks.md, "Scoped batch checks") |
| Every other top-level key | `pre_existing_changes`, `head_before_implement`, `commit_range`, `head_ref`, `review_scope_files`, `human_task_strategy`, `plan_preamble`, `progress_<phase>`, `human_decision_unresolved_<phase>`, the composites' records (`full_workflow`, `improve_*`), legacy and custom keys | `set`, `save_human_task_strategy`, `record_processing_progress`, `mark_review_phase_completed`, `record_judge_verdicts` (the unresolved list) | one value: when both writers changed it, the saver's |

**Explicit resets are authoritative.** `clear_processed_items`, `clear_human_decisions`,
`clear_processing_progress` and `clear_key` (the clears `--fresh` makes) stamp the key in
`state_resets`. A key the saver reset is the saver's whole, records another writer added to it
meanwhile included; a key another writer reset since the saver loaded is the file's, the saver's
own writes to it included, so a stale view cannot bring the cleared records back. `reset()` does
the same for the whole document (`state_resets: {"*": …}`): the resetter's save writes its
document whole, and a manager loaded before the reset takes the reset document on its next save,
its own unsaved changes dropped (they predate the reset). A task's reset is its
`implement_task_reset_at` stamp (a start-over, a `--task` rerun): a task the file's writer reset
is the file's unless the saver reset it too. A `--force` that drops a phase completion, and
`reopen_phase` (which journals the phase, so a completion another writer recorded after the
manager loaded is dropped too), are ordinary changes to that phase's record, not barriers: a
completion another writer records after them is kept.

**Upgrading.** The merge holds only between writers that all merge. A `StateManager` from before
STATE-7 still dumps its whole dict without the lock or a re-read, and when it saves last it
erases every record newer writers made since it loaded, `state_resets` stamps included (Codex
reproduced an old writer erasing a new completion and the reset stamps). Old and new writers
must not run against the same plan concurrently: during an upgrade, let the running multi-llm
commands of a plan finish (or stop them) before starting the new version on it. State files
themselves need no migration: an old file loads and saves, and an old writer reads a new file
(it ignores `state_resets`).

Metrics therefore go through `state.record_metric`/`start_metrics_phase`/`finish_metrics_phase`
(and `set_metrics_total`, `set_metrics_left_out`, `set_metrics_set_aside` for the stored total
and the closing line's tails) — the in-memory twins `metrics.py` now exposes beside its
CLI-facing file-level pair (`record_metric_in_state` and friends), with `start_metrics_phase` called once before the first
dispatch so `metrics_progress` and the `[ETA]` line `instructions/implement.md` step 5
describes exist on the executor path at all (the `batch_index`/`total_batches` that
call passes are this run's own progress and dispatchable count — `EtaLines.progress`: the
finished tasks of the set `EtaLines.task_ids` counts, and that set's size — never the plan's
global decomposition index or the bare materialized count including a deferred human task, which is
what made a resumed run's `[ETA]` line read `batch 7/6 … WARNING: batch_index > total_batches` from its first
batch on, N1 2026-09-16; **both halves count tasks**, because `len(batches_dispatched) + 1` was a batch
ordinal against a task denominator and an `implement` dependency level with k tasks is
one batch of k — every one of those k entries recorded the same ordinal, so a parallelizable plan
ended at `batch 9/14`, never reached `N/N` and never printed
`ALL BATCHES COMPLETE`, F3 2026-09-17 — and a resume skip counts too, the same way
`WriteReports.mirror_status` records it among its `tasks` rows).

`metrics.finish_phase_in_state` **returns** `(elapsed_ms, line)` instead of printing the closing
`[ETA] … phase complete` line, mirroring `record_metric_in_state`, so the CLI leg prints it and the
scheduler logs it into the phase log the rest of that run's ETA lines went to (F7).

`finalize_tracking.main`'s return code is no longer dropped: a non-zero census is a warning in the
phase log **and** a message on the result, since `reload()` would otherwise keep a stale
`tracked_files` silently and `review-code` would review it (F4, 2026-09-17); that
script's own state write is temp + `os.replace` now, as its comment always claimed — and
the one remaining second writer, `finalize_tracking`, is followed immediately by
`StateManager.reload()` (re-read the file, discarding anything unsaved — callers save first), so
the dict shows its `tracked_files` at once and a later in-memory change to them builds on the file's.

Before this, an implement run whose log said `Tracked 1 implementation files: index.html` finalized with the two stale
entries earlier phases had left, and three audited runs finished with no `metrics` key
at all after every batch had recorded one. CI missed both because `tests/test_write_executor.py`'s
`FakeState.save()` was `pass`; it writes for real now.

The four D3g outcomes are their own axis (`TaskOutcome.write_outcome`), because the model's claim is
never the verdict — a mandatory per-task pre-batch snapshot under `{phase}/pre_batch/{task_id}/` decides by
byte comparison (never `git`: the target file is frequently untracked, which every
`git diff` variant reports as unchanged): **applied**, **no-op** (`no-op`
claimed and no bytes moved — the claim and the verdict agree, so it is recorded as
`(no-op — …, verified no file changes)` and the loop continues; measured 2026-09-16, two verification-only implement
tasks were labelled clean failures and their prior-changes entries told the next batch the work had
*failed*; and a `no-op` claim whose bytes DID move — T006, 2026-09-16 — still records
`applied`, since that is what `util restore-batch` needs, but now sets
`reason` naming which of two things happened: the pre-batch snapshot was reused from
an earlier dispatch of this same batch, so the diff is that attempt's, or this dispatch's own fresh
snapshot disagrees with the claim, a foreign-write signature that also warns on the log — N2),
**clean failure** (`applied` claimed, no bytes moved anywhere → since fix round 14
never `ok`: the batch is sent once more, its prompt plus `subagent_prompts.build_nothing_changed_resend_prompt`'s
note that the last attempt changed no file — the ladder's rule 9, `RESENDS_BY_KIND`, asked
before `after_result` through the scheduler's read-only `nothing_changed` hook, never
for a check task, a crash, a jail denial or a tree the census could not see — and a second unchanged
`applied` is `STATUS_BATCH_FAILED` with `applied_without_changes`, recorded
`failed`, the loop stopping and `--resume` dispatching it again; OpenCode
racing run 5's T016 was recorded `completed` and listed "Done and kept" while the
function it described never existed, and a stamp from before the fix is re-dispatched, not resumed;
declared files unchanged while others moved is judged by the ids like any moved file, applied or
partial), the **failed batch** (`failed` claimed, or a non-zero exit, and no bytes
moved → `STATUS_BATCH_FAILED`, not `ok`: nothing to restore but the loop stops at
the boundary and `--resume` re-dispatches it, and `ResumeEvidence.already_done` accepts only an
`applied`/`no-op` result file, because a schema-valid
`{"status": "failed"}` used to read as a clean failure at `status: ok` and the phase
completed at exit 0 — and only one whose own `ids` intersect the task's
`expected_ids`, the second half of F1's defence: a resumed `implement`
re-materializes from `format_batches_for_output(skip_completed=--resume)`, so its list is SHORTER and a positional result name
re-pointed every survivor at a predecessor's file — measured 2026-09-16, T006 adopted
`implement_batch_0.json` (`ids: ["T001"]`), had no fingerprint of its own to compare, and five
never-dispatched tasks were reported `applied` at exit 0; the first half is
`subagent_tasks.implement_output_name`, which keys an implement result by the plan task's id the way
`human_decisions.verdict_output_name` keys a verdict by `group_id` (the executor's
`implement` pattern admits both spellings, and a resume skip now appends its own
`skipped` line to `subagent_audit.jsonl` naming the file it trusted and the ids that
file attests to — the branch returned before every audit site, so the artifact whose job is
answering "what did this phase do" said nothing about the five).

The rename itself leaves the OLD positional files sitting beside the new ones with nothing to clean
them up; `ResumeEvidence.warn_stale_result_files` (N6, scoped to `implement` — a positional kind's
filenames have never been renamed) logs one warning naming any that match neither a current task's
`output_name` nor any task id `state.json` has ever recorded a status for, and
never deletes them.

Resume reads the scheduler's **verdict**, never only the runner's claim (F1, 2026-09-16): every
`_classify` branch ends by stamping `verdict: {write_outcome, status, ok}` onto the result file
(`_stamp_verdict`; additive, the schema admits it; written through the result's folder held below
the plan's directory, as `persist_result` wrote it, so a phase folder swapped for a link in between is
refused and the stamp is logged as not recorded), `ResumeEvidence.already_done` re-dispatches a
file whose verdict is not `ok` or whose task `state.json` records
`failed`, and the inputs fingerprint is recorded only for an `ok`
outcome — a runner that printed `applied` with every id and then died mid-edit left a
file resume skipped as done.

A resume skip also moves the task's `task_status` to `completed` (reason
`resumed from <file>`, no metric, state-tracking F5), implement's resumed materialization keeps
`failed`/`in_progress` tasks beside `pending` ones (F2: a
cleanly failed task was dropped from the resumed run and the phase completed without it), and
`driver.verify_command` re-runs on a resume that dispatched nothing whenever `state.json`
records an applied batch for the phase (`VerifyStep.phase_has_applied_batches`, F3: the `--resume` the
exit-3 message prescribes after a failed check used to stamp the phase completed without running
it).

That resumed materialization also keeps a **deferred human task** (status `skipped`,
not `pending`), or the run loses `skipped_tasks` and the summary's
`## Manual Tasks (Deferred)` section entirely), **partial application** (bytes moved but the batch
reported failure or only some `expected_ids` came back → stops the loop at the batch
boundary, snapshots kept, phase not completed, exit **3 even under `--yes`**),
**schema rejection** (rungs 5/6 — prose or the wrong object, never counted as applied; one whose
batch moved bytes, and any other failed dispatch that never reached `_classify` with
moved bytes — the report re-ask failing again or timing out — is a partial application,
`_partial_when_bytes_moved`, fix round 9).

Finalization hands every file an `ok` outcome touched to `finalize_tracking.py --touched`
(repeatable): that script subtracts `pre_existing_changes` from the current git diff, which drops a
file the run edited *and* that was already dirty when the phase started — measured 2026-09-16, nine
batches edited only an `AM index.html`, `tracked_files` named one stray session
export, and `review-code` would have reviewed that instead.

`git_utils.get_modified_files()` runs plain `git status --porcelain` (unquoting the paths git quotes, so a
filename with a space is stored as itself and not as `"sp ace.txt"` — F6, 2026-09-16), so an
untracked *directory* stays one compact `?? some_dir/` entry, and **the subtraction is
prefix-aware** (`git_utils.subtract_baseline` / `baseline_covers`, used by `finalize_tracking` and
by `review-code`'s changed-file filter): a baseline entry ending in `/`
covers every path beneath it.

Only what SURVIVES the subtraction — a directory the phase itself created — is expanded back to its
files (`git_utils.list_untracked_files`, called from `finalize_tracking`), because a directory path has no
per-file diff and `review-code` silently reviewed none of a new module on the native leg
(F2, 2026-09-16); a baseline-covered directory is never expanded, which is what keeps the 1
511-entry regression below from recurring. Censusing with `-uall` instead was tried
and reverted — it disagreed with the compact baselines already stored in every
`state.json`, so nothing was subtracted and all 1 511 untracked files in a repo landed in
`tracked_files` (295 KB of state, and `review-code` fed 41 audio thumbnails instead
of the plan).

An untracked file has no "modified" state in git, so a file-granular census cannot spot an edit
inside an untracked tree anyway; `--touched` is the authoritative signal.
`finalize_tracking` **replaces** `tracked_files` rather than unioning it, so re-running
`util finalize-tracking --touched …` repairs a bad list (each entry's `action` is
`created`/`deleted`/`modified` read off
`head_before_implement`'s tree, else `HEAD`'s (the empty tree when `HEAD` has no commit yet),
and the baseline —
`_file_actions`, 2026-10-05; it was always `modified`, so a created
`index.html` read as an edit), and it prints at most 20 paths (state.json holds the rest).

The declared set of an implement task comes from `task_decomposer._extract_files`, and its
`**Files to modify**:` / `**Files to create**:` lines (what `plan_updater` renders for every
generated task) win outright over the keyword heuristic, which is for a hand-written task without
them: measured 2026-09-16, the heuristic read `CONFIG.boost`, `Camera.update`,
`HUD.update` and `e.preventDefault` out of a task's narrative as files to *create*, so
the executor snapshotted, swept, prompted for and reported on four files that do not exist.
`update_plan_tasks` therefore renders **both** lines for every task, `none` when
the list is empty — an omitted line is read as "hand-written task, guess" and is the one way a
*generated* task reaches the heuristic.

`**Complexity**` is read the same way (`_explicit_complexity` before `_estimate_complexity`,
which now judges the stripped narrative since the word "Complexity" itself contains the heuristic's
first high indicator): it was the only field of the JSON → markdown → JSON round-trip that did not
survive, and all 14 tasks of an audited `tasks.md` came back `high`,
contradicting the colours of the mermaid graph in the same file. The sweep's "no rollback point"
warning names the files it could not retain and why (up to five, `_skip_reason`): a bare
count left the reader guessing whether the gap mattered — measured 2026-09-16, two runs printed
`3 file(s)` and it was the three under `.multi-llm/`, denied by design.

A file `driver.write_paths` denies is left out of that warning and named once on the closing line
below instead, since a write to it already fails the batch on the policy check (racing run 4: the
same `.multi-llm/providers.yaml` warning opened every write phase). Once per run, after the sweep is done
and before the store is torn down, one more line reports overall utilisation against the budget
(`rollback store peaked at N MB of the 64 MB budget (files, shards); discarded now — the restore points are the pre-batch snapshots in <safety dir>/pre_batch/`, the directory named in full because a jailed repo-wide batch keeps them
under the state home, racing run 4), so degradation toward the cap is visible before files start
being skipped rather than only once they are, and the wording no longer claims the bytes are still
there one statement after they are deleted (F12, 2026-09-16).

That total is honest across an inherited store too (F12, 2026-09-16): `ContainmentSweep.store_blob` used to
return early for a blob already on disk — this run's own earlier copy, or one a killed run's store
left behind — without adding its size to the running total, so a run that reused a killed run's
store reported `0.1 MB of 64 MB` for a directory that measured 47 MB and the cap went
unenforced for the rest of that run; each digest is now counted once, on whichever call finds it
first.

Adapters: `claude-code` `--permission-mode acceptEdits`, `codex`
`--sandbox workspace-write`, `opencode` `--agent build`, each with a non-argv
(`stdin`) transport and never a `--yolo`-class bypass;
`tests/test_provider_contract.py` cross-checks `agent-write` against `supports_file_edits` in both
directions. `utils/write_phase_bridge.py` is the one conversion from each phase's existing batch payload
into materialized write tasks (stable `prior_changes_id`, declared file set, monotonic result
names).

**`prior_changes_id` has to be unique per batch as well as stable**, and `utils/prior_changes.entry_id`
is the one owner of both halves: every reader sees one entry per `(id, phase)`, the newest
(`latest_entries`; `append` skips an identical summary and appends a changed
one, which supersedes the earlier line — fix round 14: a check re-run to a pass kept its findings
line, and the task after it refused), so a *colliding* id silently DROPS an entry while an
*unstable* one silently DOUBLES it.

The three batched phases keyed it on the bare `file_key`/`section_key`, which
is a partition and not a batch — the batchers emit many batches per key (`MAX_FIXES_PER_BATCH`, the
char caps, one batch per security/HIGH fix, a section that overflows) — so only the first batch on
each key was ever recorded and every later one read a context missing its predecessors, at exit 0.
The id is now that key plus a short digest of the batch's own member ids (the same list the task
carries as `expected_ids`), computed **once in Python** and serialized into each batcher's
`to_dict()`, so the native invoker reads `batch.prior_changes_id` off the batch instead of
picking a key and both paths append under byte-identical ids.

`implement` is unaffected: it keys on `task_id`, which is already one per
batch. **How an apply phase ENDS is the base's job, not the scheduler's** (`utils/apply_orchestrator_base._write_outputs`).

Before the first batch it snapshots the single file it is about to overwrite as
`{phase}/backup.md` — `write_target_file()`, gated on `has_single_write_target`, so
apply-code-fixes writes none (no one target) and apply-task-suggestions answers with the
`tasks-backup.md` it already publishes — and an existing backup is KEPT only when the phase has
RECORDED PROGRESS (a processed item, `write_batch_report.json`, one of this write kind's own batch
results, or an explicit `--resume`), because that is what makes the target half-applied;
keying on the backup file's existence instead treated a *new review cycle* — same phase dir, no
progress in it — as a resume, so cycle 2 kept cycle 1's snapshot, printed "Backup kept", and saved
the bytes it was about to overwrite nowhere.

The same mistake survived one level down until 2026-10-09: the phase dir and `state.json`
outlive a review re-run, so cycle 1's records counted as cycle 2's progress. `_phase_has_recorded_progress`
now dates each signal against the review's latest completion (`ResumeEvidence.review_completed_at`), strictly, as
`ResumeEvidence.earlier_report_rows` does — a processed record by its `timestamp`, the report by its
`written_at` (else its mtime), a batch result by its mtime — and an older one is an
earlier cycle's; a missing date on either side keeps the signal, and `--resume` still
counts on its own (mid-cycle it is the native leg's only signal).

That rule is one function, `state_manager.predates_review`, with one stamp reader
(`_parse_completion_time`) and one cutoff (`write_batch_scheduler.review_completed_at`), and
every cycle check calls it: `ResumeEvidence.earlier_report_rows`, `TaskSnapshot.taken_before`,
`_phase_has_recorded_progress`, `_fresh_target_refusal`, the improve summary's applied files and
`check_workflow_prerequisites`. Two readers pass a parameter: the audit log and snapshot manifests
are stamped to the second (`whole_seconds`), and a manifest with no date is set aside rather than
trusted (`undated_predates`). `tests/test_review_cycle_rule.py` holds the table.

Any re-stamp over a backup whose bytes differ keeps the earlier one aside first
(`keep_backup_aside`, `backup.<sha8>.md`), so the plan from before cycle 1 survives cycle 2
(`tests/test_apply_backup_across_rounds.py`). `--fresh` re-stamps for the same reason, and it is the one
apply invocation whose scheduler does not resume (`run_write_executor`: every batch dispatched
again, no result file trusted as done, no earlier row carried, no snapshot reused — implement's run
without `--resume`; `--resume` beside it still resumes, and a plain re-run
still resumes so a landed batch is never applied twice).

It presumes the target is back at its pre-run bytes and checks: a target whose sha256 is a
`sha256_after` some completion of this review cycle recorded with moved bytes still carries
that run's edits, so `_fresh_target_refusal` is exit 3 at `_setup` step 10 — before
anything is cleared — naming `backup.md` and `util restore-batch` (measured 2026-10-02:
a completed run then `--fresh` landed every batch twice at exit 0 and re-stamped
`backup.md` and every `pre_batch/` slot with already-applied bytes, so nothing
held the pre-run file); and what it re-stamps never destroys a rollback point: a differing earlier
`backup.md`/`tasks-backup.md` moves to `<stem>.<sha8>.md`
(`keep_backup_aside`) and an occupied `pre_batch/<id>` slot is set aside before
`take` whenever the scheduler is not resuming.

**`--fresh` voids the earlier runs' evidence in the save that clears their records**
(`utils/fresh_reset.py`, `tests/test_fresh_voids_resume_evidence.py`). The scheduler not
resuming covers only the batches the `--fresh` run itself dispatches; every later run resumes from
the result files on disk. Before 2026-11-18 a `--fresh` that dispatched nothing (`--dry-run`,
`--dry-run-subagents`, a failure before the first batch) left every reverted batch done for the
next run, and one that stopped at batch k left the batches after k done. At `_setup` step 10, after
the refusal, `record_fresh_reset` stamps `fresh_reset_at_<kind>` in `state.json` and puts the
phase's task records (`apply-batch-N`, `apply-task-batch-N`, `apply-fix-batch-N`) back to
`pending` (reason and verdict dropped, `TASK_RESET_AT_KEY` stamped, as `implement`'s start-over
does), in the same `save()` as the clears, so the reset happens whole or not at all. Nothing on
disk moves:

- `ResumeEvidence.task_fingerprint` hashes the stamp in, so every result bound before the reset
  reads as made from other inputs (D2g) and is dispatched again. With no stamp the fingerprint is
  the one it always was. The result's own verdict `inputs_fingerprint` wins over
  `.write_task_inputs.json` (a separate write that only warns, and would keep a pre-reset entry);
  after a reset a result with neither is not done.
- `ResumeEvidence.cycle_cutoff` (and `_cycle_cutoff` in the apply base) is the later of the review's
  completion and the reset: report rows, pre-batch snapshot reuse and reinstatement, and the
  backup's recorded progress date against it. `_fresh_target_refusal` keeps the review completion:
  it must still see what a run before a reset applied.
- `--fresh` is refused (exit 3) while another process holds the phase dir's lock
  (`_refuse_fresh_under_a_live_run`): that run's batches are bound without the stamp, and the next
  run would apply them again. Not refused: a process holding the lock itself (a composite's
  step), and a detached worker holding the lock its launcher handed it but not adopted yet
  (`detach.handed_lock_is`, matched by file identity). It probes rather than holds the lock: a
  hold in `_setup` (reviewed 2026-11-18, kept as
  `bench/candidates/fresh-reset-lock-hold.CANDIDATE.patch`) broke `--fresh --detach` reattach and
  takeover, leaked the lock when its label write failed and wrote through a symlinked `.lock`.
  Because the live-run check refuses, `--fresh --detach --if-not-running` or `--force` over a live
  detached run also exits 3 now (base cleared the live run's records first); abort the run, then
  start over.
- Foreground and detached apply operations now hold the same phase lock from entry
  through reset, scheduling and completion. The launch gate handles detach reattachment
  before writes; the state-file lock remains innermost and is never held over a model call.
  Native `write-prompt`/`batch-done` commands take short phase holds and maintain an outstanding
  batch ledger between commands. While any native batch is outstanding, another apply or
  implement invocation, `--fresh` and `--mark-completed` refuse. Rebinding the same native
  batch retains its ownership. There is no clock-based expiry: after stopping an abandoned
  writer, record its outcome with `util batch-done --status failed --reason abandoned`.
  Short native utility commands serialize with each other; they never wait behind a model run.
  Review replacement still uses its existing round checks; this phase ownership rule is not
  a cross-phase transaction between review and apply.
- Snapshot manifests are stamped to the second, so an earlier run's snapshot taken in the reset's
  own second is still reused (a script, not a person, gets there).
- `--resume` wins over `--fresh` for the whole block, the backup re-stamp and the scheduler
  (`_fresh_start`): clearing the records under a resume re-emitted a native run's recorded batches.
  A `--fresh --dry-run` resets as it always cleared.

**`--max-batch-size` other than the phase default is refused** (`refuse_unsupported_batch_size`,
`tests/test_batch_layout_on_resume.py`). Both batchers honour their `max_per_batch` and `max_chars`
(`SuggestionBatch.max_items`/`max_chars`, `CodeFixBatch` the same, not serialized); until
2026-11-18 they read the module constants and the arguments did nothing. The flag stays held at the
default (4; 3 for apply-code-fixes) as a usage error at parse time (exit 3 through
`multi_llm.py`; the apply-commit-fixes front door refuses it before it records the range), because resume evidence is keyed by the
batch: a stopped run resumed under another cap forms other batches from the same items and applies
the landed ones again. `--no-batch` changes the layout the same way. Both dispatch legs stamp
`write_tasks.json.batch_layout.batching_enabled`; continuation under a different layout
refuses at setup, before state changes or dispatch. This includes implicit executor resumes.
Use the original flags to resume, or restore the target and use `--fresh` to start over.
Legacy task files without the stamp remain readable with a warning to retain their original
flags. Batch fingerprints keep their existing input binding.

After the loop, on the executor leg only, it calls `record_artifacts` + `detach.record_output_files`
with the file it edited, `orchestrator_output.json`, `write_batch_report.json` and `prior_changes.jsonl`
(a fully successful detached run reported `artifacts: []` and no `output_files`,
measured 2026-09-16), and replaces `print_text_summary` — a *plan of work*, printed in the future
tense 0.1 s after the work finished, 12.5 KB of it — with an outcome summary: batches ok/total,
items applied (the `expected_ids` of the `ok` outcomes), per-batch
status/verdict/duration/runner from `SchedulerResult.outcomes`, and every skipped item with its status,
`group_id` and reason (the skip's own when it was skipped, not the needs-human
validation text it superseded).

That block goes to **stderr** when `--output-format json` was requested: the machine payload is then
the whole of stdout, which is what the flag promises. F7 (2026-09-16) extended the hand-back for a
phase with no single write target: every `ok` outcome's own `files_touched`
also joins it as `touched_file_{n}` (resolved against `write_safety.resolve_repo_root`, the same way
`implement` resolves its own) plus the judge's kind-named report and the
decisions-overlay report path when either exists, and the RESULT block / `summary.md`
print that touched set as `Files changed:` instead of falling back to `self.plan_path` —
a phase like apply-code-fixes that never opens the plan had been reporting the plan as what it
changed.

That last part is also the only place the decision summary reaches this leg: `util decisions`
is step 3 of the apply instructions and `--exec-subagents` finishes the phase in one invocation,
so the step never runs. `skipped_items` carries `group_id` now for the same
reason `to_apply` always did — a skip that can only be matched back to the report by
title is not traceable.

**And the skip list is rebuilt after judging, not before it** (`_rebuild_formatted_skipped`, called from
`_apply_user_feedback` and again from `run()` past `_handle_human_decisions`): built
once, the list and the `skipped_count` published beside it disagreed by exactly the judged
items — measured 2026-09-16, `skipped_count: 3` over two `skipped_items`,
`Skipped: 2` in the RESULT block, and `util decisions` listing 19 of 20 groups, so
the only decision the run actually *made* was missing from every surface meant to report decisions.
A judge-sourced skip carries `status: "judge_skipped"` plus its `decision_source` and the judge's
own reason, and `display_decisions.py` buckets it apart from `invalid`.

The judge's persisted names (`judge_decide`, `judge_auto_decide[_salvage]`, `judge_skipped`,
`judge_decide_item_ids`, `judgeDecided`) live in `utils/judge_vocab.py`, which is also the
one map from the `claude_*` spellings written before 2026-10-02: writers use only the
new names, and every load boundary (`StateManager`, the selections loaders,
`util decisions`, the `report_data.json` sidecar) reads both.

`StateManager` also writes an upgrade that changed something straight back to
`state.json` (the upgraded document alone, skipped if another process saved since its
read), because the host reads that file raw and a native-leg `--resume` saves nothing
before `--mark-completed`; the reporting reads (`status`, `util next-command`,
`--status`, the tasks staleness probe) load it `read_only=True`, which never
writes and makes `save()` raise.

**Steps 7 and 8 of the apply instructions run on this leg too** (`write_apply_summary_report`,
`regenerate_decisions_overlay`, both on `utils/apply_report.py`'s `ApplyPhaseReport`, plus a `Decided by the judge agent` block in the RESULT output): the
`{phase}/summary.md` the instructions advertise and the decision badges on the review HTML lived
only on the native leg, which `--exec-subagents` never reaches, so the first run that judged
anything had no durable human-readable home for the decision. The overlay is called as a function,
not shelled out as `util report regenerate-decisions`, and is a quiet no-op when the review predates
`report_data.json`. The native leg keeps `print_text_summary`: there it really is a plan of work
the host is about to execute, its counts and the two files that hold the rest
([The host summary](#the-host-summary)).

F10 (2026-09-16) gave `write_apply_summary_report` the per-fix detail its own template promises — each
batch's own fix/suggestion titles and `file`/`line_range` from
`self.batches`, its runner's free-text `notes` read back from
`output_path`, and `Base ref`/batching-efficiency lines when the orchestrator
computed them — and F11 patches `write_batch_report.json`'s `summary_file` (serialized
`null` by the scheduler, which runs before this leg's own summary exists) once the
summary path is known.

Both use `item_noun_plural` (F8: defaults to the arithmetic plural in `__init_subclass__`,
overridden to `"fixes"` on `ApplyCodeFixesOrchestrator` since `"fix"+"s"` read
"Fixs" on every one of these surfaces) rather than pluralizing `item_noun` inline.

**`TaskOutcome` carries its own verification evidence on write outcomes**
(`expected_ids`, `returned_ids`, `sha256_before`/`sha256_after` per
file, F9, 2026-09-16), populated once in `_classify` right after the post-run
`observed` hashes are computed so every branch below it shares the same row —
`write_batch_report.json` (`SchedulerResult.to_dict`) and this run's own `subagent_batch_report.json`
(`BatchReport`, built from the identical `TaskOutcome` list) therefore both answer
"did every item come back?" and "is the hash chain contiguous?" without a reader re-deriving it from
`subagent_audit.jsonl` or the per-batch result file.

**A stop accounts for every task and names a way forward that works** (racing re-run 3, 2026-10-05):
`StopAccount.record_stop` gives every materialized task the stop left undispatched a
`not run — …` reason on its `pending` status and lists it in
`SchedulerResult.not_run` (→ `write_batch_report.json`'s `not_run_tasks`/`stop`,
the mirror's `not_run_task_ids`, `summary.md`'s accounting line and
`## Cancelled` list, `status`'s `not run T012, T013`), and
`StopAccount.stop_message` names the failed task, what a check reported (`TaskOutcome.runner_notes`, the
runner's `notes`), whether anything is half-applied (only when a failed batch moved
bytes, `stop.bytes_moved` — fix round 14; `status`'s resume line reads the mirror
rows' `files_touched` the same way), the remedy in the host's own command spelling
(`user_commands`, built by `implement_orchestrator._stop_user_commands` through `next_phase_words.phase_command`) and the
accept path; the one-line `stop["headline"]` is recorded as the result line's
`error` (`cli_common.record_error`; the key is gated on the line's
`state` word, `error`/`needs-human`, not the exit code, so a
`status --exit-zero` poll keeps it — fix round 8), which the detached close-out writes as
`run.error` and a pinned terminal `status` poll re-records, since both
package servers relay `payload.error` as "the last line it left".

`--human-task <id>=done|skip|retry` answers a code task the state records `failed`, on
`--resume` only (`done` → `HumanTaskPlan.accepted`, not dispatched,
dependents run; `skip` → the skip walk, under every strategy —
`skip-continue` satisfies only a manual task's edges; `retry` → one-shot,
never persisted); the native emit applies the same answers (fix round 8: it used to resolve the plan
only for a plan holding a manual task, and handed an accepted task out again as
`failed`) — an accepted task leaves the batches and is named in the handoff's
`accepted_tasks`, a skipped code task is materialized on `--resume` like a human
task so the resumed account keeps it (one the resolved plan no longer skips — `--resume --force-strategy skip-continue`
after `skip-dependents` — is handed out and recorded `pending` on both legs,
`mark_no_longer_skipped`, fix round 9), and `_applicable_task_decisions` keeps a `skip`
while the state says `skipped`; a human task answered `done` is the
`completed manual` bucket (an accepted failure and a manual task answered `done`
that a later `--resume` no longer materializes are read back from their recorded
reasons, `answered_done_on_record`, on both legs — the native handoff's `accepted_tasks` and
`completed_manual_tasks` — fix round 9), and a skip the user chose (`USER_DECLINED_REASON`,
`ANSWERED_SKIP_PREFIX`, their chain — `HumanTaskPlan.declined()`, twinned in `StateManager._deferred_to_user`) is
`skipped at your request` and `## Skipped at your request`, never a deferral (summary.md's
`## Task Results` gives a task this run's answers settled one row, the answer as its outcome
and the earlier run's outcome inside it, fix round 26); and `CheckHolds.unchanged_since_failure` refuses to
re-dispatch a failed verification-only task while `git_utils.worktree_fingerprint` (tracked +
untracked-not-ignored files by size and mtime, the plugin's own trees excluded; stamped on the
failed verdict as `tree_fingerprint`) still matches, producing a `not_rerun` outcome
with no metric and no new prior-changes line — the executor leg keeps stop-on-failure (continuing
past a failed check with its independent siblings was judged unsafe to add under the single-stop
resume contract; the native leg's instructions continue with independent tasks, a documented
difference).

## The verdict table

`utils/write_verdict.py` decides which D3g outcome a schema-valid write reply lands on.
`decide(WriteFacts) -> Verdict` is pure and reads its rows in order; the first that matches decides.
`WriteBatchScheduler._classify` gathers the facts, asks it, and applies the verdict, and every side
effect stays there: the containment sweep is consumed exactly once, a policy violation's files are
restored, the jail's records are kept, and one audit line closes the dispatch. `reason_for` words each
row; `status`, `summary.md` and the stop messages print the reason, so its wording is part of the contract.

| Order | Row (`VerdictRule`) | When | Outcome |
|---|---|---|---|
| 1 | `POLICY_VIOLATION` | the post-run `WritePolicy.check` refuses a touched path: a declared file that moved, a write the sweep saw outside the declared set (the task's own, one a sibling also saw, one with no retained bytes), or a path the commit review's guard watches | policy violation; each path restored, put back from the guard's copy, or named as having no rollback point |
| 2 | `REPLACED_TARGET` | on the plugin-landlock rung, the target's `(st_dev, st_ino)` differs from the one recorded at this dispatch's snapshot | failed; nothing is rolled back over the file now at the path |
| 3 | `JAIL_PARTIAL`, `JAIL_FAILED` | a failed `file_change` or a command denial on an in-scope path (partial when any file moved), or a `replacement` denial while the target is unchanged | partial application, failed |
| 4 | `CHECK_UNOBSERVED`, `CHECK_MOVED`, `CHECK_COULD_NOT_RUN`, `CHECK_FINDINGS`, `VERIFIED` | an implement task that declares no files: the sweep could not look; any path moved; its check did not run; its check listed findings; it passed | failed, partial application, failed, no-op, no-op |
| 5 | `PARTIAL` | declared bytes moved, and the runner crashed, claimed `failed`, left an expected id unattested, or declined every item | partial application |
| 6 | `APPLIED_NO_OP_CLAIMED` | declared bytes moved under a `no-op` claim | applied; the reason says whether the snapshot was reused from an earlier attempt |
| 7 | `FAILED` | no declared byte moved, and a crash, or a `failed` claim that did not decline every item | clean failure |
| 8 | `NO_OP` | no declared byte moved, and a `no-op` claim, or every item declined with no stray write of its own | no-op |
| 9 | `PARTIAL_OUTSIDE`, `APPLIED_OUTSIDE` | no declared byte moved, but a code batch's own stray writes did: partial when an expected id is unaccounted for or every item was declined | partial application, applied |
| 10 | `NOT_APPLIED` | success claimed and not one byte of the change moved | clean failure, `applied_without_changes` |
| 11 | `APPLIED` | every other case, which is reachable only on a clean exit | applied |

The order is the contract. The guards (rows 1 to 4) come before every claim row because the claim is
never the verdict: codex ends a turn whose every write the jail refused on `turn.completed` with exit 0.
A non-zero exit never lands on APPLIED (D3k): with declared bytes moved it is row 5, without them row 7,
and a verification-only task's crash, or a `failed` reply whose check did not run, falls through to
row 7 as well. `changed` is the declared set, compared before the sweep adopts the dispatch's undeclared
writes into the snapshot; `files_touched` is the rollback set, and no row reads it. A plan or
task-list batch is judged on its declared file alone, so its stray writes never reach row 9, and a
stray write a sibling running at the same time also saw is never a task's own.

`_classify` gathers each guard's facts only while no guard before it has matched
(`write_verdict.guard`, the rows 1 to 3 that `decide` asks first): the target's inode is read and
the replaced-target check's "before" spent only once the policy passed; the jail's denials are read
only once the target was not replaced, and its paths resolved only for what its row words (the
denied paths when a jail row decides, the note's when none does); the reply's `check`, the declined
items' wording and the declared files' names (`DECLARED_NAMES_ROWS`) only past every guard. Reading
a later fact can fail (a jail path that does not resolve), and must never stand between a matched
guard and what its row does: a policy violation's files are restored, and its verdict and reason
set, before its restore is audited and before anything a later row needs is read. A guard row reads
only its own facts and those before it, so no fact skipped after it could change the verdict.

`tests/test_write_verdict_table.py` drives the real `_classify` over the guards crossed with the
claim inputs, each guard alone crossed with every verification-only row and reply shape, and every
list a reason prints at the lengths around its cut (an empty batch, one item, five and six paths,
three and four findings), and compares every verdict, its reason, its side effects and the order it
first crossed each I/O boundary with `tests/golden/write_verdict_table.json`. It also checks that
filling in the facts a matched guard skipped never changes `decide`'s verdict, which a row moved
ahead of a guard would. Regenerate the golden file with `MULTI_LLM_UPDATE_GOLDEN=1` only for an
intended change, and read the diff.

## Retry after edits

**A write batch is never sent twice on top of its own edits** (fix round 8): before any retry or
rate-limit backoff would re-send a write batch's own prompt (a timeout, a runner error, a prose
reply, a 429), `dispatch_task` asks the scheduler's `changed_files` hook whether the
attempt moved bytes (T4.8, which asked only for a denied turn). One that did is a partial
application (loop stops, snapshot kept, exit 3, `util restore-batch` named), except a write kind's
prose reply (implement's too since fix round 14), which gets the rule-7 report re-ask instead; the
ladder's side is rule 8, `RetryLadder.record(..., repeatable=False)`. A writer the idle timeout
stopped (`driver.subagent_idle_timeout_s`, kill confirmed) after it had finished speaking (its turn
ended, or its last word was a message after a tool call, or on a report re-ask any finished
message) is read as an exit, not a timeout, so its
prose after edits takes that re-ask too; one stopped in mid-turn stays a timeout, never re-asked,
and a partial application if it moved bytes ([an idle writer](delegation.md#an-idle-writer)).

Its converse is rule 9 (fix round 14): an `applied` reply that moved nothing is sent
once more, told so (`record_resend`); for a plan or task-list batch "nothing" means its
declared file, a stray write beside an unchanged plan included, and a code batch whose declared
files did not move is applied on its own stray writes only, never on a path a co-scheduled sibling's
window also saw move (`UndeclaredWrites.shared`, fix round 15). A stop's `bytes_moved` and
`status`'s resume cost read what the sweep observed, a moved file with no rollback
point (`TaskOutcome.unrestorable`, named on the stop) included (fix round 15).

A failed batch writes the native leg's `(task failed — …)` / `(batch failed — …, verified no file changes)` prior-changes
line (fix round 15; none for an apply batch that moved bytes, a task refused before dispatch or a
check not run again), which the resumed dispatch's real entry supersedes, since
`append` keeps the newest summary per `(id, phase)` (fix round 14). A
dispatch that persisted no result file gets no verdict stamp (`_stamp_verdict` returns
quietly).

## Declined items and partial applications

Tests: `tests/test_write_outcomes.py` (the rules), `tests/test_write_batch_declined.py`,
`tests/test_write_retry_redispatch.py`, `tests/test_write_resume_verdicts.py`,
`tests/test_refused_answers.py`, `tests/test_resume_why.py`, `tests/test_stop_resume_wording.py`.

**An apply batch may decline an item, and a partial application its resume would only repeat has a
way out** (fix round 18, Codex racing run 7's 08/08b: a batch left a fix out on purpose, said so
only in `notes`, and stopped on every resume). The three apply kinds' result contract
carries `declined: [{id, reason}]` beside `ids` (`with_result_contract`, the report
re-ask's shape, `write_batch_result.schema.json`; `implement` has none — a task its runner will not
do is `failed`, and a reply declining its task is read so).

`batch_reply.declined_items` reads it leniently (a reason is recorded as the batch wrote it, closing stop
included, fix round 26; a line that ends the sentence after it adds a full stop only where the
reason ends in no `.`, `?`, `!` or
`…` of its own, `text_clip.with_closing_mark`, fix round 27): an expected id declined
with a reason is neither applied nor missing, a batch whose every item is applied or declined is
complete (a no-op, never re-sent by rule 9, when it moved nothing, whatever its
`status` word — `failed` too, which a resume keeps,
`_declined_from_a_failed_claim`, fix round 19), and an id in both lists, an id the batch does not hold or an
entry without a reason is a missing id, i.e. a partial application with the problem named.

`TaskOutcome.declined` rides the row, the verdict stamp, a resume skip, the batch log line, the
mirror's `declined_items` (`status` names them; `items_applied` excludes
them), summary.md's own `## Declined by their batch (not applied)` / `## Skipped at your request (not applied)` sections (fix round 22:
never under an applied heading, on both legs — the executor's summary, the runbooks' template, the
`[BATCH_DECLINED]`/`[BATCH_SKIPPED]` lines) and counts, and `ApplyPhaseReport.run_notes` (the
notice).

On the executor leg a readable report that, after edits that moved bytes, leaves items out of both
lists first gets the one report re-ask (`incomplete_report` hook, `RetryLadder.record_report_reask`,
`REPAIR_INCOMPLETE_REPORT`; the attempt that drew it is recorded `incomplete_report`, with no failure
capture, fix round 19; a re-ask that cannot restate leaves the first report to decide, one that
moves a file is a partial application); a partial application whose readable report still attests at
least one item in `ids` (fix round 19) and leaves others out
(`unapplied_ids`) offers `--resume --human-task <batch>=skip` (way-forward lines, headline,
`stop.answers` → the tool routes' options), which the scheduler checks against the stopped
verdict, the items, the inputs and the bytes on disk (`ResumeEvidence.check_partial_skips`, else exit 3 with
nothing dispatched, recorded as an `answer-refused` stop whose headline is the result line's
`error` and whose mirror drops the refused answer, fix round 19) and then keeps the
batch as it stands (`ResumeEvidence.kept_outcome`, then `_keep_at_request`: re-stamped verdict,
audit completion line, prior-changes append, the left-out items as `skipped_items`, never counted
as applied); an apply phase
takes only `=skip`, only with `--resume` and `--exec-subagents`.

On the native leg `util batch-done --declined <id>=<reason>` / `--skipped <id>` (refused when no item of the batch
is left applied, fix round 19) record those items `declined` / `skipped` in
`processed_<phase>`, print `[BATCH_DECLINED]` / `[BATCH_SKIPPED]`, and the apply
runbooks give the user both ways forward; `status`'s native apply view names them in
the executor's words (`run_status.not_applied_item_clauses`, fix round 22; `1 declined by its batch (not applied): …`, after the
`items applied` count, fix round 26).

Since fix round 22 the scheduler writes the same `processed_<phase>` record per batch
(`state_manager.record_batch_items_in_state`, both legs:
`applied`/`no-op`/`declined`/`skipped`/`failed`,
with `task_id`, `prior_changes_id`, `grouped_sha256`, `leg`;
the native leg records a verified no-op batch as `applied`, `util batch-done`
having no flag for it, and no reader tells the two apart, fix round 23), and step 23 reads it
through `processed_record_counts`: on the executor leg its own records drop nothing (its resume keeps a
batch from the result file under its own id, so the ids a stop's `=skip` names do not
move), and an earlier review's declined or skipped record drops nothing on either leg (offered
again; an applied record still counts).

## One record writer for both legs

**A finished batch's per-task record in `state.json` has one writer,
`write_record.record_batch_facts`, which both legs call.** The executor's scheduler
(`WriteBatchScheduler._record_batch_effects`, and its resume skip) reads a `TaskOutcome` into
`write_record.BatchFacts` (`_batch_facts`); `util batch-done` (`batch_done.record_batch`) reads the
host's flags into the same facts. The writer records, in order: the task's status and reason (through
the caller's status writer, so the executor's `StateManager.update_task_status` still journals it);
for an implement task its check findings and check tree, its own failing check and own text, that
its own check ran, the accepted and repeated findings split out of it, the code tasks a check's new
findings move (`move_check_repeats_in_state`) and its note; an apply-code-fixes batch's check report
(`known_checks.set_batch_check_report_in_state`); an apply batch's items in `processed_<phase>`.

It is a pure mutation of the state dict: each leg keeps its own lock and save (the scheduler's
effects lock over its in-memory `StateManager`, `util batch-done`'s `state_file_lock` over the
file). Two rules hold whatever a leg read: a record other than `completed` clears every earlier
verdict of the task, and an apply-code-fixes check report is written unless the executor refused
the batch before dispatch and read it as done (`dispatched or kept or not ok`). A resumed batch
(`BatchFacts.resumed`) gets its status and items only; its verdict stays as its earlier run recorded
it. What only one leg does stays with that leg: the commit guard, completion stamp, held dependents,
`[ETA]` total and `tracked_files` on the native leg; the verdict stamp, prior-changes line, metric
and the moved repeats' rows and stamps on the executor.

A new per-task fact is a `BatchFacts` field that both builders set, or that one leaves at its
default for a reason `tests/test_write_record.py` (`LEG_DEFAULTS`) names; that test fails
otherwise. `tests/test_write_legs_parity.py` runs one implement scenario through both legs from
the same starting state and compares the whole `state.json`: every key equal, or named in its
`ONE_LEG_KEYS` with the reason only one leg writes it, and the same ledger and tally.

## A batch's records

**One batch's outcome is recorded seven times, and `utils/batch_ledger.py` is where they are read
together.** The result file's `verdict`, the audit log's `completed` line, `state.json`'s
`task_status` and `processed_<phase>`, `write_batch_report.json`, `subagent_batch_report.json`
and the `.status.json` write mirror each have a reason to exist, and each is written at its own
time: the crash windows depend on the order (the result file lands before the batch's effects are
recorded), so all seven stay.

- **The verdict's round trip.** `verdict_record` builds the stamp `_stamp_verdict` writes on the
  result file, and `outcome_from_verdict` reads it back for a resume skip, each field from the
  verdict first, then the audit line, for a result file written before the verdict carried it.
  `read_verdict_checks` is the part a kept-at-request batch reads too. `VERDICT_FIELDS` says, for
  every `TaskOutcome` field, whether the stamp carries it and the skip reads it back, or why not;
  `tests/test_batch_ledger.py` fails a field with no row, and a stamped field that does not
  survive the round trip.
- **What a phase changed.** `touched_files(rows, include_partial=...)` is the one reader of
  `files_touched`, over report rows or `TaskOutcome`s, and its call states the filter:
  `tracked_files` (`VerifyStep.touched_files`) and implement's handed-back files take the
  `ok` rows only, so a stopped batch's half-applied edits are never recorded as the phase's code;
  an apply's handed-back files (`ApplyPhaseReport.touched_files`, the improve workflow's summary)
  include the partial applications, whose edits the stop keeps. `BatchLedger(phase_dir)` reads the
  report's rows and its `written_at` for the latter.
- **The agreement check.** `BatchLedger.disagreements(state)` names every record that differs from
  the report on whether a batch finished or what its checks reported, and every record a batch
  should have and lacks: this run's row in `subagent_batch_report.json` and in the write mirror;
  the mirror row's check findings and own-check findings, which its rebuilt lists come from, and
  the checks its `batch_check_accepted` and `batch_check_repeats` maps name; the audit's
  `completed` line of a row a runner ran; the task's `task_status` entry, an apply batch's
  `processed_<phase>` items and an implement task's four check-finding maps in `state.json`; and an
  older mirror's id lists against its own rows. Its docstring names each record that may be
  absent and why (an earlier run's row has no row in this run's executor report or mirror; a row
  not `ok` has no check facts); nothing missing is skipped otherwise. It is for tests: the records a
  characterisation run leaves when it ends must agree (`tests/test_batch_ledger.py`,
  `tests/test_write_legs_parity.py`, whose second scenario puts accepted and repeated findings on
  both legs).
- **The write mirror is read one way.** It writes no id list its `tasks` rows already carry, nor
  `completed`, `finalized` or `pending_human_task_ids`
  ([status.md](status.md#status-parity-across-execution-paths)). A current reader renders an older
  mirror, whose recorded lists it reads as they are; an older reader shows less of a current mirror,
  since the lists it reads are gone. That is accepted, because one install writes and reads its own
  mirrors, so the writer adds no transitional keys. The container golden bundles
  (`tests/golden/container/*/bundle.json`) still carry the removed keys; they are regenerated in the
  Docker lane, as a reviewed re-capture ([tests/container/README.md](../../skills/multi-llm/tests/container/README.md#the-golden-gate-and-how-to-move-it)),
  never edited by hand.

## Dispatch counts

**Implement's counts are what a run dispatches, on both legs** (fix round 18, run 7 #2/#3/#9).

The executor's `Organized into …` line is the scheduler's own (`WriteBatchScheduler._dispatch_preview`, printed
once the human-task plan is resolved, in the native emit's words, `dispatch_line`): the
loop's own read-only tests with its log muted — resume evidence and `CheckHolds.check_findings_rerun` (a check
after a task this run dispatched counts as run again), `CheckHolds.unchanged_since_failure` and the write policy,
either of which stops the run so later tasks are not reached (the tasks dispatched in the same group
beside it still count: the walk runs over `admit_disjoint_groups` under `write_ceiling()`, fix
round 19) — and a task after a check this run dispatches counts, named as waiting on it; the
orchestrator prints it only for `--dry-run`.

The `[ETA]` line counts tasks, one record per dispatched task: on the native leg
`util batch-done` takes out of `metrics_progress.implement.total_batches` (`withdrawn`, put back when
that task is recorded again unless a check with findings or a failed task upstream still keeps it
out, `_still_kept_out`, fix round 19) each handed-out task its record keeps from running — held
by a check's findings, after a failed task, refused at `util write-prompt` — and
`util metrics record` counts against that stored total whatever the host passes
(`_settle_eta_total`, `metrics.withdraw_from_progress_in_state`); the executor's total (`EtaLines.total`)
leaves out accepted, manual and held tasks and, since fix round 20 (run 8 #1: "5 task(s) to
dispatch" beside `[ETA]` 1/7 … 4/6), starts from the dispatch walk's own set
(`_dispatch_walk` → `EtaLines.scope`: a task refused before dispatch, the tasks after it
and a resume's kept tasks are never in it; a task that finishes without a runner leaves it and one
dispatched against the walk joins it, `EtaLines.mark`; a stop short of the total logs
`[ETA] implement: run stopped after task N/M · <what it left>` (fix round 22, live run 9 #1: implement's lines say `task`,
the N/N line of a run about to stop claims no completion, `EtaLines.ends_short`, and both legs name
each task left, `metrics.left_out_tail` over `EtaLines.left_out` / the native emit's
`metrics_left_out` record and `withdrawn`; a run that dispatched nothing closes on
`run stopped with nothing dispatched · …`, on the native leg through `util metrics finish` with or without a
`start`, and a native task recorded `failed` ends on
`run stopped` too, `metrics_progress.{phase}.failed`, written by `util batch-done` for every
write kind since fix round 23, whose apply batch refused before dispatch leaves the count on both
legs, `EtaLines.unrun`; an apply phase's closing words count `batch(es)`); since
fix round 21 every ending of a write phase logs one closing line, `EtaLines.close` — a stop at
N/N too, a refusal, the tasks a check holds (`· T004, T005 not run: check T003 reported problems`), a failed
`driver.verify_command`, an exception out of the loop, a foreground Ctrl-C, a detached worker's abort
(`metrics.aborted_eta_line`, printed by the signal handler) — beside a finished phase's
`phase complete`, and re-stamps `metrics_progress.{phase}.total_batches`; a check's held tasks leave the total
from its own line on, `EtaLines.held`, and on the native leg `util metrics finish` after
records that kept tasks out says `run stopped after task N/M in … · <what it left>`), and the write mirror's
`total`/`items_total` (`status`'s progress line, the OpenCode
poll) count the same tasks (`EtaLines.task_ids`, fix round 19: a held T007 read "6/6 … ALL
BATCHES COMPLETE" beside "6/7 batches ok"); the line still names a held task, with its check.

The write mirror names a resume's kept tasks (`kept_task_ids`: since fix round 22 every task
the `resume: kept` line names, `ResumeEvidence.resume_kept_rows`, where Codex 01b's
`status` said "1 kept" beside "kept 4"; since fix round 23 the ones kept on a
`=done` answer too, `ResumeEvidence.resume_answered_ids`, a manual one also in
`completed_by_hand_task_ids`), rendered `(<n> kept from an earlier run: <ids>)` on the progress line
(`<kind>: nothing dispatched (…)` when the run dispatched nothing, and implement's `<ok>/<total> tasks ok`; a
run record that ended with exit 3 heads its block `stopped and needs you (exit 3)`, `run_status._stopped_for_the_user`,
glossing `nothing crashed` only while no runner or model of it failed (`runner_failed_task_ids`,
`_a_dispatch_failed`, fix round 23), its `run.state:` line reading
`stopped (exit 3: …)` while the record keeps `failed` (fix round 26), and a stopped
write mirror's `stopped` step is terminal, heading a foreground run
`stopped in foreground (needs you; …)` since fix round 23), each with what it is in the `resume: kept`
lines' words on both legs (`kept_named`: a check whose findings stand reads
`KEPT_WITH_FINDINGS_LABEL`, and an implement run's accepted tasks fold in as `accepted with its check findings` /
`accepted after failing`, the `status` tally's words too — fix round 20, run 8 #6), and
its `ok` counts the same tasks as its `total`.

A first implement starts nothing over (`_has_earlier_implement_records`: no record, so no reset stamp and no
started mark), and completing or skipping a phase drops `phases_started` once it is empty.

## Prior-batch context

**An apply-code-fixes batch's prior-batch context is its own run's batches** (fix round 22, live run
9 #7: implement entries past the record's budget listed as "Batch 15-18", and a first batch's
fall-back to the whole log listed the planning phases' plan-edit batches).

The `## Implementation record` (`code_fix_batcher`) ends with `- and N more tasks: <ids>` for the
implement entries its budget left out; `bind_prior_changes` renders a phase in
`OWN_RUN_CONTEXT_PHASES` (`apply-fixes`) with `prior_changes.render(own_run_only=True, since=last_phase_end(...))`: only that phase's
entries recorded after its last completion or skip stamp in `state.json`
(`prior_changes.run_entries`; fix round 23: a completion does not count while `processed_<phase>`
holds a `failed` record of the batch's review, a phase closed over a failed batch, and
the run is then bounded by the skip stamp and another review's newest record), no other phase's or
their count, no fall-back; `util write-prompt`'s context count and `[WRITE_PROMPT_ORDER]` read
the same entries.

The raw prompt (and so `ResumeEvidence.task_fingerprint`) moves only when the record leaves an entry out. Fix
round 24 (live run 10 #6: "Batch 1/2/3" beside `apply-fix-batch-0/1/2`, "- (T002): T002: …"): every
list of earlier batches names each by the id of the batch that wrote it (`prior_changes.entry_line`,
`- **apply-fix-batch-0** (index.html#a4d7fa43): …`, the entry id alone when they match), never a list number; the id is the
entry's `task_id`, recorded by both legs' `append` (the scheduler passes
its own, `util prior-changes append` reads it off the phase's `write_tasks.json`), and no line prints
an id twice (`summary_without_ids`, the record's `record_line` too, which
`quoted_in` matches).

Fix round 25: each is one plain line, its entry id through `prior_changes.plain_entry_id`
(`?` when it is not a plain id) and its summary through `plain_line`,
in the record and its left-out ids too.

## Prompt order

**A write batch's dispatched prompt leads with the text every batch of the phase shares and ends
with the batch's ids** (PERF-9, code-health 2026-11-07). `with_result_contract`, the one seam both
invokers bind through (the scheduler's dispatch and `util write-prompt`), renders, in order: the
`## Process safety`, `## Git` and `## Scratch files` blocks, the `## Result` shape and field
list, the check contracts (`CHECK_RESULT_CONTRACT`, `WRITE_CHECK_CONTRACT` with the known-checks
section, `IMPLEMENT_WHICH_CHECKS`); a `---` rule; the bound batch prompt with its scope block; and
last `## Result ids`, the `ids` line spelling out `expected_ids` in prompt order (with
`declined` for the apply kinds). Before, the batch prompt came first, so batches of one run
shared about 20 characters of prefix; now they share the whole contract (about 2.1K characters for
apply-suggestions, 4.6K for apply-code-fixes, 5.1K for an implement code task), which a provider
can serve as a cached prefix. The known-checks section stays with the contract: its command list
is the run's, and only an earlier batch's failing check makes it differ. The prompt still ends with
what the reply must contain, so a runner reading the batch's own prose `Return Format` last is
still told which ids its JSON object names.

Only dispatched bytes moved. The task file's `prompt` (what `ResumeEvidence.task_fingerprint` and the snapshot
binding's run hash cover) and the prompt file names are unchanged, so a run started before the
change resumes as before; the audit log's `prompt_sha256` and a failed attempt's capture hash the
dispatched text, and are records, never compared on resume.

## Write reply extraction

**A write reply is read as its report object, and the records end a quoted sentence once** (fix
round 28, live run 12 #4/#6/#7/#9). `json_extractor.extract_json_from_text` adds `only_object`, the reply's
one JSON object outside every other document, whenever it serves something else, and both invokers
read a kind whose result is an object (`task_result.OBJECT_RESULT_KINDS`: the write kinds,
`task_generation`, `consolidation`, the judge) through `the_reply_object`: Codex's
decline batch opened with prose and the array-preferring extraction served its report's
`declined` array ("<root>: expected type object, got list", a re-ask); a reply holding
two such objects names none and keeps its re-ask.

`status`'s native apply view counts its items before the clauses for the ones its
batches declined or skipped, in the executor's words (`run_status.native_items_count`:
`2/3 items applied[ to <file>]; 1 declined by its batch (not applied): …`, over the run's items and records (fix round 29; see [native apply counts](host-reporting.md#native-apply-counts-across-resumes)),
once one names an item; `--json`'s
`items_applied`/`items_total`/`applied_to`). `status` prints
each why on the line under its command, unbracketed (`run_status.why_line`; a why ending in a
bracket read `(T006))`), the `=done` answer's why gives a check's
findings after `; <check> reported:` without their closing stop, and the CHECK FINDINGS reason
joins findings with `write_verdict.findings_clause` and ends the sentence once.

`util prior-changes append` refuses an empty or blank `--id` (exit 3, nothing written,
naming the batches of the phase's `write_tasks.json`).

## Scope policy at the write seam

**Under `--scope-policy preserve` a write task carries its scope binding, and both legs enforce
it before a prompt exists** (plans/scope-policy-and-report-tags.md §5). The apply phases run the
gate (`scope_policy.scope_decision`) over the work set twice — after selection, before the
counts, the dry-run report, the no-items exit and the judge, and again after judging, immediately
before batching — so only a bound `in_scope` group reaches a batch; the rest are recorded as the
round's `deferrals` (`scope_apply.persist_deferrals`), never as skipped, invalid, failed or
processed. Under `preserve` each apply task gets a `scope` block (`scope_apply.task_block`:
policy, `baseline_id`, `binding`, per-item relation/reason/`selected_remedy`), and
`with_result_contract` appends `scope_apply.writer_block` (the `writer_guidance` text, each
item's validated scope and the `SCOPE BLOCKER:` decline convention) after the batch prompt on
both legs. A bound `selected_remedy` is the item's description (the formatters'
`scope_annotate`; `format_fix_for_output(selected_remedy=)` concatenates nothing else), with the
members' original text kept only as `scope.original_description` in `orchestrator_output.json`.
Under `expand` none of this exists: no block, no added text, so the prompt, the task file and its
`ResumeEvidence.task_fingerprint` are what they were (`tests/test_scope_policy_default_compat.py` pins them to a
pre-feature golden).

`BatchPromptBuilder.scope_refusal` (executor dispatch, after the resume skip) and
`util write-prompt` (`render_write_prompt`) refuse a task whose materialized policy differs from the
round's effective one (the scheduler's `scope_policy=` argument, else `state.json`), whose baseline
or binding does not match, or that carries an item without a bound `in_scope` relation; a task
with no block never blocks an `expand` round. The orchestrator detects a policy change at `_setup`
step 10c (`scope_apply.detect_policy_change` over the previous `write_tasks.json` of the same
review, after `--fresh`): a `failed` record of the review is exit 3 there, before the explicit
policy is recorded (a refused run changes nothing in `state.json`), naming `--resume` under the old
policy, `util restore-batch` or a fresh review; landed items (`processed_<phase>`
applied/no-op/skipped records, written by both legs) leave the work sets before the step-25b gate,
so they are never recorded or reported as deferrals, and the new batches start past every earlier
batch index (`materialize_write_tasks(start_index=)`), so no pending work is renumbered onto a
completed id; no started work retires that file to `write_tasks.retired-<policy>-<sha8>.json`
before batching. A `preserve` decline whose reason starts with `SCOPE BLOCKER:` is the one blocker
signal: the apply exits 3 after its batches finish (`[SCOPE_BLOCKER]`, the result line's `error`)
and records `completion.outcome: blocked`. Every completion writer (`--mark-completed`, the
executor's finished loop, the empty loop, the all-deferred exit and step 27 when only a blocker
remains) derives the blockers from `processed_<phase>` through `_scope_close`, so a `--resume`
that drops the declined item stays blocked; only a completion that finds none (an `expand` apply)
or a fresh review round clears it, never `persist_deferrals`.

## The host summary

A native apply host reads `orchestrator_summary.json` beside `orchestrator_output.json` instead of
the output (`publish_orchestrator_views` in `utils/apply_output_helpers.py`): the outcome (`status`,
`message`), the target files, `summary`, `needs_human_review`, `human_review_config`, the skipped
items and `skipped_count`, and one entry per batch with its position, `section_key` or `file_key`,
`executor_role` and `prior_changes_id`, its write task's `task_id`, `batch_index`, `task_title` and
`expected_ids` (the ids `util write-prompt` and `util batch-done` are keyed on), and `detail_path`.
That names the batch's detail file, `orchestrator_batches/<task_id>.json`: the batch's output record
without its `prompt`, its suggestions or fixes with their targets. The host reads it before it
binds the batch and again before it verifies the batch's edits, so two batches with the same titles
and ids but opposite requested edits are told apart, and reads one batch's items at a time instead
of all of them.

The views follow the rule every derived view does
([delegation.md](delegation.md#the-host-index)):

- **Removed before the output changes.** `invalidate_orchestrator_views` removes the summary and
  every detail file before `orchestrator_output.json` is rewritten, by `_write_outputs` and by
  `write_and_emit_output`; one that cannot be removed stops the run with exit 3 naming it.
- **Published after their sources are written.** On the native leg, once `write_tasks.json` is
  written: the detail files first, then the summary that names them. An output with batches gets
  no views unless each batch pairs with its write task, and a view that cannot be written leaves no
  summary. `write_and_emit_output` writes outputs with no batch and publishes their summary at
  once. The executor leg publishes none: its host runs no batch loop.
- **Absence means the full files.** A host that finds no summary reads `orchestrator_output.json`
  and `write_tasks.json`, the fallback each instruction names.

The full output stays the source of truth: its batches carry the unbound `prompt` and every item
record, `to_apply` repeats those records, and `util write-prompt`, `util batch-done`, the scheduler,
`util decisions` and `--output-format json` read it. `RESERVED_OUTPUT_NAMES` holds
`orchestrator_summary.json` and `orchestrator_batches`. `print_text_summary` prints the counts and
the paths of the two files, never the batches: at 76 groups the old per-batch listing was 33 KB of
output the host received as its command's result, and `util decisions` already shows the user every
item (`detail_pointer_lines`).

## Suppressions a batch added

**After each code batch, both legs list the suppression and skip markers its edits added, report
only.** Under a lint gate unattended writers satisfy it with a `# noqa` far more often than they say
so in their summary, so nothing a person read named them. `utils/suppression_scan.py` (L0, pure)
finds them; `utils/batch_suppressions.py` hands it each leg's record of the batch's own changes;
neither a working-tree diff nor `git diff HEAD` is read, since those also hold the user's
uncommitted edits and the earlier batches'.

- **What counts.** Python comment markers (`# noqa`, `# type: ignore`, `# pyright: ignore`,
  `# pragma: no cover`, `# pylint: disable`, `# fmt: off`, `# nosec`, a file-wide `# ruff: noqa`)
  read with `tokenize`, and only where a `#` segment of a real comment starts with the marker, so a
  string or prose that mentions one never matches; C-like comment markers (`eslint-disable`,
  `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `istanbul`/`c8 ignore`, `//nolint`) right after a
  comment opener outside a string; skip and xfail markers (Python through `ast`, with the call's
  `reason` as the reason; JavaScript `it.skip(`, `xit(` and the like outside strings and comments);
  and a changed lint, type-checker or test configuration (`ruff.toml`, `pyproject.toml`'s
  `[tool.ruff]`, `[tool.pytest]`, `[tool.mypy]` and the like compared key by key, a raised
  threshold, a new ignore entry or a rule dropped from `select` named; `setup.cfg`, `mypy.ini`,
  ESLint, `tsconfig*.json` and `.golangci.*` line by line; a value JSON has no form for, such as a
  TOML date, is quoted as its text). A marker is keyed by its kind, its text and the code on its
  line (a skip by its name and enclosing function, a JavaScript skip by its line) and netted
  against the before side: per file on that key, so a moved line is not reported; for a comment
  marker only, per file on the kind and text alone, so a marker the file already held is not
  reported because the batch edited its line (`import os  # noqa: F401` becoming
  `import os, sys  # noqa: F401`; each marker the file lost cancels the added one whose code is
  most alike, counted in words with punctuation left out, and only when the two share more than
  half their words, `suppression_scan.PAIRING_MIN_ALIKE`; past `PAIRING_MAX` pairs for one
  marker in one file it nets by count alone, with no floor, since a recorded before side has no
  line to pair by), while a second copy still is; and
  across the batch's files on the whole key, so a line moved from one file to another is not
  reported. The floor sits where typical edits of a marked line (0.67 to 0.94) part from
  different lines (`import os` and `import json` 0.5, `self.x = x` and `self.y = y` 0.33); a tie
  is listed, since a doubtful pair costs a person one line to read and a wrong cancellation
  hides a suppression. What the nettings miss or over-report: a batch that drops a comment marker
  from one line and adds the same marker on a line more than half alike in the same file is not
  listed; a two-word line edited in its second word (`x = 1` becoming `x = 2`) is listed. Skip
  markers are netted on the whole key alone (a Python skip's place is its function, which editing
  its line does not change, so netting on the name alone would buy little and hide a skip moved
  between tests): a batch that un-skips or deletes one test and skips another in the same file is
  listed, and so are a renamed skipped test and an edited JavaScript skip line. The reason is
  never part of a key, since neither before side records it. A marker-free dodge (a parameter
  renamed `_name`) is not detected: there is no marker, and a heuristic for it was not reliable. The reason is the rest of the comment or a comment line directly above; the hit says
  "no reason given" otherwise. A Python file the batch left unparseable is one `unparseable` hit,
  since its skips could not be read. On seventeen apply-code-fixes runs under a ruff gate the Python
  detection listed every suppression, with no false positive and every reason tag as a person
  graded it; the C-like markers and JavaScript skips are covered by unit tests only.
- **Executor leg.** `WriteBatchScheduler._scan_suppressions` runs after a dispatch is classified
  and before `_record_batch_effects`, for a code kind's batch that moved bytes (partial applications
  included, check tasks never): `executor_scan` reads the pre-batch snapshot's manifest from disk
  (the declared files and the undeclared writes the sweep adopted), trusts a payload only while it
  hashes to `sha256_before`, and compares it with the file as the batch left it, read below the
  pinned root without following a link. A file in `unrestorable`, or with no payload, is listed as
  not scanned. The hits go on the outcome (`TaskOutcome.suppressions`,
  `suppressions_not_scanned`), into its `write_batch_report.json` row (only when there is
  something to list), and onto the log as `[SUPPRESSION_ADDED]` lines. A resume skip leaves them on
  the earlier run's row, which stands in for it; they are never stamped on a verdict
  (`batch_ledger.VERDICT_FIELDS`). A batch kept at the user's request (`--human-task <batch>=skip`)
  is not scanned again: its row replaces the stopped run's, so `_carry_suppressions` carries that
  row's hits and not-scanned files (`batch_suppressions.kept_scan`, the row found by
  `_same_batch_row`), which the scan took when the batch stopped. A scan at the resume would read
  the files as they are then and list edits made since the stop as the batch's (the keep is refused
  when a file the batch moved changed, but that check runs before the dispatch loop). With no such
  row on record (the report unreadable, or of an earlier review cycle) or one whose fields are not
  as written, its files are listed as not scanned.
- **Native leg.** It takes no snapshot of a code batch, so `util write-prompt` records a scan base
  as it binds a code batch (`prompts/<task id>.scan.json`, written through the pinned prompt folder):
  the commit `HEAD` names (`head_or_empty_tree`), the files git sees with size and mtime (the
  check guard's reading and exclusions; `null` past `SWEEP_MAX_FILES`), and
  `suppression_scan.before_side`'s marker counts of every declared file and every file that
  already differed from that commit (configuration files keep their text). `util batch-done`
  scans a `completed` or `--partial` record of a code task, before it takes the state lock: each
  file whose size or mtime moved, against its recorded counts, or against the commit's copy for a
  file that matched it at bind time; a file absent then is one the batch created. A file another
  task of the phase declares is left out, since the host may run a batch's tasks side by side (the
  check guard's reading, `changed_since_bound`); a sibling's undeclared write can still be listed
  under both. With no tree (too many files, git unreadable) only the declared files are scanned. It prints one
  `[SUPPRESSION_ADDED]` line per hit and a sentence telling the host to list them under the
  summary's heading. The base is kept, so a batch recorded again prints the same hits; the next
  bind of the task replaces it. No base (a prompt bound by an older version) lists nothing.
- **Where a person reads them.** `summary.md`'s `## Check these: suppressions added`
  (`suppression_scan.CHECK_THESE_HEADING`): `ApplyPhaseReport.write_apply_summary_report` for
  apply-code-fixes (so apply-commit-fixes and improve-code too), `WriteReports.write_summary` for
  implement, and the native host from the printed lines. Each bullet quotes the line (redacted,
  clipped), since a later batch can move it. `check_records.write_result_notice` adds a clause to
  the result's `notice` naming the first three; a detached run's poll builds the same clause from
  the write mirror's rows, which carry the hits (`status_text._write_result_notice_parts`).
  improve-code's result carries its apply's clause. Under `--cascade` each stage's archived
  `stage-<n>/artifacts/apply-fixes/summary.md` keeps that stage's section, while the live summary and
  the result's clause hold the last stage's only: each stage is a new review cycle, so its report
  drops the earlier stages' rows. The plan-editing modes (apply-suggestions,
  apply-task-suggestions) are never scanned.
- **Never a gate.** A file the scan fails on is listed as not scanned and the batch's other files
  still report (`scan_changes`' `not_scanned`); a scan that raises as a whole lists the batch's files
  as not scanned (`batch_suppressions.scan_failed`: the touched files on the executor leg, which also
  logs one line, the declared files on the native leg). Nothing it finds changes a verdict, a batch's
  status, the loop or the exit code.
- **The prompts.** An apply-code-fixes batch's known-checks section says not to add a lint,
  type-checker or coverage suppression to make a check pass unless the code is right as written,
  with a comment saying why (`known_checks.known_checks_section`; with it, reasonless markers went
  from six of nine runs to none of eight). An implement task is never sent that section, so its
  result contract carries the same rule (`batch_prompt.IMPLEMENT_NO_WEAKENING`). The known-checks
  section is empty when the repository has no known check command, so an apply batch there is not
  told the rule; the scan lists its suppressions all the same.

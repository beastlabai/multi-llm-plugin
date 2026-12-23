# Host integration and packaging

Read when changing a host shim, capability declaration, installer, generated host document, or package.

Back to the [development guide](../../skills/multi-llm/AGENTS.md). These notes retain detailed contracts and regression history from that guide. Paths beginning with `docs/`, `packaging/`, or `plans/` are repository-relative; other implementation paths are relative to `skills/multi-llm/`. Dated incidents explain the rules; verify version-specific claims against current code.

## Contents

- [Claude Code entry shim](#claude-code-entry-shim)
- [Host capability ownership](#host-capability-ownership)
- [Host-neutral instruction core](#host-neutral-instruction-core)
- [Install and uninstall](#install-and-uninstall)
- [Package distribution](#package-distribution)
- [Detecting the active route](#detecting-the-active-route)
- [Generated host documentation](#generated-host-documentation)
- [Codex ingestion provenance](#codex-ingestion-provenance)
- [OpenCode version updates](#opencode-version-updates)

## Claude Code entry shim

**`SKILL.md` is the Claude Code *shim*, not the contract (D5c).** ~120 lines: the
skill-dir binding, the uv preflight, the flag→mode-word convention, the `util instructions <mode>` read
step, the three baked verb sentences, the one dispatcher command with `--host claude-code`, and
worked examples. Everything else moved — the workflow to `instructions/`, provider
configuration to `docs/providers.md`, the standard report shape to `references/summary-format.md` — and
the argv-scanning shell preamble is **deleted**: it re-implemented `modes.py` plus the
dispatcher's own positional normalization in a shell syntax only one host runs, and the dispatcher
already rejects a bad plan path or an empty question with exit 3 naming the token.

Its three verb sentences are **byte-identical** to `host_capabilities.verb_sentences("claude-code")` — asserted by
`tests/test_shim_correctness.py`, because `installable: false` means nobody renders this file and the
reference host would otherwise be the one host free to drift from the data that governs the others.
That test is parametrized over every shipped shim (line budget against `shim_max_lines`, no
unfilled slot, no deferral to the agent, no env assignment beyond `MULTI_LLM_SKILL_DIR`, no core
paragraph copied in, every named mode resolving through the real parser), so the per-host
`.tmpl` files pick it up with no edit.

**The spawn sentence names `Agent`, and `allowed-tools` keeps `Task`.** `Agent` is the tool's current
name and `Task` its compatibility alias. Neither that spelling nor `SendMessage` is a permission
question: both were called with no denial in default permission mode, and subagent launches do not
prompt. A session's `init` event can still list `Task` while the model calls `Agent`.

**What does prompt mid-phase is measured, and neither is the subagent tool (2.1.319, 2026-11-07).**

- A skill's `allowed-tools` last only for the turn that loaded it. A background subagent ended the
  turn, and in the next one `util check-reply` and `--reaggregate` read "This command requires
  approval", which a headless session refuses, so the phase never reported. With
  `run_in_background: false` on each subagent call, the same run under the same settings finished in
  one turn, which is why `SKILL.md` asks for it. A subagent the host moves to the background anyway
  still reaches that later turn.
- A `SendMessage` resume always runs in the background, and 2.1.319 has no tool to wait on it inside
  the turn, so a send-back ends the turn and the next dispatcher command needs approval: an
  interactive session asks the user, and a headless default-mode run refuses it. Re-measured on
  2.1.322 (2026-11-12): unchanged, still no wait tool (`TaskOutput` is gone), and the skill's
  `Write`/`Edit` grants expire with the turn too, so the parent's next edit to the plan or to a
  `.multi-llm/` snapshot also asks. `SKILL.md` says to
  carry on and treat that as the host asking, never as something to work around. The plugin ships no
  `PreToolUse` allow hook for it (decided 2026-11-12): widening a permission is the user's call, and
  `docs/installation.md` ("Headless Claude Code runs in default permission mode") has the opt-in.
- In default permission mode Claude Code also asks before a shell command creates a file in the
  working directory. So the detached launch's redirect into `orchestrator-run.log`, and any `mkdir` of
  a first run's phase dir, ask whatever the allow rules say. `--permission-mode acceptEdits` clears both,
  but not the later turn's dispatcher commands above: run `01b` was `acceptEdits` and still read
  "This command requires approval".

**The plugin-host baseline is `min_host_version` on the claude-code row of `hosts/capabilities.yaml`.**
It is the lowest build the skill was run on with subagent creation and `SendMessage` resumption both
working, and the comment beside the key has the measurement. Nothing enforces it. `SKILL.md` names the
same version to a user whose build cannot resume a batch, and a test holds the two together. The
reviewer adapter's floor in `utils/providers/claude_code.py` protects a different thing, the CLI's JSON
result envelope, and stays separate.

## Host capability ownership

**`hosts/capabilities.yaml` is the verb→mechanism map, and it is data (D5b).** One entry per host id,
validated against `schemas/host_capabilities.schema.json` (every field required except a closed set of lint/doc keys
— `shim_max_lines`, `min_host_version`, `headless_invocation`, `package` — each admissible only
because it governs a lint or a generated document and never a dispatch decision; a defaulted
*capability* is the silent guess the schema exists to remove).
`subagents`/`ask`/`detach` are the three verbs;
`native_tool` is a per-verb map and **the only place a host tool name is allowed to exist**
outside a shim.

Every value carries a `provenance`
(`verified`|`documented`|`unknown`) and **a
`documented`-only value never selects the non-conservative path** — Codex and OpenCode
ship `subagents: executor` and `detach: python`/`required` for exactly that
reason, and a test enforces it. Read through `utils/host_capabilities.py`: `resolve_host_id()` is
`--host` → `$MULTI_LLM_HOST` → `claude-code` (declared, **never
sniffed**), an unknown id is exit 3, `require_executor_runner()` makes `--exec-subagents` exit 3 on a
host whose entry declares no `agent-readonly`/`agent-write` runner, and
`verb_sentence()` renders the one fixed phrasing per enum value that a shim bakes in.

`task_batch.effective_ceiling()` takes the host leg of D3i's minimum from the same entry.
`references/host-capabilities.md` is **generated** by `hosts/render_capabilities.py` (`--check` is the CI
staleness guard, byte-compared); `hosts/snippets/*.md` are the host-independent shim partials (uv
preflight, `--detach` poll loop) `install-host` interpolates into any template
that carries their slot — the two shipped shims carry neither, because a 100-line rendered budget
cannot hold uv-preflight's inlined 31-line install message *and* the poll loop, so both name
`hosts/uv-missing.txt` and print it exactly as the reference shim does.

**Nothing here is on an agent read path** — a test asserts no instruction file, reference or shim
names either the YAML or the generated markdown, because an agent reasoning over a capability matrix
mid-run is a worse failure mode than the one the verbs remove. `utils/unattended.INVENTORY` is D5d's
closed per-`ask`-class inventory over the same rows, with one renderer
(`render_option_block`) serving both presentations and refusing the fail-closed rows.

**`next_command` is the one required key that decides no dispatch**
(plans/next-phase-command.md §2.1): a host-level map, keyed by route — `default` (the
route `invocation` documents: the plugin on claude-code, the file shim on codex and
opencode), `package` (required exactly when the host has a `package:`
block, forbidden otherwise) and `skill` (claude-code's plain-skill install under
`install_paths`) — each a template ending in `{args}` with no other brace.

It is required rather than optional because `utils/next_phase.py` reads it at run time to build
output, and a host with none would silently print no next command; it is host-level rather than
inside `package:` because that block is admissible only while nothing at run time reads
it. `host_capabilities.next_command_template(host, route)` reads `default` for a `None` route and
**raises** for a key the host lacks, never falling back (falling back happens once, in
`resolve_route`).

`provenance.next_command` is a map with the same keys, one value per route, and every cell shipped
`documented` until T10, including on hosts whose `invocation` is
`verified`: only a recorded run that typed the printed command into that host and route
and saw it dispatch — named in the promotion comment, with its `RECORDED_SMOKES` row under the
dotted name (`next_command.package`) — makes one `verified`. The ledger tests and
`render_capabilities._verified_cell` flatten a map row into those dotted names, so a nested promotion cannot pass
unrecorded.

Since T10 (2026-10-01), `codex` carries
`next_command: {default: verified, package: verified}`, promoted on container runs that typed the printed command into a fresh
headless session and saw the dispatcher record the named mode with an unquoted, spaced plan path.
opencode's two cells were promoted the same way on 1.x and are `documented` again: a major version of a
host makes every row measured on the old one unproven until it is measured again.
`claude-code`'s `next_command.skill` is `verified` too (runs 20261001T114907Z
on `openai/gpt-6-luna` via OpenRouter and 20261001T121548Z on `sonnet` via the
subscription); its `default` (plugin route) stays `documented`, because the
container lane stages claude-code as a plain skill and cannot install the plugin, so the T11 Stop
hook has no lane coverage either.

The ledger (`RECORDED_SMOKES` in `tests/test_host_capabilities.py`) now includes claude-code; its
`subagents` and `ask` cells are exempted by name
(`PRE_LEDGER_VERIFIED`), because they were verified in 227af2d before the ledger existed and no
recorded run backs them, and the exemption never covers `next_command`. The host lane's
`live_next_command` tier (`make e2e-container-host-next-command`, excluded from `make e2e-container-host`) runs one
`generate-tasks` row per host and route on `plans/next phase.md`; `entrypoint.run_typed_followup` then
hands the printed `user_next_step.command` verbatim to a fresh headless session, stopped once its
receipt shows the named mode.

`TestTheNextCommandLiveCheck` grades criteria 4, 5 and the typed template over `tests/container/next_command_check.py`, and
each record carries `rows[].next_command`, including the model actually driven. codex and
claude-code host rows run on the developer's own subscription whenever the credential file
`creds.yaml` allowlists for them is present (`harness.default_host_creds`; no OpenRouter
variable enters the container), and on the OpenRouter key otherwise; opencode always uses the key,
and `MLLM_E2E_HOST_CREDS=openrouter|fallback` forces one mode on every row (2026-10-02). On the subscription each host
drives its `subscription.model` pin: codex `gpt-6-luna` at `model_reasoning_effort = "high"`,
claude-code `sonnet`. The live provider lane follows the same rule
(`LIVE_SUBSCRIPTIONS`, `MLLM_LIVE_CREDS`).

Model policy for paid test runs on the key (`tests/container/host_matrix.yaml` carries the full comment):
claude-code on `openai/gpt-6-luna`, every other host on `deepseek/deepseek-v4.1-flash`, never Haiku
through OpenRouter. A test holds each template's prefix inside the prose that documents its route
(`default`/`skill` against `invocation`,
`package` against `package.invocation`), which is why claude-code's
`invocation` carries a trailing plain-skill clause.

## Host-neutral instruction core

**The instruction core is host-neutral, and the three verbs are its whole host vocabulary (D5).**
`instructions/*.md` name *spawn subagents* / *ask the user* / *run detached* and no host tool —
no `Task`, no `AskUserQuestion`, no `run_in_background`, no
`${CLAUDE_SKILL_DIR}` — and every command in them is the one invariant prefix
`uv run {UV_RUN_FLAGS} --project "{SKILL_DIR}" -- python "{SKILL_DIR}/multi_llm.py" <mode-or-util>` (two tokens, both substituted at read time — the second from
`unattended.uv_run_args()`, because a hand-typed `uv run --project` in this corpus *is* a dispatch
without `--frozen --no-dev`).

`tests/test_instruction_portability.py` owns both halves: a forbidden-token lint (unambiguous tokens anywhere,
`Task`/`Read`/`Write`/… only in their tool spellings,
per-file allowlist entries asserted to still match) and the per-file `{SKILL_DIR}`
manifest, whose one non-zero `${CLAUDE_SKILL_DIR}` row is `SKILL.md` — the Claude Code
shim, where the host expands the variable at load time. Each verb is resolved to exactly one
concrete mechanism *in the shim*; the matrix is never on an agent read path.

**The read step comes in three forms, and the printed one never changes.** `util instructions <mode>`
prints a head banner, the rendered core and the `MULTI_LLM_CORE_END: <mode>` line (`CORE_END_MARKER`),
then the `--host` verb section when asked. The Codex package server reads that stdout through a
pipe: it checks the end line, refuses a stdout it had to cut, and drops the banner by
`TRUNCATION_BANNER_OPENING`, so the banner stays byte for byte. The OpenCode package asks for the
file form instead (below).
`--to-file` writes the same text without the banner to
`<repository root>/.multi-llm/tmp/cores/core-<mode>-<sha12>.md` and prints one
`[CORE_FILE] <path> lines=<n> bytes=<n>` line. `cores/` is this command's own folder inside the
self-ignoring workspace temp dir the write phases use, inside the workspace so the host's file tool
and its shell name the same file (the cwd stands in for the root outside a repository). The file is
written link-safe and renamed into place (`utils/prompt_files`), named by the hash of its bytes so
concurrent runs never read each other's. The next write removes core files older than seven days:
only in `cores/`, only names of the generated format (`CORE_FILE_NAME`), and only regular files,
each inspected through the folder's descriptor without following a link, so a link, a folder or a
file of any other name stays. A folder that cannot be written prints the stdout form instead, after
one stderr line, and still exits 0.

Which shim uses which form follows each host's measured tool-result cap. Claude Code (`SKILL.md`
section 4) persists a Bash result over about 30,000 characters behind a 2 KB stub, and the OpenCode
file shim's host (measured on 2.6.7) cuts a shell result over 51,200 bytes or 2,000 lines in the
middle: half from the head, half from the tail, and a line between them that names the file with the
whole output. Four cores are over that (`apply-suggestions`, `apply-task-suggestions`,
`apply-code-fixes`, `implement`), so both shims read the file, through line `<n>`, paging as their
read tool asks. The OpenCode package does the same on its tool route: `fetchInstructions` adds the
surface's `runbook.core_file.option` to its fetch, and the result's `instructions` carries the
`[CORE_FILE]` line and `runbook.core_file.read` (`multi_llm.TOOL_CORE_FILE_READ`) rather than the
core. Its result is one JSON line, so a result cut anywhere is no longer JSON: those four cores are each over 51,200 bytes once
JSON-escaped. When the file cannot be written the dispatcher prints the core instead, and the package
attaches that only whole, its end line there and its stdout uncut, and only while the result can
still be shown whole with it. Otherwise, and when the fetch failed, the result carries
`instructions_error`: why no core is attached (the dispatcher's own reason and the fix when the file
could not be written), and that the model tells the user and stops rather than run the steps from
memory, every other field as the run left it, as the codex route's `runbook_error` does. Every result
is bounded besides (`execute` → `boundResult`, `RESULT_MAX_BYTES` = 48 KiB, below opencode's
cap): its long strings are cut in the middle, longest first (the 64 KiB `output` tail before
anything else that long), the core kept until nothing else is left to cut, and a result that still
does not fit keeps its way forward and a `result_error`. A file a host reads is read line by
line (opencode's read tool stops at the same cap and names the line to go on from; 1.x also clipped a
line over 2,000 characters, which 2.6.7 does not), and no line of an instruction or a
reference is longer than 2,000 characters, the shortest per-line limit seen on a host (`tests/test_instruction_line_length.py`, with every placeholder rendered against
a long skill directory). The Codex file shim reads pages instead: codex has no file-read tool, and its shell
keeps the head and the tail of an output over its budget and drops the middle (`…N tokens
truncated…`), so a printed core, or a `cat` of the file, loses workflow steps while its end line
survives. The printed banner therefore also counts a truncation or omission note from the host as an
incomplete core, end line or not.

**Paged delivery** (`--page <i>`, optionally `--page-size <bytes>`) prints one page of the text
`--to-file` writes: the core, its end line and the `--host` section, placeholders substituted. A page
opens with `[CORE_PAGE] mode=<m> page=<i>/<n> sha=<sha12> bytes=<b>` and closes with
`[CORE_PAGE_END] mode=<m> page=<i>/<n> sha=<sha12>`; `sha` is the first 12 hex digits of the sha256
of that whole text (the digest the core file is named by) and `bytes` the page's share of it. Pages
split on line boundaries, packed greedily from the start, so every byte is on exactly one page and
the pages' bodies joined are the `--to-file` text byte for byte; a line longer than the page size gets
a page of its own. Page 1 carries, after its header, a banner that opens with
`TRUNCATION_BANNER_OPENING` and replaces the printed banner, whose one-end-line test is the wrong
test for a page; its room is the page size less the longest banner it could carry, so no page prints
more than `--page-size` bytes between its two lines unless one line alone is longer. The completeness
rule, stated in that banner and in the Codex shim's step 3:

- fetch pages 1 to `<n>` with one page size, changing only `--page`;
- each page must open with its header and close with its end line, and every one of those lines
  carries the same `sha`;
- a note from the host anywhere in a page's output that it truncated or omitted part of it makes the
  page incomplete, both lines or not. The reader fetches again at half the size (the banner names
  the number); a new size cuts the core afresh, so it starts over at page 1 and never combines pages
  of two sizes. At `CORE_PAGE_SIZE_MIN` (2,000 bytes) it stops and tells the user instead.

The composite cores (`full-workflow`, the `improve-*` cores and the commit modes) load each phase's
core with the host-neutral `util instructions <phase>`, which carries no read form of its own, so
every file shim says to load every core its own way, those phase cores included: `SKILL.md` and the
OpenCode shim add `--to-file`, the Codex shim pages. Every phase core is over the Claude Code cap
and the largest are over OpenCode's, so a printed phase core reaches the host as a stub or a cut.

The default size, `CORE_PAGE_SIZE_DEFAULT`, is 16,000 bytes: about 4,000 tokens as codex counts them
(4 bytes a token), 40% of the 10,000-token budget its models' `truncation_policy` and both its shell
tools document (codex-cli 0.167.0; `hosts/capabilities.yaml` has the source). The model may lower that
budget per call (the code-mode `exec` tool's own example passes 1,000, and one measured read kept
about 4,600 tokens), so the default sits well below the documented figure rather than filling it:
the biggest core takes four pages, and a page cut anyway costs one re-read at half the size. A page
number past the last, `--page-size` without `--page`, `--page` with `--to-file` and a size under the
minimum are exit 3, with the core printed nowhere. Without `--page` both other forms are byte for
byte what they were.

**Paged delivery on the Codex tool route.** The package server reads the printed core through a
pipe, whole, and attaches it to a tool result, and codex cuts a tool result as it cuts shell output:
measured on 0.160.0 (racing re-run 3, 06b), a 50,355-character result read through a code-mode
`exec` cell kept its head and tail, and the runbook sat in the dropped middle with its closing line
kept. So the server drops the banner, scrubs the runbook, and cuts the rest (the runbook and its last
line's newline) the way `--page` cuts the core: the same greedy line packing and the same two lines,
whose `sha` is the digest of that text. Every page has the whole size as room, since this route's
rule is a key of its own rather than a banner on page 1. An unfinished run's result carries page 1
as `runbook` and then `runbook_pages`: the page, the count, the sha, the size, the rule, and the calls
`next_page` and `smaller`, for the next page and for page 1 at half the size (absent on the last page
and at the floor). Both keys close the result (`LAST_KEYS`), because a head-and-tail cut keeps the
tail at any budget while a needs-human `message` alone can fill a small head; the way forward still
leads (`WAY_FORWARD_KEYS`). The rule, the surface's `runbook.pages.rule` (`rule_one` for one page):

- fetch pages 1 to `<n>` at one size, with calls whose `extra_flags` are
  `["--page", "<i>", "--page-size", "<size>"]`;
- each page opens with its header and closes with its end line, all with one `sha`, and one page
  carries `MULTI_LLM_CORE_END: <mode>`;
- a note from the host that it truncated or omitted part of a result makes that page incomplete: fetch
  again with `smaller`, start over at page 1 and never combine sizes; at the floor, stop and tell the
  user.

Every runbook is framed, one-page ones included. `review-commits` and `apply-commit-fixes` fit on one
page (12.6 and 11.6 KB scrubbed), and at the 06b budget (about 4,600 tokens) a cut of such a result
still keeps the closing line, so the rule has to come with every runbook.

A page request needs no schema bump: it is an ordinary call whose `extra_flags`, an array of strings
the schema has always accepted, carry `--page <i>` and optionally `--page-size <bytes>`.
`runbook_page_request` recognizes it before validation, from the mode word alone. The server answers
with the one `util instructions <mode> --host <id>` fetch the result makes, cut the same way, so page 1
of a request is page 1 of the result. Its plan, question, range, write posture and every other flag go
unread, so fetching a page never starts, resumes or repeats a run, and a malformed one is an argument
error before any spawn. The rule's words are `multi_llm.TOOL_PAGES_*`, built from the page constants,
and the server spells none of them. The `runbook.pages` block is additive within surface schema v7: a
server whose surface lacks it attaches the runbook whole and forwards a page flag as before. The
OpenCode package does not page: its tool result names the core file (see the file form above).

The fetch behind both keeps its child's whole stdout, up to `RUNBOOK_STDOUT_CHARS` (1 MiB), where
every other child keeps a 64 KiB tail: a tail keeps the closing line and loses the head, and paging
a head-cut runbook would frame the rest as complete. A stdout cut anyway (over that size, or a line
over the line bound) is a `runbook_error`, like a missing closing line. The scrub removes every
dispatcher command line, and those are the only lines of a served core that name the skill
directory, while a core names its conditional runbooks by a relative `references/<file>.md`. So a
runbook that names one opens with `runbook.references` (`multi_llm.TOOL_REFERENCES_LINE`), its
`{dir}` filled with the server's own `skills/multi-llm/references`, inside the paged text and its
sha. The cores keep the relative spelling, since a `{SKILL_DIR}` outside the dispatcher prefix
breaks rule 1 of `tests/test_instruction_portability.py`; the file-shim routes and the OpenCode
package keep the command lines, which name the directory.

**Steps a clean run never takes live in `references/`, behind a trigger sentence.** A served core
stays in the host's context for the whole phase, so a conditional branch (interrupted-run recovery,
review-plan's optional consolidation, apply revalidation, review-code's `--apply-fixes`, implement's
prerequisite markers, the apply modes' and implement's Python write executor) is a runbook in
`references/`, and the core keeps a trigger that names the file, says to read it in full, and
carries every condition that can send a host there: each marker, flag or state the moved block
handled, work already pending included (a `[CONSOLIDATION_PENDING]` from an explicit
`--consolidate` as well as the recommendation), so searching the core for a printed marker finds
it. A branch with several ways in names each case and where in the runbook it starts, and a
sentence saying when to skip the branch spells out every one of those conditions itself, so it
cannot quietly drop a case (apply revalidation's failed items print no marker until a retry is
requested, so a skip clause about the markers alone would exclude them). A branch the dispatcher
reaches by flags names every flag that reaches it: the write executor is `--exec-subagents`,
`--detach` (which implies it) and `--dry-run-subagents`, on every host alike, since a host's
capability is its default route and never a prohibition (Claude Code's `subagents: native` still
takes the executor when one of them is passed), so no host's core leaves the branch out. Keep
inline anything a host must act on without that read: the `--yes` resolution of the branch's gate
(its D6 row), any rule that also applies outside the branch (the `[SKIP]` retry line, for one,
belongs to every `--force` retry), and what the default path must not do when the branch was taken
(an executor run, a dry run included, leaves no work for the core's own steps). Say each rule once:
what the trigger carries is not repeated in the reference, and the reference opens with one
sentence of ways in and when it is not needed. A host that always takes the branch reads trigger
and reference both (Codex and OpenCode pass `--exec-subagents` on every write run), so the move
pays only while that route stays within the moved block plus the trigger's own few hundred
characters. A reference is read as it is, never through `render_instruction_text`, so it carries
no template token; its commands are spelled from the mode word on behind a `<prefix>` the file
defines as the core's own dispatcher prefix. `tests/test_instruction_references.py` holds all of
it: every named reference exists; every moved block lives only in its reference, and its trigger
and the reference's opening name every entry condition in the test's inventory; every marker a
reference handles is in that inventory, as a way in, a line the trigger itself resolves, or a line
met only inside the runbook; every skip sentence names all the ways in; every rule the executor
sections held is still in their trigger or their reference; each of the executor's flags, and an
abbreviation of each, reaches it through the real dispatcher on every host while no other option
does; and no reference carries a token.

**The frozen pre-refactor core (`legacy/`) was removed on 2026-11-08**; it lives at tag `phase3-pre-refactor`,
and `MULTI_LLM_LEGACY_INSTRUCTIONS=1` now only earns a stderr line saying so. The regression guard is
`tests/test_instruction_refactor_guard.py`: a normalized golden bundle of one fully mocked workflow run over
`tests/fixtures/e2e/plans/auth-feature.md` × `full_workflow.yaml`, captured on the `phase3-pre-refactor` tag and reproduced with a **zero**
diff outside `tests/golden/expected_changes.yaml`. Record lists (`batches`, grouped.json's `groups` and
their `suggestions`, `to_apply`) are compared by each record's stable identity, with the order as one
`@dispatch_order` or `@order` leaf (`tests/golden/bundle_compare.py`), so an entry names a leaf or an
order, never a whole record.

**No spelled invocation in the corpus** (plans/next-phase-command.md T6): the lint also forbids, as
a plain substring on every line of `instructions/*.md` and `references/*.md`
(`references/host-capabilities.md` exempt, fenced blocks and examples included), every host's
`next_command` prefix — read through `host_capabilities.next_command_prefix`, never typed, so a new route is
covered with no test edit — and a hit's message names the replacement: end the report with
`user_next_step.command`.

Its exceptions are **exact stripped lines**, not files, each with a rationale and one of three
documentary kinds a shape test checks — `usage` (inside the first fenced block under
the file's `## Usage` heading), `user-input` (the line starts with
`User: `) and `args-example` (an `ask.md` parsing example, or
the `If models provided in args (e.g., ` line) — and there is no fourth kind, so an actionable next-step or
recovery line cannot be kept by calling it documentary.

Every actionable command the cores used to show is rewritten: next-step hints point at
`references/summary-format.md`'s `### Next Steps` rule, the missing-tasks stop and the
`--force` hint name phases, and the Workflow Comparison blocks are numbered lists of
phase names.

## Install and uninstall

**`install-host`/`uninstall-host` are `utils/host_install.py`, and the installed shim
is *output* (D7).** `install-host <host> [--global|--project] [--check] [--all] [--force] [--project-root PATH]` renders `hosts/<host>/shim.md.tmpl` — the three verb slots
from the capability data, `{{uv_missing_file}}`/`{{uv_missing_text}}` and every
`hosts/snippets/*.md` slot, then `{SKILL_DIR}` and the baked `--host <id>` — and
writes it as a **rendered copy, never a symlink or junction** (which is what keeps
`SeCreateSymbolicLinkPrivilege` out of the Windows story), by the shared atomic write
([Atomic file writes](runtime.md#atomic-file-writes)): temp file *in the target directory* →
`fsync` → `os.replace`, owner-only, the text encoded with `\n` newlines so the bytes are identical
on every platform. `host_install.py` keeps the check, the write and the CLI; scopes and locations
are `utils/host_paths.py`, rendering and the header are `utils/host_shim.py`, and the package-route
resolvers are `utils/host_routes/` (`npm.py`, and `codex.py`, the one per-host piece that is code
because it reads Codex's own config). `host_install` re-exports every name.

**Verification is part of the write**: after the replace the same `--check` runs, and a
shape failure (rows 1–4) is a *failed install* — previous bytes restored, or nothing left behind —
while a row-5 *environment* miss keeps the byte-correct shim and exits 3, because deleting a correct
file cannot make a missing CLI appear.

`--check` asserts exactly five things, each with its own exit-3 message and the
one-line repair (`install-host <host>`, the same string D1c's moved-skill-dir message and the
host-install docs print): shim **present** (every copy reported in the host's discovery order,
naming the one that loads), **baked prefix current** (resolves, and equals the running skill dir —
D1c), **rendered shape valid** (frontmatter where the format requires one, exactly one dispatcher
block, the uv preflight ahead of the first `uv run`, no surviving placeholder or
unfilled slot, `--yes` baked in, the three verb sentences byte-identical to the data,
the baked `--host` a key in it), **generation current** (`shim_version`, the
shape counter, and the `template_sha256` the header records — a template body that has moved
since the shim was rendered fails here, and it is the only row that catches a prose-only template
edit; `SHIM_VERSION` moves only when a shim's rendered shape changes — a new step or slot, a
changed command form, or `render()` itself — so after a prose-only edit update the
pinned digest in `tests/test_install_host.py` and leave the counter, 4, alone), and **environment**
(`uv` via `unattended.find_uv` — D6c layer 1 — plus four facts about the runner
the *executor* would really dispatch, not the capability entry's default read on its own:
`host_install.configured_runner` resolves it through `get_subagent_runner` with the same host id and project
anchor as a run and reports the layer that supplied it (D3o), then **present** through
`init_config`'s own `get_provider(...).is_available()` detection, **authenticated** and **version**
through the executor's own `preflight_runner` (installed is not authenticated — D3c), and the
host's `nested_exec` legs, `denied` on any of which is a failure; plus Git
Bash on Windows).

Every rendered shim carries a one-line `multi_llm_shim` header (host id,
`shim_version`, template hash, hash of the body as written) in the file's own comment
syntax, placed *after* the frontmatter; it is what makes re-install **idempotent** (byte-identical,
nothing rewritten), what makes a **local edit** exit 3 rather than a silent overwrite
(`--force` keeps it as `<shim>.local.bak`), what makes a target owned by a
*different* host id a reported conflict, and what `uninstall-host <host> [--global|--project|--all] [--dry-run] [--force]` identifies its candidates
by — **never by filename**, never outside that host's own `install_paths`, and never a
compatibility location.

**Nothing is per-host**: the target file is `install_paths[scope][0]` (expanded:
`$HOME`/`~`/`%USERPROFILE%`, `$XDG_CONFIG_HOME` →
`<home>/.config`, a relative entry against the project root) joined with
`basename(shim.installed)`, precedence is project→global and preferred→compat, and the reload line comes
from `reload`. `install-host claude-code` is `--check`-only
(`installable: false`, rows 3–5 only); `link-skill.sh`/`sync-skill.sh` are
Claude-Code-only dev tooling and **not** an install backend. Both modes carry `requires_uv=False`
in `modes.py` — `--check` *is* the uv-bootstrap's install-time layer and
must report a miss, not die on the layer-3 backstop.

`tests/test_install_host.py` drives all of it against a fixture skill dir **containing a space** with
`install_paths` redirected to a temp `$HOME`/`%USERPROFILE%`, and
re-runs `tests/test_shim_correctness.py`'s assertions over the *installed* file so CI's notion of a valid shim
and the installer's cannot diverge. `init` is a thin wrapper forwarding to
`init_config.main` (narrative in `instructions/`).

## Package distribution

**`packaging/opencode/` and `packaging/claude/` are further distributions of the same tree, and
neither is a second host.** The Claude Code plugin closes this section.
`packaging/opencode/` builds `opencode-multi-llm`, an npm package carrying `skills/multi-llm/` beside an
OpenCode 2 plugin (a default export `{id, setup}`): `setup` registers `/multi-llm`, whose text is a
pack-time render of `hosts/opencode/plugin-command.md.tmpl`, and a model-callable
`multi_llm` tool whose `execute` composes the dispatcher argv, refuses the flags
it owns, runs the uv preflight and supervises a `--detach`ed run to a terminal result.

The point is that **the plugin knows where it is**: `import.meta.dirname` resolves the skill dir at
every startup, so there is no baked absolute prefix to go stale, no `--check` row 2 to
fail and no `install-host --all` owed after an update — and the baked `--host opencode --yes --exec-subagents` stop
being prose a model may improvise past and become code. `build.py` stages by
**allowlist** (parsed from `tests/container/context_manifest.txt`, never re-typed), refuses an unexpected file,
asserts a required inventory, sweeps for credentials and **never invokes npm**;
`packaging/common/payload.py` is that machinery, shared so a second host's packaging plan is a thin driver
over it.

**Every npm release after the first goes through `publish-opencode-plugin.yml`.** npm configures a trusted
publisher only on a package that already exists, so 0.1.1 (tag `opencode-v0.1.1`) was a one-off upload from the
maintainer's machine, and its evidence is
`tests/container/records/20261026T175524Z-opencode-release-network-check.json`. The laptop target and
`packaging/opencode/first_release.py` were removed once that release shipped, since they could only refuse
after it. A second npm package needing its own first upload would restore them from git history
(`git log --diff-filter=D -- packaging/opencode/first_release.py`).

The JS holds no mode word, alias, summary, flag name, exit code or message of its own — everything
the model reads is generated into `dist/cli-surface.json` from
`modes.py`/`cli_common.py`, and `tests/test_opencode_package.py` greps the committed
`src/index.mjs` for any of it. `hosts/opencode/shim.md.tmpl` is untouched and stays the file route's
shim; the two routes are not mutually exclusive, and when both are installed the command FILE hides
the plugin's command of the same name, silently as far as OpenCode is concerned, while the plugin's
tool stays. `install-host --check`'s route-detection note says so.

Both package supervisors accept an explicit preview that finishes before detaching without
requiring a run-id banner. Surface schema v7 exports `dispatcher.foreground_preview_flags`
from `cli_common.FOREGROUND_PREVIEW_FLAGS`; the supervisors still require a valid structured
result. Ordinary launches still require the banner, and a preview that actually detaches is
polled by its banner's run id as usual. A running result or a launch handshake carrying a
continuation still requires the banner even with a preview flag. A successful preview finishes the invocation without
claiming that the workflow phase applied changes or completed.

**The required inventory is the static list plus every `target_module` in
`modes.py`**: `build.py`'s `target_module_paths` maps each dotted target to
`x/y.py` (or `x/y/__init__.py`) and passes them as `payload.stage(required_extra=…)` and to
`--scan-tarball`. Staging takes its candidates from `git ls-files`, so an untracked
runtime module is never staged and `ALLOW_DIRTY=1` cannot see the gap —
`utils/doctor.py` shipped that way once (2026-09-11), the modes table pointing at a module the
tarball did not carry, `ModuleNotFoundError` on `doctor` from the staged tree.

**The plugin asks the session, not the process.** It runs inside the OpenCode server, by default one
background service per user that serves every project, so neither its working directory nor its
environment says anything about the session. `sessionFacts` reads the session's directory and its
current model (`ctx.session.get`, a bounded budget, never throws), and the model is exported as
`env[surface.dispatcher.session_model_env]` for the launcher and every poll (the detached worker inherits it through
`child_env`), with its variant as an `:effort` suffix only when it is one of
the efforts the adapter splits back off, which the surface lists. The result echoes `session_model` the
way `anchor` is echoed.

**A cancelled call and an unloaded plugin are two different ends.** A cancellation aborts the run the call
started. An unload (a config reload, the server stopping) ends only the watching: the detached run goes on,
and the result hands back the `next` that watches it. When a stopping server does both, the first one decides.
Before the launch either one starts nothing, and an unloaded call says to send it again.

OpenCode waits 5 s for the result of a cancelled tool. The launcher starts the worker a moment before it prints
the banner with the run's id, so a cancelled launch that detaches is not killed at once: it has
`LAUNCH_GRACE_MS` (3 s) to name its run, which is then aborted. Measured with the real dispatcher on a loaded
machine: the worker starts 0.4 s into the launch, the banner follows 0.3 s later, and the abort takes about
0.4 s. A launch that names no run in that time is killed, and the result says that a run may have started
(`run_may_be_live`) and hands back a `status_command`. A commit range typed as a phrase has none, because
`status` never resolves a range; the message says what sending the call again does instead.

**The `instructions` attachment is gated on the outcome, not only on the mode**
(`rowNeedsInstructions(row, outcome)`: `supports_detach` **and** an unfinished outcome — a non-null
`next`, or a state that is not `done`); reading
`row.supports_detach` alone shipped the whole rendered runbook with every finished run, measured
2026-09-16 at 22 860 of a 25 829-char result, fifteen of its lines `uv run …` commands
the same result's message forbids the model to run. What it attaches is the core file's
`[CORE_FILE]` line and the surface's read rule, never the core itself, or `instructions_error` when
there is no core it can attach (the file form, in "Host-neutral instruction core").

And `normalizePlan` strips **one** leading `@` — this host's
file-attachment sigil, which is how a user names a file here and which reaches the model verbatim —
so `@plans/x.md` no longer resolves to `<workspace>/@plans/x.md` and dies on "Plan file not
found"; the `plan` property description says so too. **And the mid-run relay reports
itself in numbers**: `relays` (`{attempted, delivered, rejected, unavailable}`) is attached to the tool result
by `execute` — not by the dispatcher — because a silent relay failure was
undiagnosable.

Progress goes through the tool context's `progress`, which updates the tool's own part: OpenCode 2 has no
toast for a plugin. Nothing records a relay that failed, so without the counts "it never fired" and "the
user missed it" leave the same evidence: none. Counts only, no
authored text, under the same rule: what it relays is the dispatcher's `progress_lines`,
passed through verbatim. `attempted` is exact when the result is composed;
`delivered`/`rejected` settle asynchronously, so the last relay of a call may land in neither.

Read them as a floor: `attempted - delivered - rejected <= 1`. **Both tool routes lift `user_next_step` and
never follow it** (plans/next-phase-command.md §2.4): `terminalResult` here and the codex MCP
server's `terminal_result` move the redacted result's `user_next_step` to the top level
of the tool result on the exit-0 and exit-2 branches (moved, not copied, since fix round 26: the
section is in the result once) (the completed form included; a poll's exit 2 means the run is still
moving and never carries it), `isMechanical`/`is_mechanical` stay keyed on
`next` alone, and `_tool_description` appends `modes.TOOL_USER_NEXT_STEP_LINE` after the
outcomes line on both hosts, so the model reads before any result that the key is the user's to type
and never a call.

The report ends with `command` **and** each `optional_before` command, each in its
own fenced block, verbatim: every shim says so, as do `modes.TOOL_USER_NEXT_STEP_LINE` and the instructions
that list optional phases (before 2026-10-01 only `references/summary-format.md` did, and T10 measured the
OpenCode file-shim route writing the optional command inline on two models; after the wording fix it
passed, run 20261001T130949Z). Each exposed mode row also carries `optional_why`.

Surface schema version 5 (`dispatcher.route_env` and the per-row `optional_why`); a v5
server refuses a v4 surface, or a v5 one without `route_env`, through the existing
degraded path rather than spawning without `MULTI_LLM_ROUTE`, which would print the file-shim
spelling on a tool route.

**`packaging/claude/multi-llm/` is the Claude Code plugin: generated, checked in, and exactly what an
install copies.** `.claude-plugin/marketplace.json` names it as the plugin's `source`, and installing
copies that directory with no build on the user's machine, so every commit changing a shipped file owes
a regenerated tree in the same commit. The root `.claude-plugin/plugin.json`, root `hooks/` and
`skills/multi-llm/` stay the authored sources, and `claude --plugin-dir <checkout>` still loads the root
during development. [`packaging/claude/README.md`](../../packaging/claude/README.md) is the maintainers'
guide; the procedures below are the same ones.

**Staging covers the whole plugin, not just the payload.** `payload.stage`'s swap and sweep reach
`skills/multi-llm/` alone, and this plugin's manifest and hooks live outside it. So `build()` assembles the
complete plugin in a scratch directory: the shared allowlist through `stage`, then the manifest, hooks and
licence with the mode the git index records. It sweeps the complete root for credentials and asserts the result
before anything moves: the exact file
list both ways, the manifest's name, version and `hooks` pointer, every hook command resolving from
`${CLAUDE_PLUGIN_ROOT}` to a file in the tree, each hook script executable, `SKILL.md`, the marketplace
entry, and the `claude-code` entry of `DISTRIBUTION_BUDGETS` in `packaging/common/payload.py`. Only then is
the tree swapped in, so a failure leaves the previous complete plugin in place.

`make claude-regen` rewrites the tree before the commit, tolerating modified inputs and refusing
untracked ones. `make claude-package` is the clean rebuild after it, which must equal the committed tree.
`make claude-package-check-ci` is the CI tier, in the `package` job: no Docker, no `claude` binary, no
registry. `make claude-package-container` installs the plugin in the test image through the published sparse
form and grades what a session really loads: Docker, no key, no network. `make claude-check-release` is the moved-tree rule below, and `make claude-check-bump` adds the
shared-version check and reads the registry.

**`docs/` is in no host's payload, and two links point at it online.** `SKILL.md` and
`instructions/init-config.md` name the user documentation by URL:

- `https://github.com/beastlabai/multi-llm-plugin/blob/master/docs/providers.md`
- `https://github.com/beastlabai/multi-llm-plugin/blob/master/docs/configuration.md`

These are the explicit exception to the rule that every runtime reference resolves locally. A
repository-relative pointer resolves neither in an installed plugin nor in a user's project. Reading them
needs the network and running the plugin does not, and those two paths stay stable as public link targets.

**Bumping the version is one commit.** `skills/multi-llm/pyproject.toml` owns it, and the new version must be
newer than every version any family has released. Synchronize `skills/multi-llm/uv.lock` (`uv lock --project
skills/multi-llm`), the root `.claude-plugin/plugin.json`, `skills/multi-llm/hosts/capabilities.yaml` and
`packaging/opencode/package.json` with `packaging/opencode/README.md`, then run
`hosts/render_capabilities.py`, `make codex-regen` and `make claude-regen`. `make bump-version VERSION=x.y.z`
does all of that, after checking every mirror still says the current version. A root manifest bump alone
updates neither the installed manifest nor its version-keyed cache: Claude Code reads the copy inside the tree.

**The Claude release is the bumped `master` commit containing the regenerated tree.** Run
`make claude-check-bump` before publishing, from a full clone with every tag, and keep the candidate off
`master` until it is verified as an installed plugin. Pushing it to `master` is the release. Record that exact
commit with an immutable `claude-v<version>` tag as part of publishing it, because the moved-tree rule and the
shared-version check both read that tag. No workflow runs on it, and the Codex and OpenCode release procedures
are unchanged. `make claude-publish` runs those checks on the local `master` and prints the push and tag it
would make; `PUSH=1` makes them. `make claude-hook-install` adds a local `pre-push` hook that refuses a push
of `master` failing the moved-tree rule or carrying a stale generated tree, before users can fetch it.

**The post-release policy has one exception: this tree.** After a Codex or OpenCode release, `master` may
change shipped bytes while still saying the released version, since those users install from the `release`
ref or a pinned npm version. Claude Code installs follow `master` and cache by version, so a same-version edit
would reach fresh installs and nobody already holding that version. After the first Claude tag, any commit
that moves `packaging/claude/multi-llm/` under an unmoved version fails the check, so unfinished payload
changes stay off `master` until ready to release. Every change is held to this from the moment the tree is
on `master`, tag or no tag, because `packaging/claude/build.py --check-release` also compares with
`CLAUDE_RELEASE_BASE`, which the `package` job sets to a pull request's target, or on a push to the commit
`master` was at before it. It compares
git tree ids, so hooks and the executable bit both count, neither of which the shared-payload digest
sees. The shared-version check itself (`--check-bump`) reads the registry and stays out of the `tests` workflow.

## Detecting the active route

**`install-host --check` answers a question it never used to ask: *which route is live?***
`host_install.package_route()` reads the host's config files **first** and looks at one place on disk
second. For opencode (`utils/host_routes/npm.py`, measured on 2.6.7) the files are, lowest precedence first:
`opencode.json[c]` in the global directory, or in `$OPENCODE_CONFIG_DIR` *instead* of it;
`$OPENCODE_CONFIG` in addition; `opencode.json[c]` in every directory from the root down to the project;
then the same files in each `.opencode/` on that walk; and last the document in
`$OPENCODE_CONFIG_CONTENT`, which the note names as that variable. A relative spec starts from the file that
holds it, and from the working directory in the variable. `$OPENCODE_DISABLE_PROJECT_CONFIG` set to `1` or
`true` (any case, nothing else) drops the project's files. Both the `plugins` key and its 1.x spelling
`plugin` count, an entry is a string or `{"package", "options"}`, and `-multi-llm` or `-*` switches the
plugin off. A spec is an npm one, whose copy is
`<cache>/npm/<name>@<version, or latest>/<stamp>/node_modules/<name>` (the newest stamp, and only with the
innermost component there: the spec directory is created before resolution and survives every failure
empty), or a local directory, which counts when its `package.json` has our name. A package folder in a
`plugins/` directory counts with no entry at all. Of several declarations the first that can load is the
route: OpenCode refuses the later ones as duplicates.

Config-first is deliberate: an extracted cache tree is not evidence of an install, because removing the
entry leaves it behind, and a false warning is worse than none.

**A 1.x build is not a route.** A payload whose entry file has no `setup` was published for OpenCode 1.x and
2.x refuses to load it. Row 1 fails and says so, and here `install-host` is the right repair.

**Nor is a package without its entry file**, which is a checkout's `packaging/opencode` before its build, or an
npm copy that lost the file (`PackageRoute.missing_entry`). Row 1 fails with a repair of its own: build the
directory, or delete OpenCode's copy so that it is installed again.

Row 1 becomes route-aware rather than skipped (its question is "is a route present and loadable?",
not "is there a file?"), so the user of a package that loads is never told to run `install-host`, whose
command would hide the package's; a declared-but-unresolved route **fails** row 1 with the package route's own repair.
The **note** fires ungated by `path`, so `install-host --all` — the command the
docs prescribe after every plugin update — says so at the moment it writes the shim that hides the
package's command. It
stays a note and never a row: `install()`'s verify path rolls back on a row failure, so a
promoted note would roll back an install on any machine carrying a package route.

**Three more notes come from the same sources.** `ignored_config` names a global `config.json` while there is no
`opencode.json[c]`: 1.x read that file and 2.x does not. `doctor` and `--init` print it too. Nothing renames
it. `redirected_commands` says that a set `$OPENCODE_CONFIG_DIR` moves the global command directory as well.
`unread_project_shims` names a project shim while the project switch above is set: OpenCode then loads no
project command either, so row 1 does not count that shim.

## Generated host documentation

**`docs/hosts.md`'s "Hosting multi-llm in other harnesses" section is generated** by
`hosts/render_capabilities.py` between two markers, from the same `hosts/capabilities.yaml` as
`references/host-capabilities.md` — per-host quickstarts, the capability matrix, the install-path matrix and
the after-a-plugin-update line. `python hosts/render_capabilities.py` writes both files; `--check`
byte-compares both and is the CI staleness guard, so a hand-maintained copy of either is a failure.

## Codex ingestion provenance

The ingestion-rule stamp follows the container's Codex pin after inspecting the system
skills in a fresh `CODEX_HOME`. The 2026-12-15 offline initialization of codex 0.177.4
unpacked `imagegen`, `openai-docs`, `review-agent`, `skill-creator`, `skill-installer`,
`create-statusline`, and `match-settings-to-the-task`. Neither `plugin-creator` nor its retired Python validator was present.
`SOURCE_CODEX_VERSION` and `SOURCE_READ_DATE` record this absence check; the source hash
remains the last known validator hash, rather than claiming a fresh read of missing bytes.

## OpenCode version updates

**opencode supports its newest release only, and moving it is one command.** `OpenCodeProvider.min_version`
equals `verified_version`, the newest `@opencode/cli` on npm, and `engines.opencode`,
the package README, the container's `@opencode/cli` pin (`package.json`,
`package-lock.json`, `cli-versions.lock`) and the mock's `--version` name the same
release (`tests/test_opencode_version_pins.py` fails otherwise). Below it the executor refuses (exit 3, naming
`opencode upgrade --major <pin>`); above it one line warns.

`make opencode-latest-check` exits 1 when npm has a newer release; `make opencode-bump VERSION=<x.y.z>`
(`packaging/opencode/bump.py`) re-captures `tests/fixtures/opencode/capture/<v>/`, `auth_list.<v>.json` and
`config_layers.<v>.json` offline from that release ($0, a localhost stub), deletes the previous
captures and rewrites every pin. Tests reach the captures through `tests/opencode_fixtures.py`, so a red
parser test after a bump is the release's change to review, never a reason to re-pin; then
`make e2e-image` and re-seed the opencode row of `tests/container/cli-surface.yaml`.

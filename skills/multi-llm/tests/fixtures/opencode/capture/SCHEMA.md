# opencode capture rig: the containment policies and the parser's streams

Re-captured on every opencode bump, **offline, $0**. The real `opencode run`
binary talks to a localhost chat-completions stub (`stub.py`) configured as a
custom `stub` provider. It runs on a private server (`--standalone`) under a
cleared environment with a scratch HOME/XDG tree, `TMPDIR` inside the scratch
tree, stdin `/dev/null`, `OPENCODE_DISABLE_MODELS_FETCH=1`,
`OPENCODE_DISABLE_AUTOUPDATE=1` and `OPENCODE_DISABLE_PROJECT_CONFIG=1`. No model
was called. Nothing under the user's `~/.config/opencode`,
`~/.local/share/opencode` or `/etc` was read or written, and the user's own
background service was neither asked nor started.

**Versions.** opencode supports its newest release only, and that release is
both `min_version` and `verified_version` (the pin). The committed directory is
the pin's, every case. A bump (`make opencode-bump VERSION=<x.y.z>`, which drives
`run.sh`) captures the new release into `<new version>/` and deletes the old
directory: git history keeps the earlier captures.

Reproduce: `./run.sh [--bin PATH] [--jobs N] [CASE ...]` (a thin wrapper over
`capture.py`), about a minute and a half for every case. The case table is
`capture.py:_cases()`. No `timeout` wrapper is used: every case ends on its own.
`capture.py` kills a run only past a 150 s deadline and records `exit=KILLED`; no
run needed that.

## Files per case (`<version>/CASE.*`)

| File | Content |
|---|---|
| `CASE.jsonl` | stdout of `opencode run --standalone --format json --print-logs --log-level error` |
| `CASE.stderr.txt` | stderr, ANSI colour codes included |
| `CASE.exit.txt` | `exit=N` |
| `CASE.requests.jsonl` | every HTTP request the stub saw: POSTs with `tools` (bool), `child` (bool: a subagent's session), the `role:"tool"` results they carried and the call each one answers |
| `CASE.files.json` | the files the run created, changed or removed in the project, `outside/` and `shared/` |
| `CASE.config.json` | what the case set: argv, env, `OPENCODE_CONFIG_CONTENT`, the global `opencode.json` and the scripted turns |
| `summary.tsv` | one row per case, derived from the files above. `capture.py --summarize-only` rebuilds it without re-running |

**Redaction.** Five things are rewritten: the scratch root becomes `/rig`, the
stub port `PORT`, the invoking user's home `/home/user`, the host name
`rig-host`, and every non-empty `apiKey` `REDACTED` (the rig's own is the
literal `x`). `capture.py` then refuses to finish if the invoking user's home, the user name, the scratch path or the host
name is still present in any file it wrote.

**Reading an outcome.** In `summary.tsv`, `tool_posts` counts the stub requests
that carried tools, `tools` gives each tool call's outcome (`completed`,
`error:blocked` for a policy, `error:denied` for a `deny` rule, `error:rejected`
for an `ask` that `run` answered no, `error:other`), `finish` is the last
`step_finish` reason or the `error` event's type, `retries` counts the `retry`
events and `files` names what `CASE.files.json` holds. `run` prints the tool calls
of its own agent only: a subagent's outcomes are in the `child` requests, and what
either really wrote is in `CASE.files.json`.

## The parser's stream cases

They script whole turns through `stub.py`'s `turns` (one entry per model step:
optional text, tool calls and usage) or make it fail (`fail`).
`OpenCodeProvider`'s parser and classifier are graded on them
(`tests/opencode_fixtures.py` names the files):

| Case | Shape |
|---|---|
| `run_review` | a healthy review turn on `build`: four steps, four tool calls, two text parts, finish `stop` |
| `rejected_turn` | a completed read whose output quotes plan text about rate limits, then a read of `.env` that `run` rejects. The rejection goes back to the model and the turn ends on its answer, exit 0 |
| `question` | the `question` tool, which nobody can answer: an error to the model, the turn goes on |
| `subagent_plan` | a background subagent: `background_wait` events, and the model answers again when it ends |
| `auth_error` | HTTP 401: one `provider.auth` error, no retry |
| `quota_error` | HTTP 429 `insufficient_quota`: one `provider.quota` error, no retry |
| `retry_recovered` | one HTTP 429, then an answer: one `retry` event, exit 0 |
| `retry_exhausted` | HTTP 429 every time: ten `retry` events, then a `provider.rate-limit` error |
| `cut_stream` | a stream cut before its finish chunk, every time: ten retries, `provider.invalid-output` |
| `error_envelope` | HTTP 200 carrying an error body, every time: the same as `cut_stream`, the vendor's sentence lost |
| `no_credential` | a built-in provider with no key: `Model unavailable: …`, no request |
| `invalid_model` | a model the catalog does not carry: the same sentence |
| `invalid_variant` | `#max` on a model that does not offer it: `Variant unavailable for …`, no request |
| `bare_model` | a reference with no provider half: `Invalid model reference: …`, no request |

Every case runs with `HTTP(S)_PROXY` pointed at a closed local port, so any
egress it attempted would die.

## Stream shape

- The top-level `type` is one of `step_start`, `tool_use`, `step_finish`, `text`,
  `reasoning`, `retry`, `background_wait` or `error`. The first five carry a
  `part`, whose `part.type` is `step-start`, `tool`, `step-finish`, `text` or
  `reasoning`. A top-level `reason` never exists; read `part.reason`.
- For a `tool_use` event, `part.state` keys are `status`, `input`, `time`, and
  either `output` (`completed`) or `error` (`error`). A file tool's path is
  `part.state.input.path`.
- `retry` carries `attempt` (the one it waits to make, from 2), `nextRetryAt` and
  `error`. opencode gives a failing request up after eleven attempts, about 85 s,
  and then prints an `error` event and exits 1.
- `error` is `{"type", "message"}`, with `status` and `response.body` when the
  provider answered. The type is opencode's own (`provider.auth`,
  `provider.rate-limit`, `provider.quota`, `provider.no-route`,
  `provider.invalid-request`, `provider.invalid-output`, `unknown`); the message
  is the provider's, or opencode's when no request was made.
- **Blocked by a policy**: `part.state.error` is
  `Blocked by configuration policy`, whatever the action. A call that a rule
  denies too gives the rule's text.
- **Denied by a `deny` rule**: `part.state.error` is
  `Permission denied: <action>`.
- **Rejected (`ask`)**: `part.state.error` starts
  `This non-interactive run cannot ask the user for permission`, and stderr has
  `! permission requested: <action> (<patterns>); auto-rejecting`, with ANSI
  bold/colour around the `!`.

## How rules resolve

A rule is `{action, resource, effect}`. The list is flat and the last rule that
matches both the action and the resource wins; both are wildcards. The order is
opencode's defaults, every config layer's top-level list (lowest precedence
first), then every layer's list for the agent that runs. A subagent runs on its own
agent's rules.

## How policies resolve

A policy is `{action, resource, effect}` too. For a tool the action is `tool.use`
and the resource `<rule action>:<value>`. Policies are checked after the rules, for
every agent, and the last match wins again, but the order of the documents is
turned round: the lower a document's precedence, the later its policies come. An
`allow` lifts an earlier deny and grants nothing.

"The policies" are the adapter's (`opencode.containment_policies`):
`external_directory:*` denied, lifted for `<tmp>/opencode/*` and for
`<data>/opencode/tool-output/*`, and on `plan` `edit:*` denied. `*` in a case name
stands for `plan` and `build`:

| Case | Outcome |
|---|---|
| `ext_default_*`: no content, a read outside the project | **completed**: 2.x allows it by default |
| `ext_block_*`: the policies | blocked, returned to the model |
| `env_default_*` / `env_block_*`: `.env` inside the project, without and with the policies | rejected: opencode's own `ask` |
| `env_example_*`: `.env.example` | completed |
| `builtin_tmp_*`, `builtin_toolout_*`: opencode's own directories, lifted | completed |
| `builtin_toolout_ctrl_*`: control, not lifted | blocked |
| `user_deny_*`: the user's own `external_directory: *: deny`, a read of `<tmp>/opencode` | denied: the lift grants nothing |
| `user_shared_*`: a directory the user allows, lifted, with a deny of theirs below it | the directory is readable, what is below the deny and everything else is denied |
| `user_shared_ctrl_*`: control, not lifted | blocked |
| `hostile_v1_ctrl`, `hostile_v2_ctrl`: a config that allows everything to every agent, in the 1.x and the 2.x spelling, with no policies | the run and its `general` subagent each write inside and outside the project and read outside it |
| `hostile_v1_*`, `hostile_v2_*`: that config with the policies; `inherited_v1_*`, `inherited_v2_*`: the same rules in `OPENCODE_CONFIG_CONTENT` itself | `plan`: nothing is written or read, by the run or its subagent; `build`: both write in the project only |
| `wildcard_*`: a policy that lifts the deny for `***`, `?*`, `**/*` or `/**` | completed: each matches every path |
| `policy_inherited`: a `tool.use` allow of the content's own, before ours and under `experimental` | blocked, for the subagent too |
| `policy_global`, `policy_file`, `policy_project`: one in the global config, the `OPENCODE_CONFIG` file, the project's config | **lifts ours** |
| `project_switch`, `project_switch_undone`: a project policy under `OPENCODE_DISABLE_PROJECT_CONFIG=1`, without and with `OPENCODE_CONFIG_PROJECT_DISABLE=0` | blocked / completed: the second variable wins |
| `content_jsonc`: the content with a comment and trailing commas | blocked: it is read |
| `content_cut`, `content_list`, `content_string`, `content_number`: content that is no JSON object | completed: it is ignored, and the run goes on |
| `write_inside_build`, `write_outside_build`: an edit in and outside the project | made / blocked |
| `write_inside_plan`: a workspace edit on `plan` | refused by the plan agent itself |
| `shell_paths_build`: **the documented limit** | `cd /outside && cat f` is blocked; `cat /outside/f` and `cp f /outside/` run |

A managed `/etc/opencode/opencode.json` outranks everything here. It is
administrator policy, and the rig neither writes nor overrides one.

## The model-free captures beside this directory

`../config_layers.<pin>.json` (`config_layers_capture.py`) is what the config
reader (`opencode._read_config`) is graded on: `GET /api/config` under the same
scratch procedure, no stub needed because the route makes no model call. It has a
case per provider shape (custom with an inline key, keyless, `{env:}` unset and
set, `{file:}`, built-in override with and without a key, in the 1.x and the 2.x
spelling), per layer (a commented `opencode.jsonc`, the project layer with and
without `OPENCODE_DISABLE_PROJECT_CONFIG`, `OPENCODE_CONFIG`, the global
`config.json` 2.x does not read), the user's `external_directory` rules, the
policies of a config file in both spellings, the hermetic environment, and what
`with_policies` makes of an inherited document (JSONC, 1.x, malformed). Each layer
is reduced to its providers, permissions, policies and agents, and every key is a
`sk-canary-not-a-key-<n>` canary.

`../auth_list.<pin>.json` (`auth_list_capture.py`, same procedure) is the
`opencode auth list --format json` output the auth probe is graded on.

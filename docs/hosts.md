<!-- The section below is GENERATED from skills/multi-llm/hosts/capabilities.yaml
     by skills/multi-llm/hosts/render_capabilities.py, between the two markers.
     Edit the YAML and re-render; CI byte-compares this file, so a hand-edit
     inside the markers cannot ship. The README points here; it does not keep a
     second copy of the install recipes. -->

<!-- BEGIN GENERATED: host-install (hosts/render_capabilities.py) -->

# Hosting multi-llm in other harnesses

multi-llm ships as a Claude Code plugin, and it runs unchanged inside `codex` and `opencode` as well. The workflow itself is host-neutral: the instruction core names three capability *verbs* (*spawn subagents*, *ask the user*, *run detached*) and no tool, and one dispatcher command runs every mode. What a host needs is therefore just an **entry shim** — a small file, in that host's own command/skill format, with this skill's absolute path and its `--host` id baked in. `install-host` renders and writes it:

```bash
# from anywhere; SKILL is this skill tree on disk
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host <host> [--global|--project]
```

`SKILL` is either a git checkout of this repository or the plugin install `claude plugin list --json` reports. Set it once — the first of these three that applies to you, not all three. On Windows the shell must be **Git Bash** (see [Prerequisites](../README.md#15-prerequisites)):

```bash
# Set SKILL once - the first of these three that applies to you, not all three.

# 1. You cloned this repository:
SKILL=<checkout>/skills/multi-llm

# 2. You installed the plugin: ask Claude Code where it put it (needs `jq`). Installs of the
#    same plugin coexist per project and per version, and versions older than the dispatcher
#    are still in the cache - so prefer enabled and most-recently-updated, then take the first
#    that actually carries multi_llm.py:
SKILL=$(claude plugin list --json \
  | jq -r 'map(select(.id == "multi-llm@beastlabai")) | sort_by([.enabled, .lastUpdated]) | reverse | .[].installPath' \
  | while IFS= read -r p; do [ -f "$p/skills/multi-llm/multi_llm.py" ] && { echo "$p/skills/multi-llm"; break; }; done)

# 3. Same, but no `jq` on this machine: glob the cache, whose path changes on every update.
#    The marketplace segment is pinned to the one `/plugin install` used in the README - change it if
#    you installed from a fork:
SKILL=$(dirname "$(ls -t ~/.claude/plugins/cache/beastlabai/multi-llm/*/skills/multi-llm/multi_llm.py | head -1)")

# Then install, gated on SKILL: an unresolved SKILL is empty (2) or the current directory (3),
# and either would run install-host against the wrong tree.
if [ -f "$SKILL/multi_llm.py" ]; then
  uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host codex      # add --project to scope it to one repo
  uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host opencode   # add --check to verify an install
else
  echo "no multi-llm skill tree at '$SKILL' - install the plugin, or set SKILL=<checkout>/skills/multi-llm" >&2
fi
```

It writes a **rendered copy** — never a symlink or junction, so nothing here needs symlink privileges on Windows — atomically, then verifies what it wrote and rolls back if the verification fails. `--check` re-runs that verification on its own: shim present (every copy found, in the host's discovery order, naming the one that loads), baked skill-dir prefix still current, rendered shape valid, shim generation current, and `uv` plus the host's runner CLI resolvable.

## Per-host quickstart

**`codex`**

```bash
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host codex            # machine-wide
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host codex --project  # just this repository
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host codex --check    # verify an install
```

Writes `$HOME/.codex/skills/multi-llm/SKILL.md` (`--project`: `.codex/skills/multi-llm/SKILL.md`), then start a new codex session afterwards (it enumerates its commands/skills at session start). Invoke it by name rather than as a slash command — `Use the multi-llm skill with exactly these arguments: <the same arguments the Claude Code skill takes>`. Codex installs this shim as a **skill**, which is model-invoked rather than typed: its composer answers `/multi-llm` with `Unrecognized command`. Unattended is the default on every host but Claude Code, so `--yes` is baked in.

```text
Use the multi-llm skill with exactly these arguments: plans/my-feature.md
Use the multi-llm skill with exactly these arguments: --review-code plans/my-feature.md
```

**`codex` — install via codex-marketplace** — verified

The recommended route on `codex`: two commands in this order, no config file edited by hand, and no baked path that goes stale on an update — the plugin is a copy of the `release` ref, installed where codex resolves it.

**Read this before installing.** The plugin's tool runs the orchestrator from a server codex starts *outside* its own exec sandbox, so the session's `--sandbox` posture does not govern it: installing the plugin gives a codex session a write path it did not have. So under a read-only posture, or one it cannot read, the tool **refuses write-capable modes** before it spawns anything, unless `MULTI_LLM_CODEX_UNSANDBOXED_WRITES=1` is in the environment that starts codex. Despite its name, `MULTI_LLM_CODEX_UNSANDBOXED_WRITES=1` lifts only this tool's own refusal of write-capable modes under a read-only or unreadable session posture. It never lets the codex processes the orchestrator starts write without a sandbox, and it does not change which sandbox they run under: a codex editing job refused because codex's own sandbox cannot start on this host stays refused with it set. Provider CLIs the orchestrator dispatches stay under their own sandboxes.

Install it from the marketplace — two commands, in this order, then start a **new** codex session:

```bash
codex plugin marketplace add beastlabai/multi-llm-plugin --ref release --sparse .agents --sparse packaging/codex
codex plugin add multi-llm@beastlabai
```

Needs codex 0.159.2 or newer. It provides a skill and a model-callable tool, and you invoke it with a `$` mention of the namespaced skill — `$multi-llm:multi-llm <the same arguments the Claude Code skill takes>`; plugins add no slash command, so `/multi-llm` stays unrecognized. If the model ever reworks the arguments, spell it out — `Use the multi-llm:multi-llm skill with exactly these arguments: <args>` — or let the model call the `multi_llm` tool directly.

```text
$multi-llm:multi-llm plans/my-feature.md
$multi-llm:multi-llm --review-code plans/my-feature.md
```

Then configure providers once per repository, in the new session: `$multi-llm:multi-llm --init` writes `<git-root>/.multi-llm/providers.yaml`, outside `$CODEX_HOME`, where no reinstall or upgrade touches it.

Upgrading is a different sequence from the install, because repeating the install is a no-op on a marketplace that is already registered: refresh the marketplace, re-add the plugin from it, then start a **new** codex session:

```bash
codex plugin marketplace upgrade
codex plugin add multi-llm@beastlabai
```

**`opencode`**

```bash
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host opencode            # machine-wide
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host opencode --project  # just this repository
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host opencode --check    # verify an install
```

Writes `$XDG_CONFIG_HOME/opencode/commands/multi-llm.md` (whose `$XDG_CONFIG_HOME` falls back to `~/.config` when unset) (`--project`: `.opencode/commands/multi-llm.md`), then use it, with no reload step: opencode picks the file up by itself, in an open session too. Invoke it as `/multi-llm <the same arguments the Claude Code skill takes>`. Unattended is the default on every host but Claude Code, so `--yes` is baked in.

Headless, with no interactive session, the command is spelled differently: `opencode run --standalone 'Read ~/.config/opencode/commands/multi-llm.md and follow it with these arguments: <args>'`

```text
/multi-llm plans/my-feature.md
/multi-llm --review-code plans/my-feature.md
```

**`opencode` — install via npm** — verified

The recommended route on `opencode`: one config edit, no shell bootstrap, and no baked path that goes stale on an update — the plugin resolves its own location at every startup.

Add it to the host config (`~/.config/opencode/opencode.json`):

```json
{ "plugins": ["opencode-multi-llm@0.1.18"] }
```

Needs opencode 2.6.7 or newer. Keep an exact version in the entry: it never changes by itself, and upgrading is changing it. It provides a slash command and a model-callable tool, and you invoke it as `/multi-llm <the same arguments the Claude Code skill takes>`, or by calling the `multi_llm` tool directly.

Then configure providers once per repository: `/multi-llm --init` writes `<git-root>/.multi-llm/providers.yaml`, outside the package, where no upgrade touches it.

## What differs from Claude Code

Three differences worth knowing on these hosts:

- **Unattended is the default.** Claude Code is the only host with a structured question tool, so the shim bakes in `--yes`: every gate resolves from config and flags instead of prompting you. On the `install-host` file route, `--interactive` opts back into a rendered gate. The package route on `codex` and `opencode` refuses `--interactive` and `-i` instead — it spawns the dispatcher with nothing on its stdin, so the model picker they force could not prompt — and asks you to choose non-interactively: `--models "provider:model,…"` or `--quick`, or `defaults.models` in `providers.yaml`.
- **Subagents are dispatched through a provider CLI** rather than a native task tool, so the default runner is `codex:gpt-6.3-astra` on `codex` and `opencode:opencode/big-pickle` on `opencode` — not a Claude subagent.
- **Headless `opencode` does not expand a slash command.** Use `opencode run --standalone 'Read ~/.config/opencode/commands/multi-llm.md and follow it with these arguments: <args>'`

## Capability matrix

Generated from `skills/multi-llm/hosts/capabilities.yaml` — the same data `install-host` renders a shim from. Every value carries a **provenance**: `verified` means a recorded live run observed it, `documented` means host docs only, `unknown` is the shipping default, and a `documented`-only value never selects the non-conservative path (which is why hosts whose native subagent dispatch is merely documented ship as `executor`).

| Host | Installable | Command format | Args | *spawn subagents* | *ask the user* | *run detached* | Default runner | Reload |
|---|---|---|---|---|---|---|---|---|
| `claude-code` | no (ships with the plugin) | `markdown+frontmatter` | `placeholder` | `native` (`Agent`) — verified | `structured` (`AskUserQuestion`) — verified | `native` (`run_in_background`) — verified | `claude-code:sonnet` | `none` |
| `codex` | yes | `markdown+frontmatter` | `placeholder` | `executor` (`agent`) — documented | `free-text` — documented | `python` — documented | `codex:gpt-6.3-astra` | `new-session` |
| `opencode` | yes | `markdown+frontmatter` | `placeholder` | `executor` (`subagent`) — documented | `free-text` — documented | `required` — verified | `opencode:opencode/big-pickle` | `none` |

## Where the shim goes

One row per host **and scope**, not one path per host. `install-host` writes only the preferred path of the scope you asked for; it *detects and reports* the rest, so an existing install is upgraded rather than silently shadowed. Compatibility locations stay valid inputs and are never written: migrating is re-run `install-host`, then delete the file it names. `~` is `%USERPROFILE%` on Windows and the XDG roots honour `$XDG_CONFIG_HOME`; the tokens below are what the data stores.

| Host | Global (preferred) | Project (preferred) | Compatibility (detected, never written) |
|---|---|---|---|
| `claude-code` | *n/a* — the plugin's own `SKILL.md` | *n/a* | `.claude/skills/multi-llm`, `$HOME/.claude/skills/multi-llm` (non-plugin install) |
| `codex` | `$HOME/.codex/skills/multi-llm` | `.codex/skills/multi-llm` | `$HOME/.codex/prompts/multi-llm.md` |
| `opencode` | `$XDG_CONFIG_HOME/opencode/commands`, `$HOME/.config/opencode/commands` | `.opencode/commands` | `.opencode/command/multi-llm.md`, `$XDG_CONFIG_HOME/opencode/command/multi-llm.md`, `$HOME/.config/opencode/command/multi-llm.md` |

## After a plugin update

A plugin update **changes the skill directory path** — the Claude plugin cache is keyed by commit hash — so every installed shim's baked prefix goes stale. That is the common case, not an edge case, and it is one command:

```bash
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host --check --all   # what moved
uv run --frozen --no-dev --project "$SKILL" -- python "$SKILL/multi_llm.py" install-host --all           # re-render every installed shim
```

Repair is always re-render, never in-place patching, and a re-install with nothing changed is byte-identical and does nothing. A shim you edited by hand is **never** overwritten silently: the install stops and names the file, and `--force` keeps your version as `<shim>.local.bak`. The inverse is `uninstall-host <host> [--global|--project|--all] [--dry-run]`, which removes only files carrying our `multi_llm_shim` block — identified by that block, never by filename.

<!-- END GENERATED: host-install -->

## Codex plugin route

The README has the two install commands. This section has what they don't cover. The route is published: `release` points at the newest promoted `codex-v*` tag (first release `codex-v0.1.0`), and `install-host codex` (the file route above) remains the alternative.

**Floors.** These are published but not enforced, since nothing in the plugin checks them: **codex >= 0.159.2**, **python3 >= 3.9** on `PATH` under that exact name, and **uv** at any version. Neither install command installs dependencies. The first invocation builds the plugin's venv (`pyyaml` alone), which needs the network or a warm uv cache.

```bash
codex --version                     # 0.159.2 or newer
python3 --version && uv --version   # python3 3.9 or newer, under these exact names
```

**Configuration.** Once per repository, in the new session, run *"Use the `multi-llm:multi-llm` skill with exactly these arguments: `--init`"*. It writes `<git-root>/.multi-llm/providers.yaml`, outside `$CODEX_HOME`, where no plugin reinstall or upgrade touches it. Configure through that file, never the copy installed inside the plugin.

**What it runs and what it may write.** The tool starts the orchestrator from a server that Codex launches *outside* its own exec sandbox, so the session's `--sandbox` posture does not govern it. Installing the plugin therefore gives a Codex session a write path it did not have. Under a read-only posture, or one it cannot read, the tool **refuses write-capable modes** before it spawns anything, unless `MULTI_LLM_CODEX_UNSANDBOXED_WRITES=1` is in the environment that starts Codex. Despite its name, `MULTI_LLM_CODEX_UNSANDBOXED_WRITES=1` lifts only this tool's own refusal of write-capable modes under a read-only or unreadable session posture. It never lets the Codex processes the orchestrator starts write without a sandbox, and it does not change which sandbox they run under: a Codex editing job refused because Codex's own sandbox cannot start on this host stays refused with it set. Provider CLIs the orchestrator dispatches stay under their own sandboxes. One session posture does reach them (since 2026-09-30): when the Codex chat itself runs with `danger-full-access`, the tool hands that posture to the orchestrator on each call, and a Codex editing job the plugin's own jail cannot take then runs without a sandbox instead of being refused — never ahead of that jail, and only under `sandbox_fallback: auto` (see [configuration](configuration.md#safety)). **The plugin pre-approves its own tool** (`"default_tools_approval_mode": "approve"` in its `.mcp.json`), so Codex calls it without asking. Without that, a headless `codex exec` under a sandbox refuses the call outright. To be asked before every call, set `default_tools_approval_mode = "prompt"` under `[plugins."multi-llm@beastlabai".mcp_servers.multi_llm]` in `$CODEX_HOME/config.toml` (measured on codex 0.156.1: the call then needs approval again). The install itself is a Git clone and a directory copy with no signature, so you are trusting whoever can move the `release` ref and the workflow that moves it.

| Platform | Status | Prerequisites |
| --- | --- | --- |
| Linux | `verified` — the only platform this route claims | codex >= 0.159.2; `uv` and python3 >= 3.9 on `PATH` |
| macOS | `unmeasured` | codex >= 0.159.2; `uv` and python3 >= 3.9 on `PATH` (the command-line-tools `python3` is 3.9). Caveat: the run starts through a `bash -lc` login shell, which reads `~/.bash_profile` / `~/.profile` and **not** `~/.zprofile` or `~/.zshrc` — keys and `PATH` edits that live only in the zsh files never reach it |
| Windows | `unsupported for the tool route` — `python3` is usually absent under that name, so the plugin's server never starts and the tool never lists. Use `install-host codex` (the file route) instead | codex >= 0.159.2; `uv`; python3 >= 3.9 **under that exact name**; **plus Git Bash (or another POSIX `bash`) on `PATH`, or beside a `git` that is — a hard prerequisite** (WSL's `System32\bash.exe` does not count): without it the tool refuses with a missing-`bash` error naming the `PATH` it searched, rather than running without a login shell |

**Provider keys go in the file your login shell reads.** Codex starts the plugin's server with a stripped environment, so a key exported only in the terminal you launched Codex from never reaches the run. Put `export OPENROUTER_API_KEY=…` (and whatever else your providers read) in `~/.profile` or `~/.bash_profile`, not `~/.bashrc`, and on macOS not `~/.zprofile`. Do not edit the installed `.mcp.json` to pass keys: the next `codex plugin add` replaces it wholesale. When a key does not arrive, the `environment` block in the tool result (`login_shell`, `profile_shell`) says which startup file was read.

**When it does nothing.** Suppose the new session does not know the skill, or knows the skill but has no tool. Run these:

```bash
codex plugin list             # multi-llm@beastlabai — look at `enabled`; no entry means removed
codex mcp get multi_llm       # the server codex tried to start; python3 must be on PATH
python3 --version             # if this fails the server never started, and that is the whole story
```

`codex doctor` does not see plugin servers, so it cannot diagnose any of this.

**Upgrade:** run `codex plugin marketplace upgrade`, then `codex plugin add multi-llm@beastlabai`, then start a new session. Re-running the install's first command does nothing on a marketplace that is already added. **Coming from the file route:** remove the shim with `uninstall-host codex --global`, the counterpart of `install-host`. Otherwise both skills stay advertised (`install-host codex --check` warns when they are). **Uninstall:** `codex plugin remove multi-llm@beastlabai`. Your `.multi-llm/providers.yaml` is not touched. The plugin's own page is [`packaging/codex/README.md`](../packaging/codex/README.md).

## OpenCode 2

multi-llm needs **opencode 2.6.7 or newer**, as the host you type `/multi-llm` in and as a reviewer. Each multi-llm release supports the OpenCode release that was newest when it was cut. An older one is refused with the upgrade command; a newer one runs with a one-line warning.

### Moving from OpenCode 1.x

1. **Upgrade:** `opencode upgrade --major`. A plain `opencode upgrade` stays on 1.x.
2. **Rename `config.json`.** OpenCode 1.x also read `~/.config/opencode/config.json`. OpenCode 2 reads only `opencode.json` and `opencode.jsonc`, and says nothing about the other file, so your providers and models are simply missing. `multi_llm.py doctor`, `--init` and `install-host opencode --check` tell you when you have one.
3. **Remove the old plugin entry.** `opencode-multi-llm` 0.1.17 and older are plugins for 1.x, and OpenCode 2 does not load them. Delete the entry from the `plugin` list of your OpenCode config.
4. **Install the version for OpenCode 2:** add [the npm package](#opencode-npm-route) to the `plugins` list. If you use the command file instead, run `install-host opencode` again ([above](#per-host-quickstart)).

`opencode plugin list` shows which plugins OpenCode loaded: a `-` in the ID column means that one did not load.

### What to expect

- **An effort is part of the model.** `opencode:openai/gpt-6.2-sol:high` is sent as `openai/gpt-6.2-sol#high`. OpenCode 2 refuses an effort the model does not offer, so that one reviewer fails, within seconds, with OpenCode's own sentence. OpenCode 1.x ignored it.
- **multi-llm never uses your OpenCode background service.** OpenCode 2 runs sessions in one shared service per user, which keeps the environment it was started with. multi-llm always passes `--standalone`, which gives each reviewer a private server that ends with it. Credentials therefore come from the environment multi-llm runs in, or from OpenCode's own store (`opencode auth login`).
- **What a reviewer may touch.** OpenCode 2 lets a model read and edit files outside the project unless something says no, so multi-llm adds OpenCode policies to every reviewer and writer it starts: no files outside the project, and no edits at all for a read-only one. No permission rule of yours can undo them, for the agent or for a subagent it starts, and they undo none of yours. A run that keeps your OpenCode config (a write run, or any run under [`hermetic: off`](configuration.md#opencode-keys)) can still use an outside directory that your `external_directory` rules allow by name; a rule that allows every directory (`*`) opens nothing. A `tool.use` *policy* that allows tools in one of your config files or the project's does outrank multi-llm's, and you get a warning.
- **The limit of those policies.** They bind OpenCode's read, edit and write tools. For a shell command OpenCode 2 checks only the directory it runs in and `cd` targets, so `cat`, `cp` or `rm` with an outside path still runs (1.x refused it). **OpenCode does not confine a write run to your project.** Use another runner, or a container, where that matters.
- **Progress looks plainer.** OpenCode 2 gives a plugin no pop-up messages and no title on the tool line. The progress and the result are in the tool's output.

### OpenCode in scripts

`opencode run "/multi-llm …"` does not work: OpenCode 2 expands a slash command only in the terminal UI and over its HTTP API, `run` sends the text to the model as it is, and `run --command` is gone. Ask for the command file by name instead, in single quotes because the arguments may hold double ones:

```bash
opencode run --standalone 'Read ~/.config/opencode/commands/multi-llm.md and follow it with these arguments: --review-plan "plans/my plan.md"'
```

With the plugin loaded, name the tool: `Call the multi_llm tool with …`. To run the real command, use the API on a server of your own:

```bash
export OPENCODE_PASSWORD=$(openssl rand -hex 16)
opencode serve --port 4097 & server=$!
api() { opencode api --server http://127.0.0.1:4097 "$@"; }
sleep 5
id=$(api POST /api/session --data "{\"location\":{\"directory\":\"$PWD\"}}" | jq -r .data.id)
api POST "/api/session/$id/command" --data '{"name":"multi-llm","text":"--review-plan plans/my-feature.md"}'
api POST "/api/experimental/session/$id/wait"     # returns when the agent stops
kill $server
```

## OpenCode npm route

The README has the install steps; this section covers what they don't. The route is published: [`opencode-multi-llm`](https://www.npmjs.com/package/opencode-multi-llm) is on npm, and 0.1.18 is its first version for OpenCode 2. Every version up to 0.1.17 is a plugin for OpenCode 1.x, and OpenCode 2 refuses to load it. `install-host opencode`, the file route above, remains the alternative.

**Floors.**
- **opencode 2.6.7 or newer.** OpenCode 2 does not enforce the package's `engines` field; multi-llm's own version check refuses an older one.
- **`uv` on `PATH`,** any version. It supplies Python 3.10 or newer itself.
- **Platforms.** Linux is verified: 0.1.18 was installed from npm into a fresh container and checked on opencode 2.6.7. macOS and Windows are untested on this route.

**First run.** The first start after an install or a version change downloads the package from npm. The first `/multi-llm` after that builds the package's Python environment. Both need the network; the second can use a warm `~/.cache/uv` instead.

**Upgrade.** Change the pinned version and run `opencode service restart`. Pin a version this page or npm names: one that does not exist on npm is not installed, and OpenCode does not say so.

**Local build: name the directory, never the `.tgz`.** `make opencode-package` in a checkout builds the package into `packaging/opencode/`. Add that **directory** (or a `file://` URL of it) to `~/.config/opencode/opencode.json`:

```json
{ "plugins": ["/abs/path/to/packaging/opencode"] }
```

After building again, run `opencode service restart`.

**Checking that it loaded.** `opencode plugin list` prints `multi-llm` in the ID column. A `-` there means the package was found and did not load, most often because it is a version for 1.x. Right after a restart the list is empty while OpenCode is still loading, so run it again after about 15 seconds. If there is still no line, it was not installed: npm has no such version, or the first start had no network.

**One route at a time.** A `multi-llm.md` command file hides the plugin's `/multi-llm`: the file runs, the plugin's command does not, and OpenCode does not say so. The `multi_llm` tool stays available. `install-host opencode --check` reports it. To use the plugin, run `uninstall-host opencode`.

**Configuration.** Once per repository, run `/multi-llm --init`. It writes `<git-root>/.multi-llm/providers.yaml`, outside the package, where no upgrade touches it.

**Uninstall.** Delete the entry from the `plugins` list. Your `.multi-llm/providers.yaml` is not touched. The installed copy stays in `~/.cache/opencode/npm/` until you delete it. The old 1.x downloads in `~/.cache/opencode/packages/` are not used by OpenCode 2 and can be deleted.

**A `0.0.0-stage` version on npm** is npm's own placeholder from the package's first publish, not a release. Never pin it.

The package's own page is [on npm](https://www.npmjs.com/package/opencode-multi-llm). [Its source in this repository](../packaging/opencode/README.md) describes the next release, and can name a version npm does not have yet.

## Linux sandboxed CLIs

Two provider CLIs put an OS sandbox between the model and the filesystem, and both use bubblewrap: `codex` (`--sandbox workspace-write`) and `muse` (its shell sandbox, which multi-llm now turns off with `--disable-sandbox`). On a stock Ubuntu 24.04 (`kernel.apparmor_restrict_unprivileged_userns = 1`, AppArmor 4.0) bubblewrap cannot create the user namespace it needs, so every sandboxed write dies before the model is reached — this is a property of the **machine**, not of any provider, and it is the same on every host that runs the CLI. Measured from a plain shell:

```
$ bwrap --ro-bind / / --dev /dev --unshare-net -- /bin/true
bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted
$ bwrap --ro-bind / / --dev /dev -- /bin/true
bwrap: setting up uid map: Permission denied
$ unshare -rn /bin/true
unshare: write failed /proc/self/uid_map: Operation not permitted
```

`multi_llm.py doctor` detects it (exit 3, naming the `bwrap:` line) and the executor refuses an edit-capable `codex` dispatch that no fallback rung takes before it starts (`sandbox_unavailable`, rung 1), leading with the way out that needs no change to the machine: a `driver.subagent_runner` that is not Codex. The system-level fix is one AppArmor profile of the shape Ubuntu already ships for chrome/Discord/1password, installed with sudo — the plugin prints it and never applies it:

```
# /etc/apparmor.d/bwrap
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,

  # Site-specific additions and overrides. See local/README for details.
  include if exists <local/bwrap>
}
```

then `sudo apparmor_parser -r /etc/apparmor.d/bwrap`. That grants the right to `/usr/bin/bwrap` alone; `sysctl kernel.apparmor_restrict_unprivileged_userns=0` also works but loosens every binary on the machine and is not recommended. Reviews are unaffected either way — the fan-out asks codex for its array on stdout rather than for a sandboxed file write, and without the repair codex's read-only phases take the `providers.codex.sandbox_fallback` ladder (codex's own landlock rung first, retired from codex 0.156.1; then, since 2026-09-30, the plugin's own Landlock jail, which stops stray writes, not the model; `danger-full-access` last; see [configuration](configuration.md#the-plugins-landlock-jail)). Of the write phases, only `apply-suggestions` and `apply-task-suggestions` run without this profile — on that jail, under `sandbox_fallback: auto` alone, writing only the plan file or the tasks directory, with the network not confined. For `apply-code-fixes` and `implement`, and for codex's own `workspace-write` boundary with its confined network, this profile remains the fix (a runner that is not Codex is the other way out); where the plugin's jail probes ok, `doctor` heads it as a system-level alternative. `grok`'s workspace-trust gate (`grok inspect` → `Project trusted: no`, dispatched with `--always-approve` and no trust flag) is an open question: whether it blocks a headless write is unmeasured, and `doctor` prints `trust: untested` for it until it is.

---

Back to the [README](../README.md) · [Providers](providers.md) · [Per-project configuration](configuration.md)

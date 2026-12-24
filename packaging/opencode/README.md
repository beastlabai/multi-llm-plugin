# opencode-multi-llm

Run multi-LLM plan reviews, task generation, implementation and code reviews from
inside OpenCode — several LLM CLIs in parallel, driven by one command.

## Install

Requires **OpenCode 2.6.7 or newer** and [uv](https://docs.astral.sh/uv/). Each
release of this package supports the OpenCode release that was newest when it was
cut. It does not load in OpenCode 1.x, and OpenCode 2 does not load the versions
made for 1.x.

Add the plugin to your OpenCode config, `~/.config/opencode/opencode.json`:

```json
{ "plugins": ["opencode-multi-llm@0.1.19"] }
```

Then `/multi-llm plans/my-feature.md` in a session.

**Keep the exact version.** It never changes by itself: upgrading means changing
the number. A bare name stays on the version it first installed until
`opencode plugin update`; `@latest` and a range are checked at every start and
once a day, and move without asking.

**OpenCode 2 reads only `opencode.json` and `opencode.jsonc`.** If your config is
still in `~/.config/opencode/config.json`, which 1.x also read, rename it, or
nothing in it is in force.

Supported on **Linux**. Windows and macOS are untested on this route (see
*Caveats*). The first start after an install or a version change, and the first
tool call after it, need the network (see *First run*).

### Installing a local build: a directory, never the `.tgz`

To run a build of your own, name the built package **directory**:

```json
{ "plugins": ["/abs/path/to/packaging/opencode"] }
```

A `file://` URL of the same directory works too. OpenCode loads directories, not
archives, so extract a tarball first. After building again, run
`opencode service restart`.

## First run

**The first `/multi-llm` after an install or an upgrade needs network, or a warm
`~/.cache/uv`.** Two downloads happen, at two different moments:

1. **At startup**, OpenCode fetches the package from npm, once per exact version.
2. **At the first tool call.** Every `/multi-llm` has the model call the
   plugin's `multi_llm` tool, and the first call runs the packaged Python through
   `uv run --frozen --no-dev`. That installs the runtime dependencies (only
   `pyyaml`) into a venv inside the installed package. If the machine has no
   Python 3.10 or newer, uv downloads one first.

After that the route works offline. This is the difference between "the first
`/multi-llm` is slow, or fails behind a proxy" and "the plugin is broken".

Each installed version pays for its own venv, and the old one is never reclaimed
— see *Uninstalling* below.

## Using it from a script

`opencode run "/multi-llm …"` sends that text to the model as it is: `run` does
not expand slash commands. Ask for the tool by name instead:

```bash
opencode run --standalone 'Call the multi_llm tool with mode review-plan and plan plans/my-feature.md'
```

## Troubleshooting

### `/multi-llm` does not exist

```bash
opencode plugin list
```

`multi-llm` in the ID column means the plugin loaded. A `-` there means OpenCode
found the package and could not load it, most often because it is a version for
1.x. Right after a restart the list is empty while OpenCode is still loading, so
run it again after about 15 seconds. If there is still no line, it was not
installed: the version does not exist on npm, or the first start had no network. The exit code of `opencode run` is 0
either way.

### `/multi-llm` runs something else

A command file of the same name hides the plugin's command, and OpenCode does not
say so. That is `multi-llm.md` in `commands/` or `command/`, under
`~/.config/opencode/` or a project's `.opencode/`: what `install-host opencode`
writes. Delete it to use the plugin. The `multi_llm` tool works in both cases.

### Starting over

OpenCode keeps each version in a directory of its own. Delete it while you are
online, then start OpenCode again to install that version afresh:

```bash
rm -rf ~/.cache/opencode/npm/opencode-multi-llm@0.1.19
opencode service restart
```

### `ModuleNotFoundError: No module named 'yaml'`

You set `MULTI_LLM_UV_RUN_ARGS` to something containing `--no-sync` against a
tree whose venv was never built. See the next section — that is not a bug in the
plugin, and uv reports no error of its own.

## `MULTI_LLM_UV_RUN_ARGS`

Overrides the flags passed to `uv run`. The default is `--frozen --no-dev`.

**It replaces the list; it never appends.** That is what makes `--no-sync`
expressible at all — appended, it would sit beside the very sync you are trying
to suppress. Unset, empty or whitespace-only means the default. It is split on
whitespace with no quote processing and no shell.

Because it replaces, **it can legitimately drop `--no-dev`**, and that is the one
documented way back into a first run that installs 17 packages instead of one,
and into an offline posture that fails on a test-only dependency.

Two failure signatures, which look nothing alike:

- `--no-sync` **against a tree with no venv**: uv creates an empty environment,
  runs against it anyway, and the dispatcher dies with `ModuleNotFoundError: No
  module named 'yaml'` at exit 1. No uv-level error at all, and the empty venv
  persists so every later run repeats it. `--no-sync` is correct only against a
  venv something else already built — a container image, a pre-warmed lane —
  and never on a first run.
- **The offline default**: fails *inside* uv at the download step, with
  `Network connectivity is disabled, but the requested data wasn't found in the
  cache for: pyyaml==6.0.3`.

## Uninstalling

Delete the entry from the `plugins` list. That is all this package ever
writes to: no command file, nothing else under `~/.config/opencode/`.

The installed copy stays in `~/.cache/opencode/npm/` until you delete it.

## Caveats

**Windows is untested on this route.** The uv probe carries the two `.exe`
locations the official Windows installer creates, and paths are composed with
Node's `path` module, so the spelling is right — but nothing downstream of that
probe has been measured on Windows: argv spawning, `~` expansion, the
backslash-separated skill directory travelling into `--project` and every Python
path argument, the detached worker's process-group signalling, and where OpenCode
roots its cache. macOS is in the same position. This release is validated on
Linux.

**Stream parsing is best-effort above opencode 2.6.7.** The shipped parser
fixtures were captured from that release. On a newer OpenCode a run prints one
warning line, and output that does not match the captured shapes degrades to a
best-effort read rather than failing.

**OpenCode does not confine a write run.** multi-llm denies the runs it starts
every file outside the project, but OpenCode 2 applies that rule to its own file
tools only: a shell command such as `cp` or `rm` with an outside path still runs.

**No pop-ups and no title on the tool line.** OpenCode 2 offers a plugin neither.
Progress and results are in the tool's output.

## License

MIT — see `LICENSE`.

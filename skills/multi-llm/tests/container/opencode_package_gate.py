"""Row 8 of plans/opencode-plugin-publish.md: the INSTALLED opencode package, offline.

The in-container half of the five `opencode-package-gate-*` rows. The host-side
half — the graders, the `gate-grader.json` each bundle carries, and the record —
is `tests/test_container_opencode_package_gate.py`. This file decides nothing:
it drives, measures and writes evidence, exactly as the codex package probes do.

WHAT IS UNDER TEST, AND WHAT IS NOT. The package route as a user installs it:
opencode's own config declares `plugins: ["/opt/mllm/opencode-plugin"]` (the
payload Dockerfile §10b staged), opencode loads it, the plugin registers
`/multi-llm` and the `multi_llm` tool, and the tool composes, launches
and supervises the dispatcher **from the payload's own skill tree**. No file
shim is staged, and `/opt/mllm/skill` — the checkout copy every other row runs —
is never the dispatcher here; a grader that found it would fail the row.

THE HOST'S MODEL IS A SCRIPT, NOT A MODEL. A second stub, on its own port,
answers the host's turn with ONE `multi_llm` call carrying the scenario's
arguments (`scripted_tool_call`, chat surface), and the turn carrying the tool's
result with a fixed terminal line. That grades the mechanism — the plugin's
argv, the detach claim, the supervision loop, the abort — and can never evidence
a model choosing the tool, which is not this row's question. The fan-out the
dispatcher runs is the provider lane's own: `opencode:stub/stub-model` through
`/opt/mllm/bin`, answered by the row's main stub with `container_full_chain.yaml`.

THE HOST PROVIDER IS NOT CALLED `stub`, deliberately. The fan-out's
`opencode:stub/stub-model` dispatch is hermetic, and `OpenCodeProvider` refuses a
slot whose provider is "defined only in your own opencode config" — the HOST's
config, `$HOME/.config/opencode/opencode.json`, is that config here. A host provider named `stub` fails the fan-out with exactly that
refusal. So the host's provider is `hoststub`, and the fan-out resolves the way
it does on every provider-lane row.

The prompt is the command a user types, run through opencode's own API: a
private `opencode serve`, one session, `POST /api/session/<id>/command` with the
argument text (`opencode_session.py`, the request opencode's interfaces make;
`opencode run` cannot run a slash command). The plugin's command then submits
the typed arguments, a blank line and the payload's own instructions, and the
host stub's fact probe records that this is what reached the model.

One rig accommodation, recorded in the row's evidence rather than hidden. A run
that finishes inside one `status --wait` has no non-terminal poll to supervise
and nothing to abort, so the fan-out's provider ANSWERS slowly: the row's main
stub holds each completion request (`stub_server.py --hold`) until the hold ends
or is lifted. The delay is in the fake provider, never before the real CLI
starts, so what the cancellation row aborts is a real provider turn: an
`opencode run --standalone` client AND the private server it started, which is
in a session of its own and out of reach of a process-group kill. Both are
identified by pid and start time before the abort, and must be gone after it.

THE ABORT IS OPENCODE'S OWN: `POST /api/session/<id>/interrupt`, the request its
interfaces make when the user presses the interrupt key. opencode gives a tool
about 5 s after that and records what it returned; later than that the call reads
"Tool execution interrupted" and the return is lost (measured on 2.6.7). The
plugin's stop report (the run id, the log, whether the abort was confirmed) is
read from that recorded call, so a report that comes too late fails the row, as
it would fail a user.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

try:
    import opencode_session
except ImportError:  # the suite imports this package from the repository
    from . import opencode_session

#: The five row-8 scenarios, as the `--probe` words the harness passes. The row
#: ids are the release-gate contract's (`opencode-package-gate-<scenario>`).
GATE_PROBES = ("gate-init-status", "gate-detach", "gate-supervision",
               "gate-completion", "gate-cancellation")

#: The three rows that run the same detached flow, each graded on its own aspect.
DETACHED_PROBES = ("gate-detach", "gate-supervision", "gate-completion")

#: The host's own provider and model, served by the HOST stub. Not `stub`: see
#: the module docstring.
HOST_PROVIDER = "hoststub"
HOST_MODEL = f"{HOST_PROVIDER}/stub-model"
#: Not 8097 (the codex scripted legs), 8098 (codex anchor), 8099 (the row's main
#: stub), nor a port `stub_server.LOCAL_MODEL_PROBE_PORTS` refuses.
HOST_STUB_PORT = 8096

PLAN_REL = "plans/auth-feature.md"
QUESTION = "What does this plan change?"
#: `progress.poll_s`'s floor (`run_status.WAIT_POLL_INTERVAL_S`), so each
#: `status --wait` returns within seconds and a run of SLOW_PROVIDER_S spans
#: several of them.
POLL_S = 5
#: How long the fan-out's provider holds each answer. Two-plus polls on the
#: detached rows; on the cancellation row, longer than the row ever lives.
PROVIDER_HOLD_S = {"detached": 12, "cancellation": 900}

#: The title rule every opencode turn needs (session-title generator), as the
#: chain scenario words it.
TITLE_PATTERN = "You name conversations so the user can find them later"


class GateContext:
    """What the entrypoint hands this leg: its paths and three of its helpers.

    Passed in rather than imported, because `entrypoint.py` runs as `__main__`
    in the image and an `import entrypoint` here would load a second copy.
    """

    def __init__(self, *, out: Path, home: Path, workspace: Path, real_dir: Path,
                 plugin_dir: Path, plan: Path, stub_cls, log, census,
                 plan_output_dir, hold_file: Path):
        self.out = out
        self.home = home
        self.workspace = workspace
        self.real_dir = real_dir
        self.plugin_dir = plugin_dir
        self.skill_dir = plugin_dir / "skills" / "multi-llm"
        self.plan = plan
        self.stub_cls = stub_cls
        self.log = log
        self.census = census
        self.plan_output_dir = plan_output_dir
        #: The main stub's `--hold` file: the seconds it holds each answer.
        self.hold_file = hold_file


# --------------------------------------------------------------------------- #
# The process table — `/proc`, with the session id, sampled on a thread
# --------------------------------------------------------------------------- #

def process_rows() -> list[dict]:
    """Every process: pid, ppid, pgid, sid, state, start time and argv."""
    rows = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            line = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            head, _, tail = line.rpartition(")")
            fields = tail.split()
            raw = (entry / "cmdline").read_bytes()
        except (OSError, IndexError):
            continue
        try:
            row = {"pid": int(entry.name), "state": fields[0],
                   "ppid": int(fields[1]), "pgid": int(fields[2]),
                   "sid": int(fields[3]), "start": int(fields[19])}
        except (IndexError, ValueError):
            continue
        args = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
        # A zombie has no cmdline left; its comm is all that names it.
        row["args"] = (args or f"[{head.split('(', 1)[-1]}]")[:600]
        rows.append(row)
    return sorted(rows, key=lambda r: r["pid"])


def ps_snapshot(out: Path, name: str) -> str:
    """The literal `ps -eo pid,ppid,pgid,sid,stat,args` table, kept in the bundle."""
    try:
        done = subprocess.run(["ps", "-eo", "pid,ppid,pgid,sid,stat,args"],
                              capture_output=True, text=True, timeout=20)
        text = done.stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        text = f"ps unavailable: {exc}\n"
    path = out / f"gate-ps-{name}.txt"
    path.write_text(text, encoding="utf-8")
    return path.name


def ancestry(parent: dict[int, int], pid: int) -> list[int]:
    """`pid`'s ppid chain in ONE process table, nearest first, up to init."""
    chain, seen = [], set()
    current = parent.get(pid)
    while current and current not in seen:
        seen.add(current)
        chain.append(current)
        current = parent.get(current)
    return chain


class Sampler:
    """Samples `/proc` every `interval` seconds for the whole leg.

    Keeps one entry per process (keyed by pid AND start time, so a reused pid is
    a different process), with when it was first and last seen relative to the
    sampler's start. The literal `ps` table is also kept at the moment the
    detached worker is first seen — the "while it runs" evidence scenario 2 asks
    for — and at whatever moments the leg names.

    A detached worker's process (`--internal-worker` in its argv) also carries
    its ancestry as EACH sample saw it: `ancestors_seen`, the union of its ppid
    chains, each read from that sample's own table, over every sample it was
    alive in; `first_chain`, the chain at its first sighting; and
    `samples_alive`, how many samples those were.
    The first and the latest ppid alone cannot say the worker was never inside
    opencode's tree: once the double spawn's intermediate exits, the latest
    chain stops at init, whatever it was before.
    """

    def __init__(self, out: Path, interval: float = 0.1):
        self.out = out
        self.interval = interval
        self.started = time.time()
        self.seen: dict[str, dict] = {}
        self.snapshots: dict[str, str] = {}
        self.samples = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.sample()
            self._stop.wait(self.interval)

    def sample(self) -> list[dict]:
        rows = process_rows()
        now = round(time.time() - self.started, 3)
        parent = {row["pid"]: row["ppid"] for row in rows}
        worker_new = False
        with self._lock:
            self.samples += 1
            for row in rows:
                key = f"{row['pid']}:{row['start']}"
                entry = self.seen.get(key)
                if entry is None:
                    # `first_ppid` survives a reparent: an orphan's ppid turns
                    # to 1 when its parent dies, and the grader follows the
                    # parent it was STARTED under to find the worker's tree.
                    entry = dict(row, first_seen=now, first_ppid=row["ppid"])
                    self.seen[key] = entry
                    worker_new = worker_new or "--internal-worker" in row["args"]
                entry.update(state=row["state"], ppid=row["ppid"],
                             pgid=row["pgid"], sid=row["sid"], last_seen=now)
                if row["state"] != "Z":
                    entry["last_alive"] = now
                    if "--internal-worker" in row["args"]:
                        chain = ancestry(parent, row["pid"])
                        entry["samples_alive"] = entry.get("samples_alive", 0) + 1
                        entry.setdefault("first_chain", chain)
                        entry["ancestors_seen"] = sorted(
                            set(entry.get("ancestors_seen") or []) | set(chain))
        if worker_new and "worker-live" not in self.snapshots:
            self.snapshot("worker-live")
        return rows

    def snapshot(self, name: str) -> None:
        self.snapshots[name] = ps_snapshot(self.out, name)

    def __enter__(self) -> "Sampler":
        self.sample()
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(5)
        self.sample()

    def processes(self) -> list[dict]:
        with self._lock:
            return sorted(self.seen.values(),
                          key=lambda e: (e["first_seen"], e["pid"]))

    def write(self, name: str = "gate-processes.json") -> str:
        (self.out / name).write_text(json.dumps({
            "interval_s": self.interval,
            "samples": self.samples,
            "snapshots": self.snapshots,
            "processes": self.processes(),
        }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return name


class WorkspaceWatch:
    """Censuses the workspace every `interval` seconds for a whole leg, as a union.

    The hashed census that brackets a leg (`ctx.census()` before and after) sees
    the two ends only: a file created and removed inside the leg, or changed and
    put back, is invisible to it. This one stats every file — size and mtime,
    never contents, so it is cheap enough to repeat — and keeps every path that
    was ever created, changed or removed against the census it started from.
    Something that lived less than one interval can still slip between two
    censuses; the hashed pair stays beside it for what lands for good.

    Its scope is recorded with what it saw, because it is narrower than
    "everything the leg wrote": the workspace only, `.git/` aside exactly as the
    hashed census leaves it. `$HOME` and `/tmp` are tmpfs mounts of their own,
    outside the workspace, and are not watched. Bounded at `limit` files per
    census; a census that hit the bound says so instead of passing for complete.
    """

    def __init__(self, root: Path, *, home: Path | None = None,
                 interval: float = 0.25, limit: int = 5000):
        self.root = root
        self.home = home
        self.interval = interval
        self.limit = limit
        self.started = time.time()
        self.baseline: dict[str, tuple[int, int]] = {}
        self.touched: dict[str, dict] = {}
        self.censuses = 0
        self.truncated = False
        self._latest: dict[str, tuple[int, int]] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _census(self) -> dict[str, tuple[int, int]]:
        found: dict[str, tuple[int, int]] = {}
        for directory, subdirs, files in os.walk(self.root):
            subdirs[:] = [name for name in subdirs if name != ".git"]
            for name in files:
                path = os.path.join(directory, name)
                try:
                    info = os.stat(path)
                except OSError:
                    continue  # removed between the listing and the stat
                if not stat.S_ISREG(info.st_mode):
                    continue
                if len(found) >= self.limit:
                    self.truncated = True
                    return found
                found[os.path.relpath(path, self.root)] = (info.st_size,
                                                          info.st_mtime_ns)
        return found

    def census(self) -> None:
        current = self._census()
        now = round(time.time() - self.started, 3)
        self.censuses += 1
        if self.censuses == 1:
            self.baseline = current
        for name in set(self.baseline) | set(current):
            before, after = self.baseline.get(name), current.get(name)
            if before == after:
                continue
            kind = ("created" if before is None else
                    "removed" if after is None else "changed")
            entry = self.touched.setdefault(name, {"first_seen": now, "kinds": []})
            if kind not in entry["kinds"]:
                entry["kinds"].append(kind)
        self._latest = current

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.census()

    def __enter__(self) -> "WorkspaceWatch":
        self.census()
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(10)
        self.census()

    def summary(self) -> dict:
        return {
            "scope": "workspace",
            "root": str(self.root),
            "excluded": [".git/"],
            "not_watched": {"home": str(self.home) if self.home else None,
                            "tmp": "/tmp",
                            "why": "separate tmpfs mounts, outside the workspace"},
            "interval_s": self.interval,
            "censuses": self.censuses,
            "files_at_start": len(self.baseline),
            "truncated": self.truncated,
            "touched": {name: dict(entry, present_at_end=name in self._latest)
                        for name, entry in sorted(self.touched.items())},
        }


class AbortWatch:
    """The moment the tool's `status --abort --run-id <id>` starts, and the run then.

    Scenario 5 asks whether the tool aborted a run that was still RUNNING. The
    dispatcher's exit 2 (`nothing-to-do`) is its answer for a run that was
    already terminal, and a worker killed inside opencode's own process domain
    records `aborted` through its own SIGTERM handler before any abort reaches
    it. So from just before the session abort is sent, this thread scans the
    process table every `interval` seconds; on the first sight of the tool's
    abort — a direct child of the host's `opencode serve` whose argv carries `--abort` and
    `--run-id <id>` — it keeps, from that same scan, every process of the claimed
    worker, and then reads the run's record as it stood. The abort's own
    interpreter takes ~0.2 s to reach its kill (measured: 0.28 s from the uv
    wrapper's start to its exit, 2026-10-25), so the reading lands first.
    """

    def __init__(self, ctx: "GateContext", serve_pid: int, run_id: str, *,
                 interval: float = 0.02, timeout: float = 120.0):
        self.ctx = ctx
        self.serve_pid = serve_pid
        self.run_id = run_id
        self.interval = interval
        self.timeout = timeout
        self.started: float | None = None
        self.scans = 0
        self.seen: dict | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        deadline = self.started + self.timeout
        wanted = f" --run-id {self.run_id}"
        while not self._stop.is_set() and time.time() < deadline:
            rows = process_rows()
            self.scans += 1
            abort = next((r for r in rows if r["ppid"] == self.serve_pid
                          and " --abort" in r["args"] and wanted in r["args"]), None)
            if abort is not None:
                at = round(time.time() - self.started, 3)
                workers = [{k: r[k] for k in ("pid", "ppid", "pgid", "sid", "state")}
                           for r in rows if "--internal-worker" in r["args"]
                           and f"--internal-run-id {self.run_id}" in r["args"]]
                run = next((r["run"] for r in run_records(self.ctx)
                            if r["run"].get("run_id") == self.run_id), None)
                self.seen = {"at_s": at, "scans": self.scans,
                             "abort": {k: abort[k] for k in ("pid", "ppid", "args")},
                             "workers": workers, "run": run}
                return
            self._stop.wait(self.interval)

    def start(self) -> None:
        """Just before the session abort is sent; `at_s` counts from here."""
        self.started = time.time()
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(10)

    def result(self) -> dict:
        return {"interval_s": self.interval, "scans": self.scans,
                "seen": self.seen is not None, **(self.seen or {})}


# --------------------------------------------------------------------------- #
# Wiring: the host's config, the payload's own command, the held provider
# --------------------------------------------------------------------------- #

def expected_command(plugin_dir: Path) -> dict:
    """What the payload's `/multi-llm` submits after the typed arguments.

    `dist/command.md`, every `{SKILL_DIR}` resolved to the payload's own skill
    tree, split at its frontmatter. Recomputed from the INSTALLED bytes, so a
    prompt that carries it can only have come from this payload's command.
    """
    skill_dir = plugin_dir / "skills" / "multi-llm"
    raw = (plugin_dir / "dist" / "command.md").read_text(encoding="utf-8")
    body = raw.replace("{SKILL_DIR}", str(skill_dir))
    match = re.match(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$", body)
    if not match:
        return {"instructions": body.strip(), "description": "",
                "skill_dir": str(skill_dir)}
    described = re.search(r"^description:\s*(.*)$", match.group(1), re.M)
    description = described.group(1).strip() if described else ""
    if len(description) >= 2 and description[0] == description[-1] and \
            description[0] in "\"'":
        description = description[1:-1]
    return {"instructions": match.group(2).strip(), "description": description,
            "skill_dir": str(skill_dir)}


def wire_host(ctx: GateContext) -> dict:
    """Point the host's model at the HOST stub; keep the package declaration.

    The entrypoint's wiring step has already written opencode.json through
    `_write_opencode_config(..., route="package")` — the plugin spec and the
    `external_directory` grants every package row carries. Only the `providers`
    block is replaced, so the plugin route is the credentialed rows' own.
    """
    config_path = ctx.home / ".config" / "opencode" / "opencode.json"
    document = json.loads(config_path.read_text(encoding="utf-8"))
    document["providers"] = {HOST_PROVIDER: {
        "name": "Package gate host stub",
        "package": "@opencode/ai/providers/openai-compatible",
        # A placeholder, not a credential: the stub takes anything, and the
        # provider insists on some key being set.
        "settings": {"baseURL": f"http://127.0.0.1:{HOST_STUB_PORT}/v1",
                     "apiKey": "stub-not-a-credential"},
        "models": {"stub-model": {"name": "Package gate host model"}},
    }}
    config_path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    (ctx.out / "gate-opencode.json").write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {"config": str(config_path), "plugins": document.get("plugins"),
            "provider": HOST_PROVIDER, "model": HOST_MODEL}


def file_shims(ctx: GateContext) -> list[str]:
    """Any FILE-route `/multi-llm` command beside the plugin — there must be none."""
    candidates = [ctx.home / ".config" / "opencode" / sub / "multi-llm.md"
                  for sub in ("command", "commands")]
    candidates += [ctx.workspace / ".opencode" / sub / "multi-llm.md"
                   for sub in ("command", "commands")]
    return [str(path) for path in candidates if path.exists()]


def hold_provider(ctx: GateContext, seconds: int) -> None:
    """The fan-out's provider holds every answer this long (`stub_server --hold`)."""
    ctx.hold_file.write_text(f"{int(seconds)}\n", encoding="utf-8")


def lift_hold(ctx: GateContext) -> None:
    ctx.hold_file.unlink(missing_ok=True)


def with_poll_cadence(ctx: GateContext) -> None:
    """`progress.poll_s` at its floor, appended to the seeded workspace config."""
    path = ctx.workspace / ".multi-llm" / "providers.yaml"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(text + f"progress:\n  poll_s: {POLL_S}\n", encoding="utf-8")


def host_env(ctx: GateContext) -> dict:
    return dict(os.environ, HOME=str(ctx.home), OPENCODE_LOG_LEVEL="warn")


def loaded(ctx: GateContext, server) -> dict:
    """What the host's own server says it loaded, and whether `/multi-llm` is the
    payload's. Names, paths and states only: `config_names` drops the rest of
    `GET /api/config`, which answers with credentials in plaintext."""
    listed = opencode_session.commands(server, "multi-llm")
    ours = next((c for c in listed if c.get("name") == "multi-llm"), {})
    names = opencode_session.config_names(server)
    # A plugin's commands are registered while it loads, before opencode lists it.
    plugins = wait_for(lambda: opencode_session.plugins(server), timeout=30)
    record = {
        "command_names": sorted(str(c.get("name")) for c in listed),
        "description_matches_payload": (ours.get("description")
                                        == expected_command(ctx.plugin_dir)["description"]),
        "plugins_declared": names["plugins"],
        "plugins_loaded": plugins,
        "config_commands": names["commands"],
        "payload_command_md": str(ctx.plugin_dir / "dist" / "command.md"),
    }
    (ctx.out / "gate-loaded.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return record


def command_facts(ctx: GateContext, typed: str) -> Path:
    """The stub's fact probe: did the payload's `/multi-llm` reach the model?

    `command_prompt` is the whole contract: the text typed after the command,
    unchanged, a blank line, the payload's instructions. The other two are its
    halves, so a failure says which one broke. Names only reach the log, never
    the prompt.
    """
    body = re.escape(expected_command(ctx.plugin_dir)["instructions"])
    text = re.escape(typed)
    path = ctx.out / "gate-facts.json"
    path.write_text(json.dumps({
        "command_prompt": f"(?-i:(?:\\A|\\n){text}\\n\\n\\s*{body}\\s*(?:\\n|\\Z))",
        "command_arguments": f"(?-i:(?:\\A|\\n){text}(?:\\n|\\Z))",
        "command_instructions": f"(?-i:{body})",
    }, indent=2) + "\n", encoding="utf-8")
    return path


def call_scenario(ctx: GateContext, label: str, arguments: dict) -> Path:
    """A one-call scripted scenario (JSON is YAML): `multi_llm`, chat surface."""
    path = ctx.out / f"gate-scenario-{label}.json"
    path.write_text(json.dumps({
        "name": f"opencode_package_gate_{label.replace('-', '_')}",
        "description": f"row-8 package gate, leg {label}: one scripted "
                       f"multi_llm call, then a terminal line",
        "scripted_tool_call": {
            "surfaces": ["chat"],
            "name": "multi_llm",
            "call_id": f"call_mllm_gate_{label.replace('-', '_')}",
            "arguments": arguments,
            "terminal": f"The multi_llm {label} call returned.",
        },
        "prompts": [{"pattern": TITLE_PATTERN, "content": "Package gate",
                     "description": "session-title generator"}],
        "fallback": {"content": "OK"},
    }, indent=2) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Reading back: the tool parts, the run records
# --------------------------------------------------------------------------- #

def read_jsonl(path: Path) -> list[dict]:
    rows = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _parsed(text) -> dict | None:
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def tool_parts(events: list[dict]) -> list[dict]:
    """Every `multi_llm` tool part opencode reported, with its result parsed."""
    parts = []
    for event in events:
        part = event.get("part") or {}
        if event.get("type") != "tool_use" or part.get("tool") != "multi_llm":
            continue
        state = part.get("state") or {}
        parts.append({
            "call_id": part.get("id"),
            "status": state.get("status"),
            "input": state.get("input"),
            "error": state.get("error"),
            "metadata": state.get("metadata"),
            "result": _parsed(state.get("output")),
        })
    return parts


def run_records(ctx: GateContext) -> list[dict]:
    """Every `.status.json` under the plan's output dir that carries a run."""
    root = Path(ctx.plan_output_dir(ctx.plan))
    found = []
    for status in sorted(root.rglob(".status.json")) if root.is_dir() else []:
        try:
            document = json.loads(status.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        run = document.get("run") if isinstance(document, dict) else None
        if not isinstance(run, dict):
            continue
        found.append({
            "dir": str(status.parent.relative_to(ctx.workspace)),
            "run": {k: run.get(k) for k in (
                "run_id", "state", "exit_code", "error", "pid", "pgid",
                "detached", "host", "mode", "log_path", "route")},
            "models": sorted(((document.get("progress") or {}).get("models")
                              or {}).items()),
            "files": sorted(p.name for p in status.parent.iterdir()
                            if p.is_file()),
        })
    return found


def census_delta(before: dict, after: dict) -> dict:
    return {name: [before.get(name), after.get(name)]
            for name in sorted(set(before) | set(after))
            if before.get(name) != after.get(name)}


def wait_for(predicate, timeout: float, interval: float = 0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return predicate()


# --------------------------------------------------------------------------- #
# One leg: a private server, one session, one `/multi-llm`, its own host stub
# --------------------------------------------------------------------------- #

@contextlib.contextmanager
def host_session(ctx: GateContext, label: str, typed: str, arguments: dict,
                 env: dict, record: dict):
    """`/multi-llm <typed>` running in a fresh opencode, the host stub scripted.

    Yields `(server, session id, leg)`. The server starts with stdin at
    /dev/null and dies with the block; the first leg of a row also records what
    it loaded. A leg that could not be driven keeps its reason in `leg["error"]`
    and yields no session, so the graders see a leg without a tool call.
    """
    scenario = call_scenario(ctx, label, arguments)
    stub_log = ctx.out / f"gate-stub-{label}.jsonl"
    leg: dict = {"label": label, "typed": typed, "arguments": arguments,
                 "stub_log": stub_log.name, "scenario": scenario.name,
                 "serve_log": f"gate-serve-{label}.stderr.txt"}
    ctx.log(f"package gate: leg {label}: /multi-llm {typed}")
    with ctx.stub_cls(HOST_STUB_PORT, stub_log, scenario,
                      facts=command_facts(ctx, typed)), \
            opencode_session.PrivateServer(
                ctx.real_dir / "opencode", env=env, cwd=ctx.workspace,
                log_dir=ctx.out, label=f"gate-serve-{label}") as server:
        leg["pid"] = server.pid
        session = None
        try:
            if "loaded" not in record:
                record["loaded"] = loaded(ctx, server)
            else:
                opencode_session.commands(server, "multi-llm")
            session = opencode_session.create(server, ctx.workspace, HOST_MODEL)
            opencode_session.run_command(server, session, "multi-llm", typed)
        except opencode_session.SessionError as exc:
            leg["error"] = str(exc)
        leg["session_id"] = session
        yield server, session, leg


def close_leg(ctx: GateContext, server, session: str | None, leg: dict,
              started: float, timeout: float) -> None:
    """Follow the session to its end; its events, tool calls and outcome."""
    label = leg["label"]
    events_path = ctx.out / f"gate-host-{label}.jsonl"
    events: list[dict] = []
    ended = None
    if session is not None:
        with events_path.open("w", encoding="utf-8") as out:
            def emit(event: dict) -> None:
                events.append(event)
                out.write(json.dumps(event) + "\n")
                out.flush()
            try:
                ended = opencode_session.follow(server, session, emit, timeout)
            except opencode_session.SessionError as exc:
                leg["error"] = str(exc)
    leg.update(
        events=events_path.name,
        outcome=ended,
        timed_out=session is not None and ended is None and "error" not in leg,
        wall_clock_s=round(time.time() - started, 2),
        error_events=[e.get("error") for e in events if e.get("type") == "error"],
        tool_parts=tool_parts(events))


def host_leg(ctx: GateContext, label: str, typed: str, arguments: dict, env: dict,
             record: dict, timeout: float = 420.0,
             watch: WorkspaceWatch | None = None) -> dict:
    """One `/multi-llm`, followed to its end.

    The leg runs under a `WorkspaceWatch` of its own, unless the caller hands
    it one that spans more than the host process (the detached flow's does:
    its worker outlives the tool call by a moment); the caller then records it.
    """
    own = watch is None
    watch = watch or WorkspaceWatch(ctx.workspace, home=ctx.home)
    with (watch if own else contextlib.nullcontext()):
        started = time.time()
        with host_session(ctx, label, typed, arguments, env, record) as (
                server, session, leg):
            close_leg(ctx, server, session, leg, started, timeout)
    leg["workspace_watch"] = watch.summary() if own else None
    return leg


# --------------------------------------------------------------------------- #
# The scenarios
# --------------------------------------------------------------------------- #

def init_status(ctx: GateContext, record: dict, env: dict) -> None:
    """Scenario 1: `/multi-llm --init`, then `/multi-llm --status <plan>`.

    `init` scaffolds `.multi-llm/providers.yaml` and refuses when one exists —
    and `seed_workspace.py` always writes one. So the seeded copy is set aside
    first (recorded), which is the state of a project that has never run
    multi-llm: init then has its project-local files to create, and the census
    around the leg is what shows it created them.
    """
    seeded = ctx.workspace / ".multi-llm"
    removed = sorted(str(p.relative_to(ctx.workspace))
                     for p in seeded.rglob("*") if p.is_file()) \
        if seeded.is_dir() else []
    shutil.rmtree(seeded, ignore_errors=True)
    record["workspace_set_aside"] = removed

    before = ctx.census()
    init = host_leg(ctx, "init", "--init",
                    {"mode": "init", "plan": "", "question": "",
                     "extra_flags": []}, env, record)
    after_init = ctx.census()
    status = host_leg(ctx, "status", f"--status {PLAN_REL}",
                      {"mode": "status", "plan": PLAN_REL, "question": "",
                       "extra_flags": []}, env, record)
    after = ctx.census()
    init["census_delta"] = census_delta(before, after_init)
    status["census_delta"] = census_delta(after_init, after)
    record["legs"] = [init, status]


#: The one `ask` rows 2-5 make: what a user types, and the call the host's
#: scripted model makes of it.
ASK_TYPED = f'--ask {PLAN_REL} "{QUESTION}" --quick'
ASK_ARGUMENTS = {"mode": "ask", "plan": PLAN_REL, "question": QUESTION,
                 "extra_flags": ["--quick"]}


def detached(ctx: GateContext, record: dict, env: dict) -> None:
    """Scenarios 2-4: one `ask --quick` call the tool detaches and supervises."""
    before = ctx.census()
    # The watch spans the worker's exit too: the run's registry entry
    # (`.multi-llm/runs/<run_id>.json`) is removed as the worker finishes,
    # which can land just after the poll that saw the run terminal.
    watch = WorkspaceWatch(ctx.workspace, home=ctx.home)
    with Sampler(ctx.out) as sampler, watch:
        leg = host_leg(ctx, "ask", ASK_TYPED, ASK_ARGUMENTS, env, record, watch=watch)
        # The tool returns only once its poll saw a terminal run, so the worker
        # is finishing; give its exit a moment to land in the table.
        wait_for(lambda: not any("--internal-worker" in r["args"]
                                 and r["state"] != "Z" for r in process_rows()),
                 timeout=30)
        sampler.snapshot("after")
    leg["workspace_watch"] = watch.summary()
    leg["census_delta"] = census_delta(before, ctx.census())
    record["legs"] = [leg]
    record["host_pid"] = record["serve_pid"] = leg["pid"]
    record["processes"] = sampler.write()


def _supervising(serve_pid: int) -> dict | None:
    """The tool's live `status --wait --run-id <id>` poll, if one is running.

    The uv wrapper the plugin spawns is the serve process's direct child, so
    `ppid == serve_pid` is what makes it the TOOL's poll and nothing else's.
    """
    for row in process_rows():
        args = row["args"]
        if (row["ppid"] == serve_pid and row["state"] != "Z"
                and "multi_llm.py status" in args and " --wait" in args):
            match = re.search(r"--run-id (\S+)", args)
            if match:
                return {"pid": row["pid"], "run_id": match.group(1), "args": args}
    return None


def _identity(row: dict) -> dict:
    """A process, named so a reused pid is not mistaken for it."""
    return {key: row[key] for key in ("pid", "start", "ppid", "pgid", "sid", "args")}


def _provider_turn(ctx: GateContext, run_id: str) -> dict | None:
    """The claimed run's provider turn, live: its client, that client's private
    server, and the completion request the main stub is holding for it.

    The client is the real CLI, `opencode run --standalone …`, in the process
    group of the worker whose argv names `run_id`. The server is that client's
    own `opencode serve` child, in a session of its own. Waiting for both, and
    for a request held at the provider, is what makes the abort land MID-RUN.
    """
    rows = [r for r in process_rows() if r["state"] != "Z"]
    groups = {r["pgid"] for r in rows if f"--internal-run-id {run_id}" in r["args"]}
    clients = [r for r in rows if r["pgid"] in groups
               and re.match(r"\S*opencode run ", r["args"])
               and " --standalone" in r["args"]]
    for client in clients:
        server = next((r for r in rows if r["ppid"] == client["pid"]
                       and re.search(r"opencode(?:\.exe)? serve\b", r["args"])), None)
        if server is None:
            continue
        held = [e for e in read_jsonl(Path(f"{ctx.hold_file}.jsonl"))
                if e.get("held")]
        if held:
            return {"client": _identity(client), "server": _identity(server),
                    "requests_held": len(held)}
    return None


def cancellation(ctx: GateContext, record: dict, env: dict) -> None:
    """Scenario 5: interrupt the session while the tool supervises its claimed run."""
    abort: dict = {"method": "POST /api/session/{id}/interrupt",
                   "via": "the host's own private `opencode serve`",
                   "sent": False}
    before = ctx.census()
    with Sampler(ctx.out) as sampler, \
            host_session(ctx, "ask", ASK_TYPED, ASK_ARGUMENTS, env, record) as (
                server, session, leg):
        started = time.time()
        record["host_pid"] = record["serve_pid"] = server.pid
        abort["session_id"] = session
        poll = wait_for(lambda: _supervising(server.pid), timeout=240,
                        interval=0.2) if session else None
        abort["supervising_poll"] = poll
        dispatch = AbortWatch(ctx, server.pid, poll["run_id"]) if poll else None
        try:
            if poll:
                abort["provider_at_abort"] = wait_for(
                    lambda: _provider_turn(ctx, poll["run_id"]), timeout=120)
                abort["supervising_at_abort"] = _supervising(server.pid)
                sampler.snapshot("at-abort")
                abort["run_records_at_abort"] = run_records(ctx)
                # Watching before the request goes out: the plugin's abort
                # handler can spawn its dispatch before the reply returns.
                dispatch.start()
                abort["sent_at_s"] = round(time.time() - started, 3)
                try:
                    abort["response"] = opencode_session.interrupt(server, session)
                    abort["sent"] = True
                except opencode_session.SessionError as exc:
                    abort["error"] = str(exc)
            close_leg(ctx, server, session, leg, started, timeout=120)
            if dispatch is not None and abort["sent"]:
                # Seen within one 20 ms scan of starting, or never.
                wait_for(lambda: dispatch.seen, timeout=40)
                dispatch.stop()
                abort["dispatch"] = dispatch.result()
            # The claimed worker's group has to be gone, not just signalled, and
            # so does everything it started: the provider's private server is in
            # a session of its own and ends when its client does.
            run_id = (poll or {}).get("run_id")
            wait_for(lambda: all(r["run"].get("state") in ("done", "failed",
                                                           "aborted")
                                 for r in run_records(ctx)
                                 if r["run"].get("run_id") == run_id),
                     timeout=60)
            wait_for(lambda: not any("--internal-worker" in r["args"]
                                     and r["state"] != "Z"
                                     for r in process_rows()), timeout=60)
            time.sleep(2.0)
            sampler.snapshot("after")
            turn = abort.get("provider_at_abort") or {}
            alive = {(r["pid"], r["start"]) for r in process_rows() if r["state"] != "Z"}
            abort["provider_alive_after"] = sorted(
                role for role in ("client", "server") if role in turn
                and (turn[role]["pid"], turn[role]["start"]) in alive)
        finally:
            if dispatch is not None:
                dispatch.stop()
    leg["census_delta"] = census_delta(before, ctx.census())
    record["legs"] = [leg]
    record["abort"] = abort
    record["processes"] = sampler.write()


def run(probe: str, ctx: GateContext) -> int:
    """Drive one row-8 scenario and write `opencode-gate.json`. 0 unless it broke.

    The verdict is the host-side grader's. A non-zero return means the LEG could
    not be driven at all (a missing payload, a server that never listened), which
    is a rig failure and is reported as one rather than graded.
    """
    if probe not in GATE_PROBES:
        raise SystemExit(f"opencode package gate: unknown probe {probe!r}")
    if not (ctx.plugin_dir / "package.json").is_file():
        raise SystemExit(
            f"opencode package gate: no installed payload at {ctx.plugin_dir} — "
            f"the image was built without Dockerfile §10b's staged package")
    scenario = probe.removeprefix("gate-")
    record: dict = {
        "probe": probe,
        "scenario": scenario,
        "installed_root": str(ctx.plugin_dir),
        "payload_skill_dir": str(ctx.skill_dir),
        "plan": PLAN_REL,
        "host_model": HOST_MODEL,
        "poll_s": None,
        "provider_hold_s": None,
    }
    try:
        record["opencode_version"] = subprocess.run(
            [str(ctx.real_dir / "opencode"), "--version"], capture_output=True,
            text=True, timeout=60, env=host_env(ctx),
            stdin=subprocess.DEVNULL).stdout.strip().removeprefix("opencode v")
    except (OSError, subprocess.TimeoutExpired):
        record["opencode_version"] = None

    record["wiring"] = wire_host(ctx)
    if probe != "gate-init-status":
        with_poll_cadence(ctx)
        record["poll_s"] = POLL_S
        seconds = PROVIDER_HOLD_S["cancellation" if scenario == "cancellation"
                                  else "detached"]
        hold_provider(ctx, seconds)
        record["provider_hold_s"] = seconds
    env = host_env(ctx)
    record["file_shims"] = file_shims(ctx)

    started = time.time()
    try:
        if probe == "gate-init-status":
            init_status(ctx, record, env)
        elif probe in DETACHED_PROBES:
            detached(ctx, record, env)
        else:
            cancellation(ctx, record, env)
    finally:
        lift_hold(ctx)
        record["wall_clock_s"] = round(time.time() - started, 2)
        record["run_records"] = run_records(ctx)
        record["plan_output_dir"] = str(
            Path(ctx.plan_output_dir(ctx.plan)).relative_to(ctx.workspace))
        (ctx.out / "opencode-gate.json").write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    ctx.log(f"package gate: {probe} driven in {record['wall_clock_s']}s")
    return 0

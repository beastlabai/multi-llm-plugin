#!/usr/bin/env python3
"""Row 7 of the opencode release gate: the gated tarball, loaded by the pinned OpenCode.

Run it as::

    uv run --project skills/multi-llm -- python packaging/opencode/probe.py row7 \\
        --tarball packaging/opencode/opencode-multi-llm-<version>.tgz \\
        --opencode "$(uv run --project skills/multi-llm -- python \\
                      packaging/opencode/bump.py install --prefix <dir> | tail -1)" \\
        --registry "$(make -s opencode-print-registry)" \\
        --out <evidence.json> [--keep]

**What it proves**, and only by observation: the tarball the gate packed,
extracted into a temporary directory and named in an isolated OpenCode's
``plugins`` as that **directory**, (1) registers a ``/multi-llm`` command that,
invoked, submits the text typed after it exactly as typed, a blank line and the
payload's own instructions, resolved against the payload and carrying no
``{SKILL_DIR}`` token; (2) registers the ``multi_llm`` tool, which OpenCode
advertises in the ``tools[]`` of its model request; and (3) runs ``init`` and
then ``status`` through that tool, each handing its documented result back to
the model. In a project with an initial commit and in one with none.

**What it does not take as proof.** A config entry (``plugins`` lists a path
whether or not anything loaded from it); a command name in OpenCode's list (it
says nothing about what the command submits, and a config file's command of the
same name hides the plugin's); an exit code of zero (a plugin that registers
nothing exits 0 too, the silent death the plugin source is written against);
importing the module in Node (that is not OpenCode loading it). So both are
proved from the model's side of the wire. The command is invoked through
OpenCode's own API and read as the prompt that reached the model; the tool: the localhost stub
model (``tests/container/stub_server.py``, its chat-completions
``scripted_tool_call`` leg) logs the ``tools[]`` OpenCode advertised, answers
with one ``multi_llm`` call, and logs the ``role: "tool"`` message that carries
the result back. That text must hash to what OpenCode's own ``tool_use`` event
says the tool returned, and must carry the dispatcher's ``MULTI_LLM_RESULT``.

**Never a ``.tgz`` in ``plugins``** (:func:`opencode_config` refuses one): the
loader takes package names and directories, never an archive on disk.

**Every OpenCode is private.** ``run`` gets ``--standalone``; what has to be
asked over the API (:class:`PrivateServer`) is a ``serve`` of this probe's own,
on a loopback port with a password only this process holds. A bare ``run``, a
listing command or ``debug config`` would attach to the invoking user's shared
background service, or start one that outlives the probe.

**The resolved configuration is never written down.** ``GET /api/config``
answers with every credential in plaintext (measured). It is read over
HTTP into memory and reduced at once to plugin names, command names and file
paths (:func:`reduce_config`); a failure names the request and its HTTP status,
never an answer's text.

**Isolation** (:func:`isolated_env`). Nothing in this process is reassigned: the
children get an environment built from nothing and rooted at a fresh
``probe_root`` (``HOME``, every ``XDG_*``, ``TMPDIR``, npm's cache and its user
and global config files, both empty, and uv's cache), with every inherited
``OPENCODE_*``, ``XDG_*``, ``npm_config_*``, ``UV_*``, ``MULTI_LLM_*`` and the
other families in :data:`CLEARED_PREFIXES` left behind and named in the
evidence. ``PATH`` is kept, minus the virtualenv this script runs in, with the
pinned binary's directory first.

**The registry** (:func:`discover_registry_settings`). OpenCode installs an npm
plugin spec through the npm config loader and Arborist bundled in its binary, so
which registry it resolves from is a setting this gate has to own rather than
inherit. Which setting the binary honours is measured, not assumed: one private
server per candidate (an ``npm_config_registry`` variable, a ``.npmrc`` in the
isolated home, a ``bunfig.toml``), each configured with a plugin nobody published
and naming a localhost recording registry that only that candidate points at.
``npm_config_registry``, the setting the isolated environment carries, must be
honoured; the others are recorded. After the runs, every ``package-lock.json``
in OpenCode's npm cache names where each package it installed came from
(:func:`installed_from`), and each must be the single registry. Loading a
directory installs nothing (measured), so this row normally has none.

**Cold first use.** uv's cache is empty and private to ``probe_root``, so the
first tool call's ``uv run --frozen --no-dev`` installs the payload's runtime
dependencies from the network, as a user's first call does. The offline,
pre-warmed path is row 8's evidence, not this row's.

**Every subprocess is bounded** (:func:`run_bounded`, a poll loop that kills the
child's whole session at its budget), and never by a ``timeout`` wrapper:
``timeout`` moves ``opencode run`` into a background process group of the
terminal, where it stops silently before it creates a session (measured, and
the reason this repository's captures never use one). Each child gets a session
of its own (``setsid``): no controlling terminal to be stopped by, and one kill
reaches the ``uv`` and Python processes the plugin starts in process groups of
their own.

**A SIGTERM ends the children too** (:func:`install_exit_handlers`). The gate
bounds this probe with ``release_gate.py step``, which on its budget signals
the probe's process group, and a child in a session of its own is not in that
group. Python's default SIGTERM ends the interpreter at once, no ``finally``
run, so ``opencode run`` and the ``uv`` under it outlived the probe. ``main``
therefore turns SIGTERM and SIGINT into ``SystemExit``, every ``finally``
sweep runs, and :func:`run_bounded` holds the signal across the moments a
child exists but could not yet be swept (its spawn, and the sweep itself).

**The no-commit project is graded on the committed project's terms.** Until the
shared runtime handles a repository without a ``HEAD``, its calls fail and the
probe fails with them. The plan's decision is to fix the runtime; adding a
commit to the fixture is the one thing never done here.

**Evidence.** ``--out`` always gets the row-7 JSON
(``plans/opencode-plugin-publish.impl-contract.md``), with ``"pass": false`` and
``failures`` on a refusal. Exit 0 only when every assertion passed. Diagnostics
(each child's stdout and stderr, the stub's scenarios and request logs) stay under ``probe_root/diagnostics``, whose path is
printed on failure; ``probe_root`` is removed only after a pass without
``--keep``.

**The building blocks are a library**, importable without side effects, for the
registry-install probe to reuse: :func:`isolated_env` and :func:`materialize`,
:func:`run_bounded`, :class:`PrivateServer` with :func:`read_plugin_state` and
:func:`invoke_command`, :class:`StubModel`, :func:`scripted_call_scenario`, :func:`opencode_config`,
:func:`drive_scripted_call` (with :func:`assess_call`),
:func:`discover_registry_settings` (with :class:`RecordingRegistry`) and
:func:`installed_from`.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import http.client
import importlib.util
import json
import os
import re
import secrets
import shutil
import signal
import socketserver
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent.parent
SKILL_SOURCE = REPO_ROOT / "skills" / "multi-llm"
#: The scripted stub model. Read from the repository, not the payload: tests do
#: not ship, and this is the same server the container lane runs.
STUB_SERVER = SKILL_SOURCE / "tests" / "container" / "stub_server.py"

# ``packaging/common/procgroup.py`` ends a bounded child's session. It travels in
# the registry-check kit beside this file (``registry_check.KIT_FILES``).
if str(REPO_ROOT / "packaging") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "packaging"))
from common import procgroup  # noqa: E402

ROW = "7"
#: The slash command the plugin registers (``COMMAND_NAME`` in
#: ``src/index.mjs``). The tool's name is not spelled here: it is the payload's
#: own ``dist/cli-surface.json`` ``tool_name``.
COMMAND_NAME = "multi-llm"
#: Where the payload keeps the skill, relative to the package directory.
PAYLOAD_SKILL = ("skills", "multi-llm")
#: npm's prefix for every member of a packed tarball.
TARBALL_PREFIX = "package/"

PROVIDER = "stub"
MODEL = "m"
PROJECT_KINDS = ("committed", "no-commit")
#: The plan ``status`` reads. It exists in both projects; nothing ever reviews it.
PLAN = "plans/probe.md"
#: What ``init`` scaffolds, relative to the git root.
PROVIDERS_FILE = ".multi-llm/providers.yaml"
#: The two calls, spelled as the tool's own argument descriptions require: all
#: four properties, ``plan`` empty for a mode without a plan positional,
#: ``question`` empty for every mode but ``ask``, ``extra_flags`` ``[]``. The
#: plugin's ``validateArgs`` refuses a missing one before anything runs.
INIT_ARGS = {"mode": "init", "plan": "", "question": "", "revs": "", "extra_flags": []}
STATUS_ARGS = {"mode": "status", "plan": PLAN, "question": "", "revs": "", "extra_flags": []}
#: What the command is invoked with. Quotes, a run of spaces, a ``$`` and a
#: backslash: anything that parsed or re-joined the argument text would change it.
COMMAND_ARGUMENTS = f'--status "{PLAN}"  $HOME \\ --two  spaces'
#: The run view's line for a plan with no run, which is what ``status``'s exit 2
#: means on a fresh plan ("2 = non-terminal (still running, or no run
#: recorded)", ``utils/run_status.py``'s exit-code epilog).
NO_RUN_LINE = "no run recorded"

#: Budgets in seconds, each a ceiling on one child. ``opencode run``'s is the
#: cold one: its first tool call syncs the payload's runtime from the network.
GIT_BUDGET_S = 60
SERVER_START_BUDGET_S = 60
#: One API request: every answer read here comes from the server's memory.
API_BUDGET_S = 30
#: From a server's start to its plugin being loaded or refused, a cold npm
#: install of the spec included.
PLUGIN_BUDGET_S = 180
#: From invoking the command to its prompt reaching the model.
COMMAND_BUDGET_S = 60
RUN_BUDGET_S = 600
DISCOVERY_BUDGET_S = 90
STUB_START_BUDGET_S = 20
KILL_GRACE_S = 5
#: The longest an interrupted probe's exit sweep takes, which is what a caller
#: that interrupts it must wait out before its own SIGKILL (``release_gate.py``'s
#: step runner derives its grace from this). The sweeps run one after another,
#: innermost first, each giving its child :data:`KILL_GRACE_S` after SIGTERM:
#: the bounded child's session (:func:`run_bounded`, an ``opencode run`` and
#: everything it started) or a private server's (:meth:`PrivateServer.__exit__`),
#: never both, then the stub model (:meth:`StubModel.__exit__`).
#: Nothing else a probe holds open needs one: the recording registry is a
#: thread of this process.
SWEEP_STAGES = 2
SWEEP_BOUND_S = SWEEP_STAGES * KILL_GRACE_S

#: Inherited variables that can select configuration, data or caches for one of
#: the children (OpenCode, npm, Bun, uv, git, Python, Node, this skill). None
#: reaches a child; the names found are the evidence's ``env_cleared``. Compared
#: upper-cased, so npm's lower-case ``npm_config_*`` spelling is covered.
CLEARED_PREFIXES = (
    "OPENCODE", "XDG_", "NPM_CONFIG_", "BUN_", "UV_", "VIRTUAL_ENV", "CONDA_",
    "PIP_", "PYTHON", "NODE_", "GIT_", "MULTI_LLM_", "MLLM_",
)
#: Inherited variables passed through: locale, CA bundles and proxies, which say
#: how to reach the network rather than what to load from it, and what Windows
#: needs to start a process at all. Nothing else is inherited but ``PATH``.
PASSTHROUGH = (
    "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR",
)
_PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

#: The candidate registry settings :func:`discover_registry_settings` measures,
#: in the order it measures them.
REGISTRY_CANDIDATES = ("npm_config_registry", "home_npmrc", "bunfig")
#: The one the isolated environment carries, and so the one that must be honoured.
REGISTRY_SETTING = "npm_config_registry"
#: The plugin those servers ask a registry for: this project's own name, at a
#: dist-tag it never publishes.
DISCOVERY_SPEC = "opencode-multi-llm@registry-discovery"

#: OpenCode's session-title prompt (``scripted_opencode_read_deny.yaml``'s rule,
#: verbatim). Answered as text; the scripted call never touches it.
TITLE_PATTERN = "You name conversations so the user can find them later"


class ProbeError(RuntimeError):
    """A refusal: the probe cannot go on, and the evidence says why."""


# ---------------------------------------------------------------------------
# Sibling modules, loaded by path when first needed
# ---------------------------------------------------------------------------

_SIBLINGS: Dict[str, Any] = {}


def _sibling(name: str) -> Any:
    """``packaging/opencode/<name>.py``, imported once, by path.

    By path because this script is also imported by the suite under its own
    module name, with no ``packaging/opencode`` on ``sys.path``; on first use
    because importing ``build`` imports the skill tree, which a caller that only
    wants :func:`isolated_env` should not pay for.
    """
    if name not in _SIBLINGS:
        module_name = f"opencode_{name}"
        module = sys.modules.get(module_name)
        if module is None:
            spec = importlib.util.spec_from_file_location(module_name, PACKAGE_DIR / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            # Registered before it runs, as an import would: a dataclass under
            # `from __future__ import annotations` looks its module up by name.
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
        _SIBLINGS[name] = module
    return _SIBLINGS[name]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(text: str) -> str:
    """The stub's ``_sha``: sha256 of the UTF-8 text, hex."""
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------

#: Every directory and file an isolated environment owns, relative to its root.
LAYOUT = {
    "home": "home", "config": "config", "data": "data", "cache": "cache",
    "state": "state", "runtime": "runtime", "tmp": "tmp",
    "npm_cache": "npm-cache", "npm_userconfig": "npmrc-user",
    "npm_globalconfig": "npmrc-global", "uv_cache": "uv-cache",
}


@dataclass(frozen=True)
class IsolatedEnv:
    """An environment for OpenCode and everything it starts, owned by ``root``.

    ``env`` is the complete environment, never an overlay on this process's.
    ``cleared`` names the inherited variables left behind because they select
    configuration (see :data:`CLEARED_PREFIXES`); values are never recorded.
    ``registry`` is what ``npm_config_registry`` carries, or ``None`` for an
    environment that names no registry (registry discovery's baseline).
    """

    root: Path
    env: Dict[str, str]
    cleared: Tuple[str, ...]
    registry: Optional[str]

    def path(self, name: str) -> Path:
        return self.root / LAYOUT[name]

    @property
    def home(self) -> Path:
        return self.path("home")

    @property
    def config_home(self) -> Path:
        return self.path("config")

    @property
    def opencode_config_dir(self) -> Path:
        """OpenCode's global config directory under this home (``$XDG_CONFIG_HOME/opencode``)."""
        return self.path("config") / "opencode"

    @property
    def opencode_cache_dir(self) -> Path:
        return self.path("cache") / "opencode"

    @property
    def uv_cache(self) -> Path:
        return self.path("uv_cache")


def _selects_config(name: str) -> bool:
    upper = name.upper()
    return upper == "HOME" or any(upper.startswith(prefix) for prefix in CLEARED_PREFIXES)


def _venv_bin(inherited: Mapping[str, str]) -> Optional[str]:
    venv = inherited.get("VIRTUAL_ENV")
    if not venv:
        return None
    return os.path.normcase(os.path.abspath(os.path.join(venv, "Scripts" if os.name == "nt" else "bin")))


def isolated_env(root: Path, *, binary: str, registry: Optional[str],
                 inherited: Optional[Mapping[str, str]] = None) -> IsolatedEnv:
    """The environment for ``binary`` rooted at ``root``. Pure: creates nothing.

    Built from nothing rather than filtered from ``inherited`` (this process's
    environment by default): a variable nobody thought to strip cannot select
    the maintainer's installation if no variable is copied unless named.
    ``PATH`` is the exception, because ``uv``, ``git`` and ``node`` live on it:
    kept in order, minus the virtualenv this script runs in (``uv run`` puts it
    first, and it is the builder's environment, not a user's), with ``binary``'s
    directory first so the pinned ``opencode`` is the one any child finds.
    """
    root = Path(root).absolute()
    inherited = dict(os.environ if inherited is None else inherited)
    paths = {name: str(root / rel) for name, rel in LAYOUT.items()}

    bin_dir = os.path.abspath(os.path.dirname(os.path.abspath(binary)))
    venv_bin = _venv_bin(inherited)
    kept = [entry for entry in inherited.get("PATH", "").split(os.pathsep)
            if entry and os.path.normcase(os.path.abspath(entry)) != venv_bin
            and os.path.abspath(entry) != bin_dir]

    env = {name: value for name, value in inherited.items() if name in PASSTHROUGH}
    env.update({
        "PATH": os.pathsep.join([bin_dir] + kept),
        "HOME": paths["home"],
        "XDG_CONFIG_HOME": paths["config"],
        "XDG_DATA_HOME": paths["data"],
        "XDG_CACHE_HOME": paths["cache"],
        "XDG_STATE_HOME": paths["state"],
        "XDG_RUNTIME_DIR": paths["runtime"],
        "TMPDIR": paths["tmp"],
        # OpenCode replacing itself mid-gate, or fetching a model catalogue the
        # stub provider does not need, would make the run depend on more than
        # the binary under test.
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        # `--log-level` reaches only the client half of `run`; the private
        # server reads this, and WARN is where a failed fetch is logged.
        "OPENCODE_LOG_LEVEL": "warn",
        # npm's own files, empty: the user file is what a maintainer's `.npmrc`
        # would otherwise be read as, the global one what a system prefix holds.
        "npm_config_cache": paths["npm_cache"],
        "npm_config_userconfig": paths["npm_userconfig"],
        "npm_config_globalconfig": paths["npm_globalconfig"],
        "npm_config_update_notifier": "false",
        # Empty: the first tool call's `uv run` is the cold first use.
        "UV_CACHE_DIR": paths["uv_cache"],
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    if os.name == "nt":
        env.update(USERPROFILE=paths["home"], TMP=paths["tmp"], TEMP=paths["tmp"],
                   APPDATA=paths["config"], LOCALAPPDATA=paths["data"])
    if registry:
        env["npm_config_registry"] = registry
    if any(env.get(name) for name in _PROXIES):
        # The stub model is on loopback; a proxy must never be asked for it.
        for name in ("NO_PROXY", "no_proxy"):
            present = [part for part in env.get(name, "").split(",") if part]
            env[name] = ",".join(present + [h for h in ("127.0.0.1", "localhost") if h not in present])
    cleared = tuple(sorted(name for name in inherited
                           if name not in PASSTHROUGH and name != "PATH" and _selects_config(name)))
    return IsolatedEnv(root=root, env=env, cleared=cleared, registry=registry)


def materialize(iso: IsolatedEnv) -> None:
    """Create ``iso``'s directories and its two empty npm config files."""
    for name in LAYOUT:
        if name in ("npm_userconfig", "npm_globalconfig"):
            continue
        iso.path(name).mkdir(parents=True, exist_ok=True)
    iso.path("runtime").chmod(0o700)
    for name in ("npm_userconfig", "npm_globalconfig"):
        iso.path(name).write_text("", encoding="utf-8")


def real_home() -> str:
    """The invoking user's home, by every route a child could resolve it."""
    return os.path.abspath(os.path.expanduser("~"))


# ---------------------------------------------------------------------------
# Exit signals
# ---------------------------------------------------------------------------

#: The signals :func:`install_exit_handlers` turns into ``SystemExit``.
EXIT_SIGNALS = ("SIGTERM", "SIGINT")
#: :func:`held_exit_signals`' nesting depth and the signal it deferred.
_HELD: Dict[str, Any] = {"depth": 0, "pending": None}


def _ignore_signal(_signum: int, _frame: Any) -> None:
    """A second exit signal, while the first one's sweeps run: nothing."""


def _raise_exit(signum: int) -> None:
    """``SystemExit(128 + signum)``, the shell's spelling of "killed by it".

    Once: every later exit signal is swallowed, so a second SIGTERM (``uv run``
    forwards the one it got, and the step's ``killpg`` reaches both) cannot
    interrupt the sweeps the first one started. Swallowed by a Python handler,
    not ``SIG_IGN``: an ignored disposition survives ``exec``, so a ``docker rm
    -f`` started during the sweeps would inherit it and shrug off its own
    SIGTERM.
    """
    for name in EXIT_SIGNALS:
        try:
            signal.signal(getattr(signal, name), _ignore_signal)
        except ValueError:  # not the main thread; the handler below only runs there
            pass
    raise SystemExit(128 + signum)


def _on_exit_signal(signum: int, _frame: Any) -> None:
    if _HELD["depth"]:
        _HELD["pending"] = signum
        return
    _raise_exit(signum)


def install_exit_handlers() -> None:
    """SIGTERM and SIGINT raise ``SystemExit`` in this process, from now on.

    For the probes' ``main`` (this one and ``registry_check.py``'s), never on
    import. With the default handlers a SIGTERM ends the interpreter on the
    spot and no ``finally`` runs, so every child :func:`run_bounded` started in
    a session of its own (``opencode run``, and the ``uv`` and Python under it)
    survives the probe; as an exception it unwinds through each
    :func:`run_bounded` and :class:`StubModel`, and each sweeps what it started.
    """
    for name in EXIT_SIGNALS:
        signal.signal(getattr(signal, name), _on_exit_signal)


@contextlib.contextmanager
def held_exit_signals() -> Iterable[None]:
    """Defer an exit signal until the block ends, then raise it.

    Around the moments an exception would orphan a child: between a fork and
    the handle being bound (nothing could sweep a child it has no pid for), and
    during a sweep (a ``SystemExit`` inside ``wait`` would abandon it half
    done). Main thread only, which is where Python runs signal handlers;
    harmless when no handler is installed.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    _HELD["depth"] += 1
    try:
        yield
    finally:
        _HELD["depth"] -= 1
        if not _HELD["depth"] and _HELD["pending"] is not None:
            signum, _HELD["pending"] = _HELD["pending"], None
            _raise_exit(signum)


# ---------------------------------------------------------------------------
# Bounded children
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Bounded:
    """One bounded child: how it ended and where its streams went."""

    argv: Tuple[str, ...]
    returncode: Optional[int]
    killed: bool
    reason: Optional[str]
    elapsed_s: float
    stdout: Path
    stderr: Path

    def describe(self) -> str:
        if self.killed:
            return f"killed ({self.reason}) after {self.elapsed_s:.0f}s"
        return f"exit {self.returncode} after {self.elapsed_s:.1f}s"


def _stop(proc: "subprocess.Popen[bytes]") -> None:
    """A bounded child's whole session: SIGTERM, :data:`KILL_GRACE_S` for its
    leader, then SIGKILL to every member left (:func:`procgroup.stop`). The
    session, not just the group: the plugin starts ``uv`` in a group of its own
    so that its own kill can reach the Python under it, and that group is still
    inside this session."""
    procgroup.stop(proc, grace=KILL_GRACE_S, session=True, until="leader")


def run_bounded(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], budget_s: float,
                stdout: Path, stderr: Path, stop: Optional[Callable[[], bool]] = None,
                poll_s: float = 0.2, append: bool = False) -> Bounded:
    """Run ``argv`` to its end, its budget, or ``stop()`` returning true.

    stdin is ``/dev/null`` and both streams go to files, so nothing can block on
    a pipe nobody drains (``stderr`` equal to ``stdout`` merges them into that
    one file; ``append`` adds to the files instead of replacing them). The
    child leads a new session; at the budget (or the stop, or this process
    being interrupted, an exit signal included once
    :func:`install_exit_handlers` ran) the whole session is sent SIGTERM, then
    SIGKILL after :data:`KILL_GRACE_S`. A child that exited on its own still
    has its session swept, so a straggler it left cannot outlive the probe.
    """
    stdout = Path(stdout)
    stderr = Path(stderr)
    merged = stderr == stdout
    stdout.parent.mkdir(parents=True, exist_ok=True)
    stderr.parent.mkdir(parents=True, exist_ok=True)
    kwargs: Dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
        else {"start_new_session": True})
    mode = "ab" if append else "wb"
    start = time.monotonic()
    reason: Optional[str] = None
    proc: Optional["subprocess.Popen[bytes]"] = None
    with open(stdout, mode) as out, \
            (contextlib.nullcontext(subprocess.STDOUT) if merged else open(stderr, mode)) as err:
        try:
            with held_exit_signals():
                proc = subprocess.Popen(list(argv), cwd=str(cwd), env=dict(env),
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        **kwargs)
            while proc.poll() is None:
                if time.monotonic() - start > budget_s:
                    reason = "budget"
                    break
                if stop is not None and stop():
                    reason = "stopped"
                    break
                time.sleep(poll_s)
        except BaseException:
            reason = "interrupted"
            raise
        finally:
            if proc is not None:
                with held_exit_signals():
                    if proc.poll() is None:
                        _stop(proc)
                    elif os.name != "nt":
                        procgroup.signal_group(proc.pid, signal.SIGKILL, session=True)
    killed = reason is not None
    return Bounded(argv=tuple(argv), returncode=None if killed else proc.returncode,
                   killed=killed, reason=reason, elapsed_s=round(time.monotonic() - start, 2),
                   stdout=stdout, stderr=stderr)


def _git(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> None:
    subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=str(cwd), env=dict(env),
                   check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=GIT_BUDGET_S)


# ---------------------------------------------------------------------------
# The payload
# ---------------------------------------------------------------------------

def extract_package(tarball: Path, dest: Path) -> Path:
    """Extract ``tarball`` under ``dest``; return the package directory.

    The archive is held to the rules :func:`build.tarball_facts` holds it to
    (every member under ``package/``, no absolute or ``..`` path, no link or
    device), and file modes are kept as npm would keep them.
    """
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tarball, mode="r:gz") as archive:
        for member in archive.getmembers():
            name = member.name
            parts = name.split("/")
            if name.startswith("/") or ".." in parts or not name.startswith(TARBALL_PREFIX):
                raise ProbeError(f"{tarball}: member {name!r} is not under {TARBALL_PREFIX!r}")
            target = dest / Path(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise ProbeError(f"{tarball}: member {name!r} is a link or device")
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise ProbeError(f"{tarball}: member {name!r} has no content")
            with source:
                target.write_bytes(source.read())
            target.chmod((member.mode & 0o755) | stat.S_IRUSR | stat.S_IWUSR)
    package = dest / TARBALL_PREFIX.rstrip("/")
    if not (package / "package.json").is_file():
        raise ProbeError(f"{tarball}: no {TARBALL_PREFIX}package.json")
    return package


def payload_surface(package_dir: Path) -> Dict[str, Any]:
    """The payload's own generated CLI surface (``dist/cli-surface.json``)."""
    try:
        return json.loads((Path(package_dir) / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProbeError(f"{package_dir}: cannot read dist/cli-surface.json ({exc})") from exc


def skill_dir_of(package_dir: Path) -> str:
    """The skill directory the plugin resolves ``{SKILL_DIR}`` to.

    Real path, as ``import.meta.dirname`` reports it.
    """
    return os.path.realpath(os.path.join(str(package_dir), *PAYLOAD_SKILL))


def is_inside(path: str, parent: Path) -> bool:
    try:
        Path(os.path.realpath(path)).relative_to(os.path.realpath(str(parent)))
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# OpenCode configuration
# ---------------------------------------------------------------------------

_ARCHIVE_SUFFIXES = (".tgz", ".tar.gz", ".tar", ".zip")


def stub_provider(base_url: str) -> Dict[str, Any]:
    """The stub model's ``providers`` entry. The package is one of the binary's
    own, so nothing is installed for it."""
    return {
        "name": PROVIDER, "package": "@opencode/ai/providers/openai-compatible",
        "settings": {"baseURL": base_url, "apiKey": "row7-probe-not-a-key"},
        "models": {MODEL: {"name": MODEL}},
    }


def opencode_config(plugin_dir: Path, base_url: str) -> Dict[str, Any]:
    """An ``opencode.json`` loading ``plugin_dir`` and serving the stub model.

    Refuses anything but an existing directory for ``plugins``: OpenCode loads
    no archive from disk, so a ``.tgz`` entry could prove nothing about the
    tarball.
    """
    spec = str(plugin_dir)
    if spec.lower().endswith(_ARCHIVE_SUFFIXES):
        raise ProbeError(f"refusing an archive in plugins: {spec} (extract it and name the directory)")
    if not Path(spec).is_dir():
        raise ProbeError(f"plugins must name an extracted package directory: {spec}")
    return {
        "$schema": "https://opencode.ai/config.json",
        "plugins": [spec],
        "providers": {PROVIDER: stub_provider(base_url)},
        "model": f"{PROVIDER}/{MODEL}",
    }


def write_project_config(project: Path, plugin_dir: Path, base_url: str) -> Path:
    """Write ``project/opencode.json`` (:func:`opencode_config`); return its path."""
    path = Path(project) / "opencode.json"
    path.write_text(json.dumps(opencode_config(plugin_dir, base_url), indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# A private server, and what it says about the plugin
# ---------------------------------------------------------------------------

_LISTENING = re.compile(r"\bhttp://127\.0\.0\.1:([0-9]+)")


class PrivateServer:
    """``opencode serve`` on a free loopback port, with a password of its own.

    A context manager. The server gets ``env`` and ``cwd`` (its default
    location, so an API request that names none is about that project), leads
    its own session and is stopped with everything it started. Its two streams
    go to ``diag``; the password goes to its environment alone.

    An answer can carry credentials (``GET /api/config`` does), so
    :meth:`request` returns it and a failure never quotes it: the message names
    the method, the path and the HTTP status.
    """

    USER = "opencode"

    def __init__(self, binary: str, env: Mapping[str, str], cwd: Path, diag: Path, label: str,
                 start_budget_s: float = SERVER_START_BUDGET_S):
        self.binary = binary
        self.env = dict(env)
        self.cwd = Path(cwd)
        self.stdout = Path(diag) / f"{label}.serve.stdout.txt"
        self.stderr = Path(diag) / f"{label}.serve.stderr.txt"
        self.start_budget_s = start_budget_s
        self.port: Optional[int] = None
        self._password = secrets.token_hex(16)
        self._proc: Optional["subprocess.Popen[bytes]"] = None
        # No proxy: the server is on loopback, whatever this process inherited.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def __enter__(self) -> "PrivateServer":
        self.stdout.parent.mkdir(parents=True, exist_ok=True)
        kwargs: Dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
            else {"start_new_session": True})
        try:
            with open(self.stdout, "wb") as out, open(self.stderr, "wb") as err, held_exit_signals():
                self._proc = subprocess.Popen(
                    [self.binary, "serve", "--hostname", "127.0.0.1", "--port", "0"],
                    cwd=str(self.cwd), env={**self.env, "OPENCODE_PASSWORD": self._password},
                    stdin=subprocess.DEVNULL, stdout=out, stderr=err, **kwargs)
            deadline = time.monotonic() + self.start_budget_s
            while self.port is None:
                found = _LISTENING.search(self.stdout.read_text(encoding="utf-8", errors="replace"))
                if found:
                    self.port = int(found.group(1))
                elif self._proc.poll() is not None:
                    raise ProbeError(f"opencode serve exited {self._proc.returncode} before it "
                                     f"listened; see {self.stderr}")
                elif time.monotonic() > deadline:
                    raise ProbeError(f"opencode serve did not listen within {self.start_budget_s:.0f}s")
                else:
                    time.sleep(0.05)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_exc: Any) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            with held_exit_signals():
                if proc.poll() is None:
                    _stop(proc)
                elif os.name != "nt":
                    procgroup.signal_group(proc.pid, signal.SIGKILL, session=True)

    def request(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None,
                budget_s: float = API_BUDGET_S) -> Any:
        """The answer's JSON (``None`` for an empty one), or :class:`ProbeError`."""
        what = f"opencode {method} {path}"
        token = base64.b64encode(f"{self.USER}:{self._password}".encode("ascii")).decode("ascii")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"})
        try:
            with self._opener.open(request, timeout=budget_s) as answer:
                raw = answer.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ProbeError(f"{what} answered HTTP {exc.code}") from None
        except TimeoutError:
            raise ProbeError(f"{what} did not answer within {budget_s:.0f}s") from None
        except (OSError, urllib.error.URLError, http.client.HTTPException) as exc:
            timed_out = isinstance(getattr(exc, "reason", None), TimeoutError)
            raise ProbeError(f"{what} did not answer within {budget_s:.0f}s" if timed_out else
                             f"{what} could not be asked ({type(exc).__name__})") from None
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError:
            # The parser's own message can quote the text it stopped at.
            raise ProbeError(f"{what} answered no JSON") from None


_URL_USERINFO = re.compile(r"//[^/@\s]*@")


def _plugin_spec(entry: Any) -> Optional[str]:
    """A ``plugins`` entry's package or path. Its options are dropped, and any
    ``user:token@`` a Git URL carries is blanked."""
    if isinstance(entry, dict):
        entry = entry.get("package")
    return _URL_USERINFO.sub("//", entry) if isinstance(entry, str) else None


def reduce_config(layers: Any) -> Dict[str, List[str]]:
    """``GET /api/config``'s layers, lowest first, as the only fields this probe uses.

    ``documents`` (the config files in force), ``plugin_specs`` and
    ``command_names`` (the commands config files define, which win over a
    plugin's of the same name). Built field by field, so a key nobody approved
    cannot come along.
    """
    if not isinstance(layers, list):
        raise ProbeError("opencode GET /api/config did not answer a list of layers")
    documents: List[str] = []
    specs: List[str] = []
    commands: List[str] = []
    for layer in layers:
        if not isinstance(layer, dict) or layer.get("type") != "document":
            continue
        if isinstance(layer.get("path"), str):
            documents.append(layer["path"])
        info = layer.get("info")
        if not isinstance(info, dict):
            continue
        plugins = info.get("plugins")
        specs += [spec for spec in map(_plugin_spec, plugins if isinstance(plugins, list) else []) if spec]
        named = info.get("commands")
        commands += [str(name) for name in (named if isinstance(named, dict) else {})]
    return {"documents": documents, "plugin_specs": specs, "command_names": commands}


def _location_data(answer: Any, what: str) -> List[Dict[str, Any]]:
    """The ``data`` list of a per-location answer."""
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, list):
        raise ProbeError(f"opencode {what} did not answer a list")
    return [item for item in data if isinstance(item, dict)]


@dataclass(frozen=True)
class PluginState:
    """What a private server says it loaded, and from which configuration."""

    spec: str
    plugins: Tuple[Dict[str, Any], ...] = ()
    config: Optional[Dict[str, List[str]]] = None
    error: Optional[str] = None

    @property
    def active(self) -> bool:
        return any(p["target"] and _spec_path(p["target"]) == _spec_path(self.spec)
                   and p["status"] == "active" for p in self.plugins)


def _loaded_plugins(server: PrivateServer) -> Tuple[Dict[str, Any], ...]:
    """Every plugin that is not one of OpenCode's own, and whether it loaded.

    Never a failure's text: it is the plugin's own exception, and the server's
    log has it.
    """
    listed = []
    for item in _location_data(server.request("GET", "/api/plugin"), "GET /api/plugin"):
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        if source.get("type") == "builtin":
            continue
        state = item.get("state") if isinstance(item.get("state"), dict) else {}
        listed.append({"id": item.get("id"), "source": source.get("type"),
                       "target": _plugin_spec(source.get("target") or source.get("path")),
                       "version": source.get("version"), "status": state.get("status")})
    return tuple(listed)


def wait_for_plugin(server: PrivateServer, spec: str, budget_s: float = PLUGIN_BUDGET_S) -> PluginState:
    """``spec``'s state once OpenCode has loaded or refused it.

    The server answers before its plugins are loaded and installs a missing npm
    package in the background, listing it only when that ended.
    """
    config = reduce_config(server.request("GET", "/api/config"))
    deadline = time.monotonic() + budget_s
    while True:
        plugins = _loaded_plugins(server)
        ours = [p for p in plugins if p["target"] and _spec_path(p["target"]) == _spec_path(spec)]
        if ours:
            error = None if ours[0]["status"] == "active" else \
                f"opencode did not load {spec}: its state is {ours[0]['status']!r}"
            return PluginState(spec, plugins, config, error)
        if time.monotonic() > deadline:
            return PluginState(spec, plugins, config,
                               f"opencode listed no plugin {spec} within {budget_s:.0f}s")
        time.sleep(0.2)


def read_plugin_state(binary: str, env: Mapping[str, str], cwd: Path, diag: Path, label: str,
                      spec: str) -> PluginState:
    """:func:`wait_for_plugin` on a private server started for it alone."""
    try:
        with PrivateServer(binary, env, cwd, diag, label) as server:
            return wait_for_plugin(server, spec)
    except ProbeError as exc:
        return PluginState(spec, error=str(exc))


_FRONTMATTER = re.compile(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$")
_SKILL_PATH = re.compile(r"(?:[A-Za-z]:)?[/\\][^\s\"'`]*?[/\\]skills[/\\]multi-llm(?=[/\\\s\"'`]|$)")


def expected_template(package_dir: Path, token: str) -> str:
    """The instructions the payload's command must submit after the arguments.

    ``dist/command.md`` with its frontmatter split off and every ``token``
    resolved to the payload's skill directory, worked out again from the
    payload's own bytes.
    """
    raw = (Path(package_dir) / "dist" / "command.md").read_text(encoding="utf-8")
    body = skill_dir_of(package_dir).join(raw.split(token))
    match = _FRONTMATTER.match(body)
    return match.group(2) if match else body


def command_facts(package_dir: Path, token: str, arguments: str = COMMAND_ARGUMENTS) -> Dict[str, str]:
    """What to look for in the prompt the command sent to the model (the stub's
    ``--facts``): each a name and a pattern, matched against the whole request.

    ``command_prompt`` is the contract: the argument text exactly as typed, a
    blank line, the payload's instructions, and nothing else on those lines. The
    others say which part was wrong when that one did not hold.
    """
    body = re.escape(expected_template(package_dir, token).strip())
    typed = re.escape(arguments)
    exact = {
        "command_prompt": rf"(?:\A|\n){typed}\n\n\s*{body}\s*(?:\n|\Z)",
        "command_arguments": rf"(?:\A|\n){typed}(?:\n|\Z)",
        "command_instructions": body,
        "token_left": re.escape(token),
        "placeholder_left": r"\$ARGUMENTS",
    }
    return {name: f"(?-i:{pattern})" for name, pattern in exact.items()}


def invoke_command(binary: str, env: Mapping[str, str], project: Path, stub: "StubModel", *,
                   package_dir: Path, spec: str, diag: Path, label: str,
                   token: Optional[str] = None,
                   budget_s: float = COMMAND_BUDGET_S) -> Dict[str, Any]:
    """``/multi-llm`` run in ``project`` through a private server's API, and what it did.

    ``stub`` must be armed with :func:`command_facts` of ``package_dir``, and
    the project's config must name it. OpenCode 2 has no command-line way to run
    a slash command (``run "/multi-llm x"`` is sent as plain text), so this is
    the request its own interface makes.

    * ``registered``: OpenCode lists the command and accepted the invocation;
    * ``matches_payload``: the prompt that reached the model is the typed
      arguments, a blank line and the payload's own instructions
      (:func:`command_facts`); ``arguments_verbatim`` and
      ``instructions_match`` are its two halves;
    * ``token_left`` / ``placeholder_left``: a ``{SKILL_DIR}`` or
      ``$ARGUMENTS`` reached the model;
    * ``skill_paths``: every absolute ``…/skills/multi-llm`` the instructions
      name (the current body routes to the tool and names none), each of which
      must be inside the payload;
    * ``plugin_specs``: the ``plugins`` entries in force, ``plugin_is_payload``
      whether they are ``package_dir`` alone, ``plugin_state`` what OpenCode
      says it loaded, ``shadowed_by_config`` whether a config file defines a
      command of the same name, which would hide the plugin's.

    ``error`` names the step that did not get an answer.
    """
    token = token or _sibling("build").SKILL_DIR_PLACEHOLDER
    paths = sorted(set(_SKILL_PATH.findall(expected_template(package_dir, token))))
    state = PluginState(spec)
    listed = accepted = False
    prompts: List[Mapping[str, Any]] = []
    error: Optional[str] = None
    try:
        with PrivateServer(binary, env, project, diag, label) as server:
            state = wait_for_plugin(server, spec)
            commands = _location_data(server.request("GET", "/api/command"), "GET /api/command")
            listed = any(item.get("name") == COMMAND_NAME for item in commands)
            session = server.request("POST", "/api/session", {"location": {"directory": str(project)}})
            session_id = ((session or {}).get("data") or {}).get("id")
            if not isinstance(session_id, str):
                raise ProbeError("opencode POST /api/session answered no session id")
            server.request("POST", f"/api/session/{urllib.parse.quote(session_id)}/command",
                           {"name": COMMAND_NAME, "text": COMMAND_ARGUMENTS})
            accepted = True
            deadline = time.monotonic() + budget_s
            while not prompts and time.monotonic() < deadline:
                time.sleep(0.1)
                # The title request carries no tools; the turn itself does.
                prompts = [entry for entry in stub.entries() if entry.get("has_tools")]
            if not prompts:
                raise ProbeError(f"the command's prompt never reached the model within {budget_s:.0f}s")
    except ProbeError as exc:
        error = str(exc)
    facts = set(prompts[0].get("facts") or []) if prompts else set()
    config = state.config or {"plugin_specs": [], "command_names": [], "documents": []}
    package_real = os.path.realpath(str(package_dir))
    return {
        "listed": listed,
        "registered": listed and accepted,
        "matches_payload": "command_prompt" in facts,
        "arguments_verbatim": "command_arguments" in facts,
        "instructions_match": "command_instructions" in facts,
        "token_left": "token_left" in facts,
        "placeholder_left": "placeholder_left" in facts,
        "skill_paths": paths,
        "skill_paths_inside": all(is_inside(p, package_dir) for p in paths),
        "plugin_specs": config["plugin_specs"],
        "plugin_state": list(state.plugins),
        "plugin_is_payload": state.active and bool(config["plugin_specs"]) and all(
            _spec_path(entry) == package_real for entry in config["plugin_specs"]),
        "shadowed_by_config": COMMAND_NAME in config["command_names"],
        "error": error or state.error,
    }


def command_problems(command: Mapping[str, Any]) -> List[str]:
    """What an :func:`invoke_command` result does not show, its ``plugins``
    entries aside (a directory for row 7, an npm pin for the registry check)."""
    problems = []
    if command["error"]:
        problems.append(command["error"])
    if not command["registered"]:
        problems.append(f"opencode registered no /{COMMAND_NAME} command it would run")
    elif not command["matches_payload"]:
        wrong = [text for held, text in (
            (command["arguments_verbatim"], "the arguments are not on lines of their own as typed"),
            (command["instructions_match"], "the instructions are not the payload's own"),
        ) if not held] or ["the arguments and the instructions are not joined by one blank line"]
        problems.append(f"/{COMMAND_NAME} did not submit the arguments, a blank line and the "
                        f"payload's instructions: {'; '.join(wrong)}")
    if command["token_left"]:
        problems.append(f"/{COMMAND_NAME} still carries an unresolved skill-dir token")
    if command["placeholder_left"]:
        problems.append(f"/{COMMAND_NAME} still carries a $ARGUMENTS placeholder")
    if command["shadowed_by_config"]:
        problems.append(f"a config file defines /{COMMAND_NAME} too, which hides the plugin's")
    if not command["skill_paths_inside"]:
        problems.append(f"the instructions name skill paths outside the payload: {command['skill_paths']}")
    return problems


def _spec_path(spec: str) -> str:
    """A path spec's real path; a package name, which is no path, unchanged."""
    if spec.startswith("file://"):
        spec = spec[len("file://"):]
    return os.path.realpath(spec) if os.path.isabs(spec) else spec


# ---------------------------------------------------------------------------
# The stub model
# ---------------------------------------------------------------------------

def text_scenario(name: str) -> Dict[str, Any]:
    """A stub scenario that only talks: a title for a title prompt, else ``OK``."""
    return {
        "name": f"opencode_row7_{name}",
        "description": "row-7 probe: a turn whose prompt is graded, answered as text",
        "prompts": [
            {"pattern": TITLE_PATTERN, "content": "Row seven probe"},
            {"pattern": "^", "content": "OK"},
        ],
    }


def scripted_call_scenario(tool_name: str, arguments: Mapping[str, Any], call_id: str) -> Dict[str, Any]:
    """A stub scenario: one ``tool_name`` call per request that advertises it.

    The request carrying our call's ``role: "tool"`` result gets a fixed
    terminal message, so the turn ends there. A session-title prompt gets a
    title, and anything else a plain ``OK``: a main request that does NOT
    advertise the tool is then answered as text, the run ends at exit 0 with no
    call, and the probe reports the tool unregistered rather than timing out.
    """
    return {
        "name": f"opencode_row7_{call_id}",
        "description": "row-7 probe: one scripted multi_llm call through opencode run",
        "scripted_tool_call": {
            "surfaces": ["chat"],
            "name": tool_name,
            "call_id": call_id,
            "arguments": dict(arguments),
            "terminal": f"row-7 probe: the {tool_name} call returned",
        },
        "prompts": [
            {"pattern": TITLE_PATTERN, "content": "Row seven probe"},
            {"pattern": "^", "content": "OK"},
        ],
    }


class StubModel:
    """``tests/container/stub_server.py`` on 127.0.0.1, armed with one scenario.

    A context manager: the server binds port 0 and publishes the port it got
    (no pick-then-bind race), its stdout and stderr and its request log stay in
    ``diag``, and it is stopped on exit. Each entry of :meth:`entries` is one
    request, written before its response was sent. ``facts`` arms the server's
    prompt-fact probe: an entry then names the patterns its prompt matched,
    never the prompt.
    """

    def __init__(self, scenario: Mapping[str, Any], diag: Path, label: str,
                 server: Path = STUB_SERVER, python: Optional[str] = None,
                 facts: Optional[Mapping[str, str]] = None):
        self.scenario = dict(scenario)
        self.facts = dict(facts or {})
        self.diag = Path(diag)
        self.label = label
        self.server = Path(server)
        self.python = python or sys.executable
        self.log = self.diag / f"{label}.stub-requests.jsonl"
        self.port: Optional[int] = None
        self._proc: Optional[subprocess.Popen] = None
        self._streams: List[Any] = []

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self) -> "StubModel":
        self.diag.mkdir(parents=True, exist_ok=True)
        scenario_path = self.diag / f"{self.label}.scenario.json"
        scenario_path.write_text(json.dumps(self.scenario, indent=2) + "\n", encoding="utf-8")
        port_file = self.diag / f"{self.label}.stub-port"
        port_file.unlink(missing_ok=True)
        arm: List[str] = []
        if self.facts:
            facts_path = self.diag / f"{self.label}.facts.json"
            facts_path.write_text(json.dumps(self.facts, indent=2) + "\n", encoding="utf-8")
            arm = ["--facts", str(facts_path)]
        env = dict(os.environ)
        # The server imports `tests.scenario_matcher` from the skill tree.
        env["PYTHONPATH"] = os.pathsep.join(
            [str(SKILL_SOURCE)] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
        out = open(self.diag / f"{self.label}.stub-stdout.txt", "wb")
        err = open(self.diag / f"{self.label}.stub-stderr.txt", "wb")
        self._streams = [out, err]
        with held_exit_signals():
            self._proc = subprocess.Popen(
                [self.python, str(self.server), "--port", "0", "--port-file", str(port_file),
                 "--log", str(self.log), "--scenario", str(scenario_path), *arm],
                env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        deadline = time.monotonic() + STUB_START_BUDGET_S
        while True:
            if port_file.exists():
                text = port_file.read_text(encoding="utf-8").strip()
                if text:
                    self.port = int(text)
                    return self
            if self._proc.poll() is not None:
                self.__exit__(None, None, None)
                raise ProbeError(f"the stub model exited {self._proc.returncode} before binding; "
                                 f"see {self.diag / (self.label + '.stub-stderr.txt')}")
            if time.monotonic() > deadline:
                self.__exit__(None, None, None)
                raise ProbeError(f"the stub model did not bind within {STUB_START_BUDGET_S}s")
            time.sleep(0.05)

    def __exit__(self, *_exc: Any) -> None:
        with held_exit_signals():
            proc, self._proc = self._proc, None
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=KILL_GRACE_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            for stream in self._streams:
                stream.close()
            self._streams = []

    def entries(self) -> List[Dict[str, Any]]:
        if not self.log.exists():
            return []
        out = []
        for line in self.log.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


# ---------------------------------------------------------------------------
# One scripted call through `opencode run`
# ---------------------------------------------------------------------------

def parse_events(text: str) -> List[Dict[str, Any]]:
    """``opencode run --format json``'s NDJSON, skipping anything that is not an object."""
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def assess_call(events: Sequence[Mapping[str, Any]], entries: Sequence[Mapping[str, Any]], *,
                tool_name: str, call_id: str) -> Dict[str, Any]:
    """What one run proves about the tool, from both sides of the wire.

    * ``advertised``: a model request's ``tools[]`` named ``tool_name`` (the
      stub logs every request's tool names), so OpenCode registered the tool
      and exposed it to the model;
    * ``served_call``: the stub answered such a request with our one call;
    * ``tool_status`` / ``output``: OpenCode's own ``tool_use`` event for that
      call id, and the string the tool's ``execute`` returned;
    * ``returned``: the ``role: "tool"`` text the next model request carried,
      and ``returned_identical`` when it hashes to ``output``;
    * ``outcome``: that text parsed — the plugin's JSON result, whose
      ``result`` is the dispatcher's ``MULTI_LLM_RESULT``.

    ``problems`` names every part that did not hold.
    """
    problems: List[str] = []
    advertised = any(tool_name in (entry.get("tool_names") or []) for entry in entries)
    scripted = [entry.get("scripted") or {} for entry in entries]
    served = any(s.get("phase") == "call" and s.get("declaration") for s in scripted)
    terminal = next((s for s in scripted if s.get("phase") == "terminal"), None)
    unmatched = sum(1 for entry in entries if entry.get("unmatched") or entry.get("unhandled"))

    part = None
    errors = []
    for event in events:
        if event.get("type") == "error":
            errors.append(json.dumps(event.get("error"))[:500])
        candidate = event.get("part") or {}
        if (event.get("type") == "tool_use" and candidate.get("tool") == tool_name
                and candidate.get("id") in (call_id, None)):
            part = candidate
    state = (part or {}).get("state") or {}
    output = state.get("output") if isinstance(state.get("output"), str) else None

    if not advertised:
        problems.append(f"no model request advertised {tool_name} in tools[]: the tool was not registered")
    elif not served:
        problems.append(f"the stub never served the scripted {tool_name} call")
    if part is None:
        problems.append(f"opencode emitted no tool_use event for {tool_name}")
    elif state.get("status") != "completed":
        problems.append(f"the {tool_name} call ended {state.get('status')!r}: {str(state.get('error'))[:300]}")

    returned = None
    identical = False
    if terminal is None:
        if advertised and served:
            problems.append("the tool's result never reached the model (no request carried it back)")
    else:
        identical = output is not None and terminal.get("output_sha") == _sha256(output)
        if identical:
            returned = output
        elif not terminal.get("output_truncated"):
            returned = terminal.get("output")
            problems.append("the text the model received differs from what the tool returned")
        else:
            problems.append("the model received a result that does not hash to the tool's output")

    outcome = None
    if returned is not None:
        try:
            outcome = json.loads(returned)
        except ValueError:
            problems.append("the returned result is not the plugin's JSON")
        else:
            if not isinstance(outcome, dict):
                outcome = None
                problems.append("the returned result is not a JSON object")
    return {
        "advertised": advertised, "served_call": served, "tool_status": state.get("status"),
        "tool_input": state.get("input"), "output": output, "returned": returned,
        "returned_identical": identical, "outcome": outcome, "error_events": errors,
        "unmatched_requests": unmatched, "problems": problems,
    }


def drive_scripted_call(binary: str, env: Mapping[str, str], project: Path, stub: StubModel, *,
                        tool_name: str, call_id: str, mode: str, diag: Path, label: str,
                        budget_s: float = RUN_BUDGET_S) -> Dict[str, Any]:
    """One ``opencode run`` in ``project`` whose model is ``stub``; :func:`assess_call` of it.

    The stub must already be armed (:func:`scripted_call_scenario`) and the
    project's config must name it. Adds ``bounded`` (how the run ended) and the
    run's ``opencode_exit``.
    """
    prompt = f"Run the {tool_name} tool with mode {mode}."
    bounded = run_bounded(
        [binary, "run", "--standalone", "--format", "json", "--print-logs", "--log-level", "info",
         "--model", f"{PROVIDER}/{MODEL}", prompt],
        cwd=project, env=env, budget_s=budget_s,
        stdout=diag / f"{label}.stdout.jsonl", stderr=diag / f"{label}.stderr.txt")
    events = parse_events(bounded.stdout.read_text(encoding="utf-8", errors="replace"))
    verdict = assess_call(events, stub.entries(), tool_name=tool_name, call_id=call_id)
    verdict["bounded"] = bounded
    verdict["opencode_exit"] = bounded.returncode
    if bounded.killed:
        verdict["problems"].append(f"opencode run was {bounded.describe()}")
    elif bounded.returncode != 0:
        verdict["problems"].append(f"opencode run exited {bounded.returncode}")
    return verdict


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------

class _Loopback(ThreadingHTTPServer):
    """No reverse lookup of 127.0.0.1 at bind (it hung the macOS runner; see
    ``stub_server.LoopbackHTTPServer``)."""

    daemon_threads = True

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Quiet: a client killed mid-request is how every discovery run ends."""


class RecordingRegistry:
    """A localhost "registry" that records every request and answers 404.

    Enough to learn whether a client asked it at all, which is the only
    question registry discovery puts to it. A context manager; :attr:`url` has
    no trailing slash.

    """

    def __init__(self) -> None:
        self.requests: List[Tuple[str, str]] = []
        self._lock = threading.Lock()
        self._server: Optional[_Loopback] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "RecordingRegistry":
        registry = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                with registry._lock:
                    registry.requests.append((self.command, self.path))
                body = b'{"error":"Not found"}'
                try:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the server was stopped while it was asking

            do_GET = do_POST = _answer

            def log_message(self, *_args: Any) -> None:
                pass

        self._server = _Loopback(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def package_requests(self, since: int = 0) -> List[str]:
        """Paths asked after the first ``since`` requests."""
        with self._lock:
            seen = self.requests[since:]
        return [path for method, path in seen if method == "GET"]

    def count(self) -> int:
        with self._lock:
            return len(self.requests)


def _apply_registry_candidate(iso: IsolatedEnv, setting: str, url: str) -> Dict[str, str]:
    """``iso``'s environment with only ``setting`` naming ``url``."""
    env = dict(iso.env)
    env.pop("npm_config_registry", None)
    if setting == "npm_config_registry":
        env["npm_config_registry"] = url + "/"
    elif setting == "home_npmrc":
        # npm reads the user file from `npm_config_userconfig` when set, so the
        # home `.npmrc` is only reached with that variable gone.
        env.pop("npm_config_userconfig", None)
        (iso.home / ".npmrc").write_text(f"registry={url}/\n", encoding="utf-8")
    elif setting == "bunfig":
        for where in (iso.home, iso.config_home):
            (where / ".bunfig.toml").write_text(f'[install]\nregistry = "{url}/"\n', encoding="utf-8")
    else:
        raise ValueError(f"unknown registry setting {setting!r}")
    return env


def discover_registry_settings(binary: str, root: Path, *,
                               inherited: Optional[Mapping[str, str]] = None,
                               candidates: Sequence[str] = REGISTRY_CANDIDATES,
                               budget_s: float = DISCOVERY_BUDGET_S) -> List[Dict[str, Any]]:
    """Which registry settings ``binary``'s package installer honours, measured.

    One private server per candidate, each in its own isolated home whose
    environment names no registry except through that one candidate, which
    points at a :class:`RecordingRegistry`. Its config names
    :data:`DISCOVERY_SPEC`, which nobody published, so OpenCode has to ask a
    registry for it and no answer can hand it code to run. Asking the recorder
    is ``honoured: True``. OpenCode reporting the plugin failed without having
    asked it is ``False``: it was refused by some other registry. Neither within
    the budget is ``None``, inconclusive (an unreachable default registry).
    """
    results: List[Dict[str, Any]] = []
    with RecordingRegistry() as recorder:
        for setting in candidates:
            iso = isolated_env(Path(root) / setting, binary=binary, registry=None, inherited=inherited)
            materialize(iso)
            env = _apply_registry_candidate(iso, setting, recorder.url)
            iso.opencode_config_dir.mkdir(parents=True, exist_ok=True)
            (iso.opencode_config_dir / "opencode.json").write_text(json.dumps({
                "$schema": "https://opencode.ai/config.json", "plugins": [DISCOVERY_SPEC],
            }), encoding="utf-8")
            work = iso.root / "work"
            work.mkdir(exist_ok=True)
            _git(["init", "-q"], work, iso.env)
            mark = recorder.count()
            started = time.monotonic()
            refused = False
            with PrivateServer(binary, env, work, iso.root, "discovery") as server:
                while (not recorder.package_requests(mark) and not refused
                       and time.monotonic() - started < budget_s):
                    refused = any(p["target"] == DISCOVERY_SPEC for p in _loaded_plugins(server))
                    time.sleep(0.2)
            asked = recorder.package_requests(mark)
            results.append({"setting": setting, "honoured": True if asked else False if refused else None,
                            "requests": len(asked), "elapsed_s": round(time.monotonic() - started, 2)})
    return results


def _origin(url: str) -> str:
    match = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*://[^/]+)", url)
    return match.group(1) if match else url


def installed_from(cache_dir: Path, registry: Optional[str] = None) -> Dict[str, Any]:
    """Where every package OpenCode installed came from, per its own lockfiles.

    Reads every ``package-lock.json`` OpenCode's installer left under its cache
    directory (``npm/<spec>/<stamp>/package-lock.json``; found by
    walking, not assumed), never one a package ships. ``foreign`` lists each
    ``resolved`` URL that is not under ``registry``.
    """
    cache_dir = Path(cache_dir)
    lockfiles = sorted(p for p in cache_dir.rglob("package-lock.json")
                       if "node_modules" not in p.relative_to(cache_dir).parts) \
        if cache_dir.is_dir() else []
    read: List[str] = []
    resolved: List[str] = []
    for lockfile in lockfiles:
        try:
            packages = json.loads(lockfile.read_text(encoding="utf-8")).get("packages") or {}
        except (OSError, ValueError):
            continue
        read.append(str(lockfile))
        resolved += [str(entry["resolved"]) for key, entry in packages.items()
                     if key and isinstance(entry, dict) and entry.get("resolved")]
    prefix = (registry.rstrip("/") + "/") if registry else None
    return {
        "lockfiles": read,
        "packages": len(resolved),
        "origins": sorted({_origin(url) for url in resolved}),
        "foreign": sorted(url for url in resolved if prefix and not url.startswith(prefix)),
    }


# ---------------------------------------------------------------------------
# Row 7
# ---------------------------------------------------------------------------

def _files(project: Path) -> set:
    found = set()
    for path in Path(project).rglob("*"):
        rel = path.relative_to(project)
        if rel.parts and rel.parts[0] == ".git":
            continue
        if path.is_file():
            found.add(rel.as_posix())
    return found


def make_project(project: Path, kind: str, env: Mapping[str, str]) -> None:
    """A disposable git project: with one commit, or (``no-commit``) none at all.

    The no-commit project holds the same files, uncommitted, exactly as a
    repository is right after ``git init``. It is never given a commit.
    """
    if kind not in PROJECT_KINDS:
        raise ValueError(f"unknown project kind {kind!r}")
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Row-7 probe project\n", encoding="utf-8")
    plan = project / PLAN
    plan.parent.mkdir(parents=True)
    plan.write_text("# Probe plan\n\nNothing reviews this plan; `status` reads it.\n", encoding="utf-8")
    _git(["init", "-q"], project, env)
    if kind == "committed":
        _git(["add", "-A"], project, env)
        _git(["-c", "user.name=row7-probe", "-c", "user.email=row7-probe@example.invalid",
              "-c", "commit.gpgsign=false", "commit", "-q", "-m", "row-7 probe fixture"],
             project, env)


def _project_dir(outcome: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The ``--project`` of the uv argv the tool ran: the skill dir it resolved."""
    argv = (outcome or {}).get("argv")
    if isinstance(argv, list) and "--project" in argv:
        index = argv.index("--project")
        if index + 1 < len(argv):
            return str(argv[index + 1])
    return None


def _dispatcher_script(outcome: Mapping[str, Any]) -> Optional[str]:
    """The script in the tool's ``uv ... -- python <script>`` invocation."""
    argv = outcome.get("argv")
    if isinstance(argv, list) and "--" in argv:
        index = argv.index("--") + 2
        if index < len(argv) and isinstance(argv[index], str):
            return argv[index]
    return None


def invocation_problems(graded: Mapping[str, Any], skill_dir: Path) -> List[str]:
    """Both the uv project and dispatcher must be the expected payload's own."""
    problems = []
    for key, expected, label in (("skill_dir", Path(skill_dir), "the tool ran skill dir"),
                                 ("script", Path(skill_dir) / "multi_llm.py", "the dispatcher script is")):
        observed = graded.get(key)
        if not isinstance(observed, str) or not Path(observed).is_absolute() \
                or os.path.realpath(observed) != os.path.realpath(expected):
            problems.append(f"{label} {observed!r}, not the payload's {expected}")
    return problems


def _error_text(outcome: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not outcome:
        return None
    # `output` too: an exit-1 dispatcher prints its error object on stdout (the
    # no-HEAD `GitError` arrives there, not on stderr).
    text = "\n".join(str(outcome.get(key) or "")
                     for key in ("message", "error", "stderr", "output")).strip()
    return text[-1500:] or None


def grade_call(call: Mapping[str, Any], *, mode: str, want_exit: int, want_state: str,
               surface: Mapping[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    """``call`` (:func:`drive_scripted_call`) against ``mode``'s documented result."""
    problems = list(call["problems"])
    outcome = call.get("outcome")
    if not isinstance(outcome, dict):
        problems.append("the tool returned no JSON object result")
        outcome = {}
    result = outcome.get("result") if isinstance(outcome.get("result"), dict) else None
    if outcome.get("ok") is not True:
        problems.append(f"the tool reported ok={outcome.get('ok')!r}, state {outcome.get('state')!r}, "
                        f"exit {outcome.get('exit')!r}")
    if outcome.get("exit") != want_exit:
        problems.append(f"the dispatcher exited {outcome.get('exit')!r}, not {want_exit}")
    if result is None:
        problems.append(f"the result carries no {surface['dispatcher']['result_marker']} payload")
    else:
        if result.get("mode") != mode:
            problems.append(f"the result is mode {result.get('mode')!r}, not {mode}")
        if result.get("state") != want_state or result.get("exit") != want_exit:
            problems.append(f"the result is state {result.get('state')!r} exit "
                            f"{result.get('exit')!r}, not {want_state} exit {want_exit}")
    evidence = {
        "ok": not problems,
        "exit": outcome.get("exit"),
        "state": outcome.get("state"),
        "result": result,
        "opencode_exit": call.get("opencode_exit"),
        "tool_advertised": call["advertised"],
        "returned_to_model": call.get("returned") is not None,
        "returned_identical": call["returned_identical"],
        "skill_dir": _project_dir(outcome),
        "script": _dispatcher_script(outcome),
    }
    if problems:
        evidence["problems"] = problems
        evidence["error"] = _error_text(outcome)
    return evidence, problems


def run_project(kind: str, root: Path, iso: IsolatedEnv, package_dir: Path, binary: str,
                surface: Mapping[str, Any], diag_root: Path) -> Tuple[Dict[str, Any], List[str]]:
    """Row 7 in one fresh project: the command, then ``init``, then ``status``."""
    failures: List[str] = []
    diag = diag_root / kind
    diag.mkdir(parents=True, exist_ok=True)
    project = Path(root) / f"project-{kind}"
    make_project(project, kind, iso.env)
    tool = surface["tool_name"]
    codes = surface["dispatcher"]["exit_codes"]
    states = surface["dispatcher"]["states"]
    skill_dir = skill_dir_of(package_dir)
    entry: Dict[str, Any] = {"kind": kind, "project": str(project)}

    token = _sibling("build").SKILL_DIR_PLACEHOLDER
    with StubModel(text_scenario("command"), diag, "command",
                   facts=command_facts(package_dir, token)) as stub:
        write_project_config(project, package_dir, stub.base_url)
        command = invoke_command(binary, iso.env, project, stub, package_dir=package_dir,
                                 spec=str(package_dir), diag=diag, label="command", token=token)

    call_id = f"call_mllm_row7_init_{kind.replace('-', '_')}"
    with StubModel(scripted_call_scenario(tool, INIT_ARGS, call_id), diag, "init") as stub:
        write_project_config(project, package_dir, stub.base_url)
        before = _files(project)
        init_call = drive_scripted_call(binary, iso.env, project, stub, tool_name=tool,
                                        call_id=call_id, mode="init", diag=diag, label="init")
        created = sorted(_files(project) - before)
    init, problems = grade_call(init_call, mode="init", want_exit=codes["ok"], want_state=states["ok"],
                                surface=surface)
    init_invocation = invocation_problems(init, Path(skill_dir))
    problems += init_invocation
    init["files_created"] = created
    if PROVIDERS_FILE not in created:
        problems.append(f"init created no {PROVIDERS_FILE} in the project")
    init["ok"] = not problems
    if problems:
        init["problems"] = problems
    failures += [f"{kind}: init: {p}" for p in problems]

    call_id = f"call_mllm_row7_status_{kind.replace('-', '_')}"
    with StubModel(scripted_call_scenario(tool, STATUS_ARGS, call_id), diag, "status") as stub:
        write_project_config(project, package_dir, stub.base_url)
        status_call = drive_scripted_call(binary, iso.env, project, stub, tool_name=tool,
                                          call_id=call_id, mode="status", diag=diag, label="status")
    status, problems = grade_call(status_call, mode="status", want_exit=codes["nothing_to_do"],
                                  want_state=states["nothing_to_do"], surface=surface)
    status_invocation = invocation_problems(status, Path(skill_dir))
    problems += status_invocation
    if status_call.get("outcome") and NO_RUN_LINE not in str(status_call["outcome"].get("output") or ""):
        problems.append(f"status did not report {NO_RUN_LINE!r} for a plan with no run")
    status["ok"] = not problems
    if problems:
        status["problems"] = problems
    failures += [f"{kind}: status: {p}" for p in problems]

    failures += [f"{kind}: command: {p}" for p in command_problems(command)]
    if not command["plugin_is_payload"]:
        failures.append(f"{kind}: plugins is {command['plugin_specs']} "
                        f"({command['plugin_state']}), not the extracted payload alone and loaded")
    # `command_skill_dir` is observed, not computed. The command body this
    # build ships routes to the tool and names no path, so the skill directory
    # the plugin resolved (`SKILL_DIR` in `src/index.mjs`, the same constant
    # the command resolves `{SKILL_DIR}` with) is read off the tool's own
    # uv argv (`--project <dir>`), and any path the template does name must be
    # inside the payload as well.
    observed = init["skill_dir"] or status["skill_dir"]
    inside = not init_invocation and not status_invocation and command["skill_paths_inside"]
    tool_registered = bool(init_call["advertised"] and status_call["advertised"])

    entry.update({
        "command_registered": not command_problems(command),
        "command_skill_dir": observed,
        "command_inside_payload": inside and command["plugin_is_payload"],
        "tool_registered": tool_registered,
        "plugin_specs": command["plugin_specs"],
        "command": command,
        "init": init,
        "status": status,
    })
    entry["ok"] = not [f for f in failures if f.startswith(f"{kind}:")]
    return entry, failures


@dataclass
class Steps:
    """The row's moving parts, swappable so the suite can grade the assembly offline."""

    read_version: Callable[[str], str] = None
    pinned_version: Callable[[], str] = None
    tarball_facts: Callable[[Path], Dict[str, Any]] = None
    discover: Callable[..., List[Dict[str, Any]]] = discover_registry_settings
    project: Callable[..., Tuple[Dict[str, Any], List[str]]] = run_project
    installed_from: Callable[..., Dict[str, Any]] = installed_from

    def __post_init__(self) -> None:
        if self.read_version is None:
            self.read_version = lambda binary: _sibling("bump")._read_version(binary)
        if self.pinned_version is None:
            self.pinned_version = lambda: _sibling("bump").pinned_version()
        if self.tarball_facts is None:
            self.tarball_facts = lambda path: _sibling("build").tarball_facts(path)


def new_evidence(tarball: Path, opencode: str, registry: str) -> Dict[str, Any]:
    """The row-7 evidence before anything ran: failing, with every required key."""
    return {
        "row": ROW, "pass": False, "opencode_version": None, "registry": registry,
        "tarball": {"path": str(Path(tarball).absolute()), "integrity": None, "digest": None},
        "probe_root": None,
        "isolation": {"env_cleared": [], "home": None},
        "projects": [], "failures": [],
        "opencode_binary": str(Path(opencode).absolute()),
        "started_at": _utc_now(), "finished_at": None,
    }


def _rmtree(path: Path) -> None:
    """``shutil.rmtree`` that also clears the read-only files uv's cache holds."""
    def retry(func: Callable, target: str, _exc: Any) -> None:
        try:
            os.chmod(target, stat.S_IRWXU)
            func(target)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:  # pragma: no cover - the builder's interpreter is newer
        shutil.rmtree(path, onerror=retry)


def row7(tarball: Path, opencode: str, registry: str, out: Path, keep: bool = False,
         steps: Optional[Steps] = None, tmp_parent: Optional[Path] = None) -> int:
    """The whole row; writes ``out`` in every case; 0 only on a pass."""
    steps = steps or Steps()
    evidence = new_evidence(tarball, opencode, registry)
    failures: List[str] = evidence["failures"]
    probe_root: Optional[Path] = None
    try:
        reg = _sibling("registry")
        try:
            evidence["registry"] = reg.require_single(registry)
        except reg.RegistryError as exc:
            raise ProbeError(str(exc)) from exc
        try:
            pin = steps.pinned_version()
        except Exception as exc:  # BumpError, a pin file gone
            raise ProbeError(f"no one opencode release to probe: {exc}") from exc
        evidence["pinned_version"] = pin
        binary = str(Path(opencode).absolute())
        if not os.path.isfile(binary):
            raise ProbeError(f"--opencode {binary} is not a file")
        try:
            answered = steps.read_version(binary)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProbeError(f"{binary} --version could not be read: {exc}") from exc
        evidence["opencode_version"] = answered
        if answered != pin:
            raise ProbeError(f"{binary} answers --version {answered!r}, not the pin {pin}; "
                             "refusing before the probe runs")
        tarball = Path(tarball).absolute()
        if not tarball.is_file():
            raise ProbeError(f"--tarball {tarball} is not a file")
        try:
            facts = steps.tarball_facts(tarball)
        except Exception as exc:  # build.PayloadError: an archive it cannot account for
            raise ProbeError(f"--tarball {tarball}: {exc}") from exc
        evidence["tarball"] = {"path": str(tarball), "integrity": facts["integrity"],
                               "digest": facts["digest"], "sha256": facts.get("sha256")}

        probe_root = Path(tempfile.mkdtemp(prefix="mllm-row7-", dir=tmp_parent)).resolve()
        evidence["probe_root"] = str(probe_root)
        diag = probe_root / "diagnostics"
        package_dir = extract_package(tarball, probe_root / "payload")
        surface = payload_surface(package_dir)
        iso = isolated_env(probe_root / "env", binary=binary, registry=evidence["registry"])
        if os.path.realpath(str(iso.home)) == os.path.realpath(real_home()):
            raise ProbeError("the isolated HOME resolved to the invoking user's home")
        materialize(iso)
        evidence["isolation"] = {
            "env_cleared": list(iso.cleared),
            "home": str(iso.home),
            "xdg": {name: iso.env[name] for name in sorted(iso.env) if name.startswith("XDG_")},
            "uv_cache": str(iso.uv_cache),
            "registry_setting": REGISTRY_SETTING,
            "registry_discovery": [],
        }

        discovery = steps.discover(binary, probe_root / "discovery")
        evidence["isolation"]["registry_discovery"] = discovery
        verdict = next((d for d in discovery if d.get("setting") == REGISTRY_SETTING), None)
        if not verdict or verdict.get("honoured") is not True:
            failures.append(f"registry: this opencode's package installer did not honour "
                            f"{REGISTRY_SETTING} ({verdict}), so the single registry cannot be "
                            "enforced the way the isolated environment sets it")

        for kind in PROJECT_KINDS:
            try:
                entry, problems = steps.project(kind, probe_root, iso, package_dir, binary,
                                                surface, diag)
            except (ProbeError, OSError, subprocess.SubprocessError) as exc:
                entry = {"kind": kind, "ok": False, "error": str(exc)}
                problems = [f"{kind}: {exc}"]
            evidence["projects"].append(entry)
            failures.extend(problems)
            if kind == PROJECT_KINDS[0]:
                evidence["isolation"]["uv_cache_entries_after_first_project"] = (
                    sum(1 for _ in iso.uv_cache.rglob("*")) if iso.uv_cache.is_dir() else 0)

        installed = steps.installed_from(iso.opencode_cache_dir, evidence["registry"])
        evidence["installed_from"] = installed
        if installed["foreign"]:
            failures.append("registry: OpenCode installed packages from outside the single "
                            f"registry: {installed['foreign'][:5]}")
        if not installed["lockfiles"]:
            # Expected, and recorded: the payload under test is loaded from a
            # directory and the stub's provider package is the binary's own. A
            # package that DID install from elsewhere is the failure above.
            installed["note"] = f"OpenCode installed no package under {iso.opencode_cache_dir}"
    except ProbeError as exc:
        failures.append(str(exc))
    except SystemExit as exc:  # an exit signal (install_exit_handlers): swept, then named
        failures.append(f"the probe was interrupted (exit {exc.code}) before it finished")
        raise
    except Exception as exc:  # noqa: BLE001 - the evidence must still be written
        failures.append(f"the probe itself failed: {type(exc).__name__}: {exc}")
        raise
    finally:
        evidence["pass"] = not failures and len(evidence["projects"]) == len(PROJECT_KINDS) and all(
            p.get("ok") for p in evidence["projects"])
        if not evidence["pass"] and not failures:
            failures.append("not every project ran")
        evidence["finished_at"] = _utc_now()
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        if not evidence["pass"]:
            print(f"row 7: FAIL ({len(failures)} failure(s)); evidence: {out}", file=sys.stderr)
            for failure in failures:
                print(f"  - {failure}", file=sys.stderr)
            if probe_root is not None:
                print(f"  diagnostics kept under {probe_root / 'diagnostics'}", file=sys.stderr)
        elif probe_root is not None and not keep:
            _rmtree(probe_root)
    if not evidence["pass"]:
        return 1
    print(f"row 7: PASS; evidence: {out}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    r7 = sub.add_parser("row7", help="the clean-install probe (gate row 7)")
    r7.add_argument("--tarball", required=True, type=Path, help="the gated .tgz")
    r7.add_argument("--opencode", required=True, help="the pinned binary (bump.py install)")
    r7.add_argument("--registry", required=True, help="Makefile OPENCODE_REGISTRY")
    r7.add_argument("--out", required=True, type=Path, help="where the row-7 evidence JSON goes")
    r7.add_argument("--keep", action="store_true", help="keep probe_root after a pass")
    args = parser.parse_args(argv)
    install_exit_handlers()
    try:
        return row7(args.tarball, args.opencode, args.registry, args.out, keep=args.keep)
    except Exception:  # noqa: BLE001 - the evidence is written; this is the diagnostic
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())

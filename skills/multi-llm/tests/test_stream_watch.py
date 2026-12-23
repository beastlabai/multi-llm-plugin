"""The stdout watch (`LLMProvider.stream_watch`): a dispatch whose watch gives a
reason is stopped early, through each lane's own timeout path, and recorded
`runner_error` (docs/development/providers.md#a-cli-that-loops).

No adapter declares one today, so the watch here is a test-local one: it gives its
reason after :data:`LIMIT` :data:`TICK` lines in a row. A Python stand-in prints them;
the lane tests lend the watch to the opencode adapter.
"""

import contextlib
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import attempt_classifier, dispatch_spawn, llm_client  # noqa: E402
from utils.process_capture import PipeCapture, StreamStopped  # noqa: E402
from utils.provider_outcome import FAILURE_CATEGORY_KEY, STREAM_STOP_KEY  # noqa: E402
from utils.provider_registry import _PROVIDERS  # noqa: E402
from utils.providers.base import PROFILE_AGENT_READONLY  # noqa: E402
from utils.retry_ladder import STATUS_RUNNER_ERROR, STATUS_TIMEOUT  # noqa: E402
from utils.review_orchestrator_base import attempt_ladder_status  # noqa: E402

LIMIT = 20

#: What the looping CLI prints: an event of the adapter's own stream that says
#: nothing, as a real loop's would be.
TICK = '{"type":"step_start"}'


class TickWatch:
    """Stops a CLI that printed :data:`LIMIT` :data:`TICK` lines in a row."""

    def __init__(self):
        self.streak = 0
        self._pending = b""

    def __call__(self, chunk):
        *lines, self._pending = (self._pending + chunk).split(b"\n")
        for line in lines:
            self.streak = self.streak + 1 if line.strip() == TICK.encode() else 0
            if self.streak >= LIMIT:
                return f"the CLI looped: {LIMIT} ticks in a row"
        return None


#: A run that loops past the limit, then answers and exits 0.
_RECOVERS = "import sys; sys.stdout.write((sys.argv[1] + '\\n') * 32 + 'the answer\\n')"


@pytest.mark.parametrize("selectable", [
    pytest.param(True, id="selector-drain",
                 marks=pytest.mark.skipif(os.name == "nt", reason="POSIX drain")),
    pytest.param(False, id="reader-threads"),
])
def test_a_run_that_exited_before_the_stop_keeps_its_own_ending(selectable, capsys):
    """The drain fed the watch the last tick of a run that then answered and
    exited 0 before the wait looked: the exit decides. Nothing is stopped, the
    capture is whole and ``stream_stop`` stays ``None``."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _RECOVERS, TICK],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    )
    loop, tripped = TickWatch(), threading.Event()

    def watch(chunk):
        reason = loop(chunk)
        if reason:
            tripped.set()
        return reason

    capture = PipeCapture(proc, selectable=selectable, watch=watch)
    try:
        assert proc.wait(timeout=30) == 0
        assert tripped.wait(30), "the drain never fed the watch the limit"
        out, err = capture.communicate(timeout=30)
    finally:
        capture.close()
    assert capture.stream_stop is None and proc.returncode == 0
    assert out == (TICK + "\n") * 32 + "the answer\n"
    assert err == ""
    assert "[STREAM_STOP]" not in capsys.readouterr().err


def test_no_adapter_declares_a_watch():
    """One is declared only for a CLI measured to loop without exiting."""
    assert [name for name, adapter in sorted(_PROVIDERS.items())
            if adapter.stream_watch() is not None] == []


# --------------------------------------------------------------------------- #
# Both lanes, through their real stop paths
# --------------------------------------------------------------------------- #

#: Prints :data:`TICK` forever; with ``progress``, something else between them.
_STAND_IN = textwrap.dedent("""\
    import os, sys, time
    with open(sys.argv[1], "w") as f:
        f.write(str(os.getpid()))
    while True:
        sys.stdout.write(sys.argv[3] + "\\n" + ("working\\n" if sys.argv[2] == "progress" else ""))
        sys.stdout.flush()
        time.sleep(0.002)
""")


@pytest.fixture
def stand_in(tmp_path):
    script = tmp_path / "looping_cli.py"
    script.write_text(_STAND_IN, encoding="utf-8")
    pidfile = tmp_path / "pid"

    def argv(mode="loop"):
        return [sys.executable, str(script), str(pidfile), mode, TICK]

    argv.pidfile = pidfile
    return argv


def _gone(pidfile):
    """The stand-in is no longer running (POSIX; Windows has no signal 0)."""
    if os.name == "nt":
        return True
    pid = int(pidfile.read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


@contextlib.contextmanager
def _lane_a_opencode(monkeypatch, argv):
    """``invoke_with_provider`` for opencode with its argv swapped for the
    stand-in; the real ``_run_provider_cli`` (and its sweep) runs."""
    adapter = _PROVIDERS["opencode"]

    @contextlib.contextmanager
    def no_dispatch_context(*_args, **_kwargs):
        class _Dispatch:
            refusal = None
        yield _Dispatch()

    monkeypatch.setattr(llm_client, "_resolve_executable", lambda name: ([name], False))
    monkeypatch.setattr(llm_client, "provider_dispatch_context", no_dispatch_context)
    # The registry's adapter is process-wide, so shadow its methods through the
    # instance ``__dict__``, whose undo deletes the key. Undoing an instance
    # ``setattr`` would leave the original bound method on the instance, where
    # it shadows a later test's class-level patch of the same method
    # (``test_provider_registry``'s session rung patches ``is_available`` on the
    # class), as ``test_lane_a_ladder._patch_adapter`` explains.
    monkeypatch.setitem(vars(adapter), "is_available", lambda: True)
    monkeypatch.setitem(vars(adapter), "build_command_for_transport",
                        lambda *a, **k: (list(argv), None))
    monkeypatch.setitem(vars(adapter), "resolve_env", lambda *a, **k: dict(os.environ))
    monkeypatch.setitem(vars(adapter), "stream_watch", TickWatch)
    yield


def test_lane_a_stops_the_loop_early_and_records_runner_error(
    monkeypatch, stand_in, tmp_path, capsys,
):
    with _lane_a_opencode(monkeypatch, stand_in()):
        started = time.monotonic()
        result = llm_client.invoke_with_provider(
            "hi", "opencode:m", timeout=600, cwd=str(tmp_path),
        )
        waited = time.monotonic() - started
    assert waited < 60, waited
    details = result["details"]
    assert result["success"] is False
    assert result["error"].startswith("the CLI looped: 20 ticks in a row")
    assert "rather than at its 600s timeout" in result["error"]
    assert "timed out" not in result["error"]
    assert details[STREAM_STOP_KEY].startswith("the CLI looped:")
    assert details[FAILURE_CATEGORY_KEY] == STATUS_RUNNER_ERROR
    assert attempt_ladder_status(result, details) == STATUS_RUNNER_ERROR
    # The plugin cut the run short: the salvage gate's deadline-kill rule holds.
    assert result["error_code"] == llm_client.ERROR_TIMEOUT
    assert details["salvage_text"] == ""
    assert "[STREAM_STOP]" in capsys.readouterr().err
    assert _gone(stand_in.pidfile)


def test_lane_a_still_times_out_a_run_that_prints(monkeypatch, stand_in, tmp_path):
    """The same stand-in printing something between the ticks is progress: the
    watch never trips and the deadline decides, as before."""
    with _lane_a_opencode(monkeypatch, stand_in("progress")):
        result = llm_client.invoke_with_provider(
            "hi", "opencode:m", timeout=2, cwd=str(tmp_path),
        )
    details = result["details"]
    assert result["error"].startswith("opencode timed out after 2s")
    assert STREAM_STOP_KEY not in details
    assert details[FAILURE_CATEGORY_KEY] == STATUS_TIMEOUT
    assert _gone(stand_in.pidfile)


def test_lane_a_spawn_raises_a_timeout_carrying_the_reason(stand_in):
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        llm_client._run_provider_cli(
            stand_in(), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=600, stdin=subprocess.DEVNULL,
            stream_watch=TickWatch(),
        )
    assert caught.value.stream_stop.startswith("the CLI looped:")
    assert caught.value.timeout == 600
    assert caught.value.tree_sweep is not None
    assert llm_client._sweep_confirmed(caught.value.tree_sweep)
    assert _gone(stand_in.pidfile)


def test_lane_b_stops_the_loop_early_and_records_runner_error(
    monkeypatch, stand_in, tmp_path,
):
    adapter = _PROVIDERS["opencode"]
    monkeypatch.setitem(vars(adapter), "build_agent_command_for_transport",
                        lambda *a, **k: (stand_in(), None))
    monkeypatch.setitem(vars(adapter), "stream_watch", TickWatch)
    monkeypatch.setattr(dispatch_spawn, "dispatch_child_env", lambda *a, **k: None)
    started = time.monotonic()
    capture = dispatch_spawn._spawn_in_context(
        provider=adapter, model="m", prompt="hi", profile=PROFILE_AGENT_READONLY,
        transport="argv", timeout=600, cwd=str(tmp_path),
    )
    assert time.monotonic() - started < 60
    assert capture.timed_out is True
    assert capture.stream_stop.startswith("the CLI looped: 20 ticks in a row")
    assert capture.kill_verdict in ("killed", "gone"), capture.kill_verdict
    status, line = attempt_classifier._classify_pre_parse(capture)
    assert status == STATUS_RUNNER_ERROR
    assert line.startswith("the CLI looped:")
    assert "rather than at its per-task timeout" in line
    assert _gone(stand_in.pidfile)


def test_the_executor_reads_a_deadline_kill_as_before():
    """No watch reason: rung 2, the per-task timeout line, unchanged."""
    capture = dispatch_spawn._Capture(timed_out=True)
    status, line = attempt_classifier._classify_pre_parse(capture)
    assert status == STATUS_TIMEOUT and "exceeded its per-task timeout" in line


def test_stream_stopped_is_a_timeout_for_every_lane_handler():
    assert issubclass(StreamStopped, subprocess.TimeoutExpired)

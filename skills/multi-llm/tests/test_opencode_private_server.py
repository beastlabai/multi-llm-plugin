"""What a dispatch settles before opencode's private server starts.

* a release below the floor is refused in both lanes, with one `--version` read
  and nothing else spawned: 1.x does not know the argv, and would answer some of
  it from another server;
* a missing database is made once, under a lock, because two servers creating it
  at the same moment can collide (measured on 2.6.7: 2 of 6).

The binary here is a shell script that logs its argv; nothing real is spawned.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import llm_client, process_control, runner_preflight  # noqa: E402
from utils import provider_registry as registry  # noqa: E402
from utils import subagent_executor as executor  # noqa: E402
from utils.providers import opencode as oc  # noqa: E402
from utils.providers.base import (  # noqa: E402
    PROFILE_AGENT_READONLY,
    PROFILE_AGENT_WRITE,
    PROFILE_GENERATE,
)

SKILL = Path(__file__).resolve().parent.parent
MODEL = "opencode/big-pickle"
POSIX = pytest.mark.skipif(os.name == "nt", reason="a POSIX shell script stands in for opencode")


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    oc.sweep_config_home()
    oc.reset_hermetic_state()
    executor.reset_version_cache()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    for name in oc.CONFIG_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    yield
    oc.sweep_config_home()
    oc.reset_hermetic_state()
    executor.reset_version_cache()


@pytest.fixture
def provider():
    return registry.get_provider("opencode")


@pytest.fixture
def fake_opencode(tmp_path, monkeypatch):
    """``opencode`` first on PATH: logs its argv, prints ``version`` for
    ``--version``, runs ``body`` for anything else. Returns ``(install, calls)``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.txt"

    def install(version="opencode v2.6.7", body="echo '[]'"):
        script = bin_dir / "opencode"
        script.write_text(
            f'#!/bin/sh\necho "$*" >> "{log}"\n'
            f'if [ "$1" = --version ]; then echo "{version}"; exit 0; fi\n{body}\n',
            encoding="utf-8")
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def calls():
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    return install, calls


# --------------------------------------------------------------------------- #
# The floor
# --------------------------------------------------------------------------- #

class TestTheFloor:
    @POSIX
    @pytest.mark.cli_version_read
    @pytest.mark.config_read
    @pytest.mark.opencode_database
    @pytest.mark.parametrize("printed", ["1.19.6", "opencode v2.6.6"])
    def test_an_older_release_is_refused_in_both_lanes(self, fake_opencode, printed):
        """One cached version read, then nothing: no `run`, no config read, no
        database made, no directory claimed."""
        install, calls = fake_opencode
        install(printed)
        found = printed.rpartition("v")[2]
        for _ in range(2):
            lane_a = llm_client.invoke_with_provider(
                prompt="hi", model_spec=f"opencode:{MODEL}", timeout=5)
            assert lane_a["success"] is False
            assert f"opencode {found} is older than {oc.OpenCodeProvider.min_version}" in lane_a["error"]
            assert "opencode upgrade --major" in lane_a["error"]
        for profile in (PROFILE_AGENT_READONLY, PROFILE_AGENT_WRITE):
            lane_b = executor._spawn_child(
                provider=registry.get_provider("opencode"), model=MODEL, prompt="hi",
                profile=profile, transport="argv", timeout=5, cwd=None)
            assert lane_b.launch_error and f"opencode {found} is older" in lane_b.launch_error
            assert lane_b.argv == []
        assert calls() == ["--version"]
        assert oc._CONFIG_HOME is None
        assert not (Path(os.environ["XDG_DATA_HOME"])).exists()

    @pytest.mark.parametrize("read,given,refused", [
        ("2.6.7", None, False),
        ("2.7.0", None, False),          # newer: a warning elsewhere, never a refusal
        ("2.10.0-beta.3", None, False),
        ("1.19.6", None, True),
        ("", None, False),               # unreadable: refuses nothing
        ("unknown", None, False),
        ("1.19.6", "2.6.7", False),      # the caller's own read wins
        ("2.6.7", "1.19.6", True),
        ("1.19.6", "unknown", False),
    ])
    def test_which_version_is_refused(self, provider, monkeypatch, read, given, refused):
        monkeypatch.setattr(type(provider), "gate_version", lambda self: read)
        for profile in (PROFILE_GENERATE, PROFILE_AGENT_READONLY, PROFILE_AGENT_WRITE):
            with provider.hermetic_dispatch(profile, MODEL, runner_version=given) as refusal:
                assert bool(refusal) is refused
                assert (oc._ACTIVE.get() is None) is refused

    def test_a_probe_is_not_asked_for_a_version(self, provider, monkeypatch):
        """The preflight has judged it already, and a listing makes no turn."""
        monkeypatch.setattr(type(provider), "gate_version",
                            lambda self: pytest.fail("read the version"))
        monkeypatch.setattr(oc, "ensure_database", lambda *_a: pytest.fail("made a database"))
        with provider.hermetic_dispatch(
            PROFILE_AGENT_READONLY, MODEL, model_turn=False
        ) as refusal:
            assert refusal is None


# --------------------------------------------------------------------------- #
# The first database
# --------------------------------------------------------------------------- #

class TestWhereTheDatabaseIs:
    @pytest.mark.parametrize("env,expected", [
        ({"HOME": "/h"}, ("/h", ".local", "share", "opencode", "opencode.db")),
        ({"HOME": "/h", "XDG_DATA_HOME": "/d"}, ("/d", "opencode", "opencode.db")),
        ({"XDG_DATA_HOME": "/d", "OPENCODE_DB": "other.db"}, ("/d", "opencode", "other.db")),
        ({"XDG_DATA_HOME": "/d", "OPENCODE_DB": "/abs/other.db"}, ("/abs/other.db",)),
        ({"XDG_DATA_HOME": "/d", "OPENCODE_DB": ""}, ("/d", "opencode", "opencode.db")),
        ({"XDG_DATA_HOME": "/d", "OPENCODE_DB": ":memory:"}, None),
    ])
    def test_the_path(self, env, expected):
        assert oc.database_path(env) == (None if expected is None else os.path.join(*expected))


@pytest.mark.opencode_database
class TestEnsureDatabase:
    @pytest.fixture
    def spawned(self, monkeypatch):
        """The seam, making the database the way a server would."""
        calls = []

        def spawn(argv, env, cwd, timeout):
            calls.append({"argv": list(argv), "env": env, "timeout": timeout})
            time.sleep(0.02)
            Path(oc.database_path(env)).write_text("db", encoding="utf-8")

        monkeypatch.setattr(oc, "_spawn_config_read", spawn)
        return calls

    def test_a_missing_one_is_made_by_one_private_server(self, spawned):
        for _ in range(2):
            oc.ensure_database()
        assert len(spawned) == 1
        assert spawned[0]["argv"] == ["opencode", "api", "--standalone", "GET", "/api/config"]
        assert spawned[0]["timeout"] == oc.DATABASE_WAIT_S

    @pytest.mark.parametrize("value", ["other.db", None])
    def test_the_env_it_is_given_decides(self, spawned, tmp_path, value):
        env = {"XDG_DATA_HOME": str(tmp_path / "elsewhere")}
        if value:
            env["OPENCODE_DB"] = value
        oc.ensure_database(env)
        assert (tmp_path / "elsewhere" / "opencode" / (value or "opencode.db")).exists()
        assert spawned[0]["env"] is env

    def test_an_existing_one_or_none_on_disk_costs_nothing(self, spawned, tmp_path):
        """Every run after a machine's first: no lock file, no directory."""
        oc.ensure_database({"XDG_DATA_HOME": str(tmp_path / "m"), "OPENCODE_DB": ":memory:"})
        assert not (tmp_path / "m").exists()
        folder = tmp_path / "data" / "opencode"
        folder.mkdir(parents=True)
        (folder / "opencode.db").write_text("db", encoding="utf-8")
        oc.ensure_database()
        assert spawned == []
        assert [p.name for p in folder.iterdir()] == ["opencode.db"]

    def test_concurrent_slots_make_it_once(self, spawned):
        """Whoever did not get the lock waits until the file is there."""
        ready = threading.Barrier(6)
        present = []

        def slot():
            ready.wait(timeout=30)
            oc.ensure_database()
            present.append(os.path.exists(oc.database_path(os.environ)))

        threads = [threading.Thread(target=slot) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert present == [True] * 6
        assert len(spawned) == 1

    def test_one_still_being_made_is_waited_for(self, spawned):
        """The file is there before its tables are, so what says "done" is the lock."""
        path = Path(oc.database_path(os.environ))
        path.parent.mkdir(parents=True)
        maker = process_control.PhaseLock(f"{path}.multi-llm.lock")
        maker.acquire()
        path.write_text("no tables yet", encoding="utf-8")
        slot = threading.Thread(target=oc.ensure_database)
        slot.start()
        try:
            slot.join(timeout=0.3)
            assert slot.is_alive()
        finally:
            maker.release()
        slot.join(timeout=30)
        assert not slot.is_alive()
        assert spawned == []

    def test_a_leftover_lock_nobody_holds_is_taken_and_given_back(self, spawned, monkeypatch):
        """Every run after one that made the database here: no wait, no spawn."""
        monkeypatch.setattr(oc.time, "sleep", lambda _s: pytest.fail("waited"))
        path = Path(oc.database_path(os.environ))
        path.parent.mkdir(parents=True)
        path.write_text("db", encoding="utf-8")
        leftover = Path(f"{path}.multi-llm.lock")
        leftover.touch()
        for _ in range(2):
            oc.ensure_database()
        assert spawned == [] and leftover.exists()
        after = process_control.PhaseLock(str(leftover))
        after.acquire()
        after.release()

    def test_a_refused_slot_asks_again_soon(self, spawned, monkeypatch):
        """Slots starting together take a leftover lock in turn, each for under a
        millisecond, so a long pause here would be most of what they wait."""
        path = Path(oc.database_path(os.environ))
        path.parent.mkdir(parents=True)
        path.write_text("db", encoding="utf-8")
        other = process_control.PhaseLock(f"{path}.multi-llm.lock")
        other.acquire()
        pauses = []

        def sleep(seconds):
            pauses.append(seconds)
            other.release()

        monkeypatch.setattr(oc.time, "sleep", sleep)
        oc.ensure_database()
        assert len(pauses) == 1 and pauses[0] <= 0.02

    @POSIX
    @pytest.mark.config_read
    def test_several_processes_make_it_once(self, fake_opencode, tmp_path):
        """The file appears at once and its content half a second later: none
        of them may return in between."""
        install, calls = fake_opencode
        database = tmp_path / "data" / "opencode" / "opencode.db"
        install(body=f'printf "" >> "{database}"; sleep 0.5; echo x >> "{database}"; echo "[]"')
        code = ("import sys, os; sys.path.insert(0, sys.argv[1]); "
                "from utils.providers import opencode as oc; oc.ensure_database(); "
                "print(open(oc.database_path(os.environ)).read())")
        def start():
            return subprocess.Popen([sys.executable, "-c", code, str(SKILL)], cwd=str(tmp_path),
                                    stdout=subprocess.PIPE, text=True)

        children = [start(), start()]
        deadline = time.monotonic() + 30
        while not database.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        children.append(start())  # this one finds the file from the first
        assert [child.communicate(timeout=60)[0].strip() for child in children] == ["x"] * 3
        assert calls() == ["api --standalone GET /api/config"]
        assert database.read_text(encoding="utf-8") == "x\n"

    @pytest.mark.parametrize("failure", ["directory", "lock", "spawn", "nothing-made"])
    def test_a_failure_is_silent(self, monkeypatch, capfd, tmp_path, failure):
        """Preparation may never refuse a dispatch: the slot finds out itself."""
        def boom(*_args, **_kwargs):
            raise OSError("no")

        monkeypatch.setattr(oc, "_spawn_config_read", lambda *_a: None)
        if failure == "directory":
            (tmp_path / "data").write_text("a file", encoding="utf-8")
        elif failure == "lock":
            monkeypatch.setattr(process_control.PhaseLock, "acquire", boom)
        elif failure == "spawn":
            monkeypatch.setattr(oc, "_spawn_config_read", boom)
        assert oc.ensure_database() is None
        assert capfd.readouterr() == ("", "")

    def test_a_lock_held_too_long_is_not_waited_for(self, spawned, monkeypatch, tmp_path):
        monkeypatch.setattr(oc, "DATABASE_WAIT_S", 0.0)
        path = oc.database_path(os.environ)
        os.makedirs(os.path.dirname(path))
        other = process_control.PhaseLock(path + ".multi-llm.lock")
        other.acquire()
        try:
            oc.ensure_database()
        finally:
            other.release()
        assert spawned == []

    def test_a_config_read_asks_for_it_unless_a_caller_is_counting(self, monkeypatch):
        """Making one can take longer than a deadline that is not ours."""
        order = []
        monkeypatch.setattr(oc, "ensure_database", lambda env=None: order.append(("database", env)))
        monkeypatch.setattr(oc, "_spawn_config_read",
                            lambda argv, env, cwd, timeout: order.append(("read", env)))
        env = {"A": "1"}
        oc._read_config(env, None)
        oc._read_config(env, None, timeout=5)
        assert order == [("database", env), ("read", env), ("read", env)]

    @pytest.mark.model_catalog
    def test_the_catalog_read_asks_for_it_first(self, provider, monkeypatch):
        """In the env of the listing itself."""
        order = []
        monkeypatch.setattr(oc, "ensure_database", lambda env=None: order.append(("database", env)))
        monkeypatch.setattr(oc, "_list_models", lambda argv, env: order.append(("list", env)))
        assert provider.describe_unlisted_model(MODEL).known is None
        assert [what for what, _env in order] == ["database", "list"]
        assert order[0][1] == order[1][1] and oc.PROJECT_CONFIG_ENV in order[0][1]

    def test_the_auth_probe_asks_for_it_first(self, monkeypatch):
        """Under the probe's own env, and once: a second model needs no probe."""
        order = []
        monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(oc, "ensure_database", lambda env=None: order.append(("database", env)))

        def probe(argv, env=None):
            order.append((argv[1], env))
            return subprocess.CompletedProcess(
                list(argv), 0, '[{"id": "openrouter", "connections": [{"type": "env"}]}]', "")

        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        executor.reset_auth_cache()
        for _ in range(2):
            assert executor._detect_auth(
                "opencode", "openrouter/a/b", key="driver.subagent_runner",
                spec="opencode:openrouter/a/b", profile=PROFILE_AGENT_WRITE) == "ok"
        executor.reset_auth_cache()
        assert [what for what, _env in order] == ["database", "auth"]
        assert order[0][1] == order[1][1]

    def test_every_model_turn_asks_for_it_before_it_starts(self, provider, monkeypatch):
        order = []
        monkeypatch.setattr(oc, "ensure_database", lambda *_a: order.append(oc._ACTIVE.get()))
        for profile in (PROFILE_GENERATE, PROFILE_AGENT_READONLY, PROFILE_AGENT_WRITE):
            with provider.hermetic_dispatch(profile, MODEL) as refusal:
                assert refusal is None
        assert order == [None, None, None]

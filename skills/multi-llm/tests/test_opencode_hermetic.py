"""M4 (donor §2.3) — hermetic opencode runs, and the directory lifecycle under them.

The goal: neutralize the user's own opencode config, which can otherwise silently
change the effective model, agent or permission set per machine and per
repository. The mechanism is an empty, **run-scoped** ``XDG_CONFIG_HOME``, with
``XDG_DATA_HOME`` retained so stored auth still resolves — auth is never
config-borne.

The five ship gates §2.3 names are the five classes below:

* ``TestGateAAuthRetention``        — stored auth survives the redirect
* ``TestGateBCustomProvider``       — a provider declared to *multi-llm* still
  resolves from ``OPENCODE_CONFIG_CONTENT`` alone; one declared **only** in the
  user's own opencode config is refused before spawn rather than mis-resolved
* ``TestGateCProjectConfigIsolation`` — a workspace ``opencode.json`` no longer
  changes the effective run
* ``TestGateDConcurrency``          — N concurrent slots create exactly one
  directory, share it, and none observes another's env
* ``TestGateECleanup``             — the directory is gone after normal exit, a
  slot timeout and a ``KeyboardInterrupt``, and a user-supplied
  ``XDG_CONFIG_HOME`` is never touched

Everything here is offline. The gates whose *subject* is opencode's own behaviour
(a, c) carry a ``live``-marked assertion against the real binary, on a scratch
HOME with no model call and no network; the offline half pins what this repo
controls — the env delta and the argv — and grades it on the
``config_layers.<pin>.json`` capture.

The directory does **not** have to stay empty: opencode may seed files in it.
That is no per-slot state, so the one-shared-directory rule stands and cleanup is
``rmtree``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import llm_client  # noqa: E402
from utils import subagent_executor as executor  # noqa: E402
from utils import dispatch_spawn  # noqa: E402
from utils import provider_registry as registry  # noqa: E402
from utils.providers import opencode as oc  # noqa: E402
from tests import opencode_fixtures as oc_pin  # noqa: E402
from utils.providers.base import (  # noqa: E402
    PROFILE_AGENT_READONLY,
    PROFILE_AGENT_WRITE,
    PROFILE_GENERATE,
    version_tuple,
)

#: XDG variables that must reach the child untouched. ``XDG_DATA_HOME`` is what
#: keeps the database and its credentials reachable; ``XDG_CACHE_HOME`` holds ``models.json``, and
#: §6.3 measured a cold cache degrading *silently* (exit 0, empty stderr, a
#: truncated model list), which is why redirecting it alongside the config home
#: is the tempting symmetry and is forbidden.
PASSTHROUGH_XDG = (
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
)


@pytest.fixture(autouse=True)
def clean_hermetic_state():
    """No directory, no memoised help read and no warn-once state leaks a test."""
    oc.sweep_config_home()
    oc.reset_hermetic_state()
    yield
    oc.sweep_config_home()
    oc.reset_hermetic_state()


@pytest.fixture
def provider():
    return registry.get_provider("opencode")


@pytest.fixture
def user_xdg(tmp_path, monkeypatch):
    """A user-supplied ``XDG_CONFIG_HOME`` with a real opencode config in it.

    Every test runs against one, because "the user's own config home is
    overridden but never touched" is only meaningful when there is one.
    """
    home = tmp_path / "user-config"
    (home / "opencode").mkdir(parents=True)
    (home / "opencode" / "opencode.json").write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "opencode/should-never-win",
                "provider": {
                    "only-in-user-config": {
                        "options": {"baseURL": "https://gateway.invalid/v1"},
                        "models": {"private-model": {}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    for name in PASSTHROUGH_XDG:
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    return home


def _use_config(tmp_path, monkeypatch, body: str) -> Path:
    """Point the loader at one override file, the way `runner_env.use` does."""
    path = tmp_path / "hermetic-config.yaml"
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("MULTI_LLM_PROVIDERS_CONFIG", str(path))
    registry._config = None
    return path


def _child_env(provider, model: str, profile: str) -> dict:
    """The child environment a spawn site would compose, delta rules included."""
    delta = llm_client.expand_env_home(provider.resolve_env(model, profile))
    env = {**os.environ, **delta}
    for key in provider.get_remove_env() or ():
        env.pop(key, None)
    return env


@pytest.fixture
def scratch_opencode(tmp_path, monkeypatch):
    """The real binary's launcher on a scratch HOME, or a skip.

    Every opencode directory is under ``tmp_path``, so nothing of the
    developer's is opened, and egress dies on a closed port. Returns
    ``run(argv, env=None, cwd=None)``.
    """
    if not shutil.which("opencode"):
        pytest.skip("opencode is not installed")
    home = tmp_path / "scratch-home"
    dirs = {"HOME": home, "XDG_CONFIG_HOME": home / ".config",
            "XDG_DATA_HOME": home / ".local" / "share", "XDG_CACHE_HOME": home / ".cache",
            "XDG_STATE_HOME": home / ".local" / "state", "TMPDIR": home / "tmp"}
    for name, path in dirs.items():
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(path))
    for name in list(os.environ):
        if name.startswith("OPENCODE") or name.endswith("_API_KEY"):
            monkeypatch.delenv(name)
    for name, value in {
        "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost", "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }.items():
        monkeypatch.setenv(name, value)

    def run(argv, env=None, cwd=None, given=""):
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=120,
                              env=env, cwd=cwd or str(home), input=given)

    adapter = registry.get_provider("opencode")
    found = adapter.parse_version(run(["opencode", "--version"]).stdout)
    if not found or version_tuple(found) < version_tuple(adapter.min_version):
        pytest.skip(f"opencode {found} is below the floor")
    return run


#: The temp dir every process on the machine shares.
_SHARED_TEMP = os.path.realpath(tempfile.gettempdir())


def _hermetic_dirs_on_disk() -> set:
    root = Path(tempfile.gettempdir())
    return {str(p) for p in root.glob(f"{oc.HERMETIC_DIR_PREFIX}*")}


@pytest.fixture
def new_hermetic_dirs(tmp_path, monkeypatch):
    """Directories *this test* created, ignoring any other process's.

    A concurrent orchestrator (or another pytest process) legitimately has its
    own directory in the shared temp dir, and one it made between this test's
    baseline and its check read as this test's leak. So the test gets a temp
    dir of its own (``gettempdir()``, where ``mkdtemp`` puts the config home),
    and only the difference from its own baseline is its business.
    """
    own = Path(os.path.realpath(tmp_path)) / "own-temp"
    own.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(own))
    baseline = _hermetic_dirs_on_disk()

    def _new() -> list:
        return sorted(_hermetic_dirs_on_disk() - baseline)

    return _new


def test_another_process_s_config_home_is_not_this_test_s(provider, user_xdg, new_hermetic_dirs):
    """Stands in for a concurrent run: a config home made in the shared temp
    dir after the baseline is never counted as one this test created (it was,
    when the scan read the shared temp dir), and the test's own still is."""
    elsewhere = tempfile.mkdtemp(prefix=oc.HERMETIC_DIR_PREFIX, dir=_SHARED_TEMP)
    try:
        assert new_hermetic_dirs() == []
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            [mine] = new_hermetic_dirs()
            assert Path(mine).parent == Path(tempfile.gettempdir())
    finally:
        os.rmdir(elsewhere)
    assert new_hermetic_dirs() == []


# --------------------------------------------------------------------------- #
# Gate (a) — stored auth retention
# --------------------------------------------------------------------------- #

class TestGateAAuthRetention:
    """Exactly one variable changes, so a logged-in opencode stays logged in."""

    def test_only_the_config_home_is_redirected(self, provider, user_xdg):
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet") as r:
            assert r is None
            delta = provider.resolve_env("opencode/sonnet", PROFILE_AGENT_READONLY)

        changed = sorted(key for key in delta if key.startswith("XDG_"))
        assert changed == ["XDG_CONFIG_HOME"], (
            "redirecting any XDG variable other than the config home is what "
            "breaks stored auth (XDG_DATA_HOME) or silently truncates the model "
            "catalog (XDG_CACHE_HOME)"
        )

    def test_the_retained_variables_reach_the_child_unchanged(
        self, provider, user_xdg
    ):
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            env = _child_env(provider, "opencode/sonnet", PROFILE_AGENT_READONLY)

        for name in PASSTHROUGH_XDG:
            assert env[name] == os.environ[name], f"{name} was not passed through"
        assert env["XDG_CONFIG_HOME"] != str(user_xdg)

    def test_the_users_own_config_home_is_overridden_never_deleted(
        self, provider, user_xdg
    ):
        marker = user_xdg / "opencode" / "opencode.json"
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            pass
        assert marker.is_file(), "a user-supplied XDG_CONFIG_HOME must never be removed"

    @pytest.mark.live
    def test_a_stored_key_survives_the_redirect(self, provider, scratch_opencode):
        """The real gate: `opencode auth list` names the same stored credential
        under the run's environment, and none with another data directory."""
        stored = scratch_opencode(
            ["opencode", "auth", "import", "--standalone"],
            given=json.dumps([{
                "id": "cred_000000000001test0000000000", "integrationID": "openrouter",
                "label": "API key", "active": True,
                "value": {"type": "key", "key": "sk-canary-not-a-key-live"}}]))
        assert stored.returncode == 0, "`auth import` failed"
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            env = _child_env(provider, "opencode/sonnet", PROFILE_AGENT_READONLY)
            redirected = scratch_opencode(provider.auth_check, env)
            moved = scratch_opencode(
                provider.auth_check, {**env, "XDG_DATA_HOME": env["XDG_CONFIG_HOME"]})
        assert provider.classify_auth_probe(redirected.stdout, "", redirected.returncode) is True
        assert provider.classify_auth_probe(moved.stdout, "", moved.returncode) is False


# --------------------------------------------------------------------------- #
# Gate (b) — custom providers
# --------------------------------------------------------------------------- #

class TestGateBCustomProvider:
    """Declared to multi-llm: it survives. Declared only to opencode: refused."""

    CONFIG = (
        "providers:\n"
        "  opencode:\n"
        "    config_providers:\n"
        "      my-gateway:\n"
        "        options:\n"
        "          baseURL: https://gateway.example.com/v1\n"
        "        models:\n"
        "          my-model: {}\n"
    )

    def test_a_declared_provider_is_carried_in_the_config_content(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        _use_config(tmp_path, monkeypatch, self.CONFIG)
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "my-gateway/my-model") as r:
            assert r is None, "a provider declared to multi-llm must not be refused"
            env = _child_env(provider, "my-gateway/my-model", PROFILE_AGENT_READONLY)

        document = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert list(document["provider"]) == ["my-gateway"], (
            "the carrier must hold only the block the slot needs — it is a "
            "last-applied merge layer, so whatever it carries wins"
        )
        assert document["provider"]["my-gateway"]["options"]["baseURL"] == (
            "https://gateway.example.com/v1"
        )
        # The user's config home is unreachable while it resolves.
        assert env["XDG_CONFIG_HOME"] != str(user_xdg)

    def test_the_carrier_holds_no_credential(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        """Credentials stay in opencode's store under the retained XDG_DATA_HOME."""
        _use_config(tmp_path, monkeypatch, self.CONFIG)
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "my-gateway/my-model"):
            env = _child_env(provider, "my-gateway/my-model", PROFILE_AGENT_READONLY)

        blob = env["OPENCODE_CONFIG_CONTENT"].lower()
        for secret in ("apikey", "api_key", "token", "secret", "password"):
            assert secret not in blob

    def test_a_built_in_provider_carries_no_provider_block(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        """A built-in provider needs no provider block: the content is there for
        the containment policies alone."""
        _use_config(tmp_path, monkeypatch, self.CONFIG)
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet") as r:
            assert r is None
            env = _child_env(provider, "opencode/sonnet", PROFILE_AGENT_READONLY)

        document = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert set(document) == {"$schema", "policies"}

    def test_a_block_in_the_2x_shape_goes_under_the_2x_key(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        """opencode translates each key's own spelling, and reads nothing from a
        block written under the other's."""
        _use_config(
            tmp_path, monkeypatch,
            "providers:\n  opencode:\n    config_providers:\n      my-gateway:\n"
            "        package: 'aisdk:@ai-sdk/openai-compatible'\n"
            "        settings: {baseURL: 'https://gateway.example.com/v1'}\n"
            "        models: {my-model: {}}\n")
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "my-gateway/my-model") as r:
            assert r is None
            env = _child_env(provider, "my-gateway/my-model", PROFILE_AGENT_READONLY)
        document = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert list(document["providers"]) == ["my-gateway"]
        assert "provider" not in document

    def test_an_inherited_config_carrier_is_stripped(
        self, provider, user_xdg, monkeypatch
    ):
        """`OPENCODE_CONFIG_CONTENT` is a merge layer applied LAST.

        An inherited one would survive — and win over — the redirect, which is
        exactly the containment this section exists to provide.
        """
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"model": "smuggled/in"}')
        monkeypatch.setenv("OPENCODE_CONFIG", "/home/someone/opencode.json")
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", "/home/someone/opencode")
        # Read before our own switch, it would put the project's config back
        # (rig `project_switch_undone`).
        monkeypatch.setenv("OPENCODE_CONFIG_PROJECT_DISABLE", "0")
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            env = _child_env(provider, "opencode/sonnet", PROFILE_AGENT_READONLY)

        # The value the child sees is ours (the T4.1 policies), never
        # the inherited one.
        assert "smuggled" not in env["OPENCODE_CONFIG_CONTENT"]
        assert "model" not in json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert "OPENCODE_CONFIG" not in env
        assert "OPENCODE_CONFIG_DIR" not in env
        assert "OPENCODE_CONFIG_PROJECT_DISABLE" not in env

    def test_a_provider_only_in_the_users_config_is_refused_before_spawn(
        self, provider, user_xdg, new_hermetic_dirs
    ):
        """The negative half: refused with a named error, never mis-resolved.

        A silent model-resolution failure is the one outcome the redirect may not
        produce — it does not return a worse answer, it burns the slot.
        """
        with provider.hermetic_dispatch(
            PROFILE_AGENT_READONLY, "only-in-user-config/private-model"
        ) as refusal:
            assert refusal, "an unreconstructible provider must be refused"
            assert "only-in-user-config" in refusal
            assert "config_providers" in refusal
            assert "hermetic: off" in refusal
        # Refused BEFORE anything was claimed: no directory was created.
        assert oc._CONFIG_HOME is None
        assert new_hermetic_dirs() == []

    def test_declaring_it_to_multi_llm_is_the_whole_migration_ask(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        """The same slug stops being refused once it is declared here."""
        _use_config(
            tmp_path, monkeypatch,
            "providers:\n"
            "  opencode:\n"
            "    config_providers:\n"
            "      only-in-user-config:\n"
            "        options:\n"
            "          baseURL: https://gateway.invalid/v1\n"
            "        models:\n"
            "          private-model: {}\n",
        )
        with provider.hermetic_dispatch(
            PROFILE_AGENT_READONLY, "only-in-user-config/private-model"
        ) as refusal:
            assert refusal is None

    def test_the_refusal_reaches_the_lane_b_spawn_site_with_nothing_spawned(
        self, provider, user_xdg, monkeypatch
    ):
        def _must_not_run(**_kwargs):  # pragma: no cover - the point of the test
            raise AssertionError("a refused slot must never reach the spawn")

        monkeypatch.setattr(dispatch_spawn, "_spawn_in_context", _must_not_run)
        capture = executor._spawn_child(
            provider=provider, model="only-in-user-config/private-model",
            prompt="hi", profile=PROFILE_AGENT_READONLY, transport="argv",
            timeout=5, cwd=None,
        )
        assert capture.launch_error and "only-in-user-config" in capture.launch_error
        assert capture.argv == []

    def test_the_refusal_reaches_the_lane_a_spawn_site(self, provider, user_xdg):
        with patch("shutil.which", return_value="/usr/bin/opencode"), \
                patch("utils.llm_client.subprocess.run") as spawned:
            result = llm_client.invoke_with_provider(
                prompt="hi",
                model_spec="opencode:only-in-user-config/private-model",
                timeout=5,
            )
        assert result["success"] is False
        assert "only-in-user-config" in result["error"]
        assert spawned.call_count == 0

    def test_an_unparseable_user_config_never_becomes_a_refusal(
        self, provider, user_xdg
    ):
        """A config problem may not end a run — the same rule R3 follows."""
        (user_xdg / "opencode" / "opencode.json").write_text("{not json", encoding="utf-8")
        with provider.hermetic_dispatch(
            PROFILE_AGENT_READONLY, "only-in-user-config/private-model"
        ) as refusal:
            assert refusal is None

    @pytest.mark.parametrize(
        "block",
        [
            {"options": {"timeout": 30}},
            {"models": {"some-new-model": {}}},
            {"options": {"timeout": 30}, "models": {"some-new-model": {}}},
        ],
        ids=["options-only", "extra-models", "both"],
    )
    def test_an_override_of_a_built_in_is_not_a_definition(
        self, provider, user_xdg, block
    ):
        """Only a provider *implementation* is unreconstructible.

        A block that adds a model to, or tweaks options on, a provider opencode
        already has still resolves after the redirect — it merely loses the
        override. Refusing it would be exactly the over-refusal this design
        forbids, and it is the single most likely shape in a real config.
        """
        (user_xdg / "opencode" / "opencode.json").write_text(
            json.dumps({"provider": {"openai": block}}), encoding="utf-8"
        )
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "openai/gpt-5.5") as r:
            assert r is None

    @pytest.mark.parametrize(
        "block",
        [
            {"npm": "@ai-sdk/some-provider", "models": {"private-model": {}}},
            {"options": {"baseURL": "https://gateway.invalid/v1"},
             "models": {"private-model": {}}},
            {"package": "aisdk:@ai-sdk/some-provider"},
            {"settings": {"baseURL": "https://gateway.invalid/v1"}},
        ],
        ids=["npm-package", "custom-base-url", "2x-package", "2x-base-url"],
    )
    def test_only_an_implementation_source_is_unreconstructible(
        self, provider, user_xdg, block
    ):
        """The two shapes that cannot be rebuilt once the config is out of reach."""
        (user_xdg / "opencode" / "opencode.json").write_text(
            json.dumps({"providers" if {"package", "settings"} & set(block) else "provider":
                        {"only-in-user-config": block}}), encoding="utf-8"
        )
        with provider.hermetic_dispatch(
            PROFILE_AGENT_READONLY, "only-in-user-config/private-model"
        ) as refusal:
            assert refusal and "only-in-user-config" in refusal


# --------------------------------------------------------------------------- #
# Gate (c) — project-config isolation
# --------------------------------------------------------------------------- #

class TestGateCProjectConfigIsolation:
    """A workspace `opencode.json` must stop deciding what the run does."""

    def test_the_run_env_closes_the_project_config_layer(self, provider, user_xdg):
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            env = _child_env(provider, "opencode/sonnet", PROFILE_AGENT_READONLY)

        # The redirect removes the GLOBAL layer only; this closes the workspace's
        # `opencode.json` and every `.opencode/` on the walk up.
        assert env[oc.PROJECT_CONFIG_ENV] == "1"

        # opencode's own home, where it looks for user-level skills. `HOME`, the
        # data directory and the caches stay put.
        assert env["OPENCODE_TEST_HOME"] == env["XDG_CONFIG_HOME"]
        assert env.get("HOME") == os.environ.get("HOME")

    def test_the_capture_re_measures_the_containment_on_every_bump(
        self, provider, user_xdg
    ):
        """`config_layers.<pin>.json`'s `hermetic_config_content`: a global, a
        project and a `~/.opencode` config are all present, and under the
        environment this adapter emits only its own content is in force. A
        release that drops one of the switches fails here at its bump, not in a
        user's run."""
        recorded = json.loads(oc_pin.CONFIG_LAYERS.read_text(encoding="utf-8"))["cases"]
        case = recorded["hermetic_config_content"]
        assert case["global_files"] and case["project_files"] and case["home_files"]
        documents = [layer for layer in case["layers"] if layer["type"] == "document"]
        assert len(documents) == 1 and "path" not in documents[0]
        assert list(documents[0]["info"]["providers"]) == ["stub"]
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            delta = provider.resolve_env("opencode/sonnet", PROFILE_AGENT_READONLY)
        assert set(case["env"]) <= set(delta), "the capture's env is not the one emitted"
        assert case["env"]["OPENCODE_TEST_HOME"] == case["env"]["XDG_CONFIG_HOME"]
        # The control: without them the project's layer is in force.
        control = recorded["project_layer"]["layers"]
        assert any(layer.get("path", "").startswith("/rig/home/ws/") for layer in control)

    def test_the_config_home_the_child_sees_is_empty_and_ours(
        self, provider, user_xdg
    ):
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            env = _child_env(provider, "opencode/sonnet", PROFILE_AGENT_READONLY)
            home = Path(env["XDG_CONFIG_HOME"])
            assert home.is_dir()
            assert list(home.iterdir()) == []
            assert home.name.startswith(oc.HERMETIC_DIR_PREFIX)
            if os.name != "nt":  # POSIX mode bits: Windows keeps only a read-only flag
                assert oct(home.stat().st_mode & 0o777) == "0o700"

    def test_the_argv_is_the_same_inside_and_outside_the_context(self, provider, user_xdg):
        """The containment is all environment."""
        def argv():
            return provider.build_agent_command(
                "hi", "opencode/sonnet", PROFILE_AGENT_READONLY)

        outside = argv()
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            assert argv() == outside

    @pytest.mark.live
    @pytest.mark.config_read
    def test_the_real_binary_sees_only_our_content(self, provider, scratch_opencode, tmp_path):
        """The real gate: a workspace config, a global one and `~/.opencode` stop
        applying, and what is left is this adapter's own content."""
        leak = json.dumps({
            "model": "opencode/should-never-win",
            "agent": {"zzz-marker": {"description": "x", "mode": "subagent"}},
            "provider": {"leaked": {"npm": "x", "options": {"apiKey": "sk-canary-not-a-key-live"}}},
        })
        workspace = tmp_path / "workspace"
        home = Path(os.environ["HOME"])
        for directory in (workspace, home / ".config" / "opencode", home / ".opencode"):
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "opencode.json").write_text(leak, encoding="utf-8")

        control = oc._read_config(None, str(workspace))
        assert control is not None and "leaked" in control.providers
        assert control.providers["leaked"] == oc.ProviderDecl(custom=True, has_key=True)
        assert "sk-canary" not in repr(control)

        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            env = _child_env(provider, "opencode/sonnet", PROFILE_AGENT_READONLY)
            done = scratch_opencode(oc.CONFIG_READ_ARGV, env, str(workspace))
        assert done.returncode == 0
        documents = [layer["info"] for layer in json.loads(done.stdout) if "info" in layer]
        assert len(documents) == 1
        ours = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert documents[0]["policies"] == ours["policies"]
        assert not {"providers", "model", "agents", "permissions"} & set(documents[0])


# --------------------------------------------------------------------------- #
# T8.5 — the user's own config, read through `opencode api GET /api/config`
# --------------------------------------------------------------------------- #

class TestUserConfigReader:
    """`_user_defines_provider` onto the reader: jsonc fixed, memoised, and a
    reader failure never changes today's verdict."""

    #: What the route prints for a user whose only config is a commented
    #: `opencode.jsonc` declaring `only-in-jsonc`: opencode parses what
    #: `json.load` cannot (the capture's `jsonc_commented`, renamed).
    JSONC_RESOLVED = oc_pin.config_layers("jsonc_commented").replace('"stub"', '"only-in-jsonc"')

    @pytest.fixture
    def jsonc_user(self, tmp_path, monkeypatch):
        home = tmp_path / "jsonc-config"
        (home / "opencode").mkdir(parents=True)
        (home / "opencode" / "opencode.jsonc").write_text(
            '{\n  // a comment\n  "provider": {"only-in-jsonc": {\n'
            '    "npm": "@ai-sdk/openai-compatible",\n'
            '    "options": {"baseURL": "http://127.0.0.1:9/v1",},\n  },},\n}\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
        monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
        return home

    def _serve(self, monkeypatch, stdout, code=0):
        calls = []

        def spawn(argv, env, cwd, timeout):
            calls.append({"argv": list(argv), "env": env})
            if stdout is None:
                return None
            return subprocess.CompletedProcess(list(argv), code, stdout, "")

        monkeypatch.setattr(oc, "_spawn_config_read", spawn)
        return calls

    def test_a_commented_jsonc_provider_is_now_refused_before_spawn(
        self, provider, jsonc_user, monkeypatch
    ):
        calls = self._serve(monkeypatch, self.JSONC_RESOLVED)
        with provider.hermetic_dispatch(
            PROFILE_AGENT_READONLY, "only-in-jsonc/m"
        ) as refusal:
            assert refusal and "only-in-jsonc" in refusal
            assert "sk-canary" not in refusal
        # The read is the user's own: no hermetic delta.
        assert calls == [{"argv": ["opencode", "api", "--standalone", "GET", "/api/config"],
                          "env": None}]

    def test_a_plain_json_config_is_answered_without_a_spawn(
        self, provider, tmp_path, monkeypatch
    ):
        """Only a plain global `opencode.json`, no `OPENCODE_CONFIG*`, no
        project config: the file read is conclusive and nothing is spawned."""
        home = tmp_path / "plain-config"
        (home / "opencode").mkdir(parents=True)
        (home / "opencode" / "opencode.json").write_text(json.dumps({
            "provider": {"only-in-json": {
                "npm": "@ai-sdk/openai-compatible",
                "options": {"baseURL": "http://127.0.0.1:9/v1"},
            }},
        }), encoding="utf-8")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
        for name in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("OPENCODE_DISABLE_PROJECT_CONFIG", "1")
        calls = self._serve(monkeypatch, self.JSONC_RESOLVED)
        assert oc._user_defines_provider("only-in-json")
        assert not oc._user_defines_provider("openrouter")
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "openrouter/m") as refusal:
            assert refusal is None
        assert calls == []

    @pytest.mark.parametrize("override,switch,skipped", [
        (None, "1", True), (None, "TRUE", True), (None, "0", False), (None, "yes", False),
        ("1", None, True), ("0", "1", False), ("", "1", False), ("true", "0", True),
    ])
    def test_whether_the_projects_config_is_skipped_as_opencode_reads_it(
        self, tmp_path, monkeypatch, override, switch, skipped
    ):
        """The first of the two variables that is set decides, and only `1` and
        `true` say yes; with the layer in force, a project config needs
        opencode's own read."""
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "none"))
        for name in oc.CONFIG_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        for name, value in (("OPENCODE_CONFIG_PROJECT_DISABLE", override),
                            ("OPENCODE_DISABLE_PROJECT_CONFIG", switch)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)
        (tmp_path / "opencode.json").write_text("{}", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        assert oc._user_config_files_conclusive() is skipped

    def test_the_file_read_alone_used_to_miss_it(self, jsonc_user):
        """The pre-T8.5 reader, kept as the fallback, still cannot parse it."""
        assert oc._user_defines_provider_from_files("only-in-jsonc") is False

    @pytest.mark.parametrize(
        "stdout, code",
        [(None, 0), ("{not json", 0), ("{}", 1)],
        ids=["spawn-failure", "non-json", "exit-1"],
    )
    def test_an_unreadable_reader_result_still_never_refuses(
        self, provider, jsonc_user, monkeypatch, stdout, code
    ):
        """Reader failure → today's file read → an unparseable file → dispatch."""
        self._serve(monkeypatch, stdout, code)
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "only-in-jsonc/m") as refusal:
            assert refusal is None

    def test_the_read_is_memoised_per_process(self, provider, jsonc_user, monkeypatch):
        calls = self._serve(monkeypatch, self.JSONC_RESOLVED)
        for _ in range(3):
            assert oc._user_defines_provider("only-in-jsonc")
            assert not oc._user_defines_provider("openrouter")
        assert len(calls) == 1
        # A failed read is cached too.
        oc.reset_hermetic_state()
        calls = self._serve(monkeypatch, None)
        oc._user_defines_provider("x")
        oc._user_defines_provider("y")
        assert len(calls) == 1

    def test_a_bounded_read_never_poisons_the_memo(self, jsonc_user, monkeypatch):
        calls = self._serve(monkeypatch, None)
        assert oc.read_user_declared_config(timeout=0.5) is None
        calls = self._serve(monkeypatch, self.JSONC_RESOLVED)
        assert oc.read_user_declared_config() is not None
        assert len(calls) == 1

    def test_an_override_read_through_the_reader_is_not_a_definition(
        self, provider, user_xdg, monkeypatch
    ):
        monkeypatch.setenv("OPENCODE_CONFIG", str(user_xdg / "elsewhere.json"))
        calls = self._serve(monkeypatch, oc_pin.config_layers("builtin_override_keyed"))
        assert oc._user_defines_provider("openrouter") is False
        assert len(calls) == 1


# --------------------------------------------------------------------------- #
# Gate (d) — concurrency
# --------------------------------------------------------------------------- #

class TestGateDConcurrency:
    """One directory per process, shared by every concurrent slot."""

    SLOTS = 8

    def test_concurrent_slots_create_exactly_one_directory_and_share_it(
        self, provider, user_xdg, new_hermetic_dirs
    ):
        # +1: the main thread waits on it too, so the assertions below run while
        # every slot is genuinely inside its context.
        barrier = threading.Barrier(self.SLOTS + 1)
        seen: list = []
        errors: list = []
        release = threading.Event()

        def slot() -> None:
            try:
                with provider.hermetic_dispatch(
                    PROFILE_AGENT_READONLY, "opencode/sonnet"
                ):
                    delta = provider.resolve_env(
                        "opencode/sonnet", PROFILE_AGENT_READONLY
                    )
                    seen.append(delta["XDG_CONFIG_HOME"])
                    barrier.wait(timeout=30)
                    # Hold the claim until every slot has taken one, so the
                    # directory is genuinely shared rather than sequentially
                    # created and destroyed.
                    release.wait(timeout=30)
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [threading.Thread(target=slot) for _ in range(self.SLOTS)]
        for thread in threads:
            thread.start()
        barrier.wait(timeout=30)
        try:
            assert len(set(seen)) == 1, f"slots did not share one directory: {seen}"
            assert len(new_hermetic_dirs()) == 1
        finally:
            release.set()
            for thread in threads:
                thread.join(timeout=30)

        assert errors == []
        # Last one out removes it.
        assert new_hermetic_dirs() == []

    def test_no_slot_observes_another_slots_env(self, provider, user_xdg):
        """A slot outside the context sees today's env, concurrently with one inside."""
        inside_ready = threading.Event()
        finish = threading.Event()
        observed: dict = {}

        def held() -> None:
            with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
                inside_ready.set()
                finish.wait(timeout=30)

        thread = threading.Thread(target=held)
        thread.start()
        try:
            assert inside_ready.wait(timeout=30)
            # This thread never entered the context: its env delta must carry no
            # hermetic keys at all, even while another slot holds one.
            observed = provider.resolve_env("opencode/sonnet", PROFILE_AGENT_READONLY)
        finally:
            finish.set()
            thread.join(timeout=30)

        assert "XDG_CONFIG_HOME" not in observed
        assert oc.PROJECT_CONFIG_ENV not in observed


# --------------------------------------------------------------------------- #
# Gate (e) — cleanup
# --------------------------------------------------------------------------- #

class TestGateECleanup:
    """`finally` plus an idempotent `atexit` sweep, and nothing borrowed is deleted."""

    def test_normal_exit_removes_the_directory(self, provider, user_xdg):
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            home = provider.resolve_env(
                "opencode/sonnet", PROFILE_AGENT_READONLY
            )["XDG_CONFIG_HOME"]
            assert Path(home).is_dir()
        assert not Path(home).exists()
        assert oc._CONFIG_HOME is None

    @pytest.mark.parametrize(
        "raised",
        [
            RuntimeError("a dispatch blew up"),
            subprocess.TimeoutExpired(cmd=["opencode"], timeout=1.0),
            KeyboardInterrupt(),
        ],
        ids=["exception", "slot-timeout", "keyboard-interrupt"],
    )
    def test_every_abnormal_exit_removes_the_directory(
        self, provider, user_xdg, raised
    ):
        home = None
        with pytest.raises(type(raised)):
            with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
                home = provider.resolve_env(
                    "opencode/sonnet", PROFILE_AGENT_READONLY
                )["XDG_CONFIG_HOME"]
                raise raised
        assert home and not Path(home).exists()
        assert oc._CONFIG_HOME is None

    def test_a_user_supplied_config_home_survives_untouched(self, provider, user_xdg):
        marker = user_xdg / "opencode" / "opencode.json"
        before = marker.read_text(encoding="utf-8")
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            pass
        oc.sweep_config_home()
        assert marker.read_text(encoding="utf-8") == before
        assert Path(os.environ["XDG_CONFIG_HOME"]) == user_xdg

    def test_the_sweep_is_idempotent_and_registered(self, provider, user_xdg):
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            pass
        assert oc._ATEXIT_REGISTERED, "the atexit backstop must be registered"
        # Tolerates the directory already being gone, however many times.
        oc.sweep_config_home()
        oc.sweep_config_home()
        assert oc._CONFIG_HOME is None

    def test_a_non_empty_directory_is_still_removed(self, provider, user_xdg):
        """opencode may write in there — `rmtree`, not `rmdir`."""
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet"):
            home = Path(
                provider.resolve_env(
                    "opencode/sonnet", PROFILE_AGENT_READONLY
                )["XDG_CONFIG_HOME"]
            )
            (home / "opencode").mkdir()
            (home / "opencode" / "opencode.jsonc").write_text("{}", encoding="utf-8")
        assert not home.exists()

    def test_the_lane_b_spawn_site_releases_in_a_finally(
        self, provider, user_xdg, new_hermetic_dirs
    ):
        """The `finally` half, at the spawn site rather than in a helper."""
        seen: dict = {}

        def _boom(**_kwargs):
            seen["active"] = oc._ACTIVE.get()
            raise RuntimeError("the dispatch blew up")

        with patch.object(dispatch_spawn, "_spawn_in_context", _boom):
            with pytest.raises(RuntimeError):
                executor._spawn_child(
                    provider=provider, model="opencode/sonnet", prompt="hi",
                    profile=PROFILE_AGENT_READONLY, transport="argv",
                    timeout=5, cwd=None,
                )

        assert seen["active"] is not None, "the spawn ran outside the context"
        assert oc._ACTIVE.get() is None
        assert oc._CONFIG_HOME is None
        assert new_hermetic_dirs() == []

    def test_the_lane_a_spawn_site_dispatches_inside_the_context_and_releases(
        self, provider, user_xdg, new_hermetic_dirs
    ):
        captured: dict = {}

        def _run(cmd, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            captured["cmd"] = list(cmd)
            captured["active"] = oc._ACTIVE.get()
            return subprocess.CompletedProcess(
                args=list(cmd), returncode=0,
                stdout=json.dumps(
                    {"type": "text", "part": {"type": "text", "text": '{"ok": true}'}}
                ),
                stderr="",
            )

        with patch("shutil.which", return_value="/usr/bin/opencode"), \
                patch("utils.llm_client.subprocess.run", side_effect=_run):
            llm_client.invoke_with_provider(
                prompt="hi", model_spec="opencode:opencode/sonnet", timeout=5
            )

        assert captured["active"] is not None, "the fan-out spawned outside the context"
        assert captured["env"]["XDG_CONFIG_HOME"].split(os.sep)[-1].startswith(
            oc.HERMETIC_DIR_PREFIX
        )
        assert captured["env"][oc.PROJECT_CONFIG_ENV] == "1"
        # Released the moment the call returned.
        assert oc._ACTIVE.get() is None
        assert oc._CONFIG_HOME is None
        assert new_hermetic_dirs() == []

    @pytest.mark.parametrize(
        "break_at",
        ["argv", "env"],
        ids=["argv-build", "env-composition"],
    )
    def test_a_lane_a_setup_failure_after_entry_still_releases_the_context(
        self, provider, user_xdg, new_hermetic_dirs, break_at
    ):
        """The Lane A sibling of the `finally` test above, for the *setup* half.

        The context is entered BEFORE argv and env are rendered (they are read
        off the same context state), so those two steps are the window in which
        a raise could leave the active context and its config-home reference
        behind. Both run inside the dispatch's own `ExitStack`, so neither can.
        """
        seen: dict = {}

        def _boom(*_args, **_kwargs):
            seen["active"] = oc._ACTIVE.get()
            raise RuntimeError(f"the {break_at} step blew up")

        broken = (
            patch.object(provider, "build_command_for_transport", _boom)
            if break_at == "argv"
            else patch.object(llm_client, "build_child_env", _boom)
        )
        with patch("shutil.which", return_value="/usr/bin/opencode"), broken:
            # `as raised` is load-bearing: the traceback keeps the failing frame
            # — and with it the dispatch's own `ExitStack` — alive, so release
            # has to be something the code did on the way out rather than
            # something refcounting did for it afterwards. That is the leak this
            # test is about; a caller that logs the exception holds it just as
            # long, and a traceback cycle can outlive the run entirely.
            with pytest.raises(RuntimeError) as raised:
                llm_client.invoke_with_provider(
                    prompt="hi", model_spec="opencode:opencode/sonnet", timeout=5
                )

        assert raised.traceback  # the frame is still reachable while we assert
        assert seen["active"] is not None, "the setup step ran outside the context"
        assert oc._ACTIVE.get() is None
        assert oc._CONFIG_HOME is None
        assert new_hermetic_dirs() == []


# --------------------------------------------------------------------------- #
# Scope and the escape hatch
# --------------------------------------------------------------------------- #

class TestHermeticScopeAndHatch:
    """Which slots are in, and the one config key that turns it all off."""

    def test_the_default_is_on(self, provider, user_xdg):
        assert oc.hermetic_policy() == oc.HERMETIC_DEFAULT == "on"

    @pytest.mark.parametrize("policy", ["on", "auto"])
    def test_an_enabled_policy_redirects_the_scoped_profiles(
        self, provider, user_xdg, tmp_path, monkeypatch, policy
    ):
        _use_config(
            tmp_path, monkeypatch,
            f"providers:\n  opencode:\n    hermetic: {policy!r}\n",
        )
        assert oc.hermetic_policy() == policy
        for profile in (PROFILE_GENERATE, PROFILE_AGENT_READONLY):
            assert oc.hermetic_enabled(profile)

    def test_a_write_slot_keeps_todays_inherited_config(
        self, provider, user_xdg, new_hermetic_dirs
    ):
        """`agent-write` joins only once the gates are green on a write slot."""
        assert not oc.hermetic_enabled(PROFILE_AGENT_WRITE)
        with provider.hermetic_dispatch(PROFILE_AGENT_WRITE, "opencode/sonnet") as r:
            assert r is None
            delta = provider.resolve_env("opencode/sonnet", PROFILE_AGENT_WRITE)
        assert "XDG_CONFIG_HOME" not in delta
        assert new_hermetic_dirs() == []

    def test_off_restores_todays_inheritance(
        self, provider, user_xdg, tmp_path, monkeypatch, new_hermetic_dirs
    ):
        _use_config(
            tmp_path, monkeypatch, "providers:\n  opencode:\n    hermetic: 'off'\n"
        )
        assert oc.hermetic_policy() == "off"
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "opencode/sonnet") as r:
            assert r is None
            delta = provider.resolve_env("opencode/sonnet", PROFILE_AGENT_READONLY)
        assert "XDG_CONFIG_HOME" not in delta
        assert oc.PROJECT_CONFIG_ENV not in delta
        assert "OPENCODE_TEST_HOME" not in delta
        assert new_hermetic_dirs() == []

    def test_off_also_stops_refusing_an_unreconstructible_provider(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        """`hermetic: off` is the no-edit exit, so it cannot leave a refusal behind."""
        _use_config(
            tmp_path, monkeypatch, "providers:\n  opencode:\n    hermetic: 'off'\n"
        )
        with provider.hermetic_dispatch(
            PROFILE_AGENT_READONLY, "only-in-user-config/private-model"
        ) as refusal:
            assert refusal is None

    @pytest.mark.parametrize("written,expected", [(True, "on"), (False, "off")])
    def test_a_yaml_boolean_means_the_documented_word(
        self, provider, user_xdg, tmp_path, monkeypatch, written, expected
    ):
        """YAML 1.1 resolves a bare `on`/`off` to a boolean; honour the intent."""
        _use_config(
            tmp_path, monkeypatch,
            f"providers:\n  opencode:\n    hermetic: {'on' if written else 'off'}\n",
        )
        assert oc.hermetic_policy() == expected

    def test_an_unrecognized_policy_warns_once_and_uses_the_default(
        self, provider, user_xdg, tmp_path, monkeypatch, capsys
    ):
        _use_config(
            tmp_path, monkeypatch, "providers:\n  opencode:\n    hermetic: sometimes\n"
        )
        capsys.readouterr()
        assert oc.hermetic_policy() == oc.HERMETIC_DEFAULT
        first = capsys.readouterr().err
        assert "providers.opencode.hermetic" in first
        assert oc.hermetic_policy() == oc.HERMETIC_DEFAULT
        assert capsys.readouterr().err == "", "the warning must be once per process"

    def test_an_unreadable_config_falls_back_to_the_default(
        self, provider, user_xdg, monkeypatch
    ):
        """A config read that raises may not break a dispatch."""
        def _explode(*_args, **_kwargs):
            raise RuntimeError("config unreadable")

        monkeypatch.setattr(registry, "load_config", _explode)
        assert oc.hermetic_policy() == oc.HERMETIC_DEFAULT

    def test_only_managed_config_adapters_declare_the_context(self):
        """Swept over the registry, so a new adapter cannot quietly inherit it."""
        from utils.provider_registry import _PROVIDERS

        for name in sorted(_PROVIDERS):
            has_hook = callable(
                getattr(registry.get_provider(name), "hermetic_dispatch", None)
            )
            assert has_hook == (name in {"opencode", "fx", "hermes"}), (
                f"{name}: only opencode's isolated config, fx's managed HOME and "
                "hermes's private HERMES_HOME (key in its .env, gateway daemon "
                "stopped on exit) currently need a dispatch-scoped "
                "configuration context"
            )


# --------------------------------------------------------------------------- #
# A dry run renders the hermetic argv and makes nothing
# (llm_client.preview_dispatch_context,
# docs/development/review-results.md#a-dry-runs-reviewer-plan)
# --------------------------------------------------------------------------- #

class TestHermeticPreview:
    """``--dry-run-subagents`` enters the context's argv half: the same refusal
    and argv as a dispatch, and no config home on disk."""

    MODEL = "opencode/sonnet"

    def _argv(self, provider, model: str = MODEL, profile: str = PROFILE_GENERATE):
        """The fan-out's build for ``generate``, the executor's for a read kind."""
        if profile == PROFILE_GENERATE:
            return provider.build_command_for_transport("P", model, "argv")[0]
        return provider.build_agent_command_for_transport("P", model, profile, "argv")[0]

    @pytest.mark.parametrize("profile", [PROFILE_GENERATE, PROFILE_AGENT_READONLY])
    def test_the_preview_renders_the_dispatch_argv_and_makes_no_home(
        self, provider, user_xdg, new_hermetic_dirs, monkeypatch, profile
    ):
        with provider.hermetic_dispatch(profile, self.MODEL, runner_version=oc_pin.PIN) as refusal:
            assert refusal is None
            dispatched = self._argv(provider, profile=profile)
        assert new_hermetic_dirs() == []
        with llm_client.preview_dispatch_context(provider, self.MODEL, profile) as context:
            assert context.refusal is None
            assert new_hermetic_dirs() == [] and oc._CONFIG_HOME is None
            previewed = self._argv(provider, profile=profile)
        assert previewed == dispatched
        assert new_hermetic_dirs() == [] and oc._ACTIVE.get() is None

    def test_a_provider_only_in_the_users_config_is_refused_in_the_preview(
        self, provider, user_xdg, new_hermetic_dirs
    ):
        with llm_client.preview_dispatch_context(
            provider, "only-in-user-config/private-model", PROFILE_GENERATE
        ) as context:
            assert "only-in-user-config" in (context.refusal or "")
        assert oc._CONFIG_HOME is None and new_hermetic_dirs() == []

    def test_a_non_hermetic_preview_holds_no_slot(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        _use_config(tmp_path, monkeypatch, "providers:\n  opencode:\n    hermetic: 'off'\n")
        with llm_client.preview_dispatch_context(provider, self.MODEL, PROFILE_GENERATE) as context:
            assert context.refusal is None and oc._ACTIVE.get() is None

    def test_preview_dispatch_spawns_no_version_read_and_makes_no_home(
        self, provider, user_xdg, new_hermetic_dirs, tmp_path, monkeypatch
    ):
        """The reviewer plan's own call: nothing made, no ``opencode --version``
        read, no database prepared."""
        # Installed as far as the check looks: a CI runner has no opencode.
        monkeypatch.setattr("shutil.which", lambda name, *_a, **_k: f"/usr/bin/{name}")
        monkeypatch.setattr(oc.OpenCodeProvider, "gate_version",
                            lambda _self: pytest.fail("read the version"))
        monkeypatch.setattr(oc, "ensure_database",
                            lambda *_a: pytest.fail("made a database"))
        monkeypatch.setattr(oc, "acquire_config_home",
                            lambda: pytest.fail("made a config home"))
        preview = llm_client.preview_dispatch(
            "P", f"opencode:{self.MODEL}", cwd=str(tmp_path), anchor=str(tmp_path))
        assert preview.refusal is None, preview
        assert preview.argv[-3:-1] == ["--model", self.MODEL]
        assert new_hermetic_dirs() == []

    def test_the_subagent_dry_run_renderer_makes_no_home_either(
        self, provider, user_xdg, new_hermetic_dirs, monkeypatch
    ):
        """The read half's ``--dry-run-subagents`` (``_preview_argv``) takes the
        same argv half as the reviewer plan."""
        monkeypatch.setattr(oc, "acquire_config_home",
                            lambda: pytest.fail("made a config home"))
        argv, refusal = executor._preview_argv(
            provider, prompt="P", model=self.MODEL, profile=PROFILE_AGENT_READONLY,
            schema=None)
        assert refusal is None and argv[-2] == self.MODEL
        assert new_hermetic_dirs() == []

    def test_only_an_adapter_whose_context_refuses_declares_a_preview(self):
        """fx's context scopes its environment alone and refuses nothing a preview
        should show, so a preview renders it with no context; opencode's refuses a
        provider it could not rebuild, which the preview half says too."""
        from utils.provider_registry import _PROVIDERS

        for name in sorted(_PROVIDERS):
            adapter = registry.get_provider(name)
            if not callable(getattr(adapter, "hermetic_dispatch", None)):
                assert not callable(getattr(adapter, "hermetic_preview", None)), name
                continue
            assert callable(getattr(adapter, "hermetic_preview", None)) == (
                name == "opencode"), name


# --------------------------------------------------------------------------- #
# D3 step 4 — `describe_unlisted_model` reads the listing in the dispatch's own
# configuration, and an unreadable listing is unknown, never a refusal
# --------------------------------------------------------------------------- #

_LISTING = (
    "opencode/big-pickle\n"
    "opencode/ling-3.0-flash-fin-free\n"
    "opencode/mimo-v2.5-free\n"
    "opencode/muse-spark-1.2-contributor-free\n"
    "opencode/muse-spark-1.3-contributor-free\n"
    "opencode/nemotron-3-ultra-free\n"
    "opencode/nemotron-3.5-lightning-free\n"
    "openai/gpt-5.5\n"
    "google/gemini-3.1-pro-preview\n"
)


def _listing(monkeypatch, stdout=_LISTING, *, returncode=0, seen=None):
    """Pin `_list_models` to one stdout, recording the env each call was given."""
    calls = seen if seen is not None else []

    def _fake(argv, env):
        calls.append((list(argv), dict(env)))
        if stdout is None:
            return None
        return subprocess.CompletedProcess(
            args=list(argv), returncode=returncode, stdout=stdout, stderr=""
        )

    monkeypatch.setattr(oc, "_list_models", _fake)
    return calls


@pytest.mark.model_catalog
class TestDescribeUnlistedModel:
    def test_a_listed_token_is_known(self, provider, user_xdg, monkeypatch):
        _listing(monkeypatch)
        verdict = provider.describe_unlisted_model("opencode/big-pickle")
        assert verdict.known is True
        assert verdict.detail == "" and verdict.suggestions == ()

    def test_the_effort_suffix_is_split_off_before_comparing(
        self, provider, user_xdg, monkeypatch
    ):
        """The token compared is the reference dispatched, without its variant."""
        _listing(monkeypatch)
        assert provider.describe_unlisted_model("openai/gpt-5.5:high").known is True
        # A suffix that is NOT an accepted effort stays part of the token.
        assert provider.describe_unlisted_model("openai/gpt-5.5:nope").known is False

    def test_comparison_is_whole_line_exact_and_case_sensitive(
        self, provider, user_xdg, monkeypatch
    ):
        _listing(monkeypatch)
        assert provider.describe_unlisted_model("opencode/Big-Pickle").known is False
        assert provider.describe_unlisted_model("opencode/big").known is False
        assert provider.describe_unlisted_model("opencode/big-pickle-free").known is False

    def test_an_unlisted_token_composes_its_own_diagnostic(
        self, provider, user_xdg, monkeypatch
    ):
        _listing(monkeypatch)
        verdict = provider.describe_unlisted_model("opencode/sonnet")
        assert verdict.known is False
        assert len(verdict.suggestions) <= 3
        assert all(s.startswith("opencode/") for s in verdict.suggestions)
        assert "lists 7 id(s) under 'opencode/'" in verdict.detail
        assert "'opencode/sonnet' is not one of them" in verdict.detail
        for suggestion in verdict.suggestions:
            assert suggestion in verdict.detail
        # Composed here from the listing, never quoted from a run-time line.
        assert "Did you mean" not in verdict.detail

    def test_suggestions_are_nearest_first_and_capped_at_three(
        self, provider, user_xdg, monkeypatch
    ):
        _listing(monkeypatch)
        verdict = provider.describe_unlisted_model("opencode/nemotron-3-ultra")
        assert verdict.suggestions[0] == "opencode/nemotron-3-ultra-free"
        assert len(verdict.suggestions) == 3

    def test_an_unknown_prefix_says_so_with_the_total(
        self, provider, user_xdg, monkeypatch
    ):
        _listing(monkeypatch)
        verdict = provider.describe_unlisted_model("nosuch/model")
        assert verdict.known is False
        assert verdict.suggestions == ()
        assert "lists no ids under 'nosuch/'" in verdict.detail
        assert "9 ids listed in all" in verdict.detail

    @pytest.mark.parametrize(
        "stdout,returncode",
        [
            (None, 0),                                   # probe could not run
            ("", 0),                                     # empty listing
            (_LISTING, 1),                               # non-zero exit
            ("timestamp=1 level=ERROR boom\n" + _LISTING, 0),  # opens with a log line
            ("not a listing at all\nnor this\nopencode/big-pickle\n", 0),  # mostly prose
            ("Available models:\n\n  - big-pickle\n", 0),  # decorated, no slugs
        ],
    )
    def test_unreadable_listings_are_unknown_never_false(
        self, provider, user_xdg, monkeypatch, stdout, returncode
    ):
        _listing(monkeypatch, stdout, returncode=returncode)
        verdict = provider.describe_unlisted_model("opencode/sonnet")
        assert verdict.known is None
        assert verdict.detail == "" and verdict.suggestions == ()

    def test_a_bare_token_is_left_to_the_structural_refusal(
        self, provider, user_xdg, monkeypatch
    ):
        seen = _listing(monkeypatch)
        assert provider.describe_unlisted_model("sonnet").known is None
        assert seen == []

    def test_a_raising_probe_is_unknown(self, provider, user_xdg, monkeypatch):
        def _boom(argv, env):
            raise RuntimeError("no")

        monkeypatch.setattr(oc, "_list_models", _boom)
        assert provider.describe_unlisted_model("opencode/sonnet").known is None

    def test_the_listing_is_read_under_the_hermetic_redirect(
        self, provider, user_xdg, monkeypatch
    ):
        """Same context as the dispatch it vets: XDG_CONFIG_HOME redirected,
        the config carriers stripped, the user's own config home not consulted."""
        monkeypatch.setenv("OPENCODE_CONFIG", "/etc/nope/opencode.json")
        seen = _listing(monkeypatch)
        provider.describe_unlisted_model(
            "opencode/big-pickle", profile=PROFILE_AGENT_READONLY
        )
        assert len(seen) == 1
        argv, env = seen[0]
        assert argv == ["opencode", "models", "--standalone"]
        assert env["XDG_CONFIG_HOME"] != str(user_xdg)
        assert env["XDG_CONFIG_HOME"].startswith(
            str(Path(oc.tempfile.gettempdir()))
        ) or oc.HERMETIC_DIR_PREFIX in env["XDG_CONFIG_HOME"]
        assert "OPENCODE_CONFIG" not in env
        for name in PASSTHROUGH_XDG:
            assert env[name] == os.environ[name], f"{name} must pass through"
        # The slot is released again: nothing stays claimed after the read.
        assert oc._ACTIVE.get() is None

    def test_the_listing_carries_the_rebuilt_config_content(
        self, provider, user_xdg, monkeypatch, tmp_path
    ):
        _use_config(
            tmp_path, monkeypatch,
            "providers:\n  opencode:\n    config_providers:\n"
            "      my-gateway:\n        options: {baseURL: https://gw.invalid/v1}\n"
            "        models: {my-model: {}}\n",
        )
        seen = _listing(monkeypatch, _LISTING + "my-gateway/my-model\n")
        verdict = provider.describe_unlisted_model("my-gateway/my-model")
        assert verdict.known is True
        _argv, env = seen[0]
        assert "my-gateway" in env["OPENCODE_CONFIG_CONTENT"]

    def test_a_provider_only_in_the_users_config_is_unknown_not_listed(
        self, provider, user_xdg, monkeypatch
    ):
        """The slot is refused before spawn; a listing here would describe a
        configuration no dispatch will use, so nothing is read."""
        seen = _listing(monkeypatch)
        verdict = provider.describe_unlisted_model("only-in-user-config/private-model")
        assert verdict.known is None
        assert seen == []

    def test_a_plain_read_when_hermetic_is_off(
        self, provider, user_xdg, monkeypatch, tmp_path
    ):
        _use_config(tmp_path, monkeypatch, "providers:\n  opencode:\n    hermetic: off\n")
        seen = _listing(monkeypatch)
        provider.describe_unlisted_model("opencode/big-pickle")
        _argv, env = seen[0]
        assert env["XDG_CONFIG_HOME"] == str(user_xdg)

    def test_a_write_profile_reads_plain_like_its_dispatch(
        self, provider, user_xdg, monkeypatch
    ):
        seen = _listing(monkeypatch)
        provider.describe_unlisted_model(
            "opencode/big-pickle", profile=PROFILE_AGENT_WRITE
        )
        _argv, env = seen[0]
        assert env["XDG_CONFIG_HOME"] == str(user_xdg)


class TestTheListingProbePins:
    """`_list_models` mirrors the executor's probe pins, so a hanging catalog
    read is killed at 30 s and read as unknown."""

    def test_the_probe_is_bounded_and_never_raises(self, monkeypatch):
        calls = []

        def _run(argv, **kwargs):
            calls.append(kwargs)
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

        monkeypatch.setattr(oc.subprocess, "run", _run)
        monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
        assert oc._list_models(["opencode", "models", "--standalone"], dict(os.environ)) is None
        assert calls and calls[0]["timeout"] == 30
        assert calls[0]["stdin"] is subprocess.DEVNULL

    def test_the_parser_shape_rules(self):
        assert oc._parse_model_listing("") is None
        assert oc._parse_model_listing("opencode/a\n") == frozenset({"opencode/a"})
        assert oc._parse_model_listing("level=ERROR x\nopencode/a\n") is None
        assert oc._parse_model_listing("a b\nc d\nopencode/a\n") is None
        # Whitespace is stripped; blank lines are ignored.
        assert oc._parse_model_listing("  opencode/a  \n\n") == frozenset({"opencode/a"})

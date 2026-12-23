"""Plan §8 (opencode-validator-false-rate-limit-and-denied-turn): providers
declared only in config, and the auth probe under the dispatch env.

* T8.2 — ``_read_config``: ``opencode api --standalone GET /api/config`` reduced
  in memory to ``{provider: (custom, has_key)}`` plus the user's
  ``external_directory`` rules per layer; ``None`` on any failure. The route
  prints keys in plaintext, so nothing it said leaves the reader.
* T8.3 — ``OpenCodeProvider.config_credential_source`` (inside the dispatch's
  hermetic context, env from the executor's shared helper) and the structural
  leg's hermetic reconstructibility refusal.
* T8.4 + T8.13 — ``_detect_auth``: the lazy config leg, the ``config`` state,
  the widened cache key, and the probe running under ``dispatch_child_env``.

Every config read here is canned (the pinned release's capture,
``tests/fixtures/opencode/config_layers.<pin>.json``, or a literal); the spawn
seam ``opencode._spawn_config_read`` is patched, so nothing runs a real binary.
``auth list`` is the committed envelope of the same release.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import provider_registry as registry  # noqa: E402
from utils import subagent_executor as executor  # noqa: E402
from utils import dispatch_spawn, runner_preflight  # noqa: E402
from utils.providers import base as pbase  # noqa: E402
from utils.providers import opencode as oc  # noqa: E402
from utils.providers.base import (  # noqa: E402
    PROFILE_AGENT_READONLY,
    PROFILE_AGENT_WRITE,
)

from tests import opencode_fixtures as oc_pin  # noqa: E402
from tests.opencode_rules import layers  # noqa: E402

CONFIG_LAYERS = json.loads(oc_pin.CONFIG_LAYERS.read_text(encoding="utf-8"))

KEY = "driver.subagent_runner"


CANARY = "sk-canary"


def _stdout(case: str) -> str:
    return oc_pin.config_layers(case)


def _completed(stdout: str, code: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["opencode"], code, stdout, "")


def _auth_run(case: str) -> subprocess.CompletedProcess:
    run = oc_pin.auth_list(case)
    return subprocess.CompletedProcess(
        list(oc.OpenCodeProvider.auth_check), run["exit"], run["stdout"], run["stderr"]
    )


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    oc.sweep_config_home()
    oc.reset_hermetic_state()
    executor.reset_auth_cache()
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    yield
    oc.sweep_config_home()
    oc.reset_hermetic_state()
    executor.reset_auth_cache()


@pytest.fixture
def provider():
    return registry.get_provider("opencode")


@pytest.fixture
def user_xdg(tmp_path, monkeypatch):
    """An empty user config home, so no real file is ever read.

    ``HOME`` moves too: a project below it walks up to ``~/.opencode/``."""
    home = tmp_path / "user-config"
    (home / "opencode").mkdir(parents=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    # Windows' `expanduser` reads USERPROFILE, never HOME; some layer reads use it.
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user-home"))
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
    return home


def _use_config(tmp_path, monkeypatch, body: str) -> None:
    path = tmp_path / "multi-llm-config.yaml"
    path.write_text(body, encoding="utf-8")
    monkeypatch.setenv("MULTI_LLM_PROVIDERS_CONFIG", str(path))
    registry._config = None


class _ConfigRead:
    """A recording stand-in for the config read's spawn seam.

    ``dispatch`` answers a read made for a dispatch (it carries an env), and
    ``stdout`` the user's own (it inherits)."""

    def __init__(self, stdout: Optional[str], code: int = 0, *, dispatch: Optional[str] = None):
        self.stdout = stdout
        self.dispatch = dispatch
        self.code = code
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, argv, env, cwd, timeout):
        self.calls.append(
            {"argv": list(argv), "env": None if env is None else dict(env),
             "cwd": cwd, "timeout": timeout, "active": oc._ACTIVE.get()}
        )
        text = self.stdout
        if env is not None and self.dispatch is not None:
            text = self.dispatch
        if text is None:
            return None
        return _completed(text, self.code)


# --------------------------------------------------------------------------- #
# T8.2 — the reader and its reduction
# --------------------------------------------------------------------------- #

class TestTheReduction:
    """Canned layers → booleans and rule lists, never text."""

    def _read(self, monkeypatch, stdout, code=0):
        fake = _ConfigRead(stdout, code)
        monkeypatch.setattr(oc, "_spawn_config_read", fake)
        return oc._read_config(None, None), fake

    @pytest.mark.parametrize(
        "case, prefix, custom, has_key",
        [
            ("custom_inline_key", "stub", True, True),
            ("custom_keyless", "keyless", True, False),
            ("custom_native", "native", True, True),
            # A reference that does not resolve is printed as "".
            ("custom_envkey_unset", "envkey", True, False),
            ("custom_envkey_set", "envkey", True, True),
            ("builtin_override_keyed", "openrouter", False, True),
            ("builtin_override_native", "openrouter", False, True),
            ("builtin_override_keyless", "openrouter", False, False),
            ("builtin_override_envkey_unset", "openrouter", False, False),
            ("builtin_override_envkey_set", "openrouter", False, True),
            ("builtin_override_empty_key", "openrouter", False, False),
            ("builtin_override_filekey", "openrouter", False, True),
            ("builtin_override_filekey_missing", "openrouter", False, False),
            ("jsonc_commented", "stub", True, True),
            ("project_layer", "stub", True, True),
            ("home_opencode_layer", "stub", True, True),
            ("opencode_config_file", "stub", True, True),
            ("layered_key", "openrouter", False, False),
            ("hermetic_config_content", "stub", True, False),
        ],
    )
    def test_each_captured_row_reduces_to_its_verdict(
        self, monkeypatch, case, prefix, custom, has_key
    ):
        """The one provider of the case; the hermetic row's user-config ones are
        redirected away."""
        declared, _ = self._read(monkeypatch, _stdout(case))
        assert declared.providers == {prefix: oc.ProviderDecl(custom, has_key)}

    @pytest.mark.parametrize(
        "case", ["nothing_declared", "project_layer_disabled", "global_config_json"]
    )
    def test_no_document_declares_nothing(self, monkeypatch, case):
        """`global_config_json`: 2.x does not read 1.x's global `config.json`,
        and neither does the adapter's own file list."""
        declared, _ = self._read(monkeypatch, _stdout(case))
        assert declared.providers == {}
        assert not any(path.endswith("config.json") and "opencode.json" not in path
                       for path in oc._user_config_paths())

    @pytest.mark.parametrize("earlier,later,expected", [
        ({"settings": {"apiKey": "k"}}, {"settings": {"timeout": 1}}, (False, True)),
        ({"settings": {"apiKey": "k"}}, {"settings": {"apiKey": "  "}}, (False, False)),
        ({"settings": {"apiKey": ""}}, {"settings": {"apiKey": "k"}}, (False, True)),
        ({"package": "x"}, {"settings": {"apiKey": 7}}, (True, False)),
        ({"settings": {"baseURL": "http://x"}}, {}, (True, False)),
    ])
    def test_a_later_layer_overrides_the_key_it_names(self, earlier, later, expected):
        """Custom in any layer is custom; the last layer that has a key decides."""
        declared = oc._reduce_config_layers(layers(
            {"providers": {"p": earlier}}, {"providers": {"p": later}}))
        assert declared.providers["p"] == oc.ProviderDecl(*expected)

    @pytest.mark.parametrize("document", [
        {"providers": ["x"]}, {"providers": {"p": "x"}}, {"providers": None},
        {"permissions": "deny"}, {"permissions": [7, {"action": 1}]}, {"agents": ["plan"]},
        {"agents": {"plan": 7}},
    ])
    def test_a_malformed_part_is_nothing_declared(self, document):
        declared = oc._reduce_config_layers(layers(document))
        assert declared.providers == {}
        assert not any(declared.external_directory.values())

    @pytest.mark.parametrize(
        "stdout, code",
        [
            ("{not json sk-canary-not-a-key-9", 0),
            ('{"providers": {}}', 0),
            ("null", 0),
            ("", 0),
            ("[" * 100000, 0),
            (_stdout("custom_inline_key"), 1),
        ],
        ids=["non-json", "not-a-list", "null", "empty", "too-deep", "non-zero-exit"],
    )
    def test_a_bad_run_is_none(self, monkeypatch, stdout, code):
        declared, _ = self._read(monkeypatch, stdout, code)
        assert declared is None

    def test_a_tripwire_assertion_is_not_swallowed(self, monkeypatch):
        """The except is narrow: a test's `AssertionError` tripwire surfaces
        instead of reading as a failed read (which would pass the test)."""
        def tripwire(*args):
            raise AssertionError("opencode was spawned for its config")

        monkeypatch.setattr(oc, "_spawn_config_read", tripwire)
        with pytest.raises(AssertionError):
            oc._read_config(None, None)

    def test_the_argv_env_and_cwd(self, monkeypatch):
        fake = _ConfigRead("[]")
        monkeypatch.setattr(oc, "_spawn_config_read", fake)
        assert oc._read_config({"A": "1"}, "/repo") == oc.DeclaredConfig(
            {}, {name: () for name in oc.EXTERNAL_DIR_LAYERS})
        assert fake.calls[0]["argv"] == CONFIG_LAYERS["argv"] == [
            "opencode", "api", "--standalone", "GET", "/api/config"]
        assert fake.calls[0]["env"] == {"A": "1"} and fake.calls[0]["cwd"] == "/repo"

    def test_the_timeout_is_the_ceiling_or_what_is_left(self, monkeypatch):
        fake = _ConfigRead("[]")
        monkeypatch.setattr(oc, "_spawn_config_read", fake)
        for timeout in (None, 2.5, 99):
            oc._read_config(None, None, timeout=timeout)
        assert [c["timeout"] for c in fake.calls] == [30.0, 2.5, 30.0]
        for timeout in (0, -1):
            assert oc._read_config(None, None, timeout=timeout) is None
        assert len(fake.calls) == 3, "an exhausted budget spawns nothing"


@pytest.mark.config_read
class TestNoCredentialLeaves:
    """The route's stdout is held in memory only. A canary printed by the child
    must appear in no return value, repr, log, output or exception, however the
    read ends."""

    TEXT = _stdout("custom_inline_key")

    @staticmethod
    def _child(outcome):
        def run(argv, **kwargs):
            assert kwargs["stdin"] is subprocess.DEVNULL and kwargs["capture_output"]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return run

    @pytest.mark.parametrize("outcome,readable", [
        (_completed(TEXT), True),
        (_completed(TEXT[:-20]), False),
        (_completed('{"x": ' + TEXT + "}"), False),
        (subprocess.CompletedProcess(["opencode"], 1, TEXT, TEXT), False),
        (subprocess.TimeoutExpired(["opencode"], 30, output=TEXT, stderr=TEXT), False),
        (subprocess.CalledProcessError(1, ["opencode"], TEXT, TEXT), False),
        (OSError(TEXT), False),
        (ValueError(TEXT), False),
    ], ids=["success", "cut", "wrong-shape", "non-zero-exit", "timeout", "process-error",
            "os-error", "value-error"])
    def test_on_every_ending(
        self, provider, user_xdg, tmp_path, monkeypatch, caplog, capfd, outcome, readable
    ):
        assert CANARY in self.TEXT
        monkeypatch.setattr(oc.subprocess, "run", self._child(outcome))
        caplog.set_level(logging.DEBUG)
        monkeypatch.setenv("OPENCODE_CONFIG", str(user_xdg / "explicit.json"))
        seen: List[Any] = [
            oc._read_config(None, None),
            oc.read_user_declared_config(cwd=str(tmp_path)),
            provider.config_declared_providers(cwd=str(tmp_path)),
            provider.config_credential_source("stub/m", profile=PROFILE_AGENT_WRITE),
            provider.describe_unresolvable_model("stub/m", profile=PROFILE_AGENT_READONLY),
        ]
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, "stub/m") as refusal:
            seen.append(refusal)
        with provider.hermetic_dispatch(PROFILE_AGENT_WRITE, "stub/m"):
            seen.append(provider.resolve_env("stub/m", PROFILE_AGENT_WRITE))
        seen.append(oc._USER_CONFIG_MEMO)
        seen.append(capfd.readouterr())
        assert (seen[0] is not None) is readable
        assert (seen[3] == pbase.CONFIG_AUTH_DECLARED) is readable
        assert CANARY not in repr(seen) + caplog.text

    def test_the_captures_hold_canaries_only(self):
        """And the reduction of each holds none."""
        def keys(node):
            if isinstance(node, dict):
                yield from ([node["apiKey"]] if "apiKey" in node else [])
            for child in node.values() if isinstance(node, dict) else (
                    node if isinstance(node, list) else ()):
                yield from keys(child)

        for name, run in CONFIG_LAYERS["cases"].items():
            assert all(key == "" or key.startswith("sk-canary-not-a-key-")
                       for key in keys(run["layers"])), name
            assert CANARY not in repr(oc._reduce_config_layers(json.dumps(run["layers"]))), name
        for path in oc_pin.CAPTURE.glob("*.json"):
            assert set(keys(json.loads(path.read_text("utf-8")))) <= {"REDACTED"}, path.name


class TestExternalDirectoryRules:
    """T8.2's second half: the user's rules per layer, for T4.7 to merge."""

    def test_the_captured_user_rules(self):
        """Both spellings; a wildcard action that covers `external_directory` is
        kept, because dropping it would revive an allow it overrides."""
        v1 = oc._reduce_config_layers(_stdout("rules_v1")).external_directory
        assert v1 == {
            "top": (("/zz/*", "allow"), ("*", "ask"), ("/shared/*", "allow"),
                    ("/shared/private/*", "deny")),
            "plan": (("/aa/*", "ask"),),
            "build": (("*", "deny"),),
        }
        v2 = oc._reduce_config_layers(_stdout("rules_v2")).external_directory
        assert v2 == {
            "top": (("/zz/*", "allow"), ("*", "deny"), ("/shared/*", "allow")),
            "plan": (("/aa/*", "ask"),),
            "build": (),
        }

    def test_layers_are_appended_in_precedence_order(self):
        declared = oc._reduce_config_layers(_stdout("rules_two_layers"))
        assert declared.external_directory["top"] == (("*", "deny"), ("/proj/*", "allow"))

    @pytest.mark.parametrize("action,kept", [
        ("external_directory", True), ("*", True), ("external_*", True), ("?xternal_directory", True),
        ("external", False), ("edit", False), ("[e]xternal_directory", False), (7, False),
    ])
    def test_which_actions_cover_it(self, action, kept):
        """opencode's wildcards are `*` and `?`; a bracket is a character."""
        rules = oc._external_rules([{"action": action, "resource": "/a/*", "effect": "allow"}])
        assert rules == ([("/a/*", "allow")] if kept else [])


# --------------------------------------------------------------------------- #
# T8.3 — config_credential_source and the structural leg
# --------------------------------------------------------------------------- #

class TestConfigCredentialSource:

    def test_the_base_default_is_unknown_for_every_other_adapter(self):
        for name, adapter in registry._PROVIDERS.items():
            if name == "opencode":
                continue
            assert adapter.config_credential_source("x/y") == pbase.CONFIG_AUTH_UNKNOWN, name

    @pytest.mark.parametrize(
        "case, model, expected",
        [
            ("custom_inline_key", "stub/m", "declared"),
            ("custom_native", "native/m:high", "declared"),
            ("custom_keyless", "keyless/m", "declared"),
            ("custom_envkey_unset", "envkey/m", "declared"),
            ("custom_envkey_set", "envkey/m", "declared"),
            ("builtin_override_keyed", "openrouter/x/y", "declared"),
            ("builtin_override_keyless", "openrouter/x/y", "unknown"),
            ("builtin_override_envkey_unset", "openrouter/x/y", "unknown"),
            ("builtin_override_envkey_set", "openrouter/x/y", "declared"),
            ("builtin_override_empty_key", "openrouter/x/y", "unknown"),
            ("builtin_override_filekey", "openrouter/x/y", "declared"),
            ("builtin_override_filekey_missing", "openrouter/x/y", "unknown"),
            ("nothing_declared", "openrouter/x/y", "unknown"),
        ],
    )
    def test_the_verdict_table_on_a_write_slot(
        self, provider, user_xdg, tmp_path, monkeypatch, case, model, expected
    ):
        """`agent-write` keeps the user's config, so its resolved config decides."""
        monkeypatch.setattr(oc, "_spawn_config_read", _ConfigRead(_stdout(case)))
        assert provider.config_credential_source(
            model, profile=PROFILE_AGENT_WRITE, cwd=str(tmp_path)
        ) == expected

    def test_the_read_happens_inside_the_hermetic_slot(
        self, provider, user_xdg, tmp_path, monkeypatch
    ):
        _use_config(tmp_path, monkeypatch, (
            "providers:\n  opencode:\n    config_providers:\n      stub:\n"
            "        npm: '@ai-sdk/openai-compatible'\n"
            "        options: {baseURL: 'http://127.0.0.1:9/v1'}\n"
        ))
        fake = _ConfigRead(None, dispatch=_stdout("hermetic_config_content"))
        monkeypatch.setattr(oc, "_spawn_config_read", fake)
        built: List[Any] = []

        def builder():
            built.append(oc._ACTIVE.get())
            return {"PATH": "/usr/bin", "XDG_CONFIG_HOME": "slot"}

        verdict = provider.config_credential_source(
            "stub/m", profile=PROFILE_AGENT_READONLY, cwd="/repo",
            env_builder=builder,
        )
        assert verdict == "declared"
        call = fake.calls[-1]
        assert call["active"] is not None and built[0] is not None
        assert call["argv"] == list(oc.CONFIG_READ_ARGV)
        assert call["cwd"] == "/repo"
        assert call["env"] == {"PATH": "/usr/bin", "XDG_CONFIG_HOME": "slot"}
        # The slot is left behind: no context, no directory.
        assert oc._ACTIVE.get() is None

    def test_a_refused_hermetic_slot_reads_unknown(self, provider, user_xdg, monkeypatch):
        """A user-config-only custom prefix is refused by the slot → unknown."""
        # A commented jsonc the file read cannot answer, so the reader is asked.
        (user_xdg / "opencode" / "opencode.jsonc").write_text(
            "// opencode parses this\n{}\n", encoding="utf-8"
        )
        fake = _ConfigRead(_stdout("custom_inline_key"))
        monkeypatch.setattr(oc, "_spawn_config_read", fake)
        assert provider.config_credential_source(
            "stub/m", profile=PROFILE_AGENT_READONLY
        ) == "unknown"
        # The only read was the user-config one (no env): no dispatch read ran.
        assert all(call["env"] is None for call in fake.calls)

    def test_a_raising_builder_reads_unknown(self, provider, user_xdg, monkeypatch):
        monkeypatch.setattr(oc, "_spawn_config_read", _ConfigRead(_stdout("custom_inline_key")))

        def boom():
            raise RuntimeError("no env")

        assert provider.config_credential_source(
            "stub/m", profile=PROFILE_AGENT_WRITE, env_builder=boom
        ) == "unknown"

    def test_a_bare_token_is_unknown_and_reads_nothing(self, provider, monkeypatch):
        fake = _ConfigRead(_stdout("custom_inline_key"))
        monkeypatch.setattr(oc, "_spawn_config_read", fake)
        assert provider.config_credential_source("stub", profile=PROFILE_AGENT_WRITE) == "unknown"
        assert fake.calls == []


class TestTheStructuralLeg:
    """A hermetic slot on a user-config-only prefix: `unresolvable_model`,
    before the auth leg, and never `not_authenticated`."""

    @pytest.fixture
    def user_only(self, user_xdg):
        (user_xdg / "opencode" / "opencode.json").write_text(json.dumps({
            "provider": {"only-in-user-config": {
                "options": {"baseURL": "https://gateway.invalid/v1",
                            "apiKey": "sk-canary-not-a-key-7"},
                "models": {"private-model": {}},
            }},
        }), encoding="utf-8")
        return user_xdg

    def test_a_provider_only_in_home_opencode_is_refused_not_lost(
        self, provider, user_xdg, monkeypatch
    ):
        """A project below HOME walks up to `~/.opencode/`, which a hermetic slot
        does not load: the file read cannot answer for that layer, so opencode
        is asked, and the slot is refused instead of resolving nothing."""
        home = Path(os.environ["HOME"])
        (home / ".opencode").mkdir(parents=True)
        (home / ".opencode" / "opencode.json").write_text("{}", encoding="utf-8")
        (home / "ws").mkdir()
        monkeypatch.chdir(home / "ws")
        monkeypatch.setattr(oc, "_spawn_config_read", _ConfigRead(_stdout("home_opencode_layer")))
        text = provider.describe_unresolvable_model("stub/m", profile=PROFILE_AGENT_READONLY)
        assert text and "config_providers" in text

    def test_describe_unresolvable_model_answers_with_profile(self, provider, user_only):
        text = provider.describe_unresolvable_model(
            "only-in-user-config/private-model", profile=PROFILE_AGENT_READONLY
        )
        assert text and "config_providers" in text
        assert "sk-canary" not in text
        # No profile: the pre-§8 structural answer, untouched.
        assert provider.describe_unresolvable_model("only-in-user-config/private-model") is None

    def test_a_write_slot_or_hermetic_off_is_not_refused(
        self, provider, user_only, tmp_path, monkeypatch
    ):
        assert provider.describe_unresolvable_model(
            "only-in-user-config/private-model", profile=PROFILE_AGENT_WRITE
        ) is None
        _use_config(tmp_path, monkeypatch, "providers:\n  opencode:\n    hermetic: off\n")
        assert provider.describe_unresolvable_model(
            "only-in-user-config/private-model", profile=PROFILE_AGENT_READONLY
        ) is None

    def test_preflight_refuses_before_any_auth_or_catalog_spawn(
        self, provider, user_only, monkeypatch
    ):
        probes: List[Any] = []
        monkeypatch.setattr(runner_preflight, "_run_probe", lambda argv, env=None: probes.append(argv))
        # Patched on the class: `monkeypatch.setattr(instance, ...)` undoes by
        # writing the bound method back onto the shared registry instance,
        # which then shadows every later class-level patch of it.
        monkeypatch.setattr(type(provider), "is_available", lambda self: True)
        with pytest.raises(executor.RunnerRejected) as excinfo:
            executor.preflight_runner(
                "opencode:only-in-user-config/private-model",
                profile=PROFILE_AGENT_READONLY, key=KEY,
            )
        assert excinfo.value.reason_code == "unresolvable_model"
        assert "config_providers" in str(excinfo.value)
        assert "sk-canary" not in str(excinfo.value)
        # Nothing spawned: no version, no `auth list`, no `opencode models`.
        assert probes == []


# --------------------------------------------------------------------------- #
# T8.4 + T8.13 — _detect_auth
# --------------------------------------------------------------------------- #

class _Probe:
    """``_run_probe`` stand-in: records env, answers by what the env carries."""

    def __init__(self, answer):
        self.answer = answer
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, argv, env=None):
        self.calls.append({"argv": list(argv), "env": env, "active": oc._ACTIVE.get()})
        return self.answer(env)


def _detect(model: str, profile: str = PROFILE_AGENT_WRITE, **kwargs) -> str:
    return executor._detect_auth(
        "opencode", model, key=KEY, spec=f"opencode:{model}", profile=profile,
        cwd=kwargs.pop("cwd", "/repo"), **kwargs,
    )


class TestDetectAuthConfigLeg:

    def test_a_declared_custom_provider_records_config(self, user_xdg, monkeypatch):
        probe = _Probe(lambda env: _auth_run("config_provider_only"))
        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        monkeypatch.setattr(oc, "_spawn_config_read", _ConfigRead(_stdout("custom_inline_key")))
        assert _detect("stub/m") == "config"
        assert any(key.endswith("|stub|plain") for key in executor._AUTH_CACHE)

    def test_a_keyless_builtin_override_is_still_refused(self, user_xdg, monkeypatch):
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(lambda env: _auth_run("empty")))
        monkeypatch.setattr(
            oc, "_spawn_config_read", _ConfigRead(_stdout("builtin_override_keyless"))
        )
        with pytest.raises(executor.RunnerRejected) as excinfo:
            _detect("openrouter/x/y")
        assert excinfo.value.reason_code == "not_authenticated"
        assert "opencode auth login" in str(excinfo.value)

    def test_the_lazy_path_never_reads_config_on_a_login(self, user_xdg, monkeypatch):
        probe = _Probe(lambda env: _auth_run("stored"))
        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        fake = _ConfigRead(_stdout("custom_inline_key"))
        monkeypatch.setattr(oc, "_spawn_config_read", fake)
        assert _detect("openrouter/x/y") == "ok"
        assert fake.calls == [] and len(probe.calls) == 1

    def test_the_cache_key_widens_by_profile_prefix_and_hermeticity(
        self, user_xdg, monkeypatch
    ):
        probe = _Probe(lambda env: _auth_run("stored"))
        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        _detect("openrouter/a", PROFILE_AGENT_WRITE)
        _detect("openrouter/b", PROFILE_AGENT_WRITE)
        _detect("openrouter/a", PROFILE_AGENT_READONLY)
        _detect("stub/a", PROFILE_AGENT_WRITE)
        assert set(executor._AUTH_CACHE) == {
            "opencode|1|agent-write|openrouter|plain",
            "opencode|1|agent-readonly|openrouter|hermetic",
            "opencode|1|agent-write|stub|plain",
        }
        assert len(probe.calls) == 3


class TestTheProbeRunsUnderTheDispatchEnv:
    """T8.13 — `resolve_env` + `build_child_env`, outside any hermetic slot."""

    def _answer_by_env(self, env):
        env = os.environ if env is None else env
        return _auth_run("env_only" if "OPENROUTER_API_KEY" in env else "empty")

    def test_the_allowlist_drops_the_key_and_the_refusal_names_it(
        self, user_xdg, tmp_path, monkeypatch
    ):
        _use_config(tmp_path, monkeypatch, "env_allowlist: on\n")
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-canary-not-a-key-8")
        probe = _Probe(self._answer_by_env)
        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        with pytest.raises(executor.RunnerRejected) as excinfo:
            _detect("openrouter/x/y")
        message = str(excinfo.value)
        assert "env_allowlist" in message and "OPENROUTER_API_KEY" in message
        assert "sk-canary" not in message
        assert "OPENROUTER_API_KEY" not in probe.calls[0]["env"]

    def test_with_the_allowlist_off_nothing_changes(self, user_xdg, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-canary-not-a-key-8")
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(self._answer_by_env))
        assert _detect("openrouter/x/y") == "ok"

    def test_a_host_guard_strips_it_from_the_probe_too(self, user_xdg, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-canary-not-a-key-8")
        monkeypatch.setattr(
            dispatch_spawn, "_host_env_guards", lambda: (["OPENROUTER_API_KEY"], [])
        )
        probe = _Probe(self._answer_by_env)
        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        with pytest.raises(executor.RunnerRejected) as excinfo:
            _detect("openrouter/x/y")
        assert "host env guard" in str(excinfo.value)
        assert "sk-canary" not in str(excinfo.value)

    def test_the_env_is_built_once_per_cache_key(self, user_xdg, monkeypatch):
        provider = registry.get_provider("opencode")
        real = type(provider).resolve_env
        calls: List[str] = []

        def counting(self, model, profile="generate", **kwargs):
            calls.append(profile)
            return real(self, model, profile, **kwargs)

        monkeypatch.setattr(type(provider), "resolve_env", counting)
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(lambda env: _auth_run("stored")))
        _detect("openrouter/x/y")
        _detect("openrouter/x/y")
        _detect("openrouter/other")
        assert calls == [PROFILE_AGENT_WRITE]

    def test_no_hermetic_slot_is_entered_for_the_probe(self, user_xdg, monkeypatch):
        probe = _Probe(lambda env: _auth_run("stored"))
        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        _detect("openrouter/x/y", PROFILE_AGENT_READONLY)
        assert probe.calls[0]["active"] is None

    def test_a_user_config_only_prefix_still_reaches_the_structural_refusal(
        self, user_xdg, monkeypatch
    ):
        """The helper never raises on that prefix, and no slot is entered."""
        (user_xdg / "opencode" / "opencode.json").write_text(json.dumps({
            "provider": {"mine": {"options": {"baseURL": "https://x.invalid/v1"}}},
        }), encoding="utf-8")
        env = executor.dispatch_child_env(
            registry.get_provider("opencode"), "mine/m", PROFILE_AGENT_READONLY
        )
        assert env is None or "XDG_CONFIG_HOME" not in env or env["XDG_CONFIG_HOME"] == str(user_xdg)
        probe = _Probe(lambda env: _auth_run("empty"))
        monkeypatch.setattr(runner_preflight, "_run_probe", probe)
        with pytest.raises(executor.RunnerRejected) as excinfo:
            _detect("mine/m", PROFILE_AGENT_READONLY)
        # The auth leg alone still refuses (the structural leg runs first in
        # `preflight_runner`); the probe ran outside any slot.
        assert excinfo.value.reason_code == "not_authenticated"
        assert probe.calls[0]["active"] is None

    def _env_keyed_reader(self, monkeypatch):
        """A built-in override with an `{env:MY_TEST_KEY}` key, answered the way
        the two captures do: opencode substitutes it in the env the read gets."""
        seen: List[Optional[Dict[str, str]]] = []

        def spawn(argv, env, cwd, timeout):
            seen.append(env)
            source = os.environ if env is None else env
            return _completed(_stdout(
                "builtin_override_envkey_set" if "MY_TEST_KEY" in source
                else "builtin_override_envkey_unset"))

        monkeypatch.setattr(oc, "_spawn_config_read", spawn)
        return seen

    @pytest.mark.parametrize("dropped_by", ["env_allowlist", "host_guard"])
    def test_an_env_key_the_child_never_gets_is_refused(
        self, user_xdg, tmp_path, monkeypatch, dropped_by
    ):
        """T8.3: `{env:VAR}` with VAR set here but removed from the child's env
        does not resolve in the child, so the refusal stands."""
        monkeypatch.setenv("MY_TEST_KEY", "sk-canary-not-a-key-3")
        if dropped_by == "env_allowlist":
            _use_config(tmp_path, monkeypatch, "env_allowlist: on\n")
        else:
            monkeypatch.setattr(dispatch_spawn, "_host_env_guards", lambda: (["MY_TEST_KEY"], []))
        seen = self._env_keyed_reader(monkeypatch)
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(lambda env: _auth_run("empty")))
        with pytest.raises(executor.RunnerRejected) as excinfo:
            _detect("openrouter/x/y", cwd=str(tmp_path))
        assert excinfo.value.reason_code == "not_authenticated"
        assert "MY_TEST_KEY" in str(excinfo.value)
        assert "sk-canary" not in str(excinfo.value)
        assert seen and all(env is not None and "MY_TEST_KEY" not in env for env in seen)

    def test_the_same_env_key_counts_when_the_child_gets_it(
        self, user_xdg, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("MY_TEST_KEY", "sk-canary-not-a-key-3")
        self._env_keyed_reader(monkeypatch)
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(lambda env: _auth_run("empty")))
        assert _detect("openrouter/x/y", cwd=str(tmp_path)) == "config"

    def test_an_unset_env_key_is_refused(self, user_xdg, tmp_path, monkeypatch):
        """The reviewer's repro: a built-in override whose `{env:}` key is set
        nowhere used to pass as `config` and fail at dispatch (offline, ~65 s of
        retries graded `connection_error`, retried by the ladder)."""
        monkeypatch.delenv("MY_TEST_KEY", raising=False)
        self._env_keyed_reader(monkeypatch)
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(lambda env: _auth_run("empty")))
        with pytest.raises(executor.RunnerRejected) as excinfo:
            _detect("openrouter/x/y", cwd=str(tmp_path))
        assert excinfo.value.reason_code == "not_authenticated"

    def test_a_hermetic_slot_does_not_count_the_users_own_key(
        self, user_xdg, tmp_path, monkeypatch
    ):
        """The user's own config declares a key: a hermetic slot does not load
        it, so the key is not evidence there, while on a non-hermetic write slot
        it is the user's config in force. Each reads under its own env."""
        def spawn(argv, env, cwd, timeout):
            hermetic = env["OPENCODE_TEST_HOME"] == env["XDG_CONFIG_HOME"] if (
                env and "OPENCODE_TEST_HOME" in env) else False
            return _completed(_stdout("nothing_declared" if hermetic else "builtin_override_keyed"))

        monkeypatch.setattr(oc, "_spawn_config_read", spawn)
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(lambda env: _auth_run("empty")))
        with pytest.raises(executor.RunnerRejected) as excinfo:
            _detect("openrouter/x/y", PROFILE_AGENT_READONLY, cwd=str(tmp_path))
        assert excinfo.value.reason_code == "not_authenticated"
        executor.reset_auth_cache()
        assert _detect("openrouter/x/y", PROFILE_AGENT_WRITE, cwd=str(tmp_path)) == "config"

    def test_a_hermetic_slot_resolves_the_key_its_own_content_carries(
        self, user_xdg, tmp_path, monkeypatch
    ):
        """The `{env:}` reference `config_providers` puts in the slot's
        `OPENCODE_CONFIG_CONTENT` is what decides."""
        _use_config(tmp_path, monkeypatch, (
            "providers:\n  opencode:\n    config_providers:\n      openrouter:\n"
            "        options: {apiKey: " "'{env:MY_TEST_KEY}'}\n"
        ))
        seen = self._env_keyed_reader(monkeypatch)
        monkeypatch.setattr(runner_preflight, "_run_probe", _Probe(lambda env: _auth_run("empty")))
        monkeypatch.delenv("MY_TEST_KEY", raising=False)
        with pytest.raises(executor.RunnerRejected):
            _detect("openrouter/x/y", PROFILE_AGENT_READONLY, cwd=str(tmp_path))
        assert "MY_TEST_KEY" in seen[-1]["OPENCODE_CONFIG_CONTENT"]
        executor.reset_auth_cache()
        monkeypatch.setenv("MY_TEST_KEY", "sk-canary-not-a-key-10")
        assert _detect("openrouter/x/y", PROFILE_AGENT_READONLY, cwd=str(tmp_path)) == "config"

    def test_run_probe_without_env_inherits(self, monkeypatch):
        seen: Dict[str, Any] = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs)
            return _completed("")

        monkeypatch.setattr(executor.subprocess, "run", fake_run)
        executor._run_probe(["opencode", "--version"])
        assert "env" not in seen
        executor._run_probe(["opencode", "--version"], env={"A": "1"})
        assert seen["env"] == {"A": "1"}


class TestCursorProfileScope:
    """T8.13: preflight's env build plus one dispatch leave one profile dir."""

    def test_preflight_and_one_dispatch_share_the_per_run_profile(
        self, tmp_path, monkeypatch
    ):
        from utils.providers import cursor_agent as cm

        scratch = tmp_path / "tmpdir"
        scratch.mkdir()
        monkeypatch.setenv("TMPDIR", str(scratch))
        monkeypatch.setattr(cm.tempfile, "tempdir", str(scratch))
        monkeypatch.delenv("CURSOR_CONFIG_DIR", raising=False)
        monkeypatch.delenv("CURSOR_DATA_DIR", raising=False)
        monkeypatch.setattr(cm, "PROFILE_DIR_SCOPE", cm.SCOPE_PER_RUN)
        _use_config(
            tmp_path, monkeypatch,
            "providers:\n  cursor-agent:\n    isolate_profile: \"on\"\n",
        )
        cm.reset_profile_state()
        cm.reset_side_effect_guard()
        try:
            probe = _Probe(lambda env: subprocess.CompletedProcess(
                ["cursor-agent"], 0, '{"isAuthenticated": true}', ""
            ))
            monkeypatch.setattr(runner_preflight, "_run_probe", probe)
            provider = registry.get_provider("cursor-agent")
            executor._detect_auth(
                "cursor-agent", "auto", key=KEY, spec="cursor-agent:auto",
                profile=PROFILE_AGENT_READONLY, cwd=str(tmp_path),
            )
            executor.dispatch_child_env(
                provider, "auto", PROFILE_AGENT_READONLY, cwd=str(tmp_path)
            )
            dirs = cm.isolated_profile_dirs()
            assert "CURSOR_CONFIG_DIR" in probe.calls[0]["env"]
            assert len(dirs) == 1
            assert probe.calls[0]["env"]["CURSOR_CONFIG_DIR"] == dirs[0]
        finally:
            cm.cleanup_isolated_profiles()
            cm.reset_profile_state()
            cm.reset_side_effect_guard()

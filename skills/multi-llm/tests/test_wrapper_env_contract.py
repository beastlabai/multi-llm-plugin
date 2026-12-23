"""The PATH wrapper must not scrub away what the product's own adapter sets.

Plain CI, no Docker, no ``container`` marker: this is a cross-check between two
tables in this repository, and it needs no image to run.

**The bug this exists to prevent, which already happened once.**
``tests/container/wrapper.py`` builds each child's environment *from scratch* and
carries over an allowlist — that scrub is a requirement of the host lane, where a
provider subprocess would otherwise inherit a live ``OPENROUTER_API_KEY`` on an
open network. But an adapter's ``get_env()`` is the product deliberately shaping
its CLI's behaviour, and the scrub was silently dropping it:

``AiderProvider.get_env()`` sets ``COLUMNS=10000`` to stop aider hard-wrapping its
output. Scrubbed, aider wrapped at ~78 columns, and the JSON document it printed
came back with **raw newlines inside its string values** — invalid JSON. Three
layers up that surfaced as ``No JSON found in aider output``, which reads like a
parser bug and is nothing of the kind. The container was testing a configuration
the product never ships.

So the rule is: **anything an adapter declares through ``get_env()`` must survive
the wrapper.** This test is what makes that a property of the code rather than a
comment, in the same declaration-vs-implementation spirit as
``tests/test_provider_contract.py``'s profile cross-checks.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
import yaml

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT))

from utils.provider_registry import get_provider, load_base_config  # noqa: E402

from .container.wrapper import ENV_CARRY_EXACT, ENV_CARRY_PREFIX  # noqa: E402

REDIRECT_YAML = Path(__file__).parent / "container" / "redirect.yaml"


def _first_model(config: dict, name: str) -> str:
    """A representative model spec, since ``get_env`` takes one."""
    models = (config["providers"].get(name) or {}).get("models") or []
    return str(models[0]) if models else "model"


def _adapters_with_env():
    """Every configured provider whose adapter contributes environment."""
    config = load_base_config()
    out = []
    for name in config["providers"]:
        provider = get_provider(name)
        if provider is None or not hasattr(provider, "get_env"):
            continue
        try:
            env = provider.get_env(_first_model(config, name))
        except TypeError:
            env = provider.get_env()
        if env:
            out.append((name, dict(env)))
    return out


ADAPTERS_WITH_ENV = _adapters_with_env()


def _redirect_env_extra() -> dict:
    """Per-CLI variable names ``redirect.yaml`` sets on the child itself.

    The carry-over allowlist is not the only way a variable reaches the CLI:
    ``build_child_env`` applies the row's own keys *after* the scrub, with values
    the rig owns. For a **credential-capable** variable that is the only correct
    route — carrying it over would hand every provider subprocess the host's live
    key, which is precisely what the sibling test below forbids. So this check
    has to accept it too, or the remedy the failure message offers is one that
    cannot make the test pass.

    **All four row keys the wrapper applies count, not just ``env_extra``.**
    ``build_child_env`` writes ``config_roots`` (rule 3), ``credential_vars`` and
    ``base_url_vars`` (rule 2) as well, each with a rig-owned per-invocation
    value — and for those three that is the *only* admissible route, since a base
    URL carried over from the host would point a container row at the host's
    endpoint and a carried credential is the exact leak the scrub exists to stop.
    This helper read ``env_extra`` alone until ``kimi`` became the first adapter
    whose ``get_env`` sets a base URL, a credential **and** a config root; before
    that no adapter exercised the other three keys, so the gap was invisible
    rather than absent. Reading all four is what keeps the failure message's
    advice true.

    Rows are indexed by both keys ``wrapper.load_row`` matches on (``cli`` and
    the optional ``binary`` alias), so a lookup by provider id behaves the same
    way here as it does in the wrapper.
    """
    if not REDIRECT_YAML.exists():
        return {}
    data = yaml.safe_load(REDIRECT_YAML.read_text(encoding="utf-8")) or {}
    out: dict = {}
    for row in data.get("clis") or []:
        declared = set(row.get("env_extra") or {})
        declared |= set(row.get("config_roots") or {})
        declared |= set(row.get("base_url_vars") or {})
        declared |= set(row.get("credential_vars") or [])
        for field in ("cli", "binary"):
            if row.get(field):
                out.setdefault(str(row[field]), set()).update(declared)
    return out


REDIRECT_ENV_EXTRA = _redirect_env_extra()


def _is_carried(key: str, cli: str) -> bool:
    return (
        key in ENV_CARRY_EXACT
        or key.startswith(ENV_CARRY_PREFIX)
        or key in REDIRECT_ENV_EXTRA.get(cli, ())
    )


class TestAdapterEnvironmentSurvivesTheScrub:
    def test_at_least_one_adapter_contributes_environment(self):
        """A control: if this goes empty the test below is vacuously green."""
        assert ADAPTERS_WITH_ENV, (
            "no adapter declares get_env() any more — either the mechanism was "
            "removed (delete this test) or the discovery here broke (fix it), but "
            "do not leave a guard that asserts nothing"
        )

    @pytest.mark.parametrize(
        "name,env",
        ADAPTERS_WITH_ENV,
        ids=[n for n, _ in ADAPTERS_WITH_ENV],
    )
    def test_every_declared_variable_is_carried_over(self, name, env):
        dropped = sorted(key for key in env if not _is_carried(key, name))
        assert not dropped, (
            f"{name}'s adapter sets {dropped} through get_env(), and neither the "
            f"container wrapper's carry-over allowlist nor this row's "
            f"`env_extra` puts it back — so the child never sees it. A provider "
            f"row would then run under a configuration the product never ships — "
            f"the way aider's COLUMNS=10000 went missing and its JSON came back "
            f"line-wrapped and unparseable.\n"
            f"Fix: add the variable to ENV_CARRY_EXACT in "
            f"tests/container/wrapper.py if it cannot carry a credential, or "
            f"declare it under the `{name}` row's `env_extra` in "
            f"tests/container/redirect.yaml if it can — the wrapper applies "
            f"env_extra after the scrub, with a value the rig owns, so the CLI "
            f"gets the variable without inheriting the host's."
        )


class TestTheAllowlistStaysCredentialFree:
    """The carry-over list is the one place a scrub can be widened by accident."""

    def test_no_carried_variable_looks_like_a_credential(self):
        suspicious = sorted(
            key for key in ENV_CARRY_EXACT
            if any(token in key.upper()
                   for token in ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH",
                                 "CREDENTIAL"))
        )
        assert not suspicious, (
            f"{suspicious} would be inherited by every provider subprocess, "
            f"including on the host lane where the parent holds a live key on an "
            f"open network. The scrub exists precisely to stop that."
        )

    def test_the_prefix_allowlist_is_ours_alone(self):
        assert ENV_CARRY_PREFIX == ("MLLM_",), (
            "widening the prefix allowlist beyond this rig's own namespace makes "
            "the scrub a denylist again — a guess about which variable next "
            "month's CLI release reads its key from"
        )


class TestFxWrapperOwnsItsSeededHome:
    @pytest.mark.parametrize("only_skill", [False, True])
    def test_login_path_cannot_restore_the_skill_venv(self, monkeypatch, tmp_path, only_skill):
        skill_env = tmp_path / "skill-venv"
        (skill_env / "bin").mkdir(parents=True)
        alias = tmp_path / "venv-alias"
        alias.symlink_to(skill_env, target_is_directory=True)
        monkeypatch.setattr(wrapper_module, "SKILL_ENVIRONMENT", skill_env)
        monkeypatch.setattr(wrapper_module, "REDIRECT_YAML", REDIRECT_YAML)
        entries = [str(skill_env / "bin"), str(alias / "bin")]
        expected = os.defpath
        if not only_skill:
            entries += ["/opt/mllm/bin", "/usr/bin", "/user/venv/bin"]
            expected = os.pathsep.join(["/opt/mllm/bin", "/usr/bin", "/user/venv/bin"])
        monkeypatch.setenv("PATH", os.pathsep.join(entries))
        monkeypatch.setenv("MULTI_LLM_FX_PATH", str(skill_env / "bin"))
        env = wrapper_module.build_child_env(
            "fx", "abc123", wrapper_module.load_row("fx"), tmp_path / "home")
        assert env["PATH"] == expected
        assert env["MULTI_LLM_FX_PATH"] == expected

    def test_bare_adapter_env_has_only_pinned_knobs_and_an_optional_key(self, monkeypatch):
        from utils.providers.fx import FxProvider

        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        env = FxProvider().get_env("stub-model")
        assert env == {
            "FX_PROVIDER": "openrouter", "FX_MAX_AGENT_STEPS": "60",
            "FX_AUTO_UPGRADE": "0", "FX_PERMISSION_MODE": "auto", "NO_COLOR": "1",
        }
        assert all(_is_carried(key, "fx") for key in env)

    def test_active_dispatch_cannot_replace_the_wrappers_home(self, monkeypatch, tmp_path):
        from utils.providers.fx import FxProvider

        monkeypatch.setattr(wrapper_module, "REDIRECT_YAML", REDIRECT_YAML)
        provider = FxProvider()
        row = wrapper_module.load_row("fx")
        root = tmp_path / "wrapper-home"
        monkeypatch.setenv("PATH", "/opt/mllm/bin:/usr/bin:/bin")
        monkeypatch.setenv("OPENROUTER_API_KEY", SENTINEL)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/real-user/.gitconfig")
        with provider.hermetic_dispatch("generate", "stub-model"):
            delta = provider.get_env("stub-model")
            managed = Path(delta["HOME"])
            assert managed.is_dir()
            for name, value in delta.items():
                monkeypatch.setenv(name, value)
            env = wrapper_module.build_child_env("fx", "abc123", row, root)
            assert env["HOME"] == str(root)
            assert env["XDG_CONFIG_HOME"] == str(root / ".config")
            assert env["XDG_DATA_HOME"] == str(root / ".local/share")
            assert env["XDG_CACHE_HOME"] == str(root / ".cache")
            assert "GIT_CONFIG_GLOBAL" not in env
            assert env["OPENROUTER_API_KEY"] == "mllm-stub-abc123"
            assert env["MULTI_LLM_FX_PATH"] == "/opt/mllm/bin:/usr/bin:/bin"
            assert all(env[k] == delta[k] for k in row["env_extra"])
        assert not managed.exists()

    def test_seed_matches_production_and_becomes_private_after_substitution(self, monkeypatch, tmp_path):
        from utils.providers.fx import render_settings

        source = Path(__file__).parent / "container/home_seed/fx/.fx/settings.json"
        assert json.loads(source.read_text()) == render_settings(base_url="{{base_url}}")
        homes = tmp_path / "homes"
        settings = homes / "fx/.fx/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(source.read_text())
        settings.parent.chmod(0o755)
        settings.chmod(0o644)
        monkeypatch.setattr(wrapper_module, "HOMES_ROOT", homes)
        url = "http://127.0.0.1:18881/s/abc123/v1"
        monkeypatch.setenv("MLLM_STUB_BASE_URL", url)
        root = tmp_path / "invocation"
        wrapper_module.seed_invocation_root("fx", root, wrapper_module.load_row("fx"))
        rendered = root / ".fx/settings.json"
        assert json.loads(rendered.read_text()) == render_settings(base_url=url)
        assert "{{" not in rendered.read_text()
        if os.name != "nt":  # POSIX mode bits: Windows keeps only a read-only flag
            assert rendered.parent.stat().st_mode & 0o777 == 0o700
            assert rendered.stat().st_mode & 0o777 == 0o600
        assert (root / ".bash_profile").read_text() == 'export PATH="$MULTI_LLM_FX_PATH"\n'


# --------------------------------------------------------------------------- #
# T4.9 (plans/opencode-validator-false-rate-limit-and-denied-turn.md): the one
# structured value the carry-over admits, and the guard that keeps it keyless.
# --------------------------------------------------------------------------- #

from .container import wrapper as wrapper_module  # noqa: E402

#: What `OpenCodeProvider` emits on a hermetic `agent-readonly` slot with a
#: built-in provider: the containment policies, no key.
POLICY_CONTENT = json.dumps({
    "policies": [{"action": "tool.use", "resource": resource, "effect": "deny"}
                 for resource in ("external_directory:*", "edit:*")],
    "$schema": "https://opencode.ai/config.json",
})
SENTINEL = "SENTINEL-not-a-real-key-7f3a"


def _child_env(monkeypatch, tmp_path, **env):
    for key in [k for k in os.environ if k.startswith("OPENCODE_")]:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    root = tmp_path / "inv"
    root.mkdir(exist_ok=True)
    return wrapper_module.build_child_env("opencode", "abc123", {}, root)


class TestTheOpencodeConfigContentIsCarried:
    def test_it_is_an_exact_name_carry(self):
        assert "OPENCODE_CONFIG_CONTENT" in ENV_CARRY_EXACT
        assert "OPENCODE_CONFIG_CONTENT" in wrapper_module.CARRY_GUARDED_JSON

    def test_the_policies_reach_the_child_byte_identical(
            self, monkeypatch, tmp_path):
        env = _child_env(monkeypatch, tmp_path,
                         OPENCODE_CONFIG_CONTENT=POLICY_CONTENT)
        assert env["OPENCODE_CONFIG_CONTENT"] == POLICY_CONTENT

    def test_its_siblings_are_still_scrubbed(self, monkeypatch, tmp_path):
        # Only the exact name: `OPENCODE_CONFIG` / `_DIR` would point the child at
        # a config the rig does not own.
        env = _child_env(monkeypatch, tmp_path,
                         OPENCODE_CONFIG_CONTENT=POLICY_CONTENT,
                         OPENCODE_CONFIG="/host/opencode.json",
                         OPENCODE_CONFIG_DIR="/host/opencode")
        assert not {"OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR"} & set(env)

    def test_the_adapters_two_switches_are_carried(self, monkeypatch, tmp_path):
        """`OpenCodeProvider.get_env`'s own: without them a container row's
        server logs at INFO and reads the workspace's opencode config."""
        env = _child_env(monkeypatch, tmp_path, OPENCODE_LOG_LEVEL="error",
                         OPENCODE_DISABLE_PROJECT_CONFIG="1")
        assert env["OPENCODE_LOG_LEVEL"] == "error"
        assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"

    def test_absent_stays_absent(self, monkeypatch, tmp_path):
        assert "OPENCODE_CONFIG_CONTENT" not in _child_env(monkeypatch, tmp_path)


class TestTheCarriedConfigHoldsNoKey:
    @pytest.mark.parametrize("document,where", [
        ({"provider": {"stub": {"options": {"apiKey": SENTINEL}}}},
         "$.provider.stub.options.apiKey"),
        ({"apiKey": SENTINEL}, "$.apiKey"),
        ({"provider": {"x": {"options": {"api_key": SENTINEL}}}},
         "$.provider.x.options.api_key"),
        ({"mcp": [{"env": {"APIKEY": SENTINEL}}]}, "$.mcp[0].env.APIKEY"),
    ], ids=["nested", "top-level", "snake-case", "inside-a-list"])
    def test_a_key_anywhere_is_a_violation_named_by_path(self, document, where):
        reason = wrapper_module.carried_config_violation(
            "OPENCODE_CONFIG_CONTENT", json.dumps(document))
        assert reason and where in reason
        assert SENTINEL not in reason

    def test_the_shipped_shapes_pass(self):
        assert wrapper_module.carried_config_violation(
            "OPENCODE_CONFIG_CONTENT", POLICY_CONTENT) is None
        # A `config_providers` block (credentials excluded by design) passes.
        provider = json.dumps({"provider": {"local": {
            "npm": "@ai-sdk/openai-compatible",
            "options": {"baseURL": "http://127.0.0.1:1234/v1"}}}})
        assert wrapper_module.carried_config_violation(
            "OPENCODE_CONFIG_CONTENT", provider) is None

    def test_a_key_value_that_is_merely_mentioned_is_not_a_key(self):
        # Only a key NAMED apiKey is a credential slot; the word inside a
        # permission pattern (an inherited 1.x map has them as keys) or a
        # value is not.
        doc = json.dumps({"agent": {"plan": {"permission": {
            "read": {"*apiKey*": "deny"}}}}, "note": "apiKey"})
        assert wrapper_module.carried_config_violation(
            "OPENCODE_CONFIG_CONTENT", doc) is None

    def test_unparseable_fails_closed_without_quoting_the_value(self):
        reason = wrapper_module.carried_config_violation(
            "OPENCODE_CONFIG_CONTENT", '{"apiKey": "' + SENTINEL)
        assert reason and "not valid JSON" in reason
        assert SENTINEL not in reason

    @pytest.mark.parametrize("value", [
        json.dumps({"provider": {"s": {"options": {"apiKey": SENTINEL}}}}),
        "{not json " + SENTINEL,
    ], ids=["nested-key", "unparseable"])
    def test_the_invocation_is_refused_loudly_and_leaves_nothing(
            self, monkeypatch, tmp_path, capsys, value):
        root = tmp_path / "inv"
        with pytest.raises(SystemExit) as refused:
            _child_env(monkeypatch, tmp_path, OPENCODE_CONFIG_CONTENT=value)
        assert refused.value.code == wrapper_module.CARRY_GUARD_EXIT
        err = capsys.readouterr().err
        assert "mllm-wrapper: opencode:" in err
        assert "OPENCODE_CONFIG_CONTENT" in err
        assert SENTINEL not in err
        assert not root.exists(), "the per-invocation root outlived the refusal"

    def test_main_refuses_before_the_call_record_is_written(
            self, monkeypatch, tmp_path):
        """The guard runs inside `build_child_env`, which `main` calls before
        `write_call_record`, so a key never reaches the call log's capture."""
        real = tmp_path / "real"
        real.mkdir()
        (real / "opencode").write_text("#!/bin/sh\nexit 0\n")
        log = tmp_path / "calls.jsonl"
        monkeypatch.setattr(wrapper_module, "REAL_DIR", real)
        monkeypatch.setattr(wrapper_module, "HOMES_ROOT", tmp_path / "homes")
        monkeypatch.setattr(wrapper_module, "REDIRECT_YAML",
                            tmp_path / "absent.yaml")
        monkeypatch.setattr(wrapper_module.sys, "argv", [str(real / "opencode")])
        monkeypatch.setenv("MLLM_CALL_LOG", str(log))
        monkeypatch.setenv("MLLM_INVOCATION_ROOT", str(tmp_path / "inv"))
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps(
            {"provider": {"s": {"options": {"apiKey": SENTINEL}}}}))
        monkeypatch.delenv("MLLM_STUB_BASE_URL", raising=False)
        with pytest.raises(SystemExit) as refused:
            wrapper_module.main(["run", "hello"])
        assert refused.value.code == wrapper_module.CARRY_GUARD_EXIT
        assert not log.exists()


class TestTheCallLogCapturesTheBlock:
    def test_the_carried_content_is_captured(self, monkeypatch, tmp_path):
        env = _child_env(monkeypatch, tmp_path,
                         OPENCODE_CONFIG_CONTENT=POLICY_CONTENT)
        log = tmp_path / "calls.jsonl"
        monkeypatch.setenv("MLLM_CALL_LOG", str(log))
        wrapper_module.write_call_record(
            "opencode", ["opencode", "run"], env, "abc123", tmp_path / "inv")
        record = json.loads(log.read_text(encoding="utf-8"))
        assert record["captured_env"]["OPENCODE_CONFIG_CONTENT"] == \
            POLICY_CONTENT
        assert "OPENCODE_CONFIG_CONTENT" in record["child_env_names"]

    def test_the_capture_allowlist_names_it(self):
        assert "OPENCODE_CONFIG_CONTENT" in wrapper_module.ENV_CAPTURE_ALLOW


class TestJunieRowRendersTheAdapterProfile:
    """The row supplies what the adapter's get_env would, because the wrapper
    rebuilds the child environment and drops the adapter's."""

    def test_env_and_profile_match_the_adapter(self, monkeypatch, tmp_path):
        from utils.providers.junie import (
            CREDENTIAL_ENV, PROFILE_NAME, JunieProvider, cleanup_home_dirs,
            render_profile)

        monkeypatch.setattr(wrapper_module, "REDIRECT_YAML", REDIRECT_YAML)
        homes = tmp_path / "homes"
        homes.mkdir()
        monkeypatch.setattr(wrapper_module, "HOMES_ROOT", homes)
        url = "http://127.0.0.1:18881/s/abc123/v1"
        monkeypatch.setenv("MLLM_STUB_BASE_URL", url)
        monkeypatch.setenv("JAVA_TOOL_OPTIONS", "-Duser.home=/real-user")
        row = wrapper_module.load_row("junie")
        root = tmp_path / "invocation"
        env = wrapper_module.build_child_env("junie", "abc123", row, root)
        assert env["JAVA_TOOL_OPTIONS"] == f"-Duser.home={root}"
        assert env["JUNIE_HOME"] == str(root / ".junie")
        assert env["JUNIE_MODEL_LOCATIONS"] == str(root / "models")
        assert env[CREDENTIAL_ENV] == "mllm-stub-abc123"
        wrapper_module.seed_invocation_root("junie", root, row)
        profile = json.loads((root / "models" / f"{PROFILE_NAME}.json").read_text())
        assert profile == render_profile("stub-model", base_url=url + "/chat/completions")
        provider_env = JunieProvider().get_env("stub-model")
        try:
            assert set(provider_env) == {
                "JUNIE_HOME", "JUNIE_MODEL_LOCATIONS", "JAVA_TOOL_OPTIONS"}
        finally:
            cleanup_home_dirs()


class TestHermesRowSharesOneRootWithItsGatewayStop:
    """Hermes's turn runs in a daemon ``chat`` starts; the adapter's
    ``gateway stop --yes`` must reach it, so the two invocations share a root."""

    SEED = Path(__file__).parent / "container" / "home_seed" / "hermes"

    def _row(self, monkeypatch):
        monkeypatch.setattr(wrapper_module, "REDIRECT_YAML", REDIRECT_YAML)
        return wrapper_module.load_row("hermes")

    def test_the_root_is_keyed_on_the_adapter_s_hermes_home(self, monkeypatch, tmp_path):
        row = self._row(monkeypatch)
        monkeypatch.setenv("MLLM_INVOCATION_ROOT", str(tmp_path))
        monkeypatch.setenv("HERMES_HOME", "/tmp/multi-llm-hermes-aaa")
        chat = wrapper_module.invocation_root_for("hermes", row, "exec1")
        stop = wrapper_module.invocation_root_for("hermes", row, "exec2")
        assert chat == stop and chat.parent == tmp_path
        assert "multi-llm-hermes" not in chat.name
        monkeypatch.setenv("HERMES_HOME", "/tmp/multi-llm-hermes-bbb")
        assert wrapper_module.invocation_root_for("hermes", row, "exec1") != chat
        monkeypatch.delenv("HERMES_HOME")
        assert wrapper_module.invocation_root_for("hermes", row, "exec3") == tmp_path / "hermes-exec3"

    def test_a_row_without_the_key_keeps_a_root_per_exec(self, monkeypatch, tmp_path):
        monkeypatch.setattr(wrapper_module, "REDIRECT_YAML", REDIRECT_YAML)
        monkeypatch.setenv("MLLM_INVOCATION_ROOT", str(tmp_path))
        monkeypatch.setenv("HERMES_HOME", "/tmp/whatever")
        row = wrapper_module.load_row("fx")
        assert wrapper_module.invocation_root_for("fx", row, "e1") == tmp_path / "fx-e1"

    def test_the_layout_and_seed_match_the_adapter(self, monkeypatch, tmp_path):
        from utils.providers.hermes import HERMES_CONFIG, HermesProvider, _home_env

        row = self._row(monkeypatch)
        homes = tmp_path / "homes"
        (homes / "hermes").mkdir(parents=True)
        for path in self.SEED.iterdir():
            (homes / "hermes" / path.name).write_bytes(path.read_bytes())
        monkeypatch.setattr(wrapper_module, "HOMES_ROOT", homes)
        url = "http://127.0.0.1:18881/s/abc123/v1"
        monkeypatch.setenv("MLLM_STUB_BASE_URL", url)
        # What the adapter's own env hands the wrapper; carried by allowlist.
        monkeypatch.setenv("NO_COLOR", "1")
        root = tmp_path / "hermes-0123456789ab"
        wrapper_module.seed_invocation_root("hermes", root, row)
        env = wrapper_module.build_child_env("hermes", "abc123", row, root)
        expected = _home_env(str(root))
        # Every variable the adapter sets: the same path, or carried (NO_COLOR).
        assert set(expected) == set(HermesProvider().get_env("stub-model"))
        for key, value in expected.items():
            assert env[key] == value, key
        # The daemon scrubs its env, so the redirect and the key are on disk.
        assert "OPENROUTER_API_KEY" not in env
        dotenv = dict(line.split("=", 1) for line in
                      (root / ".env").read_text().splitlines() if line)
        # The fake key is the wrapper's per-root session key, named by the root.
        session_key = "mllm-stub-" + root.name.rsplit("-", 1)[-1]
        assert dotenv == {"OPENROUTER_BASE_URL": url, "OPENROUTER_API_KEY": session_key}
        # The retry pins are the product's, not a copy that can drift.
        assert json.loads((root / "config.yaml").read_text()) == HERMES_CONFIG

    @pytest.mark.skipif(os.name == "nt", reason="the wrapper forks; POSIX only")
    @pytest.mark.parametrize("leaves_pid", [True, False])
    def test_the_root_is_held_while_the_daemon_s_pid_file_exists(self, tmp_path, leaves_pid):
        root = tmp_path / "hermes-0123456789ab"
        root.mkdir()
        child = tmp_path / "child.sh"
        action = "touch gateway.pid" if leaves_pid else "rm -f gateway.pid"
        child.write_text(f"#!/bin/sh\ncd '{root}' && {action}\n")
        child.chmod(0o755)
        (root / "gateway.pid").write_text("1\n")
        code = wrapper_module.run_child(child, "hermes", [], dict(os.environ), root,
                                        hold_while="gateway.pid")
        assert code == 0
        assert root.exists() is leaves_pid


class TestDshRowRendersTheAdapterPatch:
    """dsh has no model flag: the profile patch is the whole redirect, so the
    row's copy must be the adapter's own with only the endpoint moved."""

    def test_patch_is_the_adapters_with_only_the_base_url_moved(
            self, monkeypatch, tmp_path):
        from utils.providers.dsh import (
            DSH_CREDENTIAL_ENV, DSH_PROFILE_PATCH, HOME_ENV, MODEL_ENV,
            REASONING_ENV, DshProvider, cleanup_home_dirs)

        monkeypatch.setattr(wrapper_module, "REDIRECT_YAML", REDIRECT_YAML)
        homes = tmp_path / "homes"
        homes.mkdir()
        monkeypatch.setattr(wrapper_module, "HOMES_ROOT", homes)
        url = "http://127.0.0.1:18881/s/abc123/v1"
        monkeypatch.setenv("MLLM_STUB_BASE_URL", url)
        # What the product's own dispatch hands the wrapper: its private home
        # (with the production patch) and the model variables.
        monkeypatch.setenv(HOME_ENV, "/product/private/dsh-home")
        monkeypatch.setenv(MODEL_ENV, "stub-model")
        monkeypatch.setenv(REASONING_ENV, "high")
        row = wrapper_module.load_row("dsh")
        root = tmp_path / "invocation"
        env = wrapper_module.build_child_env("dsh", "abc123", row, root)
        assert env[HOME_ENV] == str(root / ".dsh")
        assert env[MODEL_ENV] == "stub-model"
        assert env[REASONING_ENV] == "high"
        assert env[DSH_CREDENTIAL_ENV] == "mllm-stub-abc123"
        wrapper_module.seed_invocation_root("dsh", root, row)
        patch = (root / ".dsh" / "profiles" / "headless" / "cordis.patch.yml").read_text()
        production = "https://openrouter.ai/api/v1"
        assert DSH_PROFILE_PATCH.count(production) == 1
        assert patch == DSH_PROFILE_PATCH.replace(production, url)
        provider_env = DshProvider().get_env("stub-model")
        try:
            # Every variable the adapter sets reaches the child by name or is
            # replaced by the row.
            assert set(provider_env) <= set(ENV_CARRY_EXACT) | {DSH_CREDENTIAL_ENV}
        finally:
            cleanup_home_dirs()

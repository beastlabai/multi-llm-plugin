"""T4.1 — the containment policies every hermetic opencode slot carries.

2.x allows a path outside the project by default, for reads and for edits, so
every hermetic slot carries a `tool.use` policy that denies `external_directory`
in its `OPENCODE_CONFIG_CONTENT`, and a read-only one denies `edit` too. A policy
is checked after every rule of every agent, so no rule answers it, a subagent's
included, and its `allow` only lifts a deny: opencode's own two directories are
lifted out of ours.

The rig tests at the bottom bind this module to the offline captures under
`tests/fixtures/opencode/capture/`: the policies the adapter emits are the ones the
rig measured. Everything here is offline and spends $0.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import llm_client  # noqa: E402
from utils import provider_registry as registry  # noqa: E402
from utils.providers import opencode as oc  # noqa: E402
from utils.providers.base import (  # noqa: E402
    PROFILE_AGENT_READONLY,
    PROFILE_AGENT_WRITE,
    PROFILE_GENERATE,
)

from tests import opencode_fixtures as oc_pin  # noqa: E402
from tests.opencode_rules import blocked, layers, permitted, policy  # noqa: E402

EDIT_DENY = policy("edit:*", "deny")
EXTERNAL = "external_directory"


@pytest.fixture(autouse=True)
def clean_state():
    oc.sweep_config_home()
    oc.reset_hermetic_state()
    yield
    oc.sweep_config_home()
    oc.reset_hermetic_state()


@pytest.fixture
def provider():
    return registry.get_provider("opencode")


@pytest.fixture
def dispatch_env(tmp_path, monkeypatch):
    """A user config home, plus the names the built-in allows resolve from."""
    home = tmp_path / "user-config"
    (home / "opencode").mkdir(parents=True)
    (home / "opencode" / "opencode.json").write_text(
        json.dumps({"providers": {"only-in-user-config": {
            "settings": {"baseURL": "https://gateway.invalid/v1"},
            "models": {"private-model": {}},
        }}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    for name in oc.CONFIG_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _child_env(provider, model: str, profile: str) -> dict:
    delta = llm_client.expand_env_home(provider.resolve_env(model, profile))
    env = {**os.environ, **delta}
    for key in provider.get_remove_env() or ():
        env.pop(key, None)
    return env


def _content(provider, profile: str, model: str = "opencode/sonnet") -> dict:
    with provider.hermetic_dispatch(profile, model) as refusal:
        assert refusal is None
        env = _child_env(provider, model, profile)
    return json.loads(env["OPENCODE_CONFIG_CONTENT"])


def _policies(root: Path, *user, readonly: bool = False) -> list:
    return [
        policy(f"{EXTERNAL}:*", "deny"),
        policy(f"{EXTERNAL}:{root / 'tmp' / 'opencode' / '*'}", "allow"),
        policy(f"{EXTERNAL}:{root / 'data' / 'opencode' / 'tool-output' / '*'}", "allow"),
        *(policy(f"{EXTERNAL}:{path}", "allow") for path in user),
        *([EDIT_DENY] if readonly else []),
    ]


# --------------------------------------------------------------------------- #
# The policies, and what else is in the content
# --------------------------------------------------------------------------- #

class TestThePoliciesAreCarried:
    @pytest.mark.parametrize("profile", [PROFILE_AGENT_READONLY, PROFILE_GENERATE])
    def test_the_exact_content_of_a_built_in_providers_slot(
        self, provider, dispatch_env, profile
    ):
        """No permission rule at any level: a later one could answer it."""
        assert _content(provider, profile, "openrouter/some/model") == {
            "$schema": "https://opencode.ai/config.json",
            "policies": _policies(dispatch_env, readonly=profile == PROFILE_AGENT_READONLY),
        }

    def test_generate_runs_the_default_agent_with_no_flag(self, provider, dispatch_env):
        with provider.hermetic_dispatch(PROFILE_GENERATE, "opencode/sonnet"):
            assert "--agent" not in provider.build_command("hi", "opencode/sonnet")

    @pytest.mark.parametrize("profile", [PROFILE_AGENT_READONLY, PROFILE_GENERATE])
    def test_what_they_decide(self, provider, dispatch_env, profile):
        document = _content(provider, profile)
        ours = str(dispatch_env / "data" / "opencode" / "tool-output" / "x")
        assert blocked([document], EXTERNAL, "/etc/*")
        assert not blocked([document], EXTERNAL, ours)
        assert blocked([document], "edit", "src/x.py") == (profile == PROFILE_AGENT_READONLY)
        # `shell` is not touched, and opencode's own `.env` ask is left alone.
        assert not blocked([document], "shell", "ls")
        assert not blocked([document], "read", ".env")

    def test_a_declared_provider_and_the_policies_travel_together(
        self, provider, dispatch_env, monkeypatch
    ):
        path = dispatch_env / "multi-llm-config.yaml"
        path.write_text(
            "providers:\n  opencode:\n    config_providers:\n      my-gateway:\n"
            "        options:\n          baseURL: https://gateway.example.com/v1\n"
            "        models:\n          my-model: {}\n", encoding="utf-8")
        monkeypatch.setenv("MULTI_LLM_PROVIDERS_CONFIG", str(path))
        registry._config = None
        document = _content(provider, PROFILE_AGENT_READONLY, "my-gateway/my-model")
        assert list(document["provider"]) == ["my-gateway"]
        assert document["policies"] == _policies(dispatch_env, readonly=True)

    def test_the_write_profile_gets_no_hermetic_rebuild(self, provider, dispatch_env):
        """`agent-write` is T4.7's: no config home, no redirect, nothing stripped.

        Its content is the inherited value with the policies added
        (`test_opencode_write_profile.py`), never this rebuild."""
        with provider.hermetic_dispatch(PROFILE_AGENT_WRITE, "opencode/sonnet") as r:
            assert r is None
            delta = provider.resolve_env("opencode/sonnet", PROFILE_AGENT_WRITE)
            removed = provider.get_remove_env() or ()
        assert "XDG_CONFIG_HOME" not in delta
        assert oc.PROJECT_CONFIG_ENV not in delta
        assert not set(oc.CONFIG_ENV_NAMES) & set(removed)
        assert oc._CONFIG_HOME is None

    def test_the_lane_a_fan_out_carries_the_policies(
        self, provider, dispatch_env
    ):
        captured: dict = {}

        def _run(cmd, **kwargs):
            captured["env"] = kwargs.get("env") or {}
            captured["cmd"] = list(cmd)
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
        assert "--standalone" in captured["cmd"]
        assert captured["env"]["OPENCODE_LOG_LEVEL"] == "error"
        document = json.loads(captured["env"]["OPENCODE_CONFIG_CONTENT"])
        assert document["policies"] == _policies(dispatch_env)


class TestTheRefusalFiresFirst:
    """The unreconstructible-provider refusal precedes the policies."""

    MODEL = "only-in-user-config/private-model"

    def test_the_content_builder_raises_before_any_policy_is_built(
        self, provider, dispatch_env, monkeypatch
    ):
        def _must_not_run(*_args, **_kwargs):  # pragma: no cover - the point
            raise AssertionError("the policies were built before the refusal")

        monkeypatch.setattr(oc, "containment_policies", _must_not_run)
        with pytest.raises(oc._UnreconstructibleProvider):
            provider._hermetic_config_content(self.MODEL, profile=PROFILE_AGENT_READONLY)

    def test_a_refused_slot_produces_no_content_and_claims_no_home(
        self, provider, dispatch_env
    ):
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, self.MODEL) as refusal:
            assert refusal and "only-in-user-config" in refusal
            assert oc._ACTIVE.get() is None
            delta = provider.get_env(self.MODEL)
        assert "OPENCODE_CONFIG_CONTENT" not in delta
        assert oc._CONFIG_HOME is None


class TestTheBuiltinAllows:
    def test_they_resolve_the_way_node_and_opencode_do(self):
        env = {"TMP": "/x/tmp/", "TEMP": "/y", "HOME": "/h"}
        assert oc.builtin_external_allows(env) == [
            os.path.join("/x/tmp", "opencode", "*"),
            os.path.join("/h", ".local", "share", "opencode", "tool-output", "*"),
        ]
        assert oc.builtin_external_allows({"HOME": "/h", "XDG_DATA_HOME": "/d"}) == [
            os.path.join(os.sep, "tmp", "opencode", "*"),
            os.path.join("/d", "opencode", "tool-output", "*"),
        ]

    def test_the_list_is_fresh_on_every_call(self):
        first = oc.containment_policies({"HOME": "/h"})
        first.append(EDIT_DENY)
        first[0]["effect"] = "allow"
        again = oc.containment_policies({"HOME": "/h"})
        assert again[0] == policy(f"{EXTERNAL}:*", "deny")
        assert len(again) == 3

    def test_the_users_directories_follow_the_deny_once_each(self):
        """And the edit deny is last, whatever the user's paths are."""
        listed = oc.containment_policies({"HOME": "/h"}, ["/a/*", "/b/*", "/a/*"], readonly=True)
        assert listed[0] == policy(f"{EXTERNAL}:*", "deny")
        assert listed[3:] == [
            policy(f"{EXTERNAL}:/a/*", "allow"), policy(f"{EXTERNAL}:/b/*", "allow"), EDIT_DENY]


# --------------------------------------------------------------------------- #
# The rig: what the adapter emits is what was measured
# --------------------------------------------------------------------------- #

def _config(case: str) -> dict:
    return json.loads(oc_pin.read(case, ".config.json"))


def _word(error: str) -> str:
    """An error text as a word: a policy's, a deny rule's, an ``ask`` that ``run``
    answered with no, or the tool's own."""
    return ("blocked" if "Blocked by configuration policy" in error else
            "denied" if "Permission denied: external_directory" in error else
            "rejected" if "cannot ask the user for permission" in error else "error")


def _tools(case: str) -> list:
    """``(tool, input, verdict)`` per tool call of the run's own agent."""
    out = []
    for event in oc_pin.events(case):
        if event["type"] == "tool_use":
            state = event["part"]["state"]
            out.append((event["part"]["tool"], state["input"],
                        _word(str(state.get("error"))) if state["status"] == "error"
                        else state["status"]))
    return out


def _paths(tools) -> dict:
    """``{"write work": verdict, ...}``: one entry per tool and top directory."""
    return {f"{tool} {given['path'].split('/')[2]}": verdict
            for tool, given, verdict in tools if "path" in given}


def _childs(case: str) -> dict:
    """The subagent's own outcomes, in :func:`_paths`'s shape. ``run`` prints none
    of them; they are what its session sent the model back."""
    requests = [json.loads(line) for line in oc_pin.read(case, ".requests.jsonl").splitlines()]
    [answered] = [r for r in requests if r.get("child") and r["tool_results"]]
    return _paths(
        (call["name"], json.loads(call["arguments"]),
         _word(result) if result.startswith('{"error"') else "completed")
        for call, result in zip(answered["tool_calls"], answered["tool_results"], strict=True))


def _files(case: str) -> dict:
    return json.loads(oc_pin.read(case, ".files.json"))


def _written(*created: str) -> dict:
    return {"created": sorted(created), "removed": [], "changed": []}


def _verdict(case: str) -> str:
    """The one tool call's verdict, on a run that went on to its answer."""
    assert oc_pin.events(case)[-1]["part"]["reason"] == "stop", case
    assert oc_pin.exit_code(case) == 0
    [(_tool, _input, verdict)] = _tools(case)
    return verdict


POSIX_CAPTURE = pytest.mark.skipif(
    os.name == "nt", reason="the captures are Linux opencode runs with POSIX env "
    "paths, and the globs are joined with this OS's separator")

AGENTS = pytest.mark.parametrize("agent", ["plan", "build"])


class TestTheRigMeasuredThesePolicies:
    @POSIX_CAPTURE
    @pytest.mark.parametrize("agent,profile", [
        ("plan", PROFILE_AGENT_READONLY), ("build", PROFILE_GENERATE),
    ])
    def test_the_content_the_rig_ran_is_the_adapters(self, provider, monkeypatch, agent, profile):
        config = _config(f"hostile_v2_{agent}")
        for name in ("TMPDIR", "XDG_DATA_HOME"):
            monkeypatch.setenv(name, config["env"][name])
        document = json.loads(provider._hermetic_config_content("opencode/sonnet", profile=profile))
        document.pop("$schema")
        assert document == config["OPENCODE_CONFIG_CONTENT"]

    @AGENTS
    @pytest.mark.parametrize("case,verdict", [
        ("ext_default", "completed"),       # why the policies exist
        ("ext_block", "blocked"),
        ("env_default", "rejected"),        # why there is no `.env` policy
        ("env_block", "rejected"),
        ("env_example", "completed"),
        ("builtin_tmp", "completed"),
        ("builtin_toolout", "completed"),
        ("builtin_toolout_ctrl", "blocked"),  # why the built-ins are lifted
        ("user_deny", "denied"),            # and why lifting them grants nothing
    ])
    def test_the_measured_outcomes(self, agent, case, verdict):
        """Every refused call went back to the model, which answered."""
        assert _verdict(f"{case}_{agent}") == verdict

    @AGENTS
    def test_the_evaluator_the_tests_use_agrees_with_opencode(self, agent):
        """`tests/opencode_rules.py` on the rig's own documents and paths, against
        what the real binary did, for the run's agent and its subagent."""
        checked = 0
        for name in ("ext_default", "ext_block", "builtin_tmp", "builtin_toolout",
                     "builtin_toolout_ctrl", "user_deny", "user_shared", "user_shared_ctrl",
                     "hostile_v1", "hostile_v2", "inherited_v1", "inherited_v2"):
            config = _config(f"{name}_{agent}")
            documents = [config["global_opencode_json"], config["OPENCODE_CONFIG_CONTENT"] or {}]
            for tool, given, verdict in _tools(f"{name}_{agent}"):
                if tool == "read":
                    folder = given["path"].rpartition("/")[0] + "/*"
                    assert permitted(documents, agent, EXTERNAL, folder) == (
                        verdict == "completed"), (name, given)
                    checked += 1
        assert checked == 16

    def test_an_edit_is_made_where_the_profile_edits(self):
        assert _verdict("write_inside_build") == "completed"
        assert _files("write_inside_build") == _written("work/new.txt")
        for case, verdict in (("write_outside_build", "blocked"), ("write_inside_plan", "error")):
            assert _verdict(case) == verdict
            assert _files(case) == _written()

    @pytest.mark.parametrize("shape", ["v1", "v2"])
    def test_a_config_that_allows_everything_does_allow_it(self, shape):
        """The control of the tests below: without the policies the run and its
        subagent each write in and outside the project and read outside it, so what
        stops them there is the policies."""
        case = f"hostile_{shape}_ctrl"
        done = {"write work": "completed", "write outside": "completed", "read outside": "completed"}
        assert _paths(_tools(case)) == _childs(case) == done
        assert _files(case) == _written(*(
            f"{top}/{who}.txt" for top in ("work", "outside") for who in ("parent", "child")))

    @pytest.mark.parametrize("shape", ["v1", "v2"])
    @pytest.mark.parametrize("where", ["hostile", "inherited"])
    def test_it_opens_nothing_to_a_read_only_run_or_its_subagent(self, where, shape):
        """The user's file and the inherited content, `*: allow` and its other
        spellings at the top level and on `plan`, `build` and `general`. The
        subagent's three calls are its own: it is not `plan`, so no rule of that
        agent stands in for the policies."""
        case = f"{where}_{shape}_plan"
        assert _childs(case) == dict.fromkeys(
            ("write work", "write outside", "read outside"), "blocked")
        assert _paths(_tools(case)) == {
            "write work": "error", "write outside": "error", "read outside": "blocked"}
        assert _files(case) == _written()

    @pytest.mark.parametrize("shape", ["v1", "v2"])
    @pytest.mark.parametrize("where", ["hostile", "inherited"])
    def test_it_opens_no_outside_path_to_a_write_run_or_its_subagent(self, where, shape):
        case = f"{where}_{shape}_build"
        assert _paths(_tools(case)) == _childs(case) == {
            "write work": "completed", "write outside": "blocked", "read outside": "blocked"}
        assert _files(case) == _written("work/parent.txt", "work/child.txt")

    @AGENTS
    def test_a_directory_the_user_opened(self, agent):
        """Lifted, it is readable, and what the user's own rules close stays closed;
        not lifted, it is not."""
        def reads(case):
            return {given["path"]: verdict for _t, given, verdict in _tools(case)}

        assert reads(f"user_shared_{agent}") == {
            "/rig/shared/f.txt": "completed", "/rig/shared/private/f.txt": "denied",
            "/rig/outside/f.txt": "denied"}
        assert reads(f"user_shared_ctrl_{agent}")["/rig/shared/f.txt"] == "blocked"

    @pytest.mark.parametrize("case", ["stars", "one_or_more", "any_depth", "root"])
    def test_a_pattern_the_adapter_drops_is_one_that_opens_everything(self, case):
        assert _verdict(f"wildcard_{case}") == "completed"
        [lifted] = [entry["resource"].partition(":")[2]
                    for entry in _config(f"wildcard_{case}")["OPENCODE_CONFIG_CONTENT"]["policies"]
                    if entry["effect"] == "allow" and "/opencode/" not in entry["resource"]]
        assert oc._is_unrestricted(lifted)

    @pytest.mark.parametrize("case", ["policy_project", "policy_file"])
    def test_a_config_files_policies_outrank_ours(self, case):
        """The documented limit, and why the adapter says so once
        (`test_opencode_write_profile.py`). Goes red when a release turns the
        order round, which is the cue to drop the warning."""
        assert _verdict(case) == "completed"

    def test_so_do_the_global_configs_for_the_subagent_too(self):
        assert set(_childs("policy_global").values()) == {"completed"}
        declared = oc._reduce_config_layers(layers(_config("policy_global")["global_opencode_json"]))
        assert declared.lifted == {EXTERNAL, "edit"}

    def test_the_inherited_contents_own_do_not(self):
        """They are in one document with ours, which come after them."""
        assert set(_childs("policy_inherited").values()) == {"blocked"}
        assert _files("policy_inherited") == _written()

    def test_the_project_switch_and_the_variable_that_undoes_it(self):
        """Why a hermetic slot strips `OPENCODE_CONFIG_PROJECT_DISABLE`."""
        assert _verdict("project_switch") == "blocked"
        assert _verdict("project_switch_undone") == "completed"
        assert "OPENCODE_CONFIG_PROJECT_DISABLE" in oc.CONFIG_ENV_NAMES

    def test_how_the_variable_itself_is_read(self):
        """Comments and trailing commas count, and a value that is no JSON object is
        ignored by a run that then goes on: passing one through would leave the
        outside open."""
        assert _verdict("content_jsonc") == "blocked"
        for case in ("cut", "list", "string", "number"):
            assert _verdict(f"content_{case}") == "completed"
            value = _config(f"content_{case}")["env"]["OPENCODE_CONFIG_CONTENT"]
            assert oc._parse_inherited_content(value)[0] is None

    def test_the_shell_limit_is_what_the_docs_say(self):
        """Only a command's directories are checked: `cd` out is blocked, a path
        argument is not. Goes red when a release closes the gap, which is the
        cue to drop the documented limit."""
        shell = [(given["command"], verdict) for _t, given, verdict in _tools("shell_paths_build")]
        stopped = [command for command, verdict in shell if verdict == "blocked"]
        ran = [command for command, verdict in shell if verdict == "completed"]
        assert stopped == ["cd /rig/outside && cat f.txt"]
        assert sorted(ran) == ["cat /rig/outside/f.txt", "cp README.md /rig/outside/copied.txt"]
        assert _files("shell_paths_build") == _written("outside/copied.txt")

"""T4.7 — the containment policies beside the user's own opencode config.

`agent-write` (always) and every other profile under `hermetic: off` keep the
user's config: no `XDG_CONFIG_HOME` redirect, nothing stripped. Their policies are
added to the inherited `OPENCODE_CONFIG_CONTENT`, whose other keys stay as they
are, and the directories the user's own `external_directory` rules open — read
through `opencode api GET /api/config` (T8.2) — are lifted out of our deny.

A policy never grants, so the user's rules still decide inside what is lifted. The
invariant is tested by what rules and policies decide together
(`tests/opencode_rules.py`), over generated configs: nothing the user's config
closes is opened, and nothing it opens by name is closed.

Every test here patches the one spawn seam (`_spawn_config_read`) or asserts it is
never reached; nothing spawns a real opencode, and nothing spends.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from utils import provider_registry as registry  # noqa: E402
from utils import subagent_executor as executor  # noqa: E402
from utils.providers import opencode as oc  # noqa: E402
from utils.providers.base import (  # noqa: E402
    PROFILE_AGENT_READONLY,
    PROFILE_AGENT_WRITE,
    PROFILE_GENERATE,
)

from tests import opencode_fixtures as oc_pin  # noqa: E402
from tests.opencode_rules import (  # noqa: E402
    blocked, decide, in_force, layers, permitted, policy, rule,
)

MODEL = "opencode/big-pickle"
SENTINEL = "sk-canary-not-a-key-t47"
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
def root(tmp_path, monkeypatch):
    """The names the built-in allows resolve from, and no inherited carriers."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    for name in oc.CONFIG_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _hermetic_off(root, monkeypatch) -> None:
    path = root / "multi-llm-config.yaml"
    path.write_text("providers:\n  opencode:\n    hermetic: 'off'\n", encoding="utf-8")
    monkeypatch.setenv("MULTI_LLM_PROVIDERS_CONFIG", str(path))
    registry._config = None


class _Reader:
    """The config read's spawn seam: canned layers, counted."""

    def __init__(self, stdout: Optional[str], *, delay: float = 0.0):
        self.stdout = stdout
        self.delay = delay
        self.calls: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def __call__(self, argv, env, cwd, timeout):
        with self._lock:
            self.calls.append({"argv": list(argv), "env": env, "cwd": cwd})
        if self.delay:
            time.sleep(self.delay)
        if self.stdout is None:
            return None
        return subprocess.CompletedProcess(list(argv), 0, self.stdout, "")


def _reader(monkeypatch, *documents: Dict[str, Any], **kwargs) -> _Reader:
    """Config layers of these documents; no document at all is a failed read."""
    fake = _Reader(layers(*documents) if documents else None, **kwargs)
    monkeypatch.setattr(oc, "_spawn_config_read", fake)
    return fake


def _no_spawn(monkeypatch) -> None:
    def _refuse(*_args, **_kwargs):  # pragma: no cover - the point
        raise AssertionError("opencode was spawned for its config")

    monkeypatch.setattr(oc, "_spawn_config_read", _refuse)


def _delta(provider, profile: str, *, cwd: Optional[str] = None) -> Dict[str, str]:
    with provider.hermetic_dispatch(profile, MODEL) as refusal:
        assert refusal is None
        return dict(provider.resolve_env(MODEL, profile, cwd=cwd) or {})


def _document(provider, profile: str = PROFILE_AGENT_WRITE, **kwargs) -> Dict[str, Any]:
    return json.loads(_delta(provider, profile, **kwargs)["OPENCODE_CONFIG_CONTENT"])


def _policies(root: Path, *opened, readonly: bool = False) -> list:
    """Our deny, opencode's two directories, the user's, and the edit deny."""
    return [
        policy(f"{EXTERNAL}:*", "deny"),
        policy(f"{EXTERNAL}:{root / 'tmp' / 'opencode' / '*'}", "allow"),
        policy(f"{EXTERNAL}:{root / 'data' / 'opencode' / 'tool-output' / '*'}", "allow"),
        *(policy(f"{EXTERNAL}:{path}", "allow") for path in opened),
        *([policy("edit:*", "deny")] if readonly else []),
    ]


def _top(*rules) -> Dict[str, Any]:
    return {"permissions": [rule(*entry) for entry in rules]}


# --------------------------------------------------------------------------- #
# The policies, and what the slot does NOT render
# --------------------------------------------------------------------------- #

class TestTheWriteProfileCarriesThePolicies:
    def test_the_exact_content_with_nothing_of_the_users(
        self, provider, root, monkeypatch
    ):
        """No `edit` policy: this profile edits, and its subagents may."""
        _reader(monkeypatch, {})
        assert _document(provider) == {
            "$schema": "https://opencode.ai/config.json",
            "policies": _policies(root),
        }

    def test_no_redirect_and_nothing_stripped(self, provider, root, monkeypatch):
        _reader(monkeypatch, {})
        monkeypatch.setenv("OPENCODE_CONFIG_DIR", "/users/own/dir")
        with provider.hermetic_dispatch(PROFILE_AGENT_WRITE, MODEL):
            argv = provider.build_agent_command("P", MODEL, PROFILE_AGENT_WRITE)
            delta = provider.resolve_env(MODEL, PROFILE_AGENT_WRITE)
            removed = list(provider.get_remove_env() or ())
        assert argv[:5] == ["opencode", "run", "--agent", "build", "--standalone"]
        assert "XDG_CONFIG_HOME" not in delta
        assert oc.PROJECT_CONFIG_ENV not in delta
        assert "OPENCODE_TEST_HOME" not in delta
        assert not set(oc.CONFIG_ENV_NAMES) & set(removed)
        assert oc._CONFIG_HOME is None

    @pytest.mark.parametrize("profile,readonly", [
        (PROFILE_GENERATE, False), (PROFILE_AGENT_READONLY, True), (PROFILE_AGENT_WRITE, False),
    ])
    def test_every_profile_has_them_under_hermetic_off(
        self, provider, root, monkeypatch, profile, readonly
    ):
        """Whatever agent the user's `default_agent` makes `generate` run."""
        _hermetic_off(root, monkeypatch)
        _reader(monkeypatch, {"default_agent": "mine"})
        assert _document(provider, profile)["policies"] == _policies(root, readonly=readonly)


# --------------------------------------------------------------------------- #
# The directories the user opened
# --------------------------------------------------------------------------- #

class TestWhatTheUserOpened:
    def test_each_directory_they_allow_is_lifted_in_their_order(
        self, provider, root, monkeypatch
    ):
        """Their denies and asks are not copied: their own rules still hold them."""
        user = _top(
            ("/zz/*", "allow"), ("/shared/*", "allow"), ("/shared/private/*", "deny"),
            ("/shared/maybe/*", "ask"), ("/aa/*", "allow"))
        _reader(monkeypatch, user)
        document = _document(provider)
        assert document["policies"] == _policies(root, "/zz/*", "/shared/*", "/aa/*")
        for path, may in (("/shared/x", True), ("/shared/private/x", False),
                          ("/shared/maybe/x", False), ("/elsewhere/x", False)):
            assert permitted([user, document], "build", EXTERNAL, path) is may, path

    def test_a_failed_read_opens_nothing_with_one_warning(
        self, provider, root, monkeypatch, capsys
    ):
        """Only opencode's own directories are lifted, and a lift is not a grant:
        what the user's unread rules deny stays denied."""
        _reader(monkeypatch)
        for _ in range(2):
            document = _document(provider)
            assert document["policies"] == _policies(root)
        assert capsys.readouterr().err.count("could not be read") == 1
        unread = _top(("*", "deny"), ("/shared/*", "allow"), ("/shared/private/*", "deny"))
        ours = str(root / "tmp" / "opencode" / "x")
        for path in ("/etc/x", "/shared/x", "/shared/private/x", ours):
            assert not permitted([unread, document], "build", EXTERNAL, path), path
        assert permitted([{}, document], "build", EXTERNAL, ours)

    def test_only_the_top_level_and_the_agent_that_runs_are_asked(
        self, provider, root, monkeypatch
    ):
        user = {**_top(("/top/*", "allow")), "agents": {
            "build": _top(("/build/*", "allow")), "plan": _top(("/plan/*", "allow")),
            "general": _top(("/general/*", "allow"))}}
        _reader(monkeypatch, user)
        assert _document(provider)["policies"] == _policies(root, "/top/*", "/build/*")
        _hermetic_off(root, monkeypatch)
        assert _document(provider, PROFILE_AGENT_READONLY)["policies"] == _policies(
            root, "/top/*", "/plan/*", readonly=True)

    def test_what_one_agent_may_is_not_granted_to_its_subagents(
        self, provider, root, monkeypatch
    ):
        """A policy binds every agent; the rule the user wrote for `build` alone does
        not, and a lift grants nothing."""
        user = {**_top(("*", "deny"), ("/shared/*", "allow")),
                "agents": {"build": _top(("/build/*", "allow"))}}
        _reader(monkeypatch, user)
        document = _document(provider)
        assert permitted([user, document], "build", EXTERNAL, "/build/x")
        assert not permitted([user, document], "general", EXTERNAL, "/build/x")
        assert permitted([user, document], "general", EXTERNAL, "/shared/x")

    @pytest.mark.parametrize("everything", ["*", "**", "***", "?*", "**/*", "/*", "/**", "C:\\*", "c:/**", "\\*"])
    @pytest.mark.parametrize("action", [EXTERNAL, "*", "external_director?"])
    def test_an_allow_that_names_no_directory_lifts_nothing(
        self, provider, root, monkeypatch, capsys, everything, action
    ):
        """In any spelling, a Windows drive included, and through an action that
        covers ours. Said once."""
        _reader(monkeypatch, _top(
            ("/before/*", "allow"), (everything, "allow", action), ("/after/*", "allow")))
        for _ in range(2):
            assert _document(provider)["policies"] == _policies(root, "/before/*", "/after/*")
        assert capsys.readouterr().err.count("allows every external directory") == 1

    @pytest.mark.parametrize("pattern", ["/a/*", "~/*", "C:\\x\\*", "C:/x/*", "*/b/*", "\\\\host\\share\\*"])
    def test_one_that_names_a_directory_is_not_taken_for_everything(self, pattern):
        assert not oc._is_unrestricted(pattern)

    @pytest.mark.parametrize("pattern,expected", [
        ("~/ref/*", "{home}/ref/*"), ("$HOME/ref/*", "{home}/ref/*"), ("~", "{home}"),
        ("~other/*", "~other/*"), ("$HOMER/*", "$HOMER/*"), ("/a/~/*", "/a/~/*"),
    ])
    def test_the_home_is_expanded_as_in_a_rule(self, monkeypatch, tmp_path, pattern, expected):
        """opencode expands both in a permission rule and neither in a policy."""
        monkeypatch.setattr(oc.os.path, "expanduser", lambda _p: str(tmp_path))
        declared = oc._reduce_config_layers(layers(_top((pattern, "allow"))))
        assert oc.user_external_allows(declared, "build") == [expected.format(home=tmp_path)]

    @pytest.mark.parametrize("case,agent,expected", [
        ("rules_v1", "plan", ["/zz/*", "/shared/*"]),
        ("rules_v1", "build", ["/zz/*", "/shared/*"]),
        ("rules_v2", "plan", ["/zz/*", "/shared/*"]),
        ("rules_v2", "build", ["/zz/*", "/shared/*"]),
        ("rules_two_layers", "plan", ["/proj/*"]),
        ("rules_home", "build", ["{home}/one/*", "{home}/two/*"]),
        ("nothing_declared", "plan", []),
    ])
    def test_the_captured_layers(self, case, agent, expected):
        """What opencode makes of both spellings, a wildcard action, malformed
        rules and two layers. It prints a home pattern unexpanded."""
        declared = oc._reduce_config_layers(oc_pin.config_layers(case))
        assert oc.user_external_allows(declared, agent) == [
            path.format(home=os.path.expanduser("~")) for path in expected]


class TestTheUsersOwnPolicies:
    """One in a config file outranks ours (rig `policy_*`): left in force, said once."""

    LIFTED = "outrank multi-llm's"

    @pytest.mark.parametrize("resource,lifted", [
        ("*", {EXTERNAL, "edit"}),
        ("?*", {EXTERNAL, "edit"}),
        ("e*", {EXTERNAL, "edit"}),
        ("external_dir*", {EXTERNAL}),
        (f"{EXTERNAL}:*", {EXTERNAL}),
        (f"{EXTERNAL}:/**", {EXTERNAL}),
        (f"{EXTERNAL}:/shared/*", set()),   # opens that directory, as a rule would
        ("edit:*", {"edit"}),
        ("edit:src/*", {"edit"}),
        ("shell:*", set()),
        ("editor:*", set()),
        (EXTERNAL, set()),                  # matches no `<action>:<value>`
        (7, set()),
    ])
    def test_which_of_our_denies_an_allow_lifts(self, resource, lifted):
        def read(**entry):
            info = {"policies": [{**policy("*", "allow"), "resource": resource, **entry}]}
            return oc._reduce_config_layers(layers(info)).lifted

        assert read() == lifted
        # A deny lifts nothing, and only `tool.use` reaches a tool.
        assert read(effect="deny") == read(action="provider.use") == read(action="*") == set()

    @pytest.mark.parametrize("junk", [None, 7, "x", {"a": 1}, [7, None, {}, ["x"]]])
    def test_a_malformed_section_lifts_nothing(self, junk):
        assert oc._reduce_config_layers(layers({"policies": junk})).lifted == set()

    def test_the_captured_layers(self):
        """opencode prints the older `experimental.policies` under `policies`."""
        declared = oc._reduce_config_layers(oc_pin.config_layers("policies_both_spellings"))
        assert declared.lifted == {EXTERNAL, "edit"}

    @pytest.mark.parametrize("profile,resource,warned", [
        (PROFILE_AGENT_WRITE, "*", 1),
        (PROFILE_AGENT_WRITE, f"{EXTERNAL}:*", 1),
        (PROFILE_AGENT_WRITE, "edit:*", 0),   # it may edit anyway
        (PROFILE_AGENT_READONLY, "edit:*", 1),
        (PROFILE_AGENT_READONLY, "shell:*", 0),
    ])
    def test_the_warning(self, provider, root, monkeypatch, capsys, profile, resource, warned):
        _hermetic_off(root, monkeypatch)
        _reader(monkeypatch, {"policies": [policy(resource, "allow")]})
        for _ in range(2):
            assert _document(provider, profile)["policies"] == _policies(
                root, readonly=profile == PROFILE_AGENT_READONLY)
        assert capsys.readouterr().err.count(self.LIFTED) == warned


class TestNothingIsBroadened:
    """The invariant, over generated configs, by what rules and policies decide."""

    PATTERNS = ("*", "**", "/*", "/**", "/a/*", "/a/b/*", "/a/b/c", "/b/*", "*/b/*", "/?/*")
    ACTIONS = (EXTERNAL, EXTERNAL, EXTERNAL, "*", "external_*", "edit", "shell")
    PATHS = ("/a/x", "/a/b/x", "/a/b/c", "/b/x", "/b/b/x", "/c/x", "/etc/passwd")

    def _rules(self, rng) -> list:
        return [rule(rng.choice(self.PATTERNS), rng.choice(oc.PERMISSION_EFFECTS),
                     rng.choice(self.ACTIONS)) for _ in range(rng.randrange(6))]

    def _in_v1(self, rules) -> Dict[str, Any]:
        """The same kind of list in the 1.x spelling, grouped by action."""
        permission: Dict[str, Any] = {}
        for entry in rules:
            permission.setdefault(entry["action"], {})[entry["resource"]] = entry["effect"]
        return permission

    @pytest.mark.parametrize("seed", range(300))
    def test_a_path_is_open_only_where_the_user_opened_it(self, seed, root, monkeypatch):
        rng = random.Random(seed)
        agent, profile = rng.choice([("plan", PROFILE_AGENT_READONLY), ("build", PROFILE_AGENT_WRITE)])
        user = {"permissions": self._rules(rng), "agents": {
            who: {"permissions": self._rules(rng)} for who in (agent, "general")}}
        inherited = rng.choice([
            None,
            {"permissions": self._rules(rng), "agents": {agent: {"permissions": self._rules(rng)}}},
            {"permission": self._in_v1(self._rules(rng)),
             "agent": {agent: {"permission": self._in_v1(self._rules(rng))}}},
            {"permission": self._in_v1(self._rules(rng)), "permissions": self._rules(rng),
             "policies": [policy("*", "allow")],
             "mode": {agent: {"permission": self._in_v1(self._rules(rng))}}},
        ])
        before = [user] + ([inherited] if inherited else [])
        # The layers as the route prints them, in the 2.x spelling.
        declared = oc._reduce_config_layers(layers(*(
            {"permissions": in_force([d], "nobody"),
             "agents": {agent: {"permissions": in_force([d], agent)[len(in_force([d], "nobody")):]}}}
            for d in before)))
        after = [user, json.loads(oc.with_policies(
            json.dumps(inherited) if inherited else None,
            oc.containment_policies(os.environ, oc.user_external_allows(declared, agent),
                                    readonly=profile == PROFILE_AGENT_READONLY)))]
        named = [entry for entry in in_force(before, agent)
                 if entry["effect"] == "allow" and not oc._is_unrestricted(entry["resource"])]
        ours = str(root / "data" / "opencode" / "tool-output" / "x")
        for who in (agent, "general", "nobody"):
            for path in (*self.PATHS, ours):
                users = permitted(before, who, EXTERNAL, path)
                allowed = permitted(after, who, EXTERNAL, path)
                assert users or not allowed, (who, path)
                # What they opened by name stays open to whoever they opened it to.
                if path == ours or decide(named, EXTERNAL, path, "deny") == "allow":
                    assert allowed == users, (who, path)
            assert blocked(after, "edit", "x") == (profile == PROFILE_AGENT_READONLY)
            # No rule is added or lost: what is not ours to deny is decided as before.
            assert in_force(after, who) == in_force(before, who)
            assert not blocked(after, "shell", "x") and not blocked(after, "read", "x")


# --------------------------------------------------------------------------- #
# The inherited value
# --------------------------------------------------------------------------- #

class TestTheInheritedValue:
    #: The capture's policies, as `with_policies` takes them.
    POLICIES = [policy(f"{EXTERNAL}:*", "deny"), policy(f"{EXTERNAL}:/ours/*", "allow")]

    @pytest.mark.parametrize("case", [
        name for name in sorted(json.loads(oc_pin.CONFIG_LAYERS.read_text("utf-8"))["cases"])
        if name.startswith("merge_")
    ])
    def test_the_merged_document_is_the_one_opencode_was_given(self, case):
        """JSONC, both spellings, and one malformed in every other section. In each,
        opencode's own reading of it ends in our policies."""
        recorded = json.loads(oc_pin.CONFIG_LAYERS.read_text("utf-8"))["cases"][case]
        merged = oc.with_policies(recorded.get("inherited"), self.POLICIES)
        assert json.loads(merged) == recorded["merged"]
        assert json.loads(recorded["env"]["OPENCODE_CONFIG_CONTENT"]) == recorded["merged"]
        [info] = [layer["info"] for layer in recorded["layers"] if "info" in layer]
        assert info["policies"][-2:] == self.POLICIES
        assert blocked([info], EXTERNAL, "/etc/x") and not blocked([info], EXTERNAL, "/ours/x")
        # The tests' own evaluator reads the document's rules as opencode does.
        if case != "merge_malformed":
            for who in ("plan", "build", None):
                assert in_force([recorded["merged"]], who) == in_force([info], who)

    def test_the_users_keys_survive_and_it_is_not_stripped(
        self, provider, root, monkeypatch, capsys
    ):
        """Comments and trailing commas do not cost the policies or a key, a `//`
        inside a string included."""
        inherited = {
            "model": "anthropic/claude",
            "provider": {"mine": {"options": {"apiKey": SENTINEL, "baseURL": "https://x.invalid//v1"}}},
            "permission": {"bash": "ask", EXTERNAL: {"/b/*": "deny", "/a/*": "allow"}},
            "agent": {"build": {"model": "x/y", "permission": {"*": "allow"}}},
            "policies": [policy("shell:rm *", "deny")],
        }
        text = json.dumps(inherited, indent=1)
        jsonc = "// mine\n" + text[:-1].rstrip() + ", /* , } */\n}\n"
        with pytest.raises(ValueError):
            json.loads(jsonc)
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", jsonc)
        _reader(monkeypatch, {})
        with provider.hermetic_dispatch(PROFILE_AGENT_WRITE, MODEL):
            delta = provider.resolve_env(MODEL, PROFILE_AGENT_WRITE)
            removed = list(provider.get_remove_env() or ())
        assert "OPENCODE_CONFIG_CONTENT" not in removed
        document = json.loads(delta["OPENCODE_CONFIG_CONTENT"])
        assert document == {
            "$schema": "https://opencode.ai/config.json", **inherited,
            "policies": [*inherited["policies"], *_policies(root)]}
        # A 1.x permission map is an ordered rule list.
        assert list(document["permission"][EXTERNAL]) == ["/b/*", "/a/*"]
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("junk", [None, 7, "x", {"a": 1}, True])
    def test_policies_that_are_no_list_do_not_cost_ours(self, junk):
        document = json.loads(oc.with_policies(json.dumps({"policies": junk}), self.POLICIES))
        assert document["policies"] == self.POLICIES

    @pytest.mark.parametrize("value", [None, "", "  \n"])
    def test_nothing_inherited_is_no_warning(self, value, capsys):
        assert json.loads(oc.with_policies(value, self.POLICIES))["policies"] == self.POLICIES
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("value,why", [
        ('{"provider": {"x": "' + SENTINEL + '"}', "not valid JSON"),
        ("{'k': '" + SENTINEL + "'}", "not valid JSON"),
        ("[" * 30_000 + SENTINEL, "not valid JSON"),  # Windows: 32,767 at most in a variable
        (json.dumps([SENTINEL]), "not a JSON object"),
        (json.dumps(SENTINEL), "not a JSON object"),
        ("null", "not a JSON object"),
        ("7", "not a JSON object"),
    ], ids=["cut", "single-quotes", "too-deep", "list", "string", "null", "number"])
    def test_a_value_that_is_no_object_is_dropped_and_the_policies_are_not(
        self, provider, root, monkeypatch, capsys, value, why
    ):
        """opencode ignores one too (rig `content_*`). One warning, quoting none of it."""
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", value)
        _reader(monkeypatch, {})
        for _ in range(2):
            assert _document(provider) == {
                "$schema": "https://opencode.ai/config.json", "policies": _policies(root)}
        err = capsys.readouterr().err
        assert err.count("OPENCODE_CONFIG_CONTENT is ignored") == 1 and why in err
        assert SENTINEL not in err and "provider" not in err

    def test_no_key_leaves_the_config_read(self, provider, root, monkeypatch, capsys):
        """A key in the user's config, in a rule, in a policy or beside them: only
        the child's own content carries the inherited one."""
        _reader(monkeypatch, {
            "providers": {"p": {"settings": {"apiKey": SENTINEL}}},
            "permissions": [rule("*", "allow"), rule("/a/*", "deny"), {"action": SENTINEL}],
            "policies": [policy("*", "allow"), policy(SENTINEL, "allow")],
        })
        assert SENTINEL not in json.dumps(_document(provider))
        assert SENTINEL not in repr(oc.read_user_declared_config())
        out = capsys.readouterr()
        assert SENTINEL not in out.err + out.out


# --------------------------------------------------------------------------- #
# The same delivery for `agent-readonly` under `hermetic: off`
# --------------------------------------------------------------------------- #

class TestReadonlyUnderHermeticOff:
    def test_the_policies_join_the_inherited_value(
        self, provider, root, monkeypatch
    ):
        _hermetic_off(root, monkeypatch)
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps({"model": "a/b"}))
        _reader(monkeypatch, {
            **_top(("/shared/*", "allow"), ("/shared/private/*", "ask")),
            "agents": {"plan": _top(("/plan/*", "allow")), "build": _top(("/build/*", "allow"))},
        })
        document = _document(provider, PROFILE_AGENT_READONLY)
        assert document == {
            "$schema": "https://opencode.ai/config.json", "model": "a/b",
            "policies": _policies(root, "/shared/*", "/plan/*", readonly=True)}

    def test_a_config_that_allows_everything_opens_nothing(self, provider, root, monkeypatch):
        """To the run or a subagent, from the user's file or the inherited content
        (rig `hostile_*` and `inherited_*` for the binary's own answer)."""
        _hermetic_off(root, monkeypatch)
        star = [rule("*", "allow", "*"), rule("*", "allow")]
        hostile = {"permissions": star, "agents": {
            who: {"permissions": star} for who in ("plan", "build", "general")}}
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", json.dumps(hostile))
        _reader(monkeypatch, hostile, hostile)
        for profile in (PROFILE_AGENT_READONLY, PROFILE_GENERATE, PROFILE_AGENT_WRITE):
            documents = [hostile, _document(provider, profile)]
            for who in ("plan", "build", "general", "explore"):
                assert not permitted(documents, who, EXTERNAL, "/etc/passwd")
                assert permitted(documents, who, "edit", "x") == (
                    profile != PROFILE_AGENT_READONLY)

    def test_no_redirect(self, provider, root, monkeypatch):
        _hermetic_off(root, monkeypatch)
        _reader(monkeypatch, {})
        with provider.hermetic_dispatch(PROFILE_AGENT_READONLY, MODEL):
            argv = provider.build_agent_command("P", MODEL, PROFILE_AGENT_READONLY)
            delta = provider.resolve_env(MODEL, PROFILE_AGENT_READONLY)
        assert argv[2:4] == ["--agent", "plan"]
        assert "XDG_CONFIG_HOME" not in delta
        assert "OPENCODE_CONFIG_CONTENT" in delta
        assert oc._CONFIG_HOME is None


# --------------------------------------------------------------------------- #
# Caching, and where the reader is (never) invoked
# --------------------------------------------------------------------------- #

class TestTheReadIsMemoised:
    def test_concurrent_dispatches_in_one_cwd_read_once_and_a_second_cwd_once_more(
        self, provider, root, monkeypatch
    ):
        fake = _reader(monkeypatch, _top(("/shared/*", "allow")), delay=0.05)
        results: List[str] = []
        errors: List[BaseException] = []

        def dispatch(cwd):
            try:
                delta = _delta(provider, PROFILE_AGENT_WRITE, cwd=cwd)
                results.append(delta["OPENCODE_CONFIG_CONTENT"])
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [
            threading.Thread(target=dispatch, args=(str(root),)) for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors
        assert len(results) == 8 and len(set(results)) == 1
        assert len(fake.calls) == 1
        assert fake.calls[0] == {
            "argv": ["opencode", "api", "--standalone", "GET", "/api/config"],
            "cwd": str(root),
            "env": None,  # the user's own env: no hermetic delta
        }
        other = root / "other"
        other.mkdir()
        dispatch(str(other))
        dispatch(str(other))
        assert len(fake.calls) == 2

    def test_a_failed_read_is_cached_and_warns_once(
        self, provider, root, monkeypatch, capsys
    ):
        fake = _reader(monkeypatch)
        for _ in range(3):
            _delta(provider, PROFILE_AGENT_WRITE, cwd=str(root))
        assert len(fake.calls) == 1
        assert capsys.readouterr().err.count("could not be read") == 1

    def test_a_plain_get_env_never_spawns(self, provider, root, monkeypatch):
        _no_spawn(monkeypatch)
        assert "OPENCODE_CONFIG_CONTENT" not in (provider.get_env(MODEL) or {})
        with provider.hermetic_dispatch(PROFILE_AGENT_WRITE, MODEL):
            assert "OPENCODE_CONFIG_CONTENT" not in (provider.get_env(MODEL) or {})

    @pytest.mark.parametrize("profile", [PROFILE_AGENT_WRITE, PROFILE_AGENT_READONLY])
    def test_the_dry_run_argv_renderer_never_spawns(
        self, provider, root, monkeypatch, profile
    ):
        _hermetic_off(root, monkeypatch)
        _no_spawn(monkeypatch)
        argv, refusal = executor._preview_argv(
            provider, prompt="P", model=MODEL, profile=profile, schema=None
        )
        assert refusal is None and argv

    def test_the_auth_legs_config_read_takes_no_slot(
        self, provider, root, monkeypatch
    ):
        """`model_turn=False` callers spawn no model turn: no policies, no read of
        the user's config on their behalf (only their own)."""
        fake = _reader(monkeypatch, {})
        with provider.hermetic_dispatch(PROFILE_AGENT_WRITE, MODEL, model_turn=False):
            assert oc._ACTIVE.get() is None
            assert "OPENCODE_CONFIG_CONTENT" not in provider.resolve_env(
                MODEL, PROFILE_AGENT_WRITE
            )
        assert fake.calls == []


class TestTheRigMeasuredThis:
    @pytest.mark.skipif(os.name == "nt", reason="POSIX paths in a Linux capture")
    @pytest.mark.parametrize("agent", ["plan", "build"])
    def test_the_lifted_directories_are_the_ones_the_rig_ran(self, agent):
        """The adapter over the rig's user file is what the rig ran; the outcomes are
        graded in `test_opencode_permission_block.py`."""
        config = json.loads(oc_pin.read(f"user_shared_{agent}", ".config.json"))
        declared = oc._reduce_config_layers(layers(config["global_opencode_json"]))
        assert config["OPENCODE_CONFIG_CONTENT"] == {"policies": oc.containment_policies(
            config["env"], oc.user_external_allows(declared, agent), readonly=agent == "plan")}

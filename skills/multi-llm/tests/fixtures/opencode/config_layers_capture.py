#!/usr/bin/env python3
"""Capture ``opencode api GET /api/config`` offline ($0, no model call).

Writes ``config_layers.<version>.json`` beside this file (``opencode_version``,
``argv``, ``captured``, ``cases``), the route the adapter's config reader
(``utils/providers/opencode.py``, ``_read_config``) is graded on. Every case runs
the real binary from a scratch HOME and XDG tree under a cleared environment (only
the variables the case names), on a private server (``--standalone``, so the
invoking user's background service is neither asked nor started), stdin
``/dev/null``, egress closed by a dead proxy. Nothing reads or writes the user's
own opencode config or data.

**The route prints credentials in plaintext.** Every key here is a canary
(``sk-canary-not-a-key-<n>``), a layer from outside the scratch tree stops the
capture (a machine's managed ``/etc/opencode`` would be one), and so does an
``apiKey`` that is neither empty nor a canary. Only what the reader reads is kept
of each layer: its ``type`` and ``path``, and of its document the providers, the
permission rules, the policies and the agents. The secret tests then assert that no canary
leaves the reader. Every absolute scratch path is rewritten to ``/rig``.

The ``merge_*`` cases hold an inherited ``OPENCODE_CONFIG_CONTENT``, as text, and
what ``with_policies`` makes of it (``merged``, written out by hand here and held
to the adapter by the tests); the capture is of the merged document.

usage: config_layers_capture.py [--bin PATH]
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ARGV = ["opencode", "api", "--standalone", "GET", "/api/config"]
#: What the reader looks at in a layer's document.
KEPT = ("providers", "permissions", "policies", "agents")
CANARY = "sk-canary-not-a-key-"

SDK = "@ai-sdk/openai-compatible"
URL = "http://127.0.0.1:9/v1"
SCHEMA = "https://opencode.ai/config.json"


def doc(**body):
    return {"$schema": SCHEMA, **body}


def v1(key=None, sdk=SDK, **options):
    """A 1.x provider block, custom unless ``sdk`` is None."""
    if key is not None:
        options["apiKey"] = key
    if sdk is None:
        return {"options": options}
    return {"npm": sdk, "options": {"baseURL": URL, **options}, "models": {"m": {}}}


def rule(action, resource, effect):
    return {"action": action, "resource": resource, "effect": effect}


def policy(resource, effect):
    return {"action": "tool.use", "resource": resource, "effect": effect}


#: The adapter's policies, shortened: our deny and one lifted directory.
POLICIES = [policy("external_directory:*", "deny"), policy("external_directory:/ours/*", "allow")]
OPEN = [rule("external_directory", "*", "allow")]


def case(setup, files=None, project=None, env=None, hermetic=False, home=None, **extra):
    return dict(setup=setup, global_files=files or {}, project_files=project or {},
                env=env or {}, hermetic=hermetic, home_files=home or {}, **extra)


def one(setup, provider, env=None, spelling="provider"):
    """A case whose only config is a global opencode.json declaring one map."""
    return case(setup, {"opencode.json": doc(**{spelling: provider})}, env=env)


def merge(setup, inherited, merged):
    """``inherited`` is the text the user's environment held."""
    return case(setup, env={"OPENCODE_CONFIG_CONTENT": json.dumps(merged)},
                inherited=inherited, merged=merged)


CASES = {
    # What the auth verdict reads: is the provider custom, has it a key.
    "custom_inline_key": one("1.x custom `stub` (npm + baseURL) with an inline key",
                             {"stub": v1(CANARY + "1")}),
    "custom_keyless": one("1.x custom `keyless`, no key", {"keyless": v1()}),
    "custom_native": one(
        "2.x custom `native` (package + settings.baseURL) with an inline key",
        {"native": {"package": "aisdk:" + SDK, "settings": {"baseURL": URL, "apiKey": CANARY + "2"},
                    "models": {"m": {}}}}, spelling="providers"),
    "custom_envkey_unset": one("custom `envkey`, key `{env:MY_TEST_KEY}`, variable unset",
                               {"envkey": v1("{env:MY_TEST_KEY}")}),
    "custom_envkey_set": one("custom `envkey`, key `{env:MY_TEST_KEY}`, variable set",
                             {"envkey": v1("{env:MY_TEST_KEY}")}, {"MY_TEST_KEY": CANARY + "3"}),
    "builtin_override_keyed": one("built-in `openrouter`, 1.x spelling, with a key",
                                  {"openrouter": v1(CANARY + "4", sdk=None)}),
    "builtin_override_native": one("built-in `openrouter`, 2.x spelling, with a key",
                                   {"openrouter": {"settings": {"apiKey": CANARY + "5"}}},
                                   spelling="providers"),
    "builtin_override_keyless": one("built-in `openrouter`, options without a key",
                                    {"openrouter": v1(sdk=None, timeout=30000)}),
    "builtin_override_envkey_unset": one(
        "built-in `openrouter`, key `{env:MY_TEST_KEY}`, variable unset",
        {"openrouter": v1("{env:MY_TEST_KEY}", sdk=None)}),
    "builtin_override_envkey_set": one(
        "built-in `openrouter`, key `{env:MY_TEST_KEY}`, variable set",
        {"openrouter": v1("{env:MY_TEST_KEY}", sdk=None)}, {"MY_TEST_KEY": CANARY + "6"}),
    "builtin_override_empty_key": one("built-in `openrouter`, key an empty string",
                                      {"openrouter": v1("", sdk=None)}),
    "builtin_override_filekey": case(
        "built-in `openrouter`, key `{file:openrouter.key}`, a file beside the config",
        {"opencode.json": doc(provider={"openrouter": v1("{file:openrouter.key}", sdk=None)}),
         "openrouter.key": CANARY + "7\n"}),
    "builtin_override_filekey_missing": one(
        "built-in `openrouter`, key `{file:missing.key}`, no such file",
        {"openrouter": v1("{file:missing.key}", sdk=None)}),
    # Which layers are in force.
    "nothing_declared": case("no config anywhere"),
    "jsonc_commented": case(
        "global opencode.jsonc with comments and trailing commas declaring `stub`",
        {"opencode.jsonc": '{\n  // a comment\n  "provider": {"stub": {"npm": "' + SDK + '",\n'
                           '    "options": {"baseURL": "' + URL + '", "apiKey": "' + CANARY + '8",},\n'
                           '    "models": {"m": {},},},},\n}\n'}),
    "global_config_json": case("global config.json declaring `stub`: 2.x does not read it",
                               {"config.json": doc(provider={"stub": v1(CANARY + "9")})}),
    "project_layer": case("project ./opencode.json only, declaring `stub`",
                          project={"opencode.json": doc(provider={"stub": v1(CANARY + "10")})}),
    "project_layer_disabled": case(
        "the same, with OPENCODE_DISABLE_PROJECT_CONFIG=1",
        project={"opencode.json": doc(provider={"stub": v1(CANARY + "11")})},
        env={"OPENCODE_DISABLE_PROJECT_CONFIG": "1"}),
    "opencode_config_file": case(
        "OPENCODE_CONFIG naming a file that declares `stub`",
        {"explicit.json": doc(provider={"stub": v1(CANARY + "12")})},
        env={"OPENCODE_CONFIG": "@rig/home/.config/opencode/explicit.json"}),
    "home_opencode_layer": case(
        "~/.opencode/opencode.json declaring `stub`: a project below HOME walks up to it",
        home={".opencode/opencode.json": doc(provider={"stub": v1(CANARY + "17")})}),
    "layered_key": case(
        "a global key for `openrouter`, blanked by the project's own",
        {"opencode.json": doc(provider={"openrouter": v1(CANARY + "13", sdk=None)})},
        project={"opencode.json": doc(provider={"openrouter": v1("", sdk=None)})}),
    # The user's own rules: the allows say which directories our deny leaves open.
    "rules_v1": case(
        "1.x rules at the top level and under two agents, not in alphabetical order",
        {"opencode.json": doc(
            permission={"external_directory": {"/zz/*": "allow", "*": "ask", "/shared/*": "allow",
                                               "/shared/private/*": "deny"}, "bash": "allow"},
            agent={"plan": {"permission": {"external_directory": {"/aa/*": "ask"}}},
                   "build": {"permission": {"external_directory": "deny"}}})}),
    "rules_v2": case(
        "the 2.x spelling, with a wildcard action and two malformed rules",
        {"opencode.json": doc(
            permissions=[rule("external_directory", "/zz/*", "allow"), rule("*", "*", "deny"),
                         rule("external_directory", "/shared/*", "allow"), rule("edit", "*", "allow"),
                         {"action": "external_directory"}, "not a rule"],
            agents={"plan": {"permissions": [rule("external_*", "/aa/*", "ask")]},
                    "general": {"permissions": [rule("external_directory", "/other/*", "allow")]}})}),
    "rules_two_layers": case(
        "a global deny, then the project's allow",
        {"opencode.json": doc(permissions=[rule("external_directory", "*", "deny")])},
        project={"opencode.json": doc(permissions=[rule("external_directory", "/proj/*", "allow")])}),
    "rules_home": case(
        "directories under the home, in both spellings opencode expands",
        {"opencode.json": doc(permissions=[rule("external_directory", "~/one/*", "allow"),
                                           rule("external_directory", "$HOME/two/*", "allow")])}),
    # Policies in config files, which outrank ours.
    "policies_both_spellings": case(
        "a global tool.use allow, a project one under the older `experimental.policies`, and policies "
        "that are not about tools",
        {"opencode.json": doc(policies=[policy("edit:*", "allow"),
                                        {"action": "provider.use", "resource": "*", "effect": "allow"}])},
        project={"opencode.json": doc(experimental={"policies": [policy("external_dir*", "allow")]})}),
    # The hermetic slot: the redirect, the switch, opencode's own home.
    "hermetic_config_content": case(
        "the hermetic env: the user's global, project and ~/.opencode layers are present and must "
        "vanish; what is left is OPENCODE_CONFIG_CONTENT (a config_providers block and the policies)",
        {"opencode.json": doc(provider={"userstub": v1(CANARY + "14")})},
        project={"opencode.json": doc(provider={"projectstub": v1(CANARY + "15")})},
        home={".opencode/opencode.json": doc(provider={"homestub": v1(CANARY + "16")})},
        env={"OPENCODE_CONFIG_CONTENT": json.dumps(doc(
            provider={"stub": v1()}, policies=[*POLICIES, policy("edit:*", "deny")]))},
        hermetic=True),
    # The policies added to an inherited OPENCODE_CONFIG_CONTENT.
    "merge_empty": merge("nothing inherited", None, doc(policies=POLICIES)),
    "merge_v2": merge(
        "a 2.x document as JSONC, with policies of its own",
        '{\n  // mine\n  "$schema": "' + SCHEMA + '",\n  "permissions": ' + json.dumps(OPEN) + ',\n'
        '  "policies": [' + json.dumps(policy("*", "allow")) + ',],\n  /* a key */ "providers": '
        '{"native": {"package": "aisdk:' + SDK + '", "settings": {"baseURL": "' + URL + '", "apiKey": "'
        + CANARY + '18"}}},\n}\n',
        doc(permissions=OPEN, policies=[policy("*", "allow"), *POLICIES],
            providers={"native": {"package": "aisdk:" + SDK,
                                  "settings": {"baseURL": URL, "apiKey": CANARY + "18"}}})),
    "merge_v1": merge(
        "a 1.x document, both agent maps",
        json.dumps(doc(permission={"external_directory": "allow"},
                       agent={"plan": {"model": "stub/m", "permission": {"*": "allow"}}},
                       mode={"build": {"permission": {"edit": "allow"}}})),
        doc(permission={"external_directory": "allow"},
            agent={"plan": {"model": "stub/m", "permission": {"*": "allow"}}},
            mode={"build": {"permission": {"edit": "allow"}}}, policies=POLICIES)),
    "merge_malformed": merge(
        "entries opencode refuses, in every section around ours",
        json.dumps(doc(permissions="x", agents=7, provider=3, policies="none", bogus=1)),
        doc(permissions="x", agents=7, provider=3, policies=POLICIES, bogus=1)),
}

#: Not recorded per case: it changes no output.
CLOSED = {**{name: "http://127.0.0.1:9" for name in ("HTTP_PROXY", "HTTPS_PROXY")},
          "NO_PROXY": "127.0.0.1,localhost", "OPENCODE_DISABLE_MODELS_FETCH": "1",
          "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_LOG_LEVEL": "error"}


def scratch_env(home, tmp):
    """The cleared environment of one run, every opencode directory under ``home``."""
    os.makedirs(home, exist_ok=True)
    os.makedirs(tmp, exist_ok=True)
    return {"PATH": "/usr/bin:/bin", "HOME": home, "TMPDIR": tmp,
            "XDG_CONFIG_HOME": home + "/.config", "XDG_DATA_HOME": home + "/.local/share",
            "XDG_CACHE_HOME": home + "/.cache", "XDG_STATE_HOME": home + "/.local/state", **CLOSED}


def read_version(binary, scratch):
    """``2.6.7`` from ``opencode v2.6.7``."""
    printed = subprocess.run(
        [binary, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        env=scratch_env(os.path.join(scratch, "version"), os.path.join(scratch, "version-tmp")),
    ).stdout.strip()
    version = printed.removeprefix("opencode v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit("could not read the opencode version: %r" % printed)
    return version


def write_files(root, files):
    os.makedirs(root, exist_ok=True)
    for name, body in files.items():
        path = os.path.join(root, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body if isinstance(body, str) else json.dumps(body, indent=2))


def check_keys(name, node):
    """Stop on an ``apiKey`` that is not one of this file's, naming no value."""
    if isinstance(node, dict):
        key = node.get("apiKey")
        if "apiKey" in node and key != "" and not str(key).startswith(CANARY):
            raise SystemExit("%s: an apiKey that is not a canary reached the capture" % name)
    for child in node.values() if isinstance(node, dict) else node if isinstance(node, list) else ():
        check_keys(name, child)


def reduce_layers(name, text, rig):
    kept = []
    for layer in json.loads(text):
        path = layer.get("path")
        if path is not None and not path.startswith(rig + os.sep):
            raise SystemExit("%s: a layer from outside the scratch tree is in force" % name)
        entry = {"type": layer["type"]}
        if path is not None:
            entry["path"] = "/rig" + path[len(rig):]
        if isinstance(layer.get("info"), dict):
            entry["info"] = {key: layer["info"][key] for key in KEPT if key in layer["info"]}
        kept.append(entry)
    check_keys(name, kept)
    return kept


def run_case(binary, name, spec, scratch):
    rig = os.path.join(scratch, name)
    home = os.path.join(rig, "home")
    workspace = os.path.join(home, "ws")  # the walk up reaches ~/.opencode
    write_files(os.path.join(home, ".config", "opencode"), spec["global_files"])
    write_files(workspace, spec["project_files"])
    write_files(home, spec["home_files"])
    env = scratch_env(home, os.path.join(rig, "tmp"))
    shown = {}
    if spec["hermetic"]:
        empty = os.path.join(rig, "hermetic-config")
        os.makedirs(empty)
        shown = {"XDG_CONFIG_HOME": empty, "OPENCODE_TEST_HOME": empty,
                 "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
    shown.update({key: value.replace("@rig", rig) for key, value in spec["env"].items()})
    done = subprocess.run([binary, *ARGV[1:]], cwd=workspace, env={**env, **shown},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        # Neither stream is quoted: both could carry a key.
        raise SystemExit("%s: opencode exited %d" % (name, done.returncode))
    recorded = {key: value for key, value in spec.items() if value not in ({}, False)}
    if "inherited" in spec:
        recorded["inherited"] = spec["inherited"]
    recorded["env"] = {key: value.replace(rig, "/rig") for key, value in shown.items()}
    recorded["layers"] = reduce_layers(name, done.stdout, rig)
    return recorded


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", default=shutil.which("opencode") or "opencode")
    args = parser.parse_args()
    scratch = os.path.realpath(tempfile.mkdtemp(prefix="oc-config-layers-"))
    try:
        version = read_version(args.bin, scratch)
        cases = {name: run_case(args.bin, name, spec, scratch) for name, spec in CASES.items()}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    out = {
        "opencode_version": version,
        "argv": ARGV,
        "captured": (
            f"{datetime.date.today().isoformat()}, config_layers_capture.py: host, scratch HOME, XDG and "
            "TMPDIR per case under a cleared env, a private server, stdin /dev/null, egress closed by a "
            "dead HTTP(S)_PROXY, no model call; every key a sk-canary-not-a-key-<n> canary; each layer "
            "reduced to its providers, permissions, policies and agents; scratch paths rewritten to /rig"
        ),
        "cases": cases,
    }
    text = json.dumps(out, indent=2, ensure_ascii=False) + "\n"
    if scratch in text or os.path.expanduser("~") + os.sep in text:
        raise SystemExit("a host path reached the capture")
    path = os.path.join(HERE, f"config_layers.{version}.json")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    print(path)


if __name__ == "__main__":
    main()

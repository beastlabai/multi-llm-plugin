#!/usr/bin/env python3
"""Capture ``opencode auth list --format json`` offline ($0, no model call).

Writes ``auth_list.<version>.json`` beside this file (``opencode_version``,
``argv``, ``captured``, ``cases``), the output the auth probe's classifier
(``OpenCodeProvider.classify_auth_probe``) is graded on. Every case runs the real
binary from a scratch HOME and XDG tree under a cleared environment, on a private
server (``--standalone``, so the invoking user's background service is neither
asked nor started), stdin ``/dev/null``, egress closed by a dead proxy. Nothing
reads or writes the user's own opencode config or data.

Every key is a canary (``sk-canary-not-a-key-<n>``); ``auth list`` prints
integration names and connection types, never keys, and a canary in the output
stops the capture. Nothing is edited but the scratch root, rewritten to ``/rig``.

usage: auth_list_capture.py [--bin PATH]
"""
import argparse
import datetime
import json
import os
import shutil
import subprocess
import tempfile

from config_layers_capture import CANARY, SCHEMA, read_version, scratch_env, v1

HERE = os.path.dirname(os.path.abspath(__file__))
ARGV = ["opencode", "auth", "list", "--standalone", "--format", "json"]

#: What ``auth import`` reads and ``auth export`` prints: one stored key.
EXPORTED = [{"id": "cred_000000000001rigcapture00000", "integrationID": "openrouter", "label": "API key",
             "active": True, "value": {"type": "key", "key": CANARY + "1"}}]

#: name -> (description, files under HOME, env, credentials to import first)
CASES = {
    "empty": ("nothing stored, no key in the environment", {}, {}, None),
    "stored": ("an OpenRouter API key stored with `opencode auth import`", {}, {}, EXPORTED),
    "stored_by_v1": (
        "an OpenRouter API key in 1.x's auth.json and no database yet: 2.x takes it over",
        {".local/share/opencode/auth.json": {"openrouter": {"type": "api", "key": CANARY + "2"}}},
        {}, None),
    "env_only": ("nothing stored, OPENROUTER_API_KEY in the environment",
                 {}, {"OPENROUTER_API_KEY": CANARY + "3"}, None),
    "stored_and_env": ("the stored key and the environment's together",
                       {}, {"OPENROUTER_API_KEY": CANARY + "4"}, EXPORTED),
    "config_provider_only": (
        "nothing stored; opencode.json declares a custom provider and a built-in one, "
        "each with its own key: neither is listed",
        {".config/opencode/opencode.json": {"$schema": SCHEMA, "provider": {
            "stub": v1(CANARY + "5"), "openrouter": v1(CANARY + "6", sdk=None)}}},
        {}, None),
}


def run_case(binary, name, spec, scratch):
    _desc, files, env_extra, imported = spec
    root = os.path.join(scratch, name)
    home = os.path.join(root, "home")
    env = {**scratch_env(home, os.path.join(root, "tmp")), **env_extra}
    for rel, body in files.items():
        path = os.path.join(home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(body, handle)

    def opencode(argv, given=""):
        return subprocess.run([binary, *argv], cwd=home, env=env, input=given,
                              capture_output=True, text=True, timeout=60)

    if imported is not None:
        stored = opencode(["auth", "import", "--standalone"], json.dumps(imported))
        if stored.returncode != 0:
            raise SystemExit(f"{name}: `auth import` exited {stored.returncode}")
    done = opencode(ARGV[1:])
    return {"exit": done.returncode, "stdout": done.stdout.replace(root, "/rig"),
            "stderr": done.stderr.replace(root, "/rig")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", default=shutil.which("opencode") or "opencode")
    args = parser.parse_args()
    scratch = os.path.realpath(tempfile.mkdtemp(prefix="oc-auth-list-"))
    try:
        version = read_version(args.bin, scratch)
        cases = {name: run_case(args.bin, name, spec, scratch) for name, spec in CASES.items()}
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    for name, run in cases.items():
        for leak in (CANARY, scratch):
            if leak in run["stdout"] + run["stderr"]:
                raise SystemExit(f"{name}: a key or the scratch path reached the capture")
    out = {
        "opencode_version": version,
        "argv": ARGV,
        "captured": (
            f"{datetime.date.today().isoformat()}, auth_list_capture.py: host, scratch HOME, XDG and "
            "TMPDIR per case under a cleared env, a private server, no TTY, egress closed by a dead "
            "HTTP(S)_PROXY, every key a sk-canary-not-a-key-<n> canary"
        ),
        "setup": {name: spec[0] for name, spec in CASES.items()},
        "cases": cases,
    }
    path = os.path.join(HERE, f"auth_list.{version}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(out, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    print(path)


if __name__ == "__main__":
    main()

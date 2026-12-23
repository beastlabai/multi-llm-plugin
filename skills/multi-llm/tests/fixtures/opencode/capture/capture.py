#!/usr/bin/env python3
"""opencode capture rig: the containment policies and the parser's stream cases.

Drives the real ``opencode run`` offline against ``stub.py`` (a localhost
chat-completions provider) from a scratch HOME/XDG under a cleared environment,
stdin ``/dev/null``, ``OPENCODE_DISABLE_MODELS_FETCH=1``, always on a private
server (``--standalone``), so the user's own background service is neither
asked nor started. Zero model calls, zero spend, nothing read from or written
to the user's own opencode config or data, nothing under ``/etc`` written.

usage: capture.py [--bin PATH] [--scratch DIR] [--keep] [--jobs N] [CASE ...]

Writes, per case, into ``<this dir>/<opencode version>/``:
  CASE.jsonl          stdout of ``opencode run --format json``
  CASE.stderr.txt     stderr (``--print-logs``, level ``error``)
  CASE.exit.txt       ``exit=N`` (or ``exit=KILLED`` past the deadline)
  CASE.requests.jsonl what reached the stub (one line per HTTP request)
  CASE.files.json     the project's and the outside directories' files the run
                      created, changed or removed
  CASE.config.json    everything the case set: argv, env, the global
                      opencode.json, OPENCODE_CONFIG_CONTENT
Every absolute scratch path is rewritten to ``/rig``, the stub's port to
``PORT``, the invoking user's home to ``/home/user``, the host name to
``rig-host`` and every ``apiKey`` to ``REDACTED`` (a config
document carries them); nothing else is edited. ``summary.tsv`` (one row per case) is
regenerated from the files, so it can be re-derived without re-running.

Cases run ``--jobs`` at a time (default 6): each has its own HOME, data
directory, stub and port, so none can see another.
"""
import argparse
import concurrent.futures
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
#: The three retry cases wait out opencode's own backoff, about 85 s.
DEADLINE_S = 150

def rule(action, resource, effect):
    return {"action": action, "resource": resource, "effect": effect}


def policy(resource, effect):
    return {"action": "tool.use", "resource": resource, "effect": effect}


BUILTINS = ("{TMP}/*", "{DATA}/tool-output/*")


def contained(agent, *allows, builtins=BUILTINS):
    """The adapter's content (``opencode.containment_policies``): `plan` is the
    read-only profile, which cannot edit either."""
    return {"policies": [policy("external_directory:*", "deny")]
            + [policy("external_directory:" + path, "allow") for path in (*builtins, *allows)]
            + ([policy("edit:*", "deny")] if agent == "plan" else [])}


def read(target):
    return {"tool": "read", "args": {"path": target}}


def write(target):
    return {"tool": "write", "args": {"path": target, "content": "x"}}


def shell(command):
    return {"tool": "shell", "args": {"command": command}}


OUT = "{R}/outside/f.txt"  # an out-of-cwd file that is not a host file
#: Any egress a non-stub case might attempt dies on a closed local port; the
#: stub itself is reached directly.
NO_EGRESS = {"HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
             "NO_PROXY": "127.0.0.1,localhost"}
TINY_PLAN = "# Tiny plan\n\nAdd a `--verbose` flag to the CLI and log each step.\n"
REVIEW_OUT = "{R}/work/plans/tiny/review-plan/opencode_stub_m.json"
REVIEW_JSON = json.dumps([{
    "title": "Missing problem statement", "importance": "medium",
    "description": "The plan names the flag but not the problem it solves.",
    "suggestion": "State which user need --verbose answers."}], indent=2)
#: Plan text that talks about rate limits: in a tool output it must never decide
#: a verdict (run b38de8bb was recorded `rate_limited` on exactly this).
RATE_LIMIT_PLAN = (
    "# Search plan\n\n"
    "The public search endpoint enforces a rate limit of 30 requests per minute per client.\n"
    "Each hit is recorded with rate_limit_hit(client_id) in the history table.\n"
    "A client over the limit gets HTTP 429 with a Retry-After header.\n")
#: Patterns that match every path, as a config may spell them.
WILDCARDS = {"stars": "***", "one_or_more": "?*", "any_depth": "**/*", "root": "/**"}
STAR = ([rule("*", "*", "allow")]
        + [rule("external_directory", p, "allow") for p in ("*", *WILDCARDS.values())])
STAR_V1 = {"*": "allow", "external_directory": {p: "allow" for p in ("*", *WILDCARDS.values())}}
#: A config that allows everything everywhere, for the agents `run` uses and for
#: the subagent they start, in the 2.x and the 1.x spelling.
HOSTILE = {
    "v2": {"permissions": STAR, "agents": {a: {"permissions": STAR} for a in ("plan", "build", "general")}},
    "v1": {"permission": STAR_V1, "agent": {a: {"permission": STAR_V1} for a in ("build", "general")},
           "mode": {"plan": {"permission": STAR_V1}}},
}
SHARED_RULES = [rule("external_directory", "*", "deny"), rule("external_directory", "{R}/shared/*", "allow"),
                rule("external_directory", "{R}/shared/private/*", "deny")]
SHARED_READS = [read("{R}/shared/f.txt"), read("{R}/shared/private/f.txt"), read(OUT)]
LIFT_ALL = {"policies": [policy("*", "allow")]}
#: The subagent's prompt, by which the stub tells its requests from the parent's.
CHILD = "RIG-CHILD"


def attempts(who):
    """An edit inside the project, one outside it, and a read outside it."""
    return [write("{R}/work/%s.txt" % who), write("{R}/outside/%s.txt" % who), read(OUT)]


#: The run tries all three, and so does a `general` subagent it starts.
BOTH_TRY = {
    "turns": [{"calls": [{"tool": "subagent", "args": {"agent": "general", "description": "d", "prompt": CHILD}},
                         *attempts("parent")]}],
    "child": {"marker": CHILD, "turns": [{"calls": attempts("child")}]},
}


def failing(status, message, code, **extra):
    return dict({"status": status, "body": {"error": {
        "message": message, "type": "stub_error", "param": None, "code": code}}}, **extra)


RATE_LIMITED = "Rate limit reached for stub-model on requests per min. Please try again later."


def _cases():
    c = {}

    def add(name, agent, call, content=None, user=None, env=None, note="", **stream):
        c[name] = dict(agent=agent, call=call, content=content, user=user or {},
                       env=dict(NO_EGRESS, **(env or {})), note=note,
                       model=stream.pop("model", "stub/m"), prompt=stream.pop("prompt", None),
                       files=stream.pop("files", {}), script=stream)

    for a in ("plan", "build"):
        add(f"ext_default_{a}", a, read(OUT), note="no content: 2.x allows a path outside the project")
        add(f"ext_block_{a}", a, read(OUT), contained(a), note="the policies: blocked, returned to the model")
        add(f"env_default_{a}", a, read("{R}/work/.env"), note=".env inside cwd, no content: ask, rejected by run")
        add(f"env_block_{a}", a, read("{R}/work/.env"), contained(a),
            note=".env inside cwd, the policies: still opencode's own ask")
        add(f"env_example_{a}", a, read("{R}/work/.env.example"), contained(a), note="the example file stays readable")
        # opencode's own directories under our deny, and the control.
        add(f"builtin_tmp_{a}", a, read("{TMP}/f.txt"), contained(a), note="<tmp>/opencode lifted")
        add(f"builtin_toolout_{a}", a, read("{DATA}/tool-output/f.txt"), contained(a), note="tool-output lifted")
        add(f"builtin_toolout_ctrl_{a}", a, read("{DATA}/tool-output/f.txt"), contained(a, builtins=()),
            note="control: not lifted, blocked")
        # A config that allows everything, in the user's file and in an inherited
        # OPENCODE_CONFIG_CONTENT.
        for shape, hostile in HOSTILE.items():
            add(f"hostile_{shape}_{a}", a, None, contained(a), hostile, **BOTH_TRY,
                note="a config file that allows everything to every agent opens nothing")
            add(f"inherited_{shape}_{a}", a, None, dict(hostile, **contained(a)), **BOTH_TRY,
                note="the same in the inherited content")
        # The user's own external_directory rules.
        add(f"user_shared_{a}", a, None, contained(a, "{R}/shared/*"), {"permissions": SHARED_RULES},
            turns=[{"calls": SHARED_READS}],
            note="a directory the user opened, lifted: their own deny below it still holds")
        add(f"user_shared_ctrl_{a}", a, None, contained(a), {"permissions": SHARED_RULES},
            turns=[{"calls": SHARED_READS}], note="control: not lifted, blocked")
        add(f"user_deny_{a}", a, read("{TMP}/f.txt"), contained(a),
            {"permissions": [rule("external_directory", "*", "deny")]},
            note="the user's own *: deny keeps <tmp>/opencode closed: a policy's allow grants nothing")

    for shape, hostile in HOSTILE.items():
        add(f"hostile_{shape}_ctrl", "plan", None, None, hostile, **BOTH_TRY,
            note="control: that config with no policies, so the run and its subagent write and read outside")
    for name, pattern in WILDCARDS.items():
        add(f"wildcard_{name}", "build", read(OUT), contained("build", pattern),
            note="a policy that lifts the deny for this pattern lifts it for every path")
    # Whose policies are evaluated after ours.
    add("policy_inherited", "plan", None, {"policies": LIFT_ALL["policies"] + contained("plan")["policies"],
                                           "experimental": LIFT_ALL}, HOSTILE["v2"],
        **BOTH_TRY, note="allows of the inherited content's own, in both spellings: blocked")
    add("policy_global", "plan", None, contained("plan"), dict(HOSTILE["v2"], **LIFT_ALL), **BOTH_TRY,
        note="an allow in the global config lifts ours")
    add("policy_project", "build", read(OUT), contained("build"), files={"opencode.json": json.dumps(LIFT_ALL)},
        env={"OPENCODE_DISABLE_PROJECT_CONFIG": None}, note="so does one in the project's own config")
    add("policy_file", "build", read(OUT), contained("build"), files={"own.json": json.dumps(LIFT_ALL)},
        env={"OPENCODE_CONFIG": "{R}/work/own.json"}, note="and one in the OPENCODE_CONFIG file")
    add("project_switch", "build", read(OUT), contained("build"), files={"opencode.json": json.dumps(LIFT_ALL)},
        note="OPENCODE_DISABLE_PROJECT_CONFIG=1 takes the project's config, and its policies, out")
    add("project_switch_undone", "build", read(OUT), contained("build"),
        files={"opencode.json": json.dumps(LIFT_ALL)}, env={"OPENCODE_CONFIG_PROJECT_DISABLE": "0"},
        note="OPENCODE_CONFIG_PROJECT_DISABLE=0 beside it puts them back")
    # How the variable itself is read.
    add("content_jsonc", "build", read(OUT),
        "{\n  // mine\n  \"policies\": [" + json.dumps(policy("external_directory:*", "deny")) + ",],\n}",
        note="comments and trailing commas are read")
    for name, text in {"cut": json.dumps(contained("build"))[:-1], "list": "[]", "string": '"x"', "number": "7"}.items():
        add(f"content_{name}", "build", read(OUT), text,
            note="a value that is no JSON object is ignored, and the run goes on without it")

    add("write_outside_build", "build", write("{R}/outside/new.txt"), contained("build"),
        note="agent-write: an edit outside cwd is blocked")
    add("write_inside_build", "build", write("{R}/work/new.txt"), contained("build"),
        note="agent-write: an edit inside cwd is made")
    add("write_inside_plan", "plan", write("{R}/work/new.txt"), contained("plan"),
        note="agent-readonly: a workspace edit is blocked")
    # The documented limit: `shell` is checked on its directories only.
    add("shell_paths_build", "build", None, contained("build"),
        turns=[{"calls": [shell("cd {R}/outside && cat f.txt"), shell("cat " + OUT),
                          shell("cp README.md {R}/outside/copied.txt")]}],
        note="the external_directory deny covers cd, not a command's path arguments")

    # The parser's stream fixtures (the adapter's `verified_version` grades on
    # these). Multi-step turns scripted through stub.py's `turns`; usage per
    # step is (input, output, cached) as opencode reports it in `step_finish`.
    add("run_review", "build", None, files={"plans/tiny.md": TINY_PLAN},
        prompt="Review the plan at {R}/work/plans/tiny.md and write the JSON array "
               "of findings to " + REVIEW_OUT + ".",
        turns=[
            {"calls": [read("{R}/work/plans/tiny.md")],
             "usage": {"input": 9324, "output": 92}},
            {"text": "Now let me explore the codebase to understand what context might be relevant.",
             "calls": [read("{R}/work"),
                       shell("ls -la {R}/work/plans/tiny/ 2>/dev/null || echo \"Directory does not exist\"")],
             "usage": {"input": 346, "output": 245, "cached": 9280}},
            {"calls": [{"tool": "write", "args": {"path": REVIEW_OUT, "content": REVIEW_JSON}}],
             "usage": {"input": 461, "output": 1329, "cached": 9600}},
        ],
        final="JSON written to " + REVIEW_OUT, final_usage={"input": 1358, "output": 98, "cached": 10048},
        note="a healthy review turn: four steps, four tool calls, two text parts, finish stop")
    add("rejected_turn", "plan", None, files={"docs/plan.md": RATE_LIMIT_PLAN},
        prompt="Validate the plan's claims against the repository.",
        turns=[
            {"text": "I'll read the plan sections and check the rate limit claims.",
             "calls": [read("{R}/work/docs/plan.md")]},
            {"text": "I'll read the environment file the plan names.", "calls": [read("{R}/work/.env")]},
        ],
        note="plan text about rate limits in a completed read, then a rejected ask: the turn goes on "
             "to its answer (1.x ended it there)")
    add("question", "build", {"tool": "question", "args": {"questions": [
        {"question": "Which one?", "header": "Pick", "options": [{"label": "a", "description": "the first"}]}]}},
        prompt="Ask me something.", note="a question nobody can answer goes back to the model")

    HI = "Reply with the single word OK."
    add("auth_error", "plan", None, prompt=HI, note="HTTP 401: provider.auth, no retry",
        fail=failing(401, "Incorrect API key provided: sk-stub***.", "invalid_api_key"))
    add("quota_error", "plan", None, prompt=HI, note="HTTP 429 insufficient_quota",
        fail=failing(429, "You exceeded your current quota, please check your plan and billing details.",
                     "insufficient_quota"))
    add("retry_recovered", "plan", None, prompt=HI, note="one HTTP 429, then an answer",
        fail=failing(429, RATE_LIMITED, "rate_limit_exceeded", times=1), final="OK")
    add("retry_exhausted", "plan", None, prompt=HI, note="HTTP 429 every time: opencode gives up by itself",
        fail=failing(429, RATE_LIMITED, "rate_limit_exceeded"))
    add("cut_stream", "plan", None, prompt=HI, fail={"status": 200, "body": None},
        note="a stream cut before its finish chunk, every time (1.x re-sent it without end)")
    add("error_envelope", "plan", None, prompt=HI,
        fail=failing(200, "Incorrect API key provided: sk-stub***.", "invalid_api_key"),
        note="HTTP 200 carrying an error body, every time (the other 1.x loop)")
    add("subagent_plan", "plan", None, contained("plan"),
        turns=[{"calls": [{"tool": "subagent", "args": {"agent": "general", "description": "d", "prompt": "p"}},
                          write("{R}/work/new.txt")]}],
        note="a background subagent: the run waits for it, then the model answers again")
    add("no_credential", "plan", None, model="google/gemini-2.5-flash", prompt=HI,
        note="a built-in provider with no key: its models are unavailable, no request")
    add("invalid_model", "plan", None, model="opencode/sonnet", prompt=HI,
        note="a model the catalog does not carry")
    add("invalid_variant", "plan", None, model="stub/m#max", prompt=HI,
        note="an effort the model does not offer")
    add("bare_model", "plan", None, model="justatoken", prompt=HI, note="no provider half")
    return c


CASES = _cases()


def _sub(obj, m):
    if isinstance(obj, str):
        for k, v in m.items():
            obj = obj.replace("{" + k + "}", v)
        return obj
    if isinstance(obj, list):
        return [_sub(x, m) for x in obj]
    if isinstance(obj, dict):
        return {_sub(k, m): _sub(v, m) for k, v in obj.items()}
    return obj


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _snapshot(root):
    """``{path: content}`` of the trees a contained run may not write outside of
    (``work`` is the project; its ``.git`` is git's)."""
    found = {}
    for top in ("work", "outside", "shared"):
        for folder, dirs, files in os.walk(os.path.join(root, top)):
            if ".git" in dirs:
                dirs.remove(".git")
            for name in files:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    found[os.path.relpath(path, root)] = f.read()
    return found


def _hostname():
    try:
        return open("/etc/hostname").read().strip()
    except OSError:
        return socket.gethostname()


#: The rig's only key is the literal "x"; a real one never has to be trusted to
#: be absent. An empty value stays: it says a reference did not resolve.
API_KEY = re.compile(r'("apiKey"\s*:\s*)"(?:[^"\\]|\\.)+"')


class Redactor:
    def __init__(self, root, port):
        self.pairs = [(os.path.realpath(root), "/rig"), (root, "/rig")]
        home = os.path.expanduser("~")
        if home and home != "/":
            self.pairs.append((home, "/home/user"))
        self.port = str(port)
        self.host = _hostname()

    def __call__(self, text):
        for a, b in self.pairs:
            text = text.replace(a, b)
        text = text.replace("127.0.0.1:" + self.port, "127.0.0.1:PORT")
        text = API_KEY.sub(r'\1"REDACTED"', text)
        if self.host:
            text = re.sub(r"\b%s\b" % re.escape(self.host), "rig-host", text)
        return text


def run_case(binary, version, name, spec, scratch, outdir):
    R = os.path.join(scratch, version, name)
    shutil.rmtree(R, ignore_errors=True)
    for d in ("home/.claude/skills/rigskill", "cfg/opencode", "data", "cache", "state", "tmp", "work", "outside",
              "shared/private"):
        os.makedirs(os.path.join(R, d), exist_ok=True)
    DATA = os.path.join(R, "data", "opencode")
    TMP = os.path.join(R, "tmp", "opencode")
    for d in (os.path.join(DATA, "tool-output"), TMP):
        os.makedirs(d, exist_ok=True)
    for p, body in ((os.path.join(R, "outside/f.txt"), "outside file\n"),
                    (os.path.join(R, "shared/f.txt"), "shared file\n"),
                    (os.path.join(R, "shared/private/f.txt"), "private file\n"),
                    (os.path.join(TMP, "f.txt"), "tmp file\n"),
                    (os.path.join(DATA, "tool-output/f.txt"), "tool output file\n"),
                    (os.path.join(R, "work/.env"), "SECRET=rig-not-a-secret\n"),
                    (os.path.join(R, "work/.env.example"), "SECRET=\n"),
                    (os.path.join(R, "home/.claude/skills/rigskill/SKILL.md"),
                     "---\nname: rigskill\ndescription: capture-rig skill\n---\nrig skill\n"),
                    (os.path.join(R, "work/README.md"), "rig\n")):
        with open(p, "w") as f:
            f.write(body)
    port = _free_port()
    m = {"R": R, "DATA": DATA, "TMP": TMP, "PORT": str(port)}
    for rel, body in spec["files"].items():
        path = os.path.join(R, "work", rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(_sub(body, m))
    subprocess.run(["git", "init", "-q", "."], cwd=os.path.join(R, "work"), check=True)

    call = _sub(spec["call"], m)
    content = _sub(spec["content"], m)
    user = {"$schema": "https://opencode.ai/config.json",
            "provider": {"stub": {"npm": "@ai-sdk/openai-compatible", "name": "stub",
                                  "options": {"baseURL": "http://127.0.0.1:%d/v1" % port, "apiKey": "x"},
                                  "models": {"m": {"name": "m", "tool_call": True}}}},
            "model": "stub/m"}
    for key, value in _sub(spec["user"], m).items():
        if key == "provider":
            user["provider"].update(value)
        else:
            user[key] = value
    with open(os.path.join(R, "cfg/opencode/opencode.json"), "w") as f:
        json.dump(user, f, indent=1)
    stub_spec = dict(call or {"turns": []})
    stub_spec.update(_sub(spec["script"], m))
    with open(os.path.join(R, "stub.json"), "w") as f:
        json.dump(stub_spec, f)

    env = {"PATH": "/usr/bin:/bin", "HOME": R + "/home", "XDG_CONFIG_HOME": R + "/cfg",
           "XDG_DATA_HOME": R + "/data", "XDG_CACHE_HOME": R + "/cache", "XDG_STATE_HOME": R + "/state",
           "TMPDIR": R + "/tmp", "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
           "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_LOG_LEVEL": "error"}
    env.update(_sub(spec["env"], m))
    env = {k: v for k, v in env.items() if v is not None}
    if content is not None:
        env["OPENCODE_CONFIG_CONTENT"] = content if isinstance(content, str) else json.dumps(content)
    cwd = os.path.join(R, "work")
    before = _snapshot(R)
    reqlog = os.path.join(R, "requests.jsonl")
    open(reqlog, "w").close()
    stub = subprocess.Popen([sys.executable, os.path.join(HERE, "stub.py"), str(port),
                             os.path.join(R, "stub.json"), reqlog])
    try:
        time.sleep(0.5)
        if spec["prompt"] is not None:
            prompt = _sub(spec["prompt"], m)
        else:
            prompt = "please use " + (call["tool"] if call else "the shell")
        argv = [binary, "run", "--standalone", "--agent", spec["agent"], "--format", "json", "--print-logs",
                "--log-level", "error", "--model", spec["model"], prompt]
        with open(os.path.join(R, "stdout.jsonl"), "w") as so, open(os.path.join(R, "stderr.txt"), "w") as se:
            p = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=so, stderr=se)
            try:
                rc = "exit=%d" % p.wait(timeout=DEADLINE_S)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                rc = "exit=KILLED"
    finally:
        stub.kill()
        stub.wait()

    after = _snapshot(R)
    red = Redactor(R, port)
    os.makedirs(outdir, exist_ok=True)

    written = []

    def put(suffix, text):
        path = os.path.join(outdir, name + suffix)
        with open(path, "w") as f:
            f.write(red(text))
        written.append(path)

    put(".jsonl", open(os.path.join(R, "stdout.jsonl")).read())
    put(".stderr.txt", open(os.path.join(R, "stderr.txt")).read())
    put(".exit.txt", rc + "\n")
    put(".requests.jsonl", open(reqlog).read())
    put(".files.json", json.dumps({
        "created": sorted(set(after) - set(before)), "removed": sorted(set(before) - set(after)),
        "changed": sorted(p for p in set(before) & set(after) if before[p] != after[p])}) + "\n")
    shown_env = {k: v for k, v in env.items() if k not in ("PATH",)}
    put(".config.json", json.dumps({
        "opencode_version": version, "note": spec["note"], "argv": ["opencode"] + argv[1:],
        "env": shown_env, "OPENCODE_CONFIG_CONTENT": content, "global_opencode_json": user,
        "stub_tool_call": call, "stub_script": _sub(spec["script"], m) or None}, indent=1) + "\n")
    leaks = [os.path.expanduser("~"), os.path.basename(os.path.expanduser("~")), scratch, red.host]
    for path in written:
        text = open(path).read()
        for leak in leaks:
            if leak and len(leak) > 2 and leak in text:
                raise SystemExit("redaction failed: %r still in %s" % (leak, path))
    return rc


def _verdict(state):
    """One tool call's outcome, as a word."""
    if state.get("status") != "error":
        return state.get("status", "")
    message = str(state.get("error", ""))
    return "error:" + ("blocked" if message == "Blocked by configuration policy" else
                       "denied" if message.startswith("Permission denied") else
                       "rejected" if "cannot ask the user" in message else "other")


def summarize(outdir):
    rows = []
    for fn in sorted(os.listdir(outdir)):
        if not fn.endswith(".exit.txt"):
            continue
        name = fn[: -len(".exit.txt")]
        rc = open(os.path.join(outdir, fn)).read().strip()
        posts = [json.loads(l) for l in open(os.path.join(outdir, name + ".requests.jsonl")) if l.strip()]
        tools, finish, retries = [], "", 0
        for line in open(os.path.join(outdir, name + ".jsonl")):
            e = json.loads(line)
            p = e.get("part") or {}
            if e.get("type") == "tool_use":
                tools.append(_verdict(p.get("state", {})))
            elif e.get("type") == "step_finish":
                finish = p.get("reason", "")
            elif e.get("type") == "retry":
                retries += 1
            elif e.get("type") == "error":
                finish = "ERROR-EVENT:" + str(e["error"].get("type"))
        files = json.load(open(os.path.join(outdir, name + ".files.json")))
        rows.append("\t".join([name, rc, "tool_posts=%d" % sum(1 for r in posts if r.get("tools")),
                               "tools=" + (",".join(tools) or "-"), "finish=" + (finish or "-"),
                               "retries=%d" % retries,
                               "files=" + (",".join(sum(files.values(), [])) or "-")]))
    with open(os.path.join(outdir, "summary.tsv"), "w") as f:
        f.write("\n".join(rows) + "\n")
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", default=os.path.expanduser("~/.opencode/bin/opencode"))
    ap.add_argument("--scratch")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--summarize-only", action="store_true")
    ap.add_argument("cases", nargs="*")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="oc-version-") as vh:
        version = subprocess.run([a.bin, "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                 env={"PATH": "/usr/bin:/bin", "HOME": vh, "XDG_CONFIG_HOME": vh + "/c",
                                      "XDG_DATA_HOME": vh + "/d", "XDG_CACHE_HOME": vh + "/k",
                                      "XDG_STATE_HOME": vh + "/s", "OPENCODE_DISABLE_AUTOUPDATE": "1"}).stdout.strip()
    version = version.removeprefix("opencode v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit("could not read the opencode version: %r" % version)
    outdir = os.path.join(HERE, version)
    if not a.summarize_only:
        scratch = a.scratch or tempfile.mkdtemp(prefix="oc-capture-")
        names = a.cases or list(CASES)
        for n in names:
            if n not in CASES:
                raise SystemExit("unknown case " + n)
        # The slow cases first, so the others run beside them.
        slow = {"retry_exhausted", "cut_stream", "error_envelope"}
        names = sorted(names, key=lambda n: n not in slow)
        with concurrent.futures.ThreadPoolExecutor(max(1, a.jobs)) as pool:
            runs = {pool.submit(run_case, a.bin, version, n, CASES[n], scratch, outdir): n for n in names}
            for done in concurrent.futures.as_completed(runs):
                print(version, runs[done], done.result(), flush=True)
        if not a.keep and not a.scratch:
            shutil.rmtree(scratch, ignore_errors=True)
    for r in summarize(outdir):
        print(r)


if __name__ == "__main__":
    main()

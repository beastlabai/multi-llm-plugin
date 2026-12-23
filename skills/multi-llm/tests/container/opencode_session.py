#!/usr/bin/env python3
"""A slash command run headless in OpenCode, on a private server.

OpenCode 2 has no command-line way to run a slash command: `opencode run` has no
`--command`, and `opencode run "/multi-llm …"` sends the line to the model as
plain text. Its server does it (`POST /api/session/<id>/command`), which is the
request its own interfaces make. This program is that client, for the host
lane's `invoke_argv` and the package gate:

    opencode_session.py --command multi-llm --model openrouter/<slug> -- <args…>

It starts `opencode serve` on a loopback port with a password of its own, creates
one session in the current directory, runs the command, and prints what the
session did as the events `opencode run --format json` prints (`tool_use`,
`text`, `step_finish`, `error`), so every reader of a host transcript keeps one
format. It exits 0 when the session ended on its own, 1 when it failed.

Like `opencode run`, it is nobody to ask: a permission prompt is rejected and a
question is cancelled, or the session would wait for an answer forever.

`GET /api/config` answers with every credential in plaintext, so a failure here
names a request and its HTTP status, never an answer's text.

Standalone and stdlib only: it runs under the image's system Python.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REAL_DIR = Path(os.environ.get("MLLM_REAL_DIR", "/opt/mllm/real"))

START_TIMEOUT_S = 90
REQUEST_TIMEOUT_S = 30
#: From the server's first answer to a command being listed: plugins and command
#: files load after it starts to listen.
COMMAND_TIMEOUT_S = 60
STOP_GRACE_S = 10
#: How often a running session is read. A turn is a model call, so a second
#: loses nothing but the live tail of a killed one.
POLL_S = 1.0

_LISTENING = re.compile(r"\bhttp://127\.0\.0\.1:([0-9]+)")


class SessionError(RuntimeError):
    """A request that failed, or a server that did not start."""


class PrivateServer:
    """`opencode serve`, reachable by this process alone, for one `with` block.

    Its two streams go to files under `log_dir`; `pid` is the server's own.
    """

    def __init__(self, binary: Path, *, env: dict, cwd: Path, log_dir: Path,
                 label: str = "serve"):
        self.binary = Path(binary)
        self.env = dict(env)
        self.cwd = Path(cwd)
        self.stdout = Path(log_dir) / f"{label}.stdout.txt"
        self.stderr = Path(log_dir) / f"{label}.stderr.txt"
        self.port: int | None = None
        self._password = secrets.token_hex(16)
        self._proc: subprocess.Popen | None = None
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def pid(self) -> int:
        assert self._proc is not None
        return self._proc.pid

    def __enter__(self) -> "PrivateServer":
        try:
            with self.stdout.open("wb") as out, self.stderr.open("wb") as err:
                self._proc = subprocess.Popen(
                    [str(self.binary), "serve", "--hostname", "127.0.0.1", "--port", "0"],
                    cwd=str(self.cwd), env={**self.env, "OPENCODE_PASSWORD": self._password},
                    stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            deadline = time.time() + START_TIMEOUT_S
            while self.port is None:
                found = _LISTENING.search(self.stdout.read_text(encoding="utf-8", errors="replace"))
                if found:
                    self.port = int(found.group(1))
                elif self._proc.poll() is not None:
                    raise SessionError(f"opencode serve exited {self._proc.returncode} before it "
                                       f"listened; see {self.stderr}")
                elif time.time() > deadline:
                    raise SessionError(f"opencode serve did not listen within {START_TIMEOUT_S}s")
                else:
                    time.sleep(0.05)
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def request(self, method: str, path: str, body: dict | None = None,
                timeout: float = REQUEST_TIMEOUT_S):
        """The answer's JSON, or `None` for an empty one."""
        what = f"opencode {method} {path}"
        token = base64.b64encode(f"opencode:{self._password}".encode()).decode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Basic {token}"})
        try:
            with self._opener.open(request, timeout=timeout) as answer:
                raw = answer.read()
        except urllib.error.HTTPError as exc:
            exc.close()
            raise SessionError(f"{what} answered HTTP {exc.code}") from None
        except (OSError, http.client.HTTPException) as exc:
            raise SessionError(f"{what} got no answer ({type(exc).__name__})") from None
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise SessionError(f"{what} answered no JSON") from None

    def data(self, path: str) -> list | dict:
        """A GET's `data`."""
        answer = self.request("GET", path)
        data = answer.get("data") if isinstance(answer, dict) else None
        if not isinstance(data, (list, dict)):
            raise SessionError(f"opencode GET {path} answered no data")
        return data


# --------------------------------------------------------------------------- #
# What a server has loaded
# --------------------------------------------------------------------------- #

def commands(server: PrivateServer, wanted: str, timeout: float = COMMAND_TIMEOUT_S) -> list[dict]:
    """Every command the server lists, once `wanted` is among them or time is up."""
    deadline = time.time() + timeout
    while True:
        listed = [c for c in server.data("/api/command") if isinstance(c, dict)]
        if any(c.get("name") == wanted for c in listed) or time.time() > deadline:
            return listed
        time.sleep(0.2)


def plugins(server: PrivateServer) -> list[dict]:
    """Every plugin that is not one of OpenCode's own: id, spec or path, status."""
    found = []
    for item in server.data("/api/plugin"):
        source = item.get("source") or {}
        if source.get("type") != "builtin":
            found.append({"id": item.get("id"), "source": source.get("type"),
                          "target": source.get("target") or source.get("path"),
                          "status": (item.get("state") or {}).get("status")})
    return found


def config_names(server: PrivateServer) -> dict:
    """`GET /api/config`, reduced here and now to the plugin entries, the command
    names and the files it read. Everything else in the answer may be a secret."""
    layers = server.request("GET", "/api/config")
    if not isinstance(layers, list):
        raise SessionError("opencode GET /api/config answered no list")
    names: dict = {"documents": [], "plugins": [], "commands": []}
    for layer in layers:
        if not isinstance(layer, dict) or layer.get("type") != "document":
            continue
        names["documents"].append(layer.get("path"))
        info = layer.get("info") or {}
        for entry in info.get("plugins") or []:
            names["plugins"].append(entry.get("package") if isinstance(entry, dict) else entry)
        names["commands"] += sorted(info.get("commands") or {})
    return names


# --------------------------------------------------------------------------- #
# One session
# --------------------------------------------------------------------------- #

def create(server: PrivateServer, directory: Path, model: str) -> str:
    """A new session in `directory` on `provider/model[#variant]`; its id."""
    reference, _, variant = model.partition("#")
    provider, _, name = reference.partition("/")
    ref = {"providerID": provider, "id": name, **({"variant": variant} if variant else {})}
    answer = server.request("POST", "/api/session",
                            {"location": {"directory": str(directory)}, "model": ref})
    session = ((answer or {}).get("data") or {}).get("id")
    if not isinstance(session, str):
        raise SessionError("opencode POST /api/session answered no session id")
    return session


def _path(session: str, rest: str) -> str:
    return f"/api/session/{urllib.parse.quote(session)}/{rest}"


def run_command(server: PrivateServer, session: str, name: str, text: str) -> None:
    """Returns once the command's prompt is queued, before the agent answers it."""
    server.request("POST", _path(session, "command"), {"name": name, "text": text})


def interrupt(server: PrivateServer, session: str) -> dict | None:
    return server.request("POST", _path(session, "interrupt"))


def messages(server: PrivateServer, session: str) -> list[dict]:
    """The whole session, oldest first."""
    found: list[dict] = []
    cursor = ""
    while True:
        answer = server.request("GET", _path(session, "message") + (
            f"?cursor={urllib.parse.quote(cursor)}" if cursor else "?order=asc&limit=100"))
        page = (answer or {}).get("data") or []
        found += page
        cursor = ((answer or {}).get("cursor") or {}).get("next") or ""
        if len(page) < 100 or not cursor:
            return found


def refuse_prompts(server: PrivateServer, session: str) -> None:
    """Reject what the session asks of a user, as `opencode run` does."""
    for request in server.data(_path(session, "permission")):
        server.request("POST", _path(session, f"permission/{request['id']}/reply"),
                       {"decision": "reject"})
    for form in server.data(_path(session, "form")):
        server.request("DELETE", _path(session, f"form/{form['id']}"))


def _text(content) -> str:
    return "\n".join(part.get("text") or "" for part in content or []
                     if isinstance(part, dict) and part.get("type") == "text")


def events(session: str, found: list[dict]) -> list[dict]:
    """A session's messages as `opencode run --format json` events, in order.

    Only what is finished: a tool call that is still running, or a step whose
    text is still arriving, is not an event yet.
    """
    out: list[dict] = []

    def emit(kind: str, at, **fields) -> None:
        out.append({"type": kind, "timestamp": at, "sessionID": session, **fields})

    for message in found:
        when = message.get("time") or {}
        ended = when.get("completed")
        if message.get("type") == "assistant":
            for index, part in enumerate(message.get("content") or []):
                common = {"id": part.get("id") or f"{message.get('id')}:{index}",
                          "messageID": message.get("id"), "sessionID": session}
                if part.get("type") == "text" and ended:
                    emit("text", ended, part={**common, "type": "text", "text": part.get("text")})
                state = part.get("state") or {}
                if part.get("type") == "tool" and state.get("status") in ("completed", "error"):
                    shown = {key: state.get(key) for key in ("status", "input", "error", "metadata")
                             if state.get(key) is not None}
                    if state["status"] == "completed":
                        shown["output"] = _text(state.get("content"))
                    emit("tool_use", (part.get("time") or {}).get("completed"),
                         part={**common, "type": "tool", "tool": part.get("name"), "state": shown})
            if ended:
                emit("step_finish", ended, part={
                    "id": f"{message.get('id')}:finish", "messageID": message.get("id"),
                    "sessionID": session, "type": "step-finish", "reason": message.get("finish"),
                    "cost": message.get("cost"), "tokens": message.get("tokens")})
        if message.get("error") and (ended or message.get("type") == "idle"):
            emit("error", ended or when.get("created"), error=message["error"])
    return out


def outcome(found: list[dict]) -> str | None:
    """How the session ended (`succeeded`, `failed`, `interrupted`), or `None`
    while it runs: the last message of a stopped session is its `idle` marker."""
    last = found[-1] if found else {}
    return last.get("outcome") if last.get("type") == "idle" else None


def follow(server: PrivateServer, session: str, emit, timeout: float) -> str | None:
    """Emit the session's events as they finish; its outcome, or `None` at `timeout`."""
    # By identity, not by position: of two parallel tool calls the second can
    # finish first.
    seen: set = set()
    deadline = time.time() + timeout
    while True:
        refuse_prompts(server, session)
        found = messages(server, session)
        ended = outcome(found)
        for event in events(session, found):
            key = (event["type"], (event.get("part") or {}).get("id") or event["timestamp"])
            if key not in seen:
                seen.add(key)
                emit(event)
        if ended:
            return ended
        if time.time() > deadline:
            return None
        time.sleep(POLL_S)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--command", required=True, help="the slash command's name, without `/`")
    parser.add_argument("--model", required=True, help="provider/model[#variant]")
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument("args", nargs="*", help="the text typed after the command, after `--`")
    args = parser.parse_args(argv)

    def stop(signum, _frame) -> None:
        raise SystemExit(128 + signum)

    # A SIGTERM must unwind, or the server outlives this process.
    signal.signal(signal.SIGTERM, stop)
    log_dir = Path(os.environ.get("TMPDIR") or "/tmp")
    server = PrivateServer(REAL_DIR / "opencode", env=dict(os.environ), cwd=Path.cwd(),
                           log_dir=log_dir, label=f"opencode-session-{os.getpid()}")
    try:
        with server:
            if not any(c.get("name") == args.command for c in commands(server, args.command)):
                raise SessionError(f"opencode lists no command {args.command!r}")
            session = create(server, Path.cwd(), args.model)
            run_command(server, session, args.command, " ".join(args.args))
            ended = follow(server, session,
                           lambda event: print(json.dumps(event), flush=True), args.timeout)
    except SessionError as exc:
        print(f"opencode_session: {exc}", file=sys.stderr)
        return 1
    finally:
        # The server's own log is the only place a load failure is explained.
        for path in (server.stderr, server.stdout):
            if path == server.stderr and path.is_file():
                sys.stderr.write(path.read_text(encoding="utf-8", errors="replace"))
            path.unlink(missing_ok=True)
    if ended != "succeeded":
        print(f"opencode_session: the session {'did not end' if ended is None else ended}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

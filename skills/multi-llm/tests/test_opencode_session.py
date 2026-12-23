"""`tests/container/opencode_session.py`: a slash command run through OpenCode's API.

The host lane's one headless way to run `/multi-llm` in OpenCode 2, and what the
package gate drives. Offline here, against a fake server object: the session's
messages have the shapes a real 2.6.7 server answered with. What matters is that
the events it prints are the ones `opencode run --format json` prints (every
reader of a host transcript parses those), that none is lost or printed twice,
that a session never waits for a user, and that no credential of `GET
/api/config` gets out.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

from .container import opencode_session as oc

SESSION = "ses_1"
CANARY = "sk-canary-0123456789abcdef"


def _user(text="go"):
    return {"id": "msg_0", "type": "user", "text": text, "time": {"created": 1}}


def _tool(call_id, name="multi_llm", status="completed", at=5, **state):
    if status == "completed":
        state.setdefault("content", [{"type": "text", "text": '{"ok": true}'}])
    return {"type": "tool", "id": call_id, "name": name,
            "state": {"status": status, "input": {"mode": "status"}, **state},
            "time": {"created": 2, "completed": at} if status != "running" else {"created": 2}}


def _step(message_id, *content, completed=9, finish="tool-calls", **extra):
    return {"id": message_id, "type": "assistant", "content": list(content), "finish": finish,
            "cost": 0.25, "tokens": {"input": 10, "output": 5},
            "time": {"created": 2, **({"completed": completed} if completed else {})}, **extra}


def _idle(outcome="succeeded", **extra):
    return {"id": "msg_9", "type": "idle", "outcome": outcome, "time": {"created": 11}, **extra}


def _text(text):
    return {"type": "text", "text": text}


class TestEvents:
    def test_a_finished_session_reads_as_opencode_run_prints_it(self):
        found = [_user(), _step("msg_1", _tool("call_1")),
                 _step("msg_2", _text("the report"), finish="stop", completed=10), _idle()]
        events = oc.events(SESSION, found)
        assert [e["type"] for e in events] == ["tool_use", "step_finish", "text", "step_finish"]
        call = events[0]["part"]
        assert (call["tool"], call["id"], call["state"]["status"]) == (
            "multi_llm", "call_1", "completed")
        assert call["state"]["output"] == '{"ok": true}'
        assert call["state"]["input"] == {"mode": "status"}
        assert events[2]["part"]["text"] == "the report"
        assert events[3]["part"]["reason"] == "stop" and events[3]["part"]["cost"] == 0.25
        assert {e["sessionID"] for e in events} == {SESSION}

    def test_the_graders_and_the_transcript_reader_understand_them(self):
        """The two readers that parse a host stream, on the printed lines."""
        from .container import next_command_check as ncc

        found = [_user(), _step("msg_1", _tool("c0", name="shell"), _tool("call_1")),
                 _step("msg_2", _text("final"), finish="stop"), _idle()]
        stream = "\n".join(json.dumps(e) for e in oc.events(SESSION, found))
        assert ncc.final_message("opencode", stream) == "final"
        assert [(c["kind"], c["name"]) for c in ncc.tool_calls("opencode", stream)] == [
            ("shell", "shell"), ("tool", "multi_llm")]

    def test_nothing_unfinished_is_an_event(self):
        found = [_user(), _step("msg_1", _text("still typ"), _tool("call_1", status="running"),
                                completed=None)]
        assert oc.events(SESSION, found) == []

    def test_a_failed_call_and_a_failed_step_carry_their_errors(self):
        aborted = {"type": "aborted", "message": "Tool execution interrupted"}
        found = [_user(), _step("msg_1", _tool("call_1", status="error", error=aborted),
                                finish="error", error={"type": "aborted", "message": "Step interrupted"}),
                 _idle("interrupted")]
        events = oc.events(SESSION, found)
        assert events[0]["part"]["state"]["error"] == aborted
        assert "output" not in events[0]["part"]["state"]
        assert events[-1] == {"type": "error", "timestamp": 9, "sessionID": SESSION,
                              "error": {"type": "aborted", "message": "Step interrupted"}}

    @pytest.mark.parametrize("found, ended", [
        ([], None), ([_user()], None), ([_user(), _step("m")], None),
        ([_user(), _step("m"), _idle()], "succeeded"),
        ([_user(), _step("m"), _idle("failed"), _user("more")], None)])
    def test_only_a_closing_idle_marker_ends_a_session(self, found, ended):
        assert oc.outcome(found) == ended


class FakeServer:
    """Answers from a list of session states, one per `messages` read."""

    def __init__(self, states, permission=(), form=()):
        self.states, self.asked = list(states), []
        self.pending = {"permission": list(permission), "form": list(form)}

    def request(self, method, path, body=None, timeout=0):
        self.asked.append((method, path, body))
        if path.split("?")[0].endswith("/message"):
            return {"data": self.states.pop(0) if len(self.states) > 1 else self.states[0]}
        for kind, waiting in self.pending.items():
            if method == "GET" and path.endswith(f"/{kind}"):
                return {"data": list(waiting)}
            if method != "GET" and f"/{kind}/" in path:
                waiting.clear()
        return None

    data = oc.PrivateServer.data


class TestFollow:
    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr(oc, "POLL_S", 0)

    def test_two_parallel_calls_that_finish_out_of_order_are_each_printed_once(self):
        first, second = _tool("a", status="running"), _tool("b")
        states = [[_user(), _step("m1", first, second, completed=None)],
                  [_user(), _step("m1", _tool("a", at=7), second)],
                  [_user(), _step("m1", _tool("a", at=7), second), _idle()]]
        printed = []
        assert oc.follow(FakeServer(states), SESSION, printed.append, 5) == "succeeded"
        assert [e["part"]["id"] for e in printed] == ["b", "a", "m1:finish"]

    def test_a_session_that_outlives_its_time_ends_as_none(self):
        assert oc.follow(FakeServer([[_user()]]), SESSION, lambda _e: None, 0) is None

    def test_what_it_asks_of_a_user_is_refused(self):
        server = FakeServer([[_user(), _idle()]], permission=[{"id": "per_1"}],
                            form=[{"id": "frm_1"}])
        oc.follow(server, SESSION, lambda _e: None, 5)
        assert ("POST", f"/api/session/{SESSION}/permission/per_1/reply",
                {"decision": "reject"}) in server.asked
        assert ("DELETE", f"/api/session/{SESSION}/form/frm_1", None) in server.asked


class TestRequests:
    def test_the_model_and_the_command_are_sent_as_the_api_takes_them(self):
        class Server:
            sent = []

            def request(self, method, path, body=None):
                self.sent.append((method, path, body))
                return {"data": {"id": SESSION}}

        server = Server()
        assert oc.create(server, "/work", "openrouter/vendor/model#high") == SESSION
        oc.run_command(server, SESSION, "multi-llm", '--ask "p q.md"  x')
        assert server.sent == [
            ("POST", "/api/session", {"location": {"directory": "/work"}, "model": {
                "providerID": "openrouter", "id": "vendor/model", "variant": "high"}}),
            ("POST", f"/api/session/{SESSION}/command",
             {"name": "multi-llm", "text": '--ask "p q.md"  x'})]

    def test_the_resolved_config_is_reduced_to_names(self):
        class Server:
            def request(self, _method, _path):
                return [{"type": "directory", "path": "/cfg"},
                        {"type": "document", "path": "/cfg/opencode.json", "info": {
                            "plugins": ["/p", {"package": "@a/b", "options": {"token": CANARY}}],
                            "commands": {"review": {"template": CANARY}},
                            "providers": {"x": {"settings": {"apiKey": CANARY}}}}}]

        assert oc.config_names(Server()) == {
            "documents": ["/cfg/opencode.json"], "plugins": ["/p", "@a/b"], "commands": ["review"]}


@pytest.mark.skipif(os.name == "nt", reason="a POSIX script stands in for opencode")
class TestTheServer:
    def _binary(self, tmp_path, body: str):
        binary = tmp_path / "opencode"
        binary.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        binary.chmod(0o755)
        return binary

    def test_a_server_that_exits_names_its_code_and_its_log(self, tmp_path):
        binary = self._binary(tmp_path, "import sys; sys.exit(5)")
        with pytest.raises(oc.SessionError, match="exited 5 before it listened"):
            with oc.PrivateServer(binary, env=dict(os.environ), cwd=tmp_path, log_dir=tmp_path):
                pass

    @pytest.mark.parametrize("answer, said", [
        ((200, f'[{{"apiKey": "{CANARY}"'), "answered no JSON"),
        ((500, f'{{"message": "{CANARY}"}}'), "answered HTTP 500")])
    def test_a_bad_answer_is_named_and_never_quoted(self, tmp_path, answer, said):
        binary = self._binary(tmp_path, f"""
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def log_message(self, *_a): pass
    def do_GET(self):
        self.send_response({answer[0]}); self.end_headers(); self.wfile.write({answer[1]!r}.encode())
s = HTTPServer(("127.0.0.1", 0), H)
print(f"server listening on http://127.0.0.1:{{s.server_port}}", flush=True)
s.serve_forever()
""")
        with oc.PrivateServer(binary, env=dict(os.environ), cwd=tmp_path, log_dir=tmp_path) as server:
            pid = server.pid
            with pytest.raises(oc.SessionError) as caught:
                oc.config_names(server)
        assert said in str(caught.value) and "GET /api/config" in str(caught.value)
        assert CANARY not in str(caught.value) and caught.value.__suppress_context__
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

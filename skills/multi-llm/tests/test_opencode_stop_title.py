"""An OpenCode stop is wholly in the tool's result.

OpenCode 2 gives a plugin no say in the line it prints for a tool call: there is
no title to set, and the default output of ``opencode run`` shows the call's name
and arguments and nothing of its result (measured on 2.6.7). The result text is
the one place a stop is told, so everything a person needs is in it: what stopped,
the command that resumes it, or the sentence saying there is none.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

import modes as mode_table  # noqa: E402
from test_opencode_package import (  # noqa: E402,F401
    built_package, node_json, pkg_build, uv_stub,
)

STOP_LINE = (
    "implement stopped at T006 (Track player progress): partial application "
    "(bytes moved, the batch did not finish). Not run: T007. To go on: inspect "
    "the half-applied state, restore or keep it, fix the cause, then resume "
    "this phase."
)
RESUME = "/multi-llm --implement plans/racing-game.md --resume"


def _tool_text(package: Path, stub, tmp_path: Path, resume: str) -> tuple:
    """``(keys, text)`` of what the registered tool returns for a stopped run."""
    script = tmp_path / "script.json"
    script.write_text(json.dumps([
        {"exit": 0, "stdout": [
            "run_id: RID", "log: /l",
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']},
        {"exit": 3, "stdout": ["MULTI_LLM_RESULT: " + json.dumps({
            "mode": "implement", "state": "needs-human", "exit": 3,
            "artifacts": [], "next": None, "error": STOP_LINE})]},
    ]), encoding="utf-8")
    got = node_json(
        f"""
        const host = opencode()
        host.ctx.session.get = async () =>
          ({{ location: {{ directory: {json.dumps(str(tmp_path))} }} }})
        const cleanup = await plugin.setup(host.ctx)
        const returned = await host.seen.tools[0].execute(
          {{ mode: "implement", plan: "plans/racing-game.md", extra_flags: [] }},
          toolContext())
        cleanup()
        emit([Object.keys(returned), returned.content])
        """,
        package,
        env={**stub.env, "STUB_LOG": str(stub.log_path),
             "STUB_SCRIPT_FILE": str(script),
             **({"STUB_RESUME_COMMAND": resume} if resume else {"STUB_RESUME_FAIL": "1"})},
    )
    return tuple(got)


@pytest.mark.parametrize("resume", [RESUME, ""])
def test_the_result_text_carries_the_whole_stop(
    built_package, uv_stub, tmp_path, resume,  # noqa: F811
):
    keys, text = _tool_text(built_package, uv_stub, tmp_path, resume)
    assert keys == ["content"]
    outcome = json.loads(text)
    assert outcome["ok"] is False and outcome["state"] == "needs-human"
    assert outcome["error"] == STOP_LINE and STOP_LINE in outcome["message"]
    assert outcome["user_next_step"] is None
    if resume:
        assert outcome["resume_command"] == RESUME
        assert "no_command_reason" not in outcome
    else:
        assert "resume_command" not in outcome
        assert outcome["no_command_reason"] == mode_table.NO_COMMAND_REASON
    # The way forward leads the text, before anything a long output pushes down.
    lead = "resume_command" if resume else "no_command_reason"
    assert list(outcome).index(lead) < list(outcome).index("output")


def test_nothing_is_said_about_a_title():
    assert not hasattr(mode_table, "STOP_TITLE")
    assert "stop_title" not in pkg_build.cli_surface()


CONTROLS = "\x1b[2K\x1b[1G\x07\x08\x00\x7f\x9b31m‮⁦"
FORGED = f"T006 (Track{CONTROLS} progress): fake resume /multi-llm --implement x.md"


def _controls_in(text: str) -> list:
    return [ch for ch in text if ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f
            or ch in "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"]


def test_the_result_lines_error_carries_no_control_character():
    """The error line holds a task title from tasks.md and the runner's own
    summary; the dispatcher keeps it plain at the source, for every reader."""
    from utils import cli_common

    context = cli_common.ResultContext(mode="implement", phase="implement")
    context.set_error(f"implement stopped at {FORGED}\n\tNot run: T007.")
    assert _controls_in(context.error) == []
    assert context.error == (
        "implement stopped at T006 (Track[2K[1G31m progress): fake resume "
        "/multi-llm --implement x.md Not run: T007."
    )

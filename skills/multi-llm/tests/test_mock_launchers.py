"""Windows mock help avoids Python startup without changing dispatch contracts."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from tests import mock_launchers
from tests.mocks.mock_llm import cursor_parser


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required by Windows mock launchers")
    monkeypatch.setattr(mock_launchers, "_IS_WINDOWS", True)
    monkeypatch.setattr(mock_launchers, "_NODE", node)
    shim = mock_launchers.install_mock_llm(tmp_path, "cursor-agent")
    return node, shim.parent / "mocks" / "cursor-agent.js"


def test_default_help_comes_from_parser_without_python(launcher, monkeypatch):
    node, script = launcher
    # A missing child interpreter proves this exact probe never spawns Python.
    source = script.read_text().replace(json.dumps(sys.executable), '"missing-python"')
    script.write_text(source)
    monkeypatch.setenv("MULTI_LLM_TEST_MODE", "1")
    monkeypatch.delenv("MOCK_LLM_PLUGIN", raising=False)
    result = subprocess.run([node, str(script), "--help"], capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout == cursor_parser(prog="cursor-agent").format_help()


@pytest.mark.parametrize("mode,plugin,args", [
    ("1", "custom-plugin.py", ["--help"]),
    ("0", "", ["--help"]),
    ("1", "", ["--help", "extra"]),
    ("1", "", ["--print", "quotes ' \" % & |", "multiline\nprompt"]),
])
def test_other_calls_reach_python_unchanged(launcher, tmp_path, mode, plugin, args):
    node, script = launcher
    child = tmp_path / "capture.py"
    child.write_text("import json, os, sys\nprint(json.dumps([sys.argv[1:], "
                     "os.environ['MOCK_LLM_PROVIDER']]))\nsys.exit(23)\n")
    script.write_text(mock_launchers._node_trampoline_source(
        [sys.executable, str(child)], {"MOCK_LLM_PROVIDER": "cursor-agent"},
        help_text=cursor_parser(prog="cursor-agent").format_help()))
    env = dict(os.environ, MULTI_LLM_TEST_MODE=mode, MOCK_LLM_PLUGIN=plugin)
    result = subprocess.run([node, str(script), *args], env=env, capture_output=True,
                            text=True, timeout=30)
    assert result.returncode == 23, result.stderr
    assert json.loads(result.stdout) == [args, "cursor-agent"]


def test_custom_mock_has_no_embedded_help(launcher, tmp_path):
    mock_launchers.install_mock_llm(tmp_path, "cursor-agent", tmp_path / "custom.py")
    assert "const HELP = null;" in launcher[1].read_text()

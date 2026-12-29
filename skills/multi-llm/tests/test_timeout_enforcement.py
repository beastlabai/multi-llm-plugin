"""The outer hang backstop is real, with an independently bounded probe."""
import os
import subprocess
import sys
from pathlib import Path

from utils import process_control


def run_pytest(tmp_path, args):
    proc = subprocess.Popen([sys.executable, '-m', 'pytest', *args], cwd=tmp_path,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=os.name != 'nt')
    try:
        output, _ = proc.communicate(timeout=25)
        return proc.returncode, output
    finally:
        if proc.poll() is None:
            process_control.kill_tree(proc.pid)
            proc.kill()
        proc.wait(timeout=5)


def test_hang_is_interrupted(tmp_path):
    (tmp_path / 'pytest.ini').write_text('[pytest]\nrequired_plugins = pytest-timeout\n')
    (tmp_path / 'test_hang.py').write_text(
        'import time, pytest\n@pytest.mark.timeout(0.5)\ndef test_hang():\n    time.sleep(90)\n')
    code, output = run_pytest(tmp_path, ['-q'])
    assert code != 0
    assert 'Timeout' in output


def test_missing_plugin_is_configuration_error(tmp_path, pytestconfig):
    assert Path(pytestconfig.inipath).name == 'pyproject.toml'
    required = pytestconfig.getini('required_plugins')
    assert any(item.split('>=')[0] == 'pytest-timeout' for item in required)
    (tmp_path / 'pytest.ini').write_text('[pytest]\nrequired_plugins = pytest-timeout\n')
    code, output = run_pytest(tmp_path, ['-q', '-p', 'no:timeout'])
    assert code == 4
    assert 'Missing required plugins' in output

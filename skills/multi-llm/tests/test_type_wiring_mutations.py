"""The checker's extracted calls are production syntax, including callback wiring."""
import pytest

from tests.tools import check_types


@pytest.mark.parametrize('before,after,code', [
    ('_task_types.decode_task(task)', 'task', 'arg-type'),
    ('phase_dir=phase_dir', 'phase_typo=phase_dir', 'call-arg'),
])
def test_actual_dispatch_mutations_fail(tmp_path, before, after, code):
    source = (check_types.SKILL / 'utils/task_batch.py').read_text()
    assert before in source
    path = tmp_path / 'dispatch_wiring.py'
    path.write_text(check_types.dispatch_wiring(source.replace(before, after)))
    result = check_types.run(path)
    assert result.returncode == 1, result.stdout
    assert f'[{code}]' in result.stdout, result.stdout


@pytest.mark.parametrize('before,after', [
    ('lambda: self._stop.set_stop_headline', 'lambda: self.log'),
    ('lambda: self._stop.accounting', 'lambda: self.log'),
])
def test_actual_scheduler_callback_mutations_fail(tmp_path, before, after):
    source = (check_types.SKILL / 'utils/write_batch_scheduler.py').read_text()
    assert before in source
    path = tmp_path / 'scheduler_wiring.py'
    path.write_text(check_types.scheduler_wiring(source.replace(before, after)))
    result = check_types.run(path)
    assert result.returncode == 1, result.stdout
    assert '[arg-type]' in result.stdout, result.stdout

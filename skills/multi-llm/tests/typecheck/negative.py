from utils.callbacks import late
from utils.write_interfaces import SchedulerState

class Owner:
    def call(self, *, value: str) -> int:
        return len(value)

owner = Owner()
callback = late(lambda: owner.call)
callback(typo='bad')
callback('bad')
result: str = callback(value='yes')
state: SchedulerState = object()

from utils.task_types import ReadTask, ClassifiedWrite, VerdictRule
read = ReadTask(task_id='T1', kind='typo', executor_role='agent', context_mode='inline',
                prompt='', output_name='x.json', document={})
read_with_write = ReadTask(task_id='T1', kind='salvage', executor_role='agent', context_mode='inline',
                           prompt='', output_name='x.json', document={}, declared_files=())
missing_evidence = ClassifiedWrite(rule=VerdictRule.APPLIED)
contradictory = ClassifiedWrite(rule=VerdictRule.APPLIED, status='failed')

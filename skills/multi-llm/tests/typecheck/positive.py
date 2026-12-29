from utils.callbacks import late
from utils.write_context import NullState
from utils.write_interfaces import SchedulerState

state: SchedulerState = NullState()

class Owner:
    def call(self, *, value: str) -> int:
        return len(value)

owner = Owner()
callback = late(lambda: owner.call)
result: int = callback(value='yes')

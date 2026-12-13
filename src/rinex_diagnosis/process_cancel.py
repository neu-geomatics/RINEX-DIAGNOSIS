"""Stop flag shared with multi-core worker processes.

Workers check for Terminate for every satellite line, which is hundreds of
thousands of times per RINEX file. ``multiprocessing.Event.is_set()`` takes a
lock shared by all workers; on Windows that lock is a kernel semaphore, so
31 workers spent about 80 % of their time waiting for it. This flag is one
shared byte that is read and written without a lock.
"""

import time


class ProcessStopFlag:
    """Drop-in for ``context.Event()`` in process pools: set, is_set, clear, wait.

    Pass it to workers through the pool initializer (like ``RawArray``), not as
    a per-job argument.
    """

    def __init__(self, context) -> None:
        self._value = context.RawValue("b", 0)

    def set(self) -> None:
        self._value.value = 1

    def clear(self) -> None:
        self._value.value = 0

    def is_set(self) -> bool:
        return bool(self._value.value)

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

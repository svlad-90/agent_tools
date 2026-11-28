from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import os
import threading
import time
from typing import BinaryIO, Callable, Iterator

from ...task_catalog.api import TaskSummary
from .actions import load_task_actions_config
from .actions import load_task_actions_data
from .actions import save_task_actions_data
from .actions import TASK_ACTIONS_FILE
from .actions import TaskActionsConfig


@dataclass(frozen=True)
class TaskActionsMutation:
    changed: bool
    errors: tuple[str, ...] = ()


_TASK_ACTIONS_MUTATION_LOCK = threading.Lock()
_TASK_ACTIONS_PROCESS_LOCK_FILE = f".{TASK_ACTIONS_FILE}.lock"


def mutate_task_actions(
    task: TaskSummary,
    mutator: Callable[[dict[str, object], TaskActionsConfig], TaskActionsMutation],
) -> TaskActionsMutation:
    with _TASK_ACTIONS_MUTATION_LOCK:
        with _task_actions_process_lock(task):
            data, errors = load_task_actions_data(task)
            if errors:
                return TaskActionsMutation(False, tuple(errors))
            config = load_task_actions_config(task)
            if config.errors:
                return TaskActionsMutation(False, tuple(config.errors))
            result = mutator(data, config)
            if result.errors or not result.changed:
                return result
            save_task_actions_data(task, data)
            return result


@contextmanager
def _task_actions_process_lock(task: TaskSummary) -> Iterator[None]:
    lock_path = task.path / _TASK_ACTIONS_PROCESS_LOCK_FILE
    with lock_path.open("a+b") as stream:
        _lock_stream(stream)
        try:
            yield
        finally:
            _unlock_stream(stream)


def _lock_stream(stream: BinaryIO) -> None:
    if os.name != "nt":
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        return

    import msvcrt

    stream.seek(0, os.SEEK_END)
    if stream.tell() == 0:
        stream.write(b"\0")
        stream.flush()
    stream.seek(0)
    retry_errors = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}
    while True:
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as error:
            if error.errno not in retry_errors:
                raise
            time.sleep(0.05)


def _unlock_stream(stream: BinaryIO) -> None:
    if os.name != "nt":
        import fcntl

        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        return

    import msvcrt

    stream.seek(0)
    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

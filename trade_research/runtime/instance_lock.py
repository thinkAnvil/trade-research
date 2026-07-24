"""Small process lock for the manual stop/config/start operating model.

This is intentionally not an automatic sender-lease handover protocol.  It
only prevents a second managed runner from starting in the same stable
profile/market/execution-mode slot before the old process has really exited.
The kernel releases the lock when the owning process terminates.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import TextIO

from trade_research.runtime.coordination import managed_runner_lock_path
from trade_research.runtime.namespace import RuntimeScope


class RunnerInstanceLockError(RuntimeError):
    """A runner lock cannot be created, acquired, or released safely."""


class RunnerAlreadyActiveError(RunnerInstanceLockError):
    """Another managed runner still owns the same runtime slot."""


class RunnerInstanceLock:
    """A non-blocking process-lifetime lock with a strategy-neutral key."""

    def __init__(
        self,
        scope: RuntimeScope,
        *,
        coordination_root: Path | None = None,
    ) -> None:
        self._stream: TextIO | None = None
        self.path = managed_runner_lock_path(
            scope.profile,
            scope.market,
            scope.execution_mode.value,
            root=coordination_root,
        )
        self._scope = scope

    @property
    def acquired(self) -> bool:
        return self._stream is not None

    def acquire(self) -> None:
        if self._stream is not None:
            raise RunnerInstanceLockError("runner instance lock is already acquired")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            stream = self.path.open("a+", encoding="utf-8")
        except OSError as exc:
            raise RunnerInstanceLockError("runner instance lock is unavailable") from exc

        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            stream.close()
            raise RunnerAlreadyActiveError(
                "another runner is still active for profile/market/executionMode"
            ) from exc
        except OSError as exc:
            stream.close()
            raise RunnerInstanceLockError("runner instance lock cannot be acquired") from exc

        try:
            stream.seek(0)
            stream.truncate()
            stream.write(
                "pid={} profile={} market={} execution_mode={}\n".format(
                    os.getpid(),
                    self._scope.profile,
                    self._scope.market,
                    self._scope.execution_mode.value,
                )
            )
            stream.flush()
            os.fsync(stream.fileno())
        except OSError as exc:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()
            raise RunnerInstanceLockError("runner instance lock metadata cannot be written") from exc
        self._stream = stream

    def release(self) -> None:
        stream = self._stream
        if stream is None:
            return
        self._stream = None
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            raise RunnerInstanceLockError("runner instance lock cannot be released") from exc
        finally:
            stream.close()

    def __enter__(self) -> "RunnerInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except (AttributeError, RunnerInstanceLockError):
            pass

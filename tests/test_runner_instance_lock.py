from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from trade_research.runtime.instance_lock import (
    RunnerAlreadyActiveError,
    RunnerInstanceLock,
    RunnerInstanceLockError,
)
from trade_research.runtime.namespace import ExecutionMode, RuntimeScope


class RunnerInstanceLockTest(unittest.TestCase):

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_same_process_slot_allows_only_one_managed_runner(self):
        first = RunnerInstanceLock(
            _scope("avg_rsi"), coordination_root=self.root
        )
        second = RunnerInstanceLock(
            _scope("scalping"), coordination_root=self.root
        )

        first.acquire()
        with self.assertRaises(RunnerAlreadyActiveError):
            second.acquire()

        first.release()
        second.acquire()
        self.assertTrue(second.acquired)
        second.release()

    def test_lock_key_does_not_change_with_strategy_identity(self):
        first = RunnerInstanceLock(
            _scope("avg_rsi"), coordination_root=self.root
        )
        second = RunnerInstanceLock(
            _scope("scalping"), coordination_root=self.root
        )

        self.assertEqual(first.path, second.path)
        self.assertNotIn("avg_rsi", str(first.path))

    def test_different_execution_scope_has_an_independent_lock(self):
        dryrun = RunnerInstanceLock(
            _scope("avg_rsi"), coordination_root=self.root
        )
        live = RunnerInstanceLock(
            _scope("avg_rsi", execution_mode=ExecutionMode.LIVE),
            coordination_root=self.root,
        )

        with dryrun, live:
            self.assertTrue(dryrun.acquired)
            self.assertTrue(live.acquired)

    def test_double_acquire_is_rejected_and_release_is_idempotent(self):
        lock = RunnerInstanceLock(
            _scope("avg_rsi"), coordination_root=self.root
        )

        lock.acquire()
        with self.assertRaises(RunnerInstanceLockError):
            lock.acquire()
        lock.release()
        lock.release()


def _scope(
    strategy_id: str,
    *,
    execution_mode: ExecutionMode = ExecutionMode.DRY_RUN,
) -> RuntimeScope:
    return RuntimeScope(
        profile="btc",
        market="KRW-BTC",
        execution_mode=execution_mode,
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        config_digest="sha256:" + "a" * 64,
        timeframe="minutes/5",
    )


if __name__ == "__main__":
    unittest.main()

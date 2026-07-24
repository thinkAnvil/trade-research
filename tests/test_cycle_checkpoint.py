from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from trade_research.runtime.atomic_json import AtomicJsonError
from trade_research.runtime.cycle_checkpoint import (
    CandleProcessingStatus,
    CycleCheckpointError,
    CycleCheckpointStore,
)
from trade_research.runtime.namespace import ExecutionMode, RuntimeScope


FIRST_CANDLE = datetime(2026, 7, 23, 1, 2, 3, tzinfo=timezone.utc)
NEXT_CANDLE = datetime(2026, 7, 23, 1, 12, 3, tzinfo=timezone.utc)


class CycleCheckpointStoreTest(unittest.TestCase):

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.store = CycleCheckpointStore(self.root)
        self.scope = _scope()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_state_commit_lifecycle_blocks_prepared_and_deduplicates_committed(self):
        self.store.assert_resolved(self.scope)
        self.assertIs(
            self.store.status_for(self.scope, FIRST_CANDLE),
            CandleProcessingStatus.NEW,
        )

        self.store.prepare_state_commit(self.scope, FIRST_CANDLE)

        with self.assertRaises(CycleCheckpointError):
            self.store.assert_resolved(self.scope)
        with self.assertRaises(CycleCheckpointError):
            self.store.status_for(self.scope, FIRST_CANDLE)
        prepared = json.loads(
            self.store.path_for(self.scope).read_text(encoding="utf-8")
        )
        self.assertEqual(prepared["phase"], "PREPARED_STATE_COMMIT")

        self.store.complete_state_commit(self.scope, FIRST_CANDLE)

        self.store.assert_resolved(self.scope)
        self.assertIs(
            self.store.status_for(self.scope, FIRST_CANDLE),
            CandleProcessingStatus.ALREADY_PROCESSED,
        )
        self.assertIs(
            self.store.status_for(self.scope, NEXT_CANDLE),
            CandleProcessingStatus.NEW,
        )
        committed = json.loads(
            self.store.path_for(self.scope).read_text(encoding="utf-8")
        )
        self.assertEqual(committed["phase"], "COMMITTED")

    def test_older_candle_is_rejected_after_a_commit(self):
        self.store.mark_processed_without_state_commit(self.scope, NEXT_CANDLE)

        with self.assertRaisesRegex(CycleCheckpointError, "moved behind"):
            self.store.status_for(self.scope, FIRST_CANDLE)

    def test_mark_processed_without_state_commit_deduplicates_candle(self):
        self.store.mark_processed_without_state_commit(self.scope, FIRST_CANDLE)

        self.store.assert_resolved(self.scope)
        self.assertIs(
            self.store.status_for(self.scope, FIRST_CANDLE),
            CandleProcessingStatus.ALREADY_PROCESSED,
        )
        payload = json.loads(
            self.store.path_for(self.scope).read_text(encoding="utf-8")
        )
        self.assertEqual(payload["closed_candle_at"], "2026-07-23T01:02:03Z")
        self.assertEqual(payload["phase"], "COMMITTED")

    def test_corrupt_and_contract_invalid_documents_fail_closed(self):
        valid = {
            "schema_version": 1,
            "namespace": self.scope.state_namespace(),
            "closed_candle_at": "2026-07-23T01:02:03Z",
            "phase": "COMMITTED",
        }
        cases = {
            "corrupt_json": "{broken",
            "unknown_root_field": json.dumps({**valid, "surprise": True}),
            "wrong_schema": json.dumps({**valid, "schema_version": 2}),
            "namespace_mismatch": json.dumps({
                **valid,
                "namespace": {
                    **self.scope.state_namespace(),
                    "profile": "other-profile",
                },
            }),
            "unknown_namespace_field": json.dumps({
                **valid,
                "namespace": {
                    **self.scope.state_namespace(),
                    "surprise": True,
                },
            }),
            "invalid_phase": json.dumps({**valid, "phase": "UNKNOWN"}),
            "invalid_timestamp": json.dumps({
                **valid,
                "closed_candle_at": "not-a-timestamp",
            }),
            "noncanonical_timestamp": json.dumps({
                **valid,
                "closed_candle_at": "2026-07-23T01:02:03+00:00",
            }),
        }

        for name, document in cases.items():
            with self.subTest(name=name):
                self.store.path_for(self.scope).parent.mkdir(
                    parents=True,
                    exist_ok=True,
                )
                self.store.path_for(self.scope).write_text(
                    document,
                    encoding="utf-8",
                )

                with self.assertRaises(CycleCheckpointError):
                    self.store.assert_resolved(self.scope)
                with self.assertRaises(CycleCheckpointError):
                    self.store.status_for(self.scope, NEXT_CANDLE)

    def test_non_utc_or_non_whole_second_inputs_are_rejected(self):
        invalid_values = (
            datetime(2026, 7, 23, 1, 2, 3),
            datetime(
                2026,
                7,
                23,
                10,
                2,
                3,
                tzinfo=timezone(timedelta(hours=9)),
            ),
            FIRST_CANDLE.replace(microsecond=1),
        )

        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    CycleCheckpointError,
                    "whole-second timezone-aware UTC",
                ):
                    self.store.status_for(self.scope, value)

        self.assertFalse(self.store.path_for(self.scope).exists())

    def test_atomic_write_failure_preserves_last_committed_checkpoint(self):
        self.store.mark_processed_without_state_commit(self.scope, FIRST_CANDLE)
        before = self.store.path_for(self.scope).read_bytes()

        with patch(
            "trade_research.runtime.cycle_checkpoint.write_json_atomic",
            side_effect=AtomicJsonError("disk unavailable"),
        ):
            with self.assertRaisesRegex(
                CycleCheckpointError,
                "could not be committed",
            ):
                self.store.prepare_state_commit(self.scope, NEXT_CANDLE)

        self.assertEqual(self.store.path_for(self.scope).read_bytes(), before)
        self.store.assert_resolved(self.scope)
        self.assertIs(
            self.store.status_for(self.scope, FIRST_CANDLE),
            CandleProcessingStatus.ALREADY_PROCESSED,
        )
        self.assertIs(
            self.store.status_for(self.scope, NEXT_CANDLE),
            CandleProcessingStatus.NEW,
        )


def _scope() -> RuntimeScope:
    return RuntimeScope(
        profile="paper-main",
        market="KRW-BTC",
        execution_mode=ExecutionMode.DRY_RUN,
        strategy_id="alpha",
        strategy_version="1.2.3",
        config_digest="sha256:" + "a" * 64,
        timeframe="minutes/10",
    )


if __name__ == "__main__":
    unittest.main()

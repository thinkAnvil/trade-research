import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from common.execution_guard import (
    ExecutionGuardError,
    ExecutionGuardPhase,
    ExecutionGuardStatus,
    ExecutionGuardStore,
    MarketBlockedError,
)
from common.signal_receipt import ReceiptOutcome, SignalReceipt


class ExecutionGuardStoreTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.store = ExecutionGuardStore(self.data_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_submitting_is_written_before_result_and_blocks_market(self):
        with self.store.market_lock("KRW-BTC"):
            state = self.store.ensure_initialized("KRW-BTC")
            self.assertEqual(state.status, ExecutionGuardStatus.CLEAR)

            self.store.mark_submitting(
                market="KRW-BTC",
                decision_id="decision-1",
                request_id="request-1",
                request_body_sha256="a" * 64,
            )
            with self.assertRaises(MarketBlockedError):
                self.store.assert_clear("KRW-BTC")

        reloaded = ExecutionGuardStore(self.data_dir).read("KRW-BTC")
        self.assertEqual(reloaded.status, ExecutionGuardStatus.UNRESOLVED)
        self.assertEqual(reloaded.phase, ExecutionGuardPhase.SUBMITTING)

    def test_unresolved_receipt_stays_latched_after_restart(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self.store.mark_submitting(
                market="KRW-BTC",
                decision_id="decision-1",
                request_id="request-1",
                request_body_sha256="a" * 64,
            )
            self.store.finish(_receipt(ReceiptOutcome.UNRESOLVED))

        reloaded = ExecutionGuardStore(self.data_dir).read("KRW-BTC")
        self.assertEqual(reloaded.status, ExecutionGuardStatus.UNRESOLVED)
        self.assertEqual(reloaded.phase, ExecutionGuardPhase.RESULT_UNKNOWN)
        self.assertEqual(reloaded.error_code, "transport_error")

    def test_confirmed_receipt_clears_submitting_guard(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self.store.mark_submitting(
                market="KRW-BTC",
                decision_id="decision-1",
                request_id="request-1",
                request_body_sha256="a" * 64,
            )
            self.store.finish(_receipt(ReceiptOutcome.CONFIRMED_FILLED))

        state = self.store.read("KRW-BTC")
        self.assertEqual(state.status, ExecutionGuardStatus.CLEAR)
        self.assertEqual(state.phase, ExecutionGuardPhase.IDLE)

    def test_missing_or_corrupt_initialized_state_is_fail_closed(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")

        self.store.state_path("KRW-BTC").unlink()
        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")

        self.store.state_path("KRW-BTC").write_text("{broken", encoding="utf-8")
        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")

    def test_markets_are_isolated(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self.store.mark_submitting(
                market="KRW-BTC",
                decision_id="decision-btc",
                request_id="request-btc",
                request_body_sha256="b" * 64,
            )
        with self.store.market_lock("KRW-ETH"):
            eth = self.store.assert_clear("KRW-ETH")

        self.assertEqual(self.store.read("KRW-BTC").status, ExecutionGuardStatus.UNRESOLVED)
        self.assertEqual(eth.status, ExecutionGuardStatus.CLEAR)

    def test_wrong_state_schema_or_market_is_fail_closed(self):
        path = self.store.state_path("KRW-BTC")
        path.write_text(json.dumps({
            "schemaVersion": 2,
            "market": "KRW-ETH",
            "status": "CLEAR",
            "phase": "IDLE",
            "updatedAt": "2026-07-20T00:00:00Z",
        }), encoding="utf-8")

        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")


def _receipt(outcome: ReceiptOutcome) -> SignalReceipt:
    return SignalReceipt(
        receipt_schema_version=1,
        outcome=outcome,
        market="KRW-BTC",
        action="BUY",
        decision_id="decision-1",
        request_id="request-1",
        request_body_sha256="a" * 64,
        received_at=datetime.now(timezone.utc),
        http_status=None if outcome is ReceiptOutcome.UNRESOLVED else 200,
        error_code="transport_error" if outcome is ReceiptOutcome.UNRESOLVED else None,
        error_reason="trade-core request failed" if outcome is ReceiptOutcome.UNRESOLVED else None,
    )


if __name__ == "__main__":
    unittest.main()

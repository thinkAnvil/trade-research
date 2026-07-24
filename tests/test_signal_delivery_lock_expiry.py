import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from common.signal_client import (
    EXECUTION_MODE_ENV,
    EXECUTION_PROFILE_ENV,
    SIGNAL_SECRET_ENV,
)
from tests.legacy_signal_client_test_adapter import (
    send_signal_v2_contract_test_adapter,
)
from common.signal_outbox import OutboxStatus, SignalOutbox
from common.signal_receipt import ReceiptOutcome


BEFORE_EXPIRY = datetime(2026, 7, 23, 0, 0, 59, tzinfo=timezone.utc)
AT_EXPIRY = datetime(2026, 7, 23, 0, 1, 0, tzinfo=timezone.utc)


class SignalDeliveryLockExpiryTest(unittest.TestCase):

    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    @patch(
        "common.signal_sender_v2._utc_whole_second",
        side_effect=(BEFORE_EXPIRY, AT_EXPIRY),
    )
    def test_waiting_past_expiry_is_rechecked_after_delivery_lock(
        self,
        clock,
        post,
        record_signal,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outbox_path = root / "outbox.sqlite3"
            with patch.dict(os.environ, {
                SIGNAL_SECRET_ENV: "test-secret",
                EXECUTION_PROFILE_ENV: "test-btc",
                EXECUTION_MODE_ENV: "DRY_RUN",
            }):
                receipt = send_signal_v2_contract_test_adapter(
                    "KRW-BTC",
                    "BUY",
                    execution_state_dir=root / "state",
                    outbox_path=outbox_path,
                    strategy_id="avg_rsi",
                    strategy_version="2.0.0",
                    config_digest="sha256:" + "a" * 64,
                    timeframe="minutes/5",
                    closed_candle_at="2026-07-23T00:00:00Z",
                    decision_at="2026-07-23T00:00:20Z",
                    expires_at="2026-07-23T00:01:00Z",
                    reason_code="entry_signal",
                )

            self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER)
            self.assertEqual(receipt.error_code, "signal_expired")
            post.assert_not_called()
            entry = SignalOutbox(outbox_path).get(receipt.request_id)
            self.assertEqual(entry.status, OutboxStatus.EXPIRED_UNSENT)
            self.assertEqual(entry.attempt_count, 0)
            self.assertEqual(clock.call_count, 2)


if __name__ == "__main__":
    unittest.main()


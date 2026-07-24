import hashlib
import json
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
from common.signal_contract import build_signal_v2
from common.signal_outbox import OutboxStatus, SignalOutbox
from common.signal_receipt import ReceiptOutcome


NOW = datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc)
CONFIG_DIGEST = "sha256:" + "a" * 64


class SignalOutboxIsolationTest(unittest.TestCase):

    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_sending_one_delivery_never_recovers_another_in_flight_delivery(
        self,
        post,
        record_signal,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outbox_path = root / "outbox.sqlite3"
            other = _envelope(closed_candle_at="2026-07-22T23:55:00Z")
            outbox = SignalOutbox(outbox_path, clock=lambda: NOW)
            outbox.prepare(other, now=NOW)
            outbox.claim_for_attempt(other.delivery_id, now=NOW)
            post.side_effect = _filled_response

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
                    now=NOW,
                    **_identity_args("2026-07-23T00:00:00Z"),
                )

            self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_FILLED)
            untouched = SignalOutbox(outbox_path).get(other.delivery_id)
            self.assertEqual(untouched.status, OutboxStatus.IN_FLIGHT)
            self.assertEqual(untouched.attempt_count, 1)
            attempt = SignalOutbox(outbox_path).list_attempts(other.delivery_id)[0]
            self.assertIsNone(attempt.completed_at)
            self.assertEqual(attempt.outcome, OutboxStatus.IN_FLIGHT.value)


def _identity_args(closed_candle_at: str) -> dict:
    return {
        "strategy_id": "avg_rsi",
        "strategy_version": "2.0.0",
        "config_digest": CONFIG_DIGEST,
        "timeframe": "minutes/5",
        "closed_candle_at": closed_candle_at,
        "decision_at": "2026-07-23T00:00:20Z",
        "expires_at": "2026-07-23T00:04:59Z",
        "reason_code": "entry_signal",
    }


def _envelope(*, closed_candle_at: str):
    # This row intentionally represents a different decision/delivery that a
    # separate process may still own.  Its window stays valid at NOW.
    return build_signal_v2(
        profile="test-btc",
        execution_mode="DRY_RUN",
        market="KRW-BTC",
        action="BUY",
        strategy_id="avg_rsi",
        strategy_version="2.0.0",
        config_digest=CONFIG_DIGEST,
        timeframe="minutes/60",
        closed_candle_at=closed_candle_at,
        decision_at="2026-07-23T00:00:10Z",
        expires_at="2026-07-23T00:30:00Z",
        reason_code="entry_signal",
    )


def _filled_response(*args, **kwargs):
    data = kwargs["data"]
    payload = json.loads(data)
    return _FakeResponse(200, {
        "schemaVersion": 2,
        "executed": True,
        "submittedNow": True,
        "replayed": False,
        "reconciliationRequired": False,
        "decisionId": payload["decisionId"],
        "deliveryId": payload["deliveryId"],
        "correlationId": payload["deliveryId"],
        "requestBodySha256": hashlib.sha256(data).hexdigest(),
        "orderId": "order-current",
        "side": "BUY",
        "status": "FILLED",
        "dryRun": True,
        "reason": "order executed",
        "code": "order_executed",
    })


class _FakeResponse:

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


if __name__ == "__main__":
    unittest.main()


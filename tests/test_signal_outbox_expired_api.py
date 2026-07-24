import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from common.signal_contract import build_signal_v2
from common.signal_outbox import OutboxExpiredUnsent, OutboxStatus, SignalOutbox


class SignalOutboxExpiredApiTest(unittest.TestCase):

    def test_already_expired_prepared_entry_raises_stable_expired_error_on_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            now = datetime(2026, 7, 23, 0, 5, tzinfo=timezone.utc)
            envelope = build_signal_v2(
                profile="test-btc",
                execution_mode="DRY_RUN",
                market="KRW-BTC",
                action="BUY",
                strategy_id="avg_rsi",
                strategy_version="2.0.0",
                config_digest="sha256:" + "a" * 64,
                timeframe="minutes/5",
                closed_candle_at="2026-07-23T00:00:00Z",
                decision_at="2026-07-23T00:00:20Z",
                expires_at="2026-07-23T00:04:59Z",
                reason_code="entry_signal",
            )
            outbox = SignalOutbox(Path(directory) / "outbox.sqlite3", clock=lambda: now)
            prepared = outbox.prepare(envelope, now=now)

            self.assertEqual(prepared.status, OutboxStatus.EXPIRED_UNSENT)
            with self.assertRaises(OutboxExpiredUnsent) as caught:
                outbox.claim_for_attempt(envelope.delivery_id, now=now)

            self.assertEqual(caught.exception.code, "signal_expired")
            stored = outbox.get(envelope.delivery_id)
            self.assertEqual(stored.status, OutboxStatus.EXPIRED_UNSENT)
            self.assertEqual(stored.attempt_count, 0)


if __name__ == "__main__":
    unittest.main()


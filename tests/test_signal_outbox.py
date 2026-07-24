from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common.signal_contract import build_signal_v2
from common.signal_outbox import (
    OutboxCorruptionError,
    OutboxExpiredUnsent,
    OutboxStateError,
    OutboxStatus,
    PayloadBindingConflict,
    SignalOutbox,
)


class FixedClock:

    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class SignalOutboxTest(unittest.TestCase):

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "signal-outbox.sqlite3"
        self.closed = datetime(2026, 7, 23, 0, 5, tzinfo=timezone.utc)
        self.clock = FixedClock(self.closed + timedelta(seconds=10))
        self.store = SignalOutbox(self.database_path, clock=self.clock)
        self.envelope = self._envelope()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_database_uses_wal_full_sync_and_foreign_keys(self):
        pragmas = self.store.database_pragmas()

        self.assertEqual(str(pragmas["journal_mode"]).lower(), "wal")
        self.assertEqual(pragmas["synchronous"], 2)
        self.assertEqual(pragmas["foreign_keys"], 1)
        self.assertEqual(pragmas["user_version"], 1)

    def test_prepare_is_idempotent_for_same_exact_body_and_binds_conflicts(self):
        first = self.store.prepare(self.envelope)
        second = self.store.prepare(self.envelope)

        self.assertEqual(first, second)
        self.assertEqual(first.status, OutboxStatus.PREPARED)
        self.assertEqual(first.attempt_count, 0)
        self.assertEqual(first.body, self.envelope.body)

        conflicting = self._envelope(action="SELL", reason_code="fixture_sell")
        self.assertEqual(conflicting.delivery_id, self.envelope.delivery_id)
        self.assertNotEqual(conflicting.request_body_sha256, self.envelope.request_body_sha256)
        with self.assertRaises(PayloadBindingConflict) as raised:
            self.store.prepare(conflicting)
        self.assertEqual(raised.exception.code, "idempotency_payload_conflict")

    def test_claim_commits_in_flight_and_attempt_before_transport_seam_returns(self):
        self.store.prepare(self.envelope)

        dispatch = self.store.claim_for_attempt(self.envelope.delivery_id)

        persisted = SignalOutbox(self.database_path, clock=self.clock).get(
            self.envelope.delivery_id
        )
        attempts = self.store.list_attempts(self.envelope.delivery_id)
        self.assertEqual(persisted.status, OutboxStatus.IN_FLIGHT)
        self.assertEqual(persisted.attempt_count, 1)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0].outcome, OutboxStatus.IN_FLIGHT.value)
        self.assertIsNone(attempts[0].completed_at)
        self.assertEqual(dispatch.body, self.envelope.body)
        self.assertEqual(dispatch.body_sha256, self.envelope.request_body_sha256)
        with self.assertRaises(OutboxStateError):
            self.store.claim_for_attempt(self.envelope.delivery_id)

    def test_crash_reopen_marks_in_flight_unresolved_and_reuses_exact_body(self):
        self.store.prepare(self.envelope)
        first = self.store.claim_for_attempt(self.envelope.delivery_id)

        reopened = SignalOutbox(self.database_path, clock=self.clock)
        pending = reopened.recover_pending()

        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].status, OutboxStatus.UNRESOLVED)
        self.assertEqual(pending[0].last_error_code, "process_restarted")
        first_attempt = reopened.list_attempts(self.envelope.delivery_id)[0]
        self.assertEqual(first_attempt.outcome, OutboxStatus.UNRESOLVED.value)
        self.assertEqual(first_attempt.error_code, "process_restarted")

        retry = reopened.claim_for_attempt(self.envelope.delivery_id)
        self.assertEqual(retry.attempt_number, 2)
        self.assertEqual(retry.body, first.body)
        self.assertEqual(retry.body_sha256, first.body_sha256)

    def test_unsent_expiry_and_attempted_unresolved_expiry_are_distinct(self):
        unsent = self._envelope(profile="btc-unsent")
        attempted = self._envelope(profile="btc-attempted")
        self.store.prepare(unsent)
        self.store.prepare(attempted)
        self.store.claim_for_attempt(attempted.delivery_id)

        self.clock.value = self.closed + timedelta(minutes=10)
        reopened = SignalOutbox(self.database_path, clock=self.clock)
        pending = reopened.recover_pending()

        self.assertEqual(reopened.get(unsent.delivery_id).status, OutboxStatus.EXPIRED_UNSENT)
        attempted_entry = reopened.get(attempted.delivery_id)
        self.assertEqual(attempted_entry.status, OutboxStatus.UNRESOLVED)
        self.assertIn(attempted.delivery_id, {entry.delivery_id for entry in pending})
        self.assertNotIn(unsent.delivery_id, {entry.delivery_id for entry in pending})

        retry = reopened.claim_for_attempt(attempted.delivery_id)
        self.assertEqual(retry.attempt_number, 2)
        self.assertEqual(retry.body, attempted.body)

    def test_claim_of_expired_never_attempted_item_commits_terminal_state(self):
        self.store.prepare(self.envelope)
        self.clock.value = self.envelope.expires_at

        with self.assertRaises(OutboxExpiredUnsent):
            self.store.claim_for_attempt(self.envelope.delivery_id)

        entry = self.store.get(self.envelope.delivery_id)
        self.assertEqual(entry.status, OutboxStatus.EXPIRED_UNSENT)
        self.assertEqual(entry.attempt_count, 0)
        self.assertEqual(self.store.list_attempts(self.envelope.delivery_id), ())

    def test_timeout_attempt_and_terminal_receipt_are_durably_audited(self):
        self.store.prepare(self.envelope)
        first = self.store.claim_for_attempt(self.envelope.delivery_id)
        unresolved = self.store.record_unresolved(
            self.envelope.delivery_id,
            first.attempt_number,
            error_code="transport_error",
            error_reason="response timeout",
        )
        self.assertEqual(unresolved.status, OutboxStatus.UNRESOLVED)

        second = self.store.claim_for_attempt(self.envelope.delivery_id)
        receipt = {
            "schemaVersion": 2,
            "code": "signal_expired",
            "replayed": False,
        }
        acknowledged = self.store.acknowledge(
            self.envelope.delivery_id,
            second.attempt_number,
            receipt_code="signal_expired",
            receipt=receipt,
        )

        self.assertEqual(acknowledged.status, OutboxStatus.ACKNOWLEDGED)
        self.assertEqual(acknowledged.attempt_count, 2)
        expected_receipt = json.dumps(
            receipt, ensure_ascii=True, allow_nan=False,
            separators=(",", ":"), sort_keys=True,
        ).encode("utf-8")
        self.assertEqual(acknowledged.receipt_body, expected_receipt)
        self.assertEqual(
            acknowledged.receipt_sha256,
            hashlib.sha256(expected_receipt).hexdigest(),
        )
        attempts = self.store.list_attempts(self.envelope.delivery_id)
        self.assertEqual(
            [attempt.outcome for attempt in attempts],
            [OutboxStatus.UNRESOLVED.value, OutboxStatus.ACKNOWLEDGED.value],
        )
        with self.assertRaises(OutboxStateError):
            self.store.claim_for_attempt(self.envelope.delivery_id)

    def test_concurrent_same_body_has_one_row_and_different_body_conflicts(self):
        barrier = threading.Barrier(8)

        def prepare_same(_index: int):
            barrier.wait()
            return self.store.prepare(self.envelope)

        with ThreadPoolExecutor(max_workers=8) as executor:
            entries = list(executor.map(prepare_same, range(8)))

        self.assertEqual({entry.delivery_id for entry in entries}, {self.envelope.delivery_id})
        self.assertEqual(len(self.store.list_by_status(OutboxStatus.PREPARED)), 1)

        other_database = Path(self.temp_dir.name) / "binding-race.sqlite3"
        other_store = SignalOutbox(other_database, clock=self.clock)
        conflicting = self._envelope(action="SELL", reason_code="fixture_sell")
        race = threading.Barrier(2)

        def prepare_racing(envelope):
            race.wait()
            try:
                other_store.prepare(envelope)
                return "prepared"
            except PayloadBindingConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(prepare_racing, (self.envelope, conflicting)))

        self.assertCountEqual(results, ["prepared", "conflict"])

    def test_digest_corruption_fails_closed_after_reopen(self):
        self.store.prepare(self.envelope)
        connection = sqlite3.connect(self.database_path)
        try:
            connection.execute(
                "UPDATE signal_outbox SET body = ? WHERE delivery_id = ?",
                (sqlite3.Binary(self.envelope.body + b" "), self.envelope.delivery_id),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaises(OutboxCorruptionError):
            SignalOutbox(self.database_path, clock=self.clock).get(self.envelope.delivery_id)

    def _envelope(self, **changes):
        values = {
            "profile": "btc",
            "execution_mode": "DRY_RUN",
            "market": "KRW-BTC",
            "action": "BUY",
            "strategy_id": "fixture_cross",
            "strategy_version": "1.2.3",
            "config_digest": (
                "sha256:0123456789abcdef0123456789abcdef"
                "0123456789abcdef0123456789abcdef"
            ),
            "timeframe": "minutes/5",
            "closed_candle_at": self.closed,
            "decision_at": self.closed + timedelta(seconds=1),
            "expires_at": self.closed + timedelta(seconds=61),
            "reason_code": "fixture_buy",
        }
        values.update(changes)
        return build_signal_v2(**values)


if __name__ == "__main__":
    unittest.main()

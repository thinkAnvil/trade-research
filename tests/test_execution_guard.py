import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from common.execution_guard import (
    EXECUTION_GUARD_SCHEMA_VERSION,
    EXECUTION_GUARD_STATE_FIELDS,
    LEGACY_EXECUTION_GUARD_STATE_FIELDS,
    ExecutionGuardError,
    ExecutionGuardMismatchError,
    ExecutionGuardPhase,
    ExecutionGuardStatus,
    ExecutionGuardStore,
    MarketBlockedError,
)
from common.signal_receipt import (
    CoreOrderStatus,
    CoreSignalResponse,
    ReceiptOutcome,
    SignalReceipt,
)


class ExecutionGuardStoreTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.store = ExecutionGuardStore(self.data_dir)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_submitting_scope_is_durable_and_blocks_after_restart(self):
        with self.store.market_lock("KRW-BTC"):
            self.assertEqual(
                self.store.ensure_initialized("KRW-BTC").status,
                ExecutionGuardStatus.CLEAR,
            )
            self._mark()
            with self.assertRaises(MarketBlockedError):
                self.store.assert_clear("KRW-BTC")

        reloaded = ExecutionGuardStore(self.data_dir).read("KRW-BTC")
        self.assertEqual(reloaded.schema_version, EXECUTION_GUARD_SCHEMA_VERSION)
        self.assertEqual(reloaded.status, ExecutionGuardStatus.UNRESOLVED)
        self.assertEqual(reloaded.phase, ExecutionGuardPhase.SUBMITTING)
        self.assertEqual(reloaded.action, "BUY")
        self.assertEqual(reloaded.profile, "test-btc")
        self.assertEqual(reloaded.mode, "DRY_RUN")
        self.assertEqual(reloaded.request_id, "request-1")
        self.assertEqual(
            reloaded.client_identifier,
            "tc-19f1064b619d49d35392eac7261cd7266c720671",
        )

    def test_unresolved_receipt_stays_latched_after_restart(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self._mark()
            self.store.finish(_receipt(ReceiptOutcome.UNRESOLVED))

        reloaded = ExecutionGuardStore(self.data_dir).read("KRW-BTC")
        self.assertEqual(reloaded.status, ExecutionGuardStatus.UNRESOLVED)
        self.assertEqual(reloaded.phase, ExecutionGuardPhase.RESULT_UNKNOWN)
        self.assertEqual(reloaded.error_code, "transport_error")
        self.assertEqual(reloaded.action, "BUY")
        self.assertEqual(reloaded.profile, "test-btc")

    def test_confirmed_fill_blocks_until_exact_state_commit_ack(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self._mark()
            filled = self.store.finish(_receipt(ReceiptOutcome.CONFIRMED_FILLED))

        self.assertEqual(filled.status, ExecutionGuardStatus.RESOLVED_FILLED)
        self.assertEqual(filled.phase, ExecutionGuardPhase.AWAITING_STATE_COMMIT)
        with self.assertRaises(MarketBlockedError):
            ExecutionGuardStore(self.data_dir).assert_clear("KRW-BTC")
        with self.assertRaises(ExecutionGuardMismatchError):
            self.store.acknowledge_state_commit(
                market="KRW-BTC",
                decision_id="wrong-decision",
                action="BUY",
            )
        with self.assertRaises(ExecutionGuardMismatchError):
            self.store.acknowledge_state_commit(
                market="KRW-BTC",
                decision_id="decision-1",
                action="SELL",
            )

        cleared = self.store.acknowledge_state_commit(
            market="KRW-BTC",
            decision_id="decision-1",
            action="BUY",
        )

        self.assertEqual(cleared.status, ExecutionGuardStatus.CLEAR)
        self.assertEqual(cleared.phase, ExecutionGuardPhase.IDLE)
        self.assertIsNotNone(cleared.state_commit_acknowledged_at)

    def test_zero_fill_or_no_order_receipt_clears_guard(self):
        for outcome in (
            ReceiptOutcome.CONFIRMED_NO_FILL,
            ReceiptOutcome.CONFIRMED_NO_ORDER,
        ):
            with self.subTest(outcome=outcome):
                directory = self.data_dir / outcome.value
                store = ExecutionGuardStore(directory)
                with store.market_lock("KRW-BTC"):
                    store.ensure_initialized("KRW-BTC")
                    self._mark(store=store)
                    state = store.finish(_receipt(outcome))
                self.assertEqual(state.status, ExecutionGuardStatus.CLEAR)

    def test_only_v1_clear_state_is_migrated(self):
        clear_payload = _legacy_clear_payload()
        self.store.state_path("KRW-BTC").write_text(
            json.dumps(clear_payload),
            encoding="utf-8",
        )

        migrated = self.store.read("KRW-BTC")

        self.assertEqual(migrated.schema_version, 2)
        persisted = json.loads(
            self.store.state_path("KRW-BTC").read_text(encoding="utf-8")
        )
        self.assertEqual(persisted["schemaVersion"], 2)
        self.assertEqual(set(persisted), EXECUTION_GUARD_STATE_FIELDS)
        self.assertTrue(all(
            persisted[field] is None
            for field in EXECUTION_GUARD_STATE_FIELDS
            - {"schemaVersion", "market", "status", "phase", "updatedAt"}
        ))

        for status, phase in (
            ("UNRESOLVED", "RESULT_UNKNOWN"),
            ("RESOLVED_PARTIAL", "RESULT_KNOWN_PARTIAL"),
        ):
            with self.subTest(status=status):
                path = self.store.state_path("KRW-ETH")
                path.write_text(
                    json.dumps({
                        **clear_payload,
                        "market": "KRW-ETH",
                        "status": status,
                        "phase": phase,
                    }),
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(
                    ExecutionGuardError,
                    "legacy non-clear",
                ):
                    self.store.read("KRW-ETH")

    def test_v1_and_v2_state_field_sets_are_exact(self):
        legacy = _legacy_clear_payload()
        self.assertEqual(set(legacy), LEGACY_EXECUTION_GUARD_STATE_FIELDS)
        for field in legacy:
            with self.subTest(schema="v1", missing=field):
                payload = dict(legacy)
                payload.pop(field)
                self.store.state_path("KRW-BTC").write_text(
                    json.dumps(payload), encoding="utf-8"
                )
                with self.assertRaises(ExecutionGuardError):
                    self.store.read("KRW-BTC")
        with self.subTest(schema="v1", unknown=True):
            self.store.state_path("KRW-BTC").write_text(
                json.dumps({**legacy, "unknownField": True}), encoding="utf-8"
            )
            with self.assertRaises(ExecutionGuardError):
                self.store.read("KRW-BTC")

        self.store.state_path("KRW-BTC").unlink(missing_ok=True)
        current = self.store.ensure_initialized("KRW-BTC")
        self.assertEqual(current.status, ExecutionGuardStatus.CLEAR)
        path = self.store.state_path("KRW-BTC")
        v2 = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(set(v2), EXECUTION_GUARD_STATE_FIELDS)
        for field in v2:
            with self.subTest(schema="v2", missing=field):
                payload = dict(v2)
                payload.pop(field)
                path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ExecutionGuardError):
                    self.store.read("KRW-BTC")
        with self.subTest(schema="v2", unknown=True):
            path.write_text(
                json.dumps({**v2, "unknownField": True}), encoding="utf-8"
            )
            with self.assertRaises(ExecutionGuardError):
                self.store.read("KRW-BTC")

    def test_state_rejects_duplicate_fields_invalid_timestamps_and_http_status(self):
        self.store.ensure_initialized("KRW-BTC")
        path = self.store.state_path("KRW-BTC")
        base = json.loads(path.read_text(encoding="utf-8"))

        duplicate = json.dumps(base).replace(
            '"market": "KRW-BTC"',
            '"market": "KRW-BTC", "market": "KRW-BTC"',
            1,
        )
        path.write_text(duplicate, encoding="utf-8")
        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")

        for field in (
            "updatedAt", "receivedAt", "resultAsOf", "reconciledAt",
            "stateCommitAcknowledgedAt",
        ):
            for value in ("not-a-time", "2026-07-23T00:00:00", 123):
                with self.subTest(field=field, value=value):
                    path.write_text(
                        json.dumps({**base, field: value}), encoding="utf-8"
                    )
                    with self.assertRaises(ExecutionGuardError):
                        self.store.read("KRW-BTC")

        for value in (True, 99, 600, "200"):
            with self.subTest(http_status=value):
                path.write_text(
                    json.dumps({**base, "httpStatus": value}), encoding="utf-8"
                )
                with self.assertRaises(ExecutionGuardError):
                    self.store.read("KRW-BTC")

    def test_scope_less_v2_blocked_state_is_rejected(self):
        self.store.state_path("KRW-BTC").write_text(
            json.dumps({
                "schemaVersion": 2,
                "market": "KRW-BTC",
                "status": "UNRESOLVED",
                "phase": "RESULT_UNKNOWN",
                "updatedAt": "2026-07-20T00:00:00Z",
                "action": "BUY",
                "decisionId": "decision-1",
                "requestId": "request-1",
                "requestBodySha256": "a" * 64,
            }),
            encoding="utf-8",
        )

        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")

    def test_v2_blocked_state_rejects_client_identifier_not_derived_from_request(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self._mark()
        payload = json.loads(
            self.store.state_path("KRW-BTC").read_text(encoding="utf-8")
        )
        payload["clientIdentifier"] = "tc-wrong"
        self.store.state_path("KRW-BTC").write_text(
            json.dumps(payload),
            encoding="utf-8",
        )

        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")

    def test_v2_blocked_state_rejects_noncanonical_binding_fields(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self._mark()
        original = json.loads(
            self.store.state_path("KRW-BTC").read_text(encoding="utf-8")
        )
        mutations = (
            ("market", lambda value: value.lower()),
            ("profile", lambda value: f" {value}"),
            ("action", lambda value: value.lower()),
            ("mode", lambda value: value.lower()),
            ("decisionId", lambda value: f"{value} "),
            ("requestId", lambda value: f" {value}"),
            ("clientIdentifier", lambda value: f"{value} "),
            ("requestBodySha256", lambda value: f" {value}"),
            ("orderId", lambda value: " order-1"),
            ("updatedAt", lambda value: f"{value} "),
        )
        for field, mutate in mutations:
            with self.subTest(field=field):
                payload = {**original, field: mutate(original[field])}
                self.store.state_path("KRW-BTC").write_text(
                    json.dumps(payload),
                    encoding="utf-8",
                )
                with self.assertRaises(ExecutionGuardError):
                    self.store.read("KRW-BTC")

    def test_missing_or_corrupt_initialized_state_is_fail_closed(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")

        self.store.state_path("KRW-BTC").unlink()
        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")

        self.store.state_path("KRW-BTC").write_text("{broken", encoding="utf-8")
        with self.assertRaises(ExecutionGuardError):
            self.store.read("KRW-BTC")

    def test_market_case_and_whitespace_share_one_durable_lock(self):
        lower_with_space = "  krw-btc  "
        with self.store.market_lock(lower_with_space):
            initialized = self.store.ensure_initialized(lower_with_space)
            submitted = self.store.mark_submitting(
                market=lower_with_space,
                action="BUY",
                decision_id="decision-1",
                request_id="request-1",
                request_body_sha256="a" * 64,
                profile="test-btc",
                mode="DRY_RUN",
            )

        self.assertEqual(initialized.market, "KRW-BTC")
        self.assertEqual(submitted.market, "KRW-BTC")
        self.assertEqual(
            self.store.state_path(lower_with_space),
            self.store.state_path("KRW-BTC"),
        )
        self.assertEqual(
            self.store.lock_path(lower_with_space),
            self.store.lock_path("KRW-BTC"),
        )
        self.assertEqual(
            self.store.marker_path(lower_with_space),
            self.store.marker_path("KRW-BTC"),
        )
        self.assertEqual(
            list(self.data_dir.glob("execution_state_*.json")),
            [self.store.state_path("KRW-BTC")],
        )
        with self.store.market_lock("KRW-BTC"):
            with self.assertRaises(MarketBlockedError):
                self.store.assert_clear("KRW-BTC")
        with self.assertRaises(ExecutionGuardError):
            self.store.state_path("   ")

    def test_markets_are_isolated(self):
        with self.store.market_lock("KRW-BTC"):
            self.store.ensure_initialized("KRW-BTC")
            self._mark()
        with self.store.market_lock("KRW-ETH"):
            eth = self.store.assert_clear("KRW-ETH")

        self.assertEqual(
            self.store.read("KRW-BTC").status,
            ExecutionGuardStatus.UNRESOLVED,
        )
        self.assertEqual(eth.status, ExecutionGuardStatus.CLEAR)

    def _mark(self, *, store=None):
        (store or self.store).mark_submitting(
            market="KRW-BTC",
            action="BUY",
            decision_id="decision-1",
            request_id="request-1",
            request_body_sha256="a" * 64,
            profile="test-btc",
            mode="DRY_RUN",
        )


def _legacy_clear_payload() -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "market": "KRW-BTC",
        "status": "CLEAR",
        "phase": "IDLE",
        "updatedAt": "2026-07-20T00:00:00Z",
        "decisionId": None,
        "requestId": None,
        "requestBodySha256": None,
        "receivedAt": None,
        "httpStatus": None,
        "outcome": None,
        "orderId": None,
        "orderStatus": None,
        "responseCode": None,
        "errorCode": None,
    }


def _receipt(outcome: ReceiptOutcome) -> SignalReceipt:
    core = None
    if outcome in {
        ReceiptOutcome.CONFIRMED_FILLED,
        ReceiptOutcome.CONFIRMED_NO_FILL,
    }:
        status = (
            CoreOrderStatus.FILLED
            if outcome is ReceiptOutcome.CONFIRMED_FILLED
            else CoreOrderStatus.CANCELLED
        )
        core = CoreSignalResponse(
            schema_version=2,
            executed=outcome is ReceiptOutcome.CONFIRMED_FILLED,
            submitted_now=True,
            replayed=False,
            reconciliation_required=False,
            decision_id="decision-1",
            delivery_id="request-1",
            correlation_id="request-1",
            request_body_sha256="a" * 64,
            order_id="order-1",
            side="BUY",
            status=status,
            dry_run=True,
            reason="test",
            code="order_executed",
            raw_fields={},
            extra_fields={},
        )
    return SignalReceipt(
        receipt_schema_version=2,
        outcome=outcome,
        market="KRW-BTC",
        action="BUY",
        decision_id="decision-1",
        request_id="request-1",
        request_body_sha256="a" * 64,
        received_at=datetime.now(timezone.utc),
        http_status=None if outcome is ReceiptOutcome.UNRESOLVED else 200,
        core_response=core,
        error_code=(
            "transport_error"
            if outcome is ReceiptOutcome.UNRESOLVED
            else None
        ),
        error_reason=(
            "trade-core request failed"
            if outcome is ReceiptOutcome.UNRESOLVED
            else None
        ),
    )


if __name__ == "__main__":
    unittest.main()

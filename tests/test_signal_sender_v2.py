import hashlib
import hmac
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import requests

from common.execution_guard import (
    ExecutionGuardPhase,
    ExecutionGuardStatus,
    ExecutionGuardStore,
)
from common.signal_client import (
    EXECUTION_MODE_ENV,
    EXECUTION_PROFILE_ENV,
    SIGNAL_SECRET_ENV,
)
from tests.legacy_signal_client_test_adapter import (
    send_signal_v2_contract_test_adapter,
)
from common.signal_contract import build_client_identifier, build_signal_v2
from common.signal_outbox import OutboxStatus, SignalOutbox
from common.signal_receipt import ReceiptOutcome
from common.signal_sender_v2 import (
    DEFAULT_SIGNAL_OUTBOX_PATH,
    SIGNAL_OUTBOX_PATH_ENV,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    recover_guarded_delivery_v2,
)


NOW = datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc)
CONFIG_DIGEST = "sha256:" + "a" * 64


class SignalSenderV2Test(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.state_dir = self.root / "state"
        self.outbox_path = self.root / "outbox.sqlite3"
        self.environment = patch.dict(os.environ, {
            SIGNAL_SECRET_ENV: "test-secret",
            EXECUTION_PROFILE_ENV: "test-btc",
            EXECUTION_MODE_ENV: "DRY_RUN",
        })
        self.environment.start()
        self.record = patch("common.signal_client._record_signal")
        self.record.start()

    def tearDown(self):
        self.record.stop()
        self.environment.stop()
        self.temp_dir.cleanup()

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_actual_client_sends_exact_v2_body_and_uses_delivery_identity(self, post):
        post.side_effect = _core_filled_response

        receipt = self._send(post)

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        body = post.call_args.kwargs["data"]
        payload = json.loads(body)
        self.assertEqual(set(payload), {
            "schemaVersion", "identityVersion", "profile", "executionMode",
            "market", "action", "strategyId", "strategyVersion",
            "configDigest", "timeframe", "closedCandleAt", "decisionAt",
            "expiresAt", "decisionId", "deliveryId", "reasonCode",
        })
        self.assertEqual(payload["schemaVersion"], 2)
        self.assertEqual(payload["executionMode"], "DRY_RUN")
        self.assertEqual(receipt.request_id, payload["deliveryId"])
        self.assertEqual(receipt.decision_id, payload["decisionId"])
        self.assertEqual(receipt.request_body_sha256, hashlib.sha256(body).hexdigest())
        self.assertNotIn("idempotencyKey", payload)
        self.assertNotIn("state", payload)
        self.assertNotIn("conviction", payload)

        state = ExecutionGuardStore(self.state_dir).read("KRW-BTC")
        self.assertEqual(state.status, ExecutionGuardStatus.RESOLVED_FILLED)
        self.assertEqual(state.phase, ExecutionGuardPhase.AWAITING_STATE_COMMIT)
        self.assertEqual(state.request_id, payload["deliveryId"])
        self.assertEqual(
            state.client_identifier,
            build_client_identifier(payload["deliveryId"]),
        )
        entry = SignalOutbox(self.outbox_path).get(payload["deliveryId"])
        self.assertEqual(entry.status, OutboxStatus.ACKNOWLEDGED)
        self.assertEqual(entry.body, body)

    @patch("common.signal_sender_v2.time.time", side_effect=(100, 101))
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_timeout_retry_reuses_exact_body_and_refreshes_only_hmac(
        self,
        post,
        mocked_time,
    ):
        calls = []

        def timeout_then_replay(*args, **kwargs):
            calls.append((kwargs["data"], dict(kwargs["headers"])))
            if len(calls) == 1:
                raise requests.exceptions.Timeout("private endpoint")
            return _core_filled_response(*args, replayed=True, **kwargs)

        post.side_effect = timeout_then_replay

        first = self._send(post)
        second = self._send(post)

        self.assertEqual(first.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertEqual(second.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertEqual(
            json.loads(calls[0][0])["deliveryId"],
            json.loads(calls[1][0])["deliveryId"],
        )
        self.assertEqual(calls[0][1][TIMESTAMP_HEADER], "100")
        self.assertEqual(calls[1][1][TIMESTAMP_HEADER], "101")
        self.assertNotEqual(
            calls[0][1][SIGNATURE_HEADER],
            calls[1][1][SIGNATURE_HEADER],
        )
        for body, headers in calls:
            expected = hmac.new(
                b"test-secret",
                headers[TIMESTAMP_HEADER].encode("ascii") + b"." + body,
                hashlib.sha256,
            ).hexdigest()
            self.assertEqual(headers[SIGNATURE_HEADER], expected)

        delivery_id = json.loads(calls[0][0])["deliveryId"]
        entry = SignalOutbox(self.outbox_path).get(delivery_id)
        self.assertEqual(entry.status, OutboxStatus.ACKNOWLEDGED)
        self.assertEqual(entry.attempt_count, 2)
        self.assertEqual(len(SignalOutbox(self.outbox_path).list_attempts(delivery_id)), 2)

    @patch("common.signal_sender_v2.time.time", side_effect=(200, 201))
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_new_daemon_recovers_guard_request_id_as_exact_attempt_two(
        self,
        post,
        mocked_time,
    ):
        calls = []

        def timeout_then_filled(*args, **kwargs):
            calls.append((kwargs["data"], dict(kwargs["headers"])))
            if len(calls) == 1:
                raise requests.exceptions.Timeout("first daemon stopped")
            return _core_filled_response(*args, replayed=True, **kwargs)

        post.side_effect = timeout_then_filled
        first = self._send(post)
        unresolved = ExecutionGuardStore(self.state_dir).read("KRW-BTC")

        recovered = recover_guarded_delivery_v2(
            "KRW-BTC",
            "http://trade-core/api/signals",
            profile="test-btc",
            execution_mode="DRY_RUN",
            secret="test-secret",
            http_post=post,
            execution_state_dir=self.state_dir,
            outbox_path=self.outbox_path,
            now=NOW,
        )

        self.assertEqual(first.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertEqual(unresolved.request_id, first.request_id)
        self.assertTrue(recovered.binding_valid)
        self.assertEqual(
            recovered.state.status,
            ExecutionGuardStatus.RESOLVED_FILLED,
        )
        self.assertEqual(
            recovered.receipt.outcome,
            ReceiptOutcome.CONFIRMED_FILLED,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertEqual(calls[0][1][TIMESTAMP_HEADER], "200")
        self.assertEqual(calls[1][1][TIMESTAMP_HEADER], "201")
        self.assertNotEqual(
            calls[0][1][SIGNATURE_HEADER],
            calls[1][1][SIGNATURE_HEADER],
        )
        entry = SignalOutbox(self.outbox_path).get(first.request_id)
        self.assertEqual(entry.body, calls[0][0])
        self.assertEqual(entry.attempt_count, 2)
        self.assertEqual(entry.status, OutboxStatus.ACKNOWLEDGED)

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_process_restart_recovers_in_flight_and_resends_exact_body(self, post):
        envelope = _envelope()
        outbox = SignalOutbox(self.outbox_path, clock=lambda: NOW)
        outbox.prepare(envelope, now=NOW)
        first_dispatch = outbox.claim_for_attempt(envelope.delivery_id, now=NOW)
        guard = ExecutionGuardStore(self.state_dir)
        with guard.market_lock("KRW-BTC"):
            guard.mark_submitting(
                market="KRW-BTC",
                action="BUY",
                decision_id=envelope.decision_id,
                request_id=envelope.delivery_id,
                request_body_sha256=envelope.request_body_sha256,
                profile="test-btc",
                mode="DRY_RUN",
            )
        post.side_effect = _core_filled_response

        receipt = self._send(post)

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        self.assertEqual(post.call_args.kwargs["data"], first_dispatch.body)
        entry = SignalOutbox(self.outbox_path).get(envelope.delivery_id)
        self.assertEqual(entry.attempt_count, 2)
        attempts = SignalOutbox(self.outbox_path).list_attempts(envelope.delivery_id)
        self.assertEqual(attempts[0].error_code, "process_restarted")
        self.assertEqual(attempts[1].outcome, OutboxStatus.ACKNOWLEDGED.value)

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_never_attempted_expired_signal_performs_zero_http(self, post):
        args = _identity_args()
        args["expires_at"] = "2026-07-23T00:01:00Z"

        receipt = send_signal_v2_contract_test_adapter(
            "KRW-BTC",
            "BUY",
            execution_state_dir=self.state_dir,
            outbox_path=self.outbox_path,
            now=datetime(2026, 7, 23, 0, 1, 0, tzinfo=timezone.utc),
            **args,
        )

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER)
        self.assertEqual(receipt.error_code, "signal_expired")
        post.assert_not_called()
        entry = SignalOutbox(self.outbox_path).get(receipt.request_id)
        self.assertEqual(entry.status, OutboxStatus.EXPIRED_UNSENT)
        self.assertEqual(entry.attempt_count, 0)

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_outbox_unavailable_corrupt_and_payload_conflict_block_before_http(self, post):
        unavailable = self.root / "directory-not-database"
        unavailable.mkdir()
        blocked = self._send(post, outbox_path=unavailable)
        self.assertEqual(blocked.outcome, ReceiptOutcome.BLOCKED)
        self.assertEqual(blocked.error_code, "signal_outbox_unavailable")

        corrupt = self.root / "corrupt.sqlite3"
        corrupt.write_bytes(b"not a sqlite database")
        corrupted = self._send(post, outbox_path=corrupt)
        self.assertEqual(corrupted.outcome, ReceiptOutcome.BLOCKED)
        self.assertEqual(corrupted.error_code, "signal_outbox_unavailable")

        envelope = _envelope(action="BUY")
        conflict_path = self.root / "conflict.sqlite3"
        SignalOutbox(conflict_path, clock=lambda: NOW).prepare(envelope, now=NOW)
        conflicted = self._send(post, action="SELL", outbox_path=conflict_path)
        self.assertEqual(conflicted.outcome, ReceiptOutcome.BLOCKED)
        self.assertEqual(conflicted.error_code, "idempotency_payload_conflict")
        post.assert_not_called()

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_any_core_correlation_mismatch_is_unresolved(self, post):
        mutations = (
            {"decisionId": "different"},
            {"deliveryId": "different", "correlationId": "different"},
            {"correlationId": "different"},
            {"requestBodySha256": "f" * 64},
        )
        for index, mutation in enumerate(mutations):
            with self.subTest(mutation=mutation):
                directory = self.root / f"mismatch-{index}"
                outbox_path = directory / "outbox.sqlite3"
                state_dir = directory / "state"

                def mismatched(*args, **kwargs):
                    response = _core_filled_response(*args, **kwargs)
                    response._payload.update(mutation)
                    return response

                post.side_effect = mismatched
                receipt = self._send(
                    post,
                    state_dir=state_dir,
                    outbox_path=outbox_path,
                )
                self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
                self.assertEqual(receipt.error_code, "response_correlation_mismatch")
                entry = SignalOutbox(outbox_path).get(receipt.request_id)
                self.assertEqual(entry.status, OutboxStatus.UNRESOLVED)
                state = ExecutionGuardStore(state_dir).read("KRW-BTC")
                self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)
                post.reset_mock()

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_http_202_is_unresolved_and_remains_retryable(self, post):
        post.side_effect = lambda *args, **kwargs: _core_no_order_response(
            *args,
            status=202,
            code="idempotency_in_progress",
            **kwargs,
        )

        receipt = self._send(post)

        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
        entry = SignalOutbox(self.outbox_path).get(receipt.request_id)
        self.assertEqual(entry.status, OutboxStatus.UNRESOLVED)

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_minimum_notional_rejection_is_acknowledged_and_clears_sell_guard(self, post):
        post.side_effect = lambda *args, **kwargs: _core_no_order_response(
            *args,
            status=200,
            code="rejected_min_notional",
            **kwargs,
        )

        receipt = self._send(post, action="SELL")

        self.assertEqual(
            receipt.outcome,
            ReceiptOutcome.CONFIRMED_NO_ORDER,
        )
        self.assertEqual(
            receipt.core_response.code,
            "rejected_min_notional",
        )
        entry = SignalOutbox(self.outbox_path).get(receipt.request_id)
        self.assertEqual(entry.status, OutboxStatus.ACKNOWLEDGED)
        self.assertEqual(entry.receipt_code, "rejected_min_notional")
        state = ExecutionGuardStore(self.state_dir).read("KRW-BTC")
        self.assertEqual(state.status, ExecutionGuardStatus.CLEAR)
        self.assertEqual(state.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER.value)

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_terminal_4xx_409_and_410_bindings_are_acknowledged(self, post):
        cases = (
            (400, "signal_contract_invalid", ReceiptOutcome.CONFIRMED_NO_ORDER),
            (409, "idempotency_payload_conflict", ReceiptOutcome.UNRESOLVED),
            (410, "signal_expired", ReceiptOutcome.CONFIRMED_NO_ORDER),
        )
        for index, (status, code, outcome) in enumerate(cases):
            with self.subTest(status=status, code=code):
                directory = self.root / f"terminal-{index}"
                post.side_effect = lambda *args, _status=status, _code=code, **kwargs: (
                    _core_no_order_response(
                        *args,
                        status=_status,
                        code=_code,
                        **kwargs,
                    )
                )
                receipt = self._send(
                    post,
                    state_dir=directory / "state",
                    outbox_path=directory / "outbox.sqlite3",
                )
                self.assertEqual(receipt.outcome, outcome)
                entry = SignalOutbox(directory / "outbox.sqlite3").get(receipt.request_id)
                self.assertEqual(entry.status, OutboxStatus.ACKNOWLEDGED)
                post.reset_mock()

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_acknowledged_restart_returns_durable_receipt_without_http(self, post):
        post.side_effect = _core_filled_response
        first = self._send(post)
        self.assertEqual(first.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        post.reset_mock()

        second = self._send(post)

        self.assertEqual(second.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        self.assertEqual(second.request_id, first.request_id)
        post.assert_not_called()

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_legacy_or_missing_v2_identity_is_blocked_before_http(self, post):
        missing = send_signal_v2_contract_test_adapter(
            "KRW-BTC",
            "BUY",
            execution_state_dir=self.state_dir,
            outbox_path=self.outbox_path,
        )
        legacy = send_signal_v2_contract_test_adapter(
            "KRW-BTC",
            "BUY",
            idempotency_key="legacy-key",
            execution_state_dir=self.state_dir,
            outbox_path=self.outbox_path,
            **_identity_args(),
        )

        self.assertEqual(missing.outcome, ReceiptOutcome.BLOCKED)
        self.assertEqual(legacy.outcome, ReceiptOutcome.BLOCKED)
        self.assertEqual(missing.error_code, "signal_schema_upgrade_required")
        self.assertEqual(legacy.error_code, "signal_schema_upgrade_required")
        post.assert_not_called()

    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_execution_mode_defaults_to_dry_run_and_env_selects_outbox_path(self, post):
        post.side_effect = _core_filled_response
        env_outbox = self.root / "env" / "signal.sqlite3"
        with patch.dict(os.environ, {
            SIGNAL_SECRET_ENV: "test-secret",
            EXECUTION_PROFILE_ENV: "test-btc",
            SIGNAL_OUTBOX_PATH_ENV: str(env_outbox),
        }, clear=True):
            receipt = send_signal_v2_contract_test_adapter(
                "KRW-BTC",
                "BUY",
                execution_state_dir=self.state_dir,
                now=NOW,
                **_identity_args(),
            )

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        self.assertEqual(json.loads(post.call_args.kwargs["data"])["executionMode"], "DRY_RUN")
        self.assertTrue(env_outbox.exists())
        self.assertEqual(DEFAULT_SIGNAL_OUTBOX_PATH.name, "signal_outbox.sqlite3")

    def _send(
        self,
        post,
        *,
        action="BUY",
        state_dir=None,
        outbox_path=None,
    ):
        return send_signal_v2_contract_test_adapter(
            "KRW-BTC",
            action,
            "http://trade-core/api/signals",
            execution_state_dir=state_dir or self.state_dir,
            outbox_path=outbox_path or self.outbox_path,
            now=NOW,
            **_identity_args(),
        )


def _identity_args() -> dict:
    return {
        "strategy_id": "avg_rsi",
        "strategy_version": "2.0.0",
        "config_digest": CONFIG_DIGEST,
        "timeframe": "minutes/5",
        "closed_candle_at": "2026-07-23T00:00:00Z",
        "decision_at": "2026-07-23T00:00:20Z",
        "expires_at": "2026-07-23T00:04:59Z",
        "reason_code": "entry_signal",
    }


def _envelope(*, action="BUY"):
    return build_signal_v2(
        profile="test-btc",
        execution_mode="DRY_RUN",
        market="KRW-BTC",
        action=action,
        **_identity_args(),
    )


def _correlation(data: bytes) -> dict:
    payload = json.loads(data)
    return {
        "decisionId": payload["decisionId"],
        "deliveryId": payload["deliveryId"],
        "correlationId": payload["deliveryId"],
        "requestBodySha256": hashlib.sha256(data).hexdigest(),
    }


def _core_filled_response(*args, replayed=False, **kwargs):
    return _FakeResponse(200, {
        "schemaVersion": 2,
        "executed": True,
        "submittedNow": not replayed,
        "replayed": replayed,
        "reconciliationRequired": False,
        **_correlation(kwargs["data"]),
        "orderId": "order-1",
        "side": "BUY",
        "status": "FILLED",
        "dryRun": True,
        "reason": "order executed",
        "code": "order_executed",
    })


def _core_no_order_response(*args, status, code, **kwargs):
    return _FakeResponse(status, {
        "schemaVersion": 2,
        "executed": False,
        "submittedNow": False,
        "replayed": False,
        "reconciliationRequired": False,
        **_correlation(kwargs["data"]),
        "orderId": None,
        "side": None,
        "status": None,
        "dryRun": None,
        "reason": "safe public reason",
        "code": code,
    })


class _FakeResponse:

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


if __name__ == "__main__":
    unittest.main()


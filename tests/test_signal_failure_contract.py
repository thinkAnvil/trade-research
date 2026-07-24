import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import requests

from common.execution_guard import ExecutionGuardStatus, ExecutionGuardStore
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


NOW = datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc)


class SignalFailureContractTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name)
        self.scope_patcher = patch.dict(os.environ, {
            EXECUTION_PROFILE_ENV: "test-btc",
            EXECUTION_MODE_ENV: "LIVE",
        })
        self.scope_patcher.start()

    def tearDown(self):
        self.scope_patcher.stop()
        self.temp_dir.cleanup()

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_pre_order_failures_are_confirmed_no_order(self, post, record_signal):
        cases = (
            (400, "invalid_action"),
            (401, "signal_auth_invalid"),
            (502, "market_data_fetch_failed"),
            (503, "signal_auth_not_configured"),
        )
        for status, code in cases:
            with self.subTest(status=status, code=code):
                receipt = self._send(
                    post,
                    response=lambda data, s=status, c=code: _FakeResponse(
                        s,
                        _no_order(data, c),
                    ),
                    state_dir=self.state_dir / code,
                    request_id=f"request-{code}",
                )
                self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER)
                self.assertEqual(receipt.http_status, status)
        self.assertEqual(record_signal.call_count, len(cases))

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_contextual_failed_orders_are_confirmed_no_fill(self, post, record_signal):
        cases = (
            (502, "order_submit_definite_failure"),
            (502, "order_submit_failed"),
            (503, "exchange_balance_lock_unavailable"),
            (500, "internal_error"),
        )
        for status, code in cases:
            with self.subTest(status=status, code=code):
                receipt = self._send(
                    post,
                    response=lambda data, s=status, c=code: _FakeResponse(
                        s,
                        _order_response(data, status="FAILED", executed=False, code=c),
                    ),
                    state_dir=self.state_dir / code,
                    request_id=f"request-{code}",
                )
                self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_FILL)
        self.assertEqual(record_signal.call_count, len(cases))

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_pending_partial_and_cancelled_partial_are_unresolved(self, post, record_signal):
        for status in ("PENDING", "PARTIALLY_FILLED", "CANCELLED_PARTIALLY_FILLED"):
            with self.subTest(status=status):
                state_dir = self.state_dir / status
                receipt = self._send(
                    post,
                    response=lambda data, s=status: _FakeResponse(
                        200,
                        _order_response(
                            data,
                            status=s,
                            executed=True,
                            code="order_executed",
                            submitted_now=True,
                        ),
                    ),
                    state_dir=state_dir,
                    request_id=f"request-{status}",
                )
                self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
                state = ExecutionGuardStore(state_dir).read("KRW-BTC")
                self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)
                self.assertEqual(state.order_status, status)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_reconciliation_flag_overrides_other_fields(self, post, record_signal):
        receipt = self._send(
            post,
            response=lambda data: _FakeResponse(502, _order_response(
                data,
                status="PENDING",
                executed=False,
                code="order_submit_result_unknown",
                reconciliation_required=True,
            )),
            request_id="result-unknown",
        )
        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertTrue(receipt.core_response.reconciliation_required)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_existing_filled_order_is_unresolved_and_latched(self, post, record_signal):
        receipt = self._send(
            post,
            response=lambda data: _FakeResponse(200, _order_response(
                data,
                status="FILLED",
                executed=False,
                code="existing_order",
                submitted_now=False,
                reconciliation_required=True,
            )),
            request_id="existing-filled",
        )
        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertEqual(receipt.core_response.order_id, "local-order-id")
        self.assertEqual(receipt.core_response.status.value, "FILLED")
        state = ExecutionGuardStore(self.state_dir).read("KRW-BTC")
        self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_uncontextualized_internal_500_is_unresolved(self, post, record_signal):
        receipt = self._send(
            post,
            response=lambda data: _FakeResponse(500, _no_order(data, "internal_error")),
            request_id="internal-unknown",
        )
        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
        entry = SignalOutbox(self.state_dir / "signal_outbox.sqlite3").get(receipt.request_id)
        self.assertEqual(entry.status, OutboxStatus.UNRESOLVED)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_invalid_json_contract_schema_side_unknown_and_correlation_are_unresolved(
        self,
        post,
        record_signal,
    ):
        def valid(data):
            return _order_response(
                data,
                status="FILLED",
                executed=True,
                code="order_executed",
                submitted_now=True,
            )

        factories = (
            lambda data: _FakeResponse(200, ["not", "an", "object"]),
            lambda data: _MalformedJsonResponse(200),
            lambda data: _FakeResponse(200, {k: v for k, v in valid(data).items() if k != "status"}),
            lambda data: _FakeResponse(200, {**valid(data), "schemaVersion": 1}),
            lambda data: _FakeResponse(200, {**valid(data), "executed": "true"}),
            lambda data: _FakeResponse(200, {**valid(data), "side": "SELL"}),
            lambda data: _FakeResponse(200, {**valid(data), "futureField": "drift"}),
            lambda data: _FakeResponse(200, {**valid(data), "requestBodySha256": "f" * 64}),
        )
        for index, factory in enumerate(factories):
            with self.subTest(index=index):
                receipt = self._send(
                    post,
                    response=factory,
                    state_dir=self.state_dir / f"invalid-{index}",
                    request_id=f"invalid-{index}",
                )
                self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
                self.assertIsNotNone(receipt.error_code)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_timeout_is_unresolved_latches_market_and_redacts_exception(self, post, record_signal):
        def timeout(data):
            raise requests.exceptions.Timeout("private upstream URL")

        receipt = self._send(post, response=timeout, request_id="timeout")
        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertEqual(receipt.error_code, "transport_error")
        self.assertNotIn("private upstream", receipt.error_reason)
        state = ExecutionGuardStore(self.state_dir).read("KRW-BTC")
        self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)

    def _send(self, post, *, response, request_id: str, state_dir: Path | None = None):
        target = state_dir or self.state_dir
        post.side_effect = lambda *args, **kwargs: response(kwargs["data"])
        return send_signal_v2_contract_test_adapter(
            "KRW-BTC",
            "BUY",
            "http://trade-core/api/signals",
            execution_state_dir=target,
            outbox_path=target / "signal_outbox.sqlite3",
            now=NOW,
            **_identity_args(request_id),
        )


def _identity_args(seed: str) -> dict:
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    return {
        "strategy_id": "avg_rsi",
        "strategy_version": "2.0.0",
        "config_digest": "sha256:" + digest,
        "timeframe": "minutes/5",
        "closed_candle_at": "2026-07-23T00:00:00Z",
        "decision_at": "2026-07-23T00:00:20Z",
        "expires_at": "2026-07-23T00:04:59Z",
        "reason_code": "entry_signal",
    }


def _correlation(data: bytes) -> dict:
    request = json.loads(data)
    return {
        "decisionId": request["decisionId"],
        "deliveryId": request["deliveryId"],
        "correlationId": request["deliveryId"],
        "requestBodySha256": hashlib.sha256(data).hexdigest(),
    }


def _no_order(data: bytes, code: str) -> dict:
    return {
        "schemaVersion": 2,
        "executed": False,
        "submittedNow": False,
        "replayed": False,
        "reconciliationRequired": False,
        **_correlation(data),
        "orderId": None,
        "side": None,
        "status": None,
        "dryRun": None,
        "code": code,
        "reason": "safe public reason",
    }


def _order_response(
    data: bytes,
    *,
    status: str,
    executed: bool,
    code: str,
    submitted_now: bool = False,
    reconciliation_required: bool = False,
) -> dict:
    return {
        "schemaVersion": 2,
        "executed": executed,
        "submittedNow": submitted_now,
        "replayed": False,
        "reconciliationRequired": reconciliation_required,
        **_correlation(data),
        "orderId": "local-order-id",
        "side": "BUY",
        "status": status,
        "dryRun": False,
        "code": code,
        "reason": "safe public reason",
    }


class _FakeResponse:

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _MalformedJsonResponse:

    def __init__(self, status_code):
        self.status_code = status_code

    def json(self):
        raise ValueError("invalid JSON containing a private body")


if __name__ == "__main__":
    unittest.main()


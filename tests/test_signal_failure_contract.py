import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from common.execution_guard import ExecutionGuardStatus, ExecutionGuardStore
from common.signal_client import SIGNAL_SECRET_ENV, send_signal
from common.signal_receipt import ReceiptOutcome


class SignalFailureContractTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_400_401_502_503_pre_order_failures_are_confirmed_no_order(
        self,
        post,
        record_signal,
    ):
        cases = (
            (400, "invalid_action"),
            (401, "signal_auth_invalid"),
            (502, "market_data_fetch_failed"),
            (503, "signal_auth_not_configured"),
        )
        for status, code in cases:
            with self.subTest(status=status, code=code):
                post.return_value = _FakeResponse(status, _no_order(code))
                receipt = self._send(
                    post,
                    state_dir=self.state_dir / code,
                    request_id=f"request-{code}",
                )

                self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER)
                self.assertEqual(receipt.http_status, status)

        self.assertEqual(record_signal.call_count, len(cases))

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_contextual_failed_orders_are_confirmed_no_fill(self, post, record_signal):
        cases = (
            (502, "order_submit_definite_failure"),
            (502, "order_submit_failed"),
            (503, "exchange_balance_lock_unavailable"),
            (500, "internal_error"),
        )
        for status, code in cases:
            with self.subTest(status=status, code=code):
                post.return_value = _FakeResponse(
                    status,
                    _order_response(
                        status="FAILED",
                        executed=False,
                        code=code,
                        reconciliation_required=False,
                    ),
                )
                receipt = self._send(
                    post,
                    state_dir=self.state_dir / code,
                    request_id=f"request-{code}",
                )

                self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_FILL)

        self.assertEqual(record_signal.call_count, len(cases))

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_pending_partial_and_cancelled_partial_are_unresolved(self, post, record_signal):
        cases = ("PENDING", "PARTIALLY_FILLED", "CANCELLED_PARTIALLY_FILLED")
        for status in cases:
            with self.subTest(status=status):
                state_dir = self.state_dir / status
                post.return_value = _FakeResponse(
                    200,
                    _order_response(
                        status=status,
                        executed=True,
                        code="order_executed",
                        submitted_now=True,
                    ),
                )
                receipt = self._send(
                    post,
                    state_dir=state_dir,
                    request_id=f"request-{status}",
                )

                self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
                state = ExecutionGuardStore(state_dir).read("KRW-BTC")
                self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)
                self.assertEqual(state.order_status, status)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_reconciliation_flag_overrides_other_fields(self, post, record_signal):
        post.return_value = _FakeResponse(
            502,
            _order_response(
                status="PENDING",
                executed=False,
                code="order_submit_result_unknown",
                reconciliation_required=True,
            ),
        )

        receipt = self._send(post, request_id="result-unknown")

        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertTrue(receipt.core_response.reconciliation_required)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_uncontextualized_internal_500_is_unresolved(self, post, record_signal):
        post.return_value = _FakeResponse(500, _no_order("internal_error"))

        receipt = self._send(post, request_id="internal-unknown")

        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_invalid_json_contract_schema_and_side_are_unresolved(self, post, record_signal):
        valid = _order_response(
            status="FILLED",
            executed=True,
            code="order_executed",
            submitted_now=True,
        )
        cases = (
            _FakeResponse(200, ["not", "an", "object"]),
            _MalformedJsonResponse(200),
            _FakeResponse(200, {key: value for key, value in valid.items() if key != "status"}),
            _FakeResponse(200, {**valid, "schemaVersion": 2}),
            _FakeResponse(200, {**valid, "executed": "true"}),
            _FakeResponse(200, {**valid, "side": "SELL"}),
        )

        for index, response in enumerate(cases):
            with self.subTest(index=index):
                post.return_value = response
                receipt = self._send(
                    post,
                    state_dir=self.state_dir / f"invalid-{index}",
                    request_id=f"invalid-{index}",
                )
                self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
                self.assertIsNotNone(receipt.error_code)

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_extra_response_fields_are_preserved(self, post, record_signal):
        payload = {
            **_order_response(
                status="FILLED",
                executed=True,
                code="order_executed",
                submitted_now=True,
            ),
            "futureField": {"source": "core"},
        }
        post.return_value = _FakeResponse(200, payload)

        receipt = self._send(post, request_id="extra-fields")

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        self.assertEqual(
            receipt.core_response.extra_fields,
            {"futureField": {"source": "core"}},
        )
        self.assertEqual(receipt.core_response.raw_fields["futureField"]["source"], "core")

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_timeout_is_unresolved_and_latches_market(self, post, record_signal):
        post.side_effect = requests.exceptions.Timeout("private upstream URL")

        receipt = self._send(post, request_id="timeout")

        self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertEqual(receipt.error_code, "transport_error")
        self.assertNotIn("private upstream", receipt.error_reason)
        state = ExecutionGuardStore(self.state_dir).read("KRW-BTC")
        self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)

    def _send(self, post, *, request_id: str, state_dir: Path | None = None):
        return send_signal(
            "KRW-BTC",
            "BUY",
            "http://trade-core/api/signals",
            idempotency_key=request_id,
            execution_state_dir=state_dir or self.state_dir,
        )


def _no_order(code: str) -> dict:
    return {
        "schemaVersion": 1,
        "executed": False,
        "submittedNow": False,
        "reconciliationRequired": False,
        "orderId": None,
        "side": None,
        "status": None,
        "dryRun": None,
        "code": code,
        "reason": "safe public reason",
    }


def _order_response(
    *,
    status: str,
    executed: bool,
    code: str,
    submitted_now: bool = False,
    reconciliation_required: bool = False,
) -> dict:
    return {
        "schemaVersion": 1,
        "executed": executed,
        "submittedNow": submitted_now,
        "reconciliationRequired": reconciliation_required,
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


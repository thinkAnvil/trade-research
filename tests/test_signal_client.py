import hashlib
import hmac
import os
import unittest
from unittest.mock import patch

from common.signal_client import (
    SIGNAL_SECRET_ENV,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    _canonical_body,
    _signature_headers,
    build_idempotency_key,
    send_signal,
)


class SignalClientSigningTest(unittest.TestCase):

    def test_canonical_body_is_stable(self):
        body = _canonical_body({"market": "KRW-BTC", "action": "BUY"})

        self.assertEqual(body, b'{"action":"BUY","market":"KRW-BTC"}')

    def test_signature_headers_match_trade_core_contract(self):
        body = b'{"action":"BUY","market":"KRW-BTC"}'
        headers = _signature_headers(body, "secret", timestamp=123)
        expected = hmac.new(b"secret", b"123." + body, hashlib.sha256).hexdigest()

        self.assertEqual(headers[TIMESTAMP_HEADER], "123")
        self.assertEqual(headers[SIGNATURE_HEADER], expected)
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_signature_requires_secret(self):
        with self.assertRaises(ValueError):
            _signature_headers(b"{}", "")



    def test_build_idempotency_key_is_stable_for_same_signal(self):
        key1 = build_idempotency_key(
            "KRW-BTC",
            "BUY",
            strategy="scalping",
            signal_time="2026-06-25 11:00:00",
            state="bull",
            reason="entry",
            price=100000000.0,
            conviction=0.8,
        )
        key2 = build_idempotency_key(
            "KRW-BTC",
            "BUY",
            strategy="scalping",
            signal_time="2026-06-25 11:00:00",
            state="bull",
            reason="entry",
            price=100000000.0,
            conviction=0.8,
        )

        self.assertEqual(key1, key2)
        self.assertTrue(key1.startswith("tr-"))

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_send_signal_includes_strategy_metadata_without_order_amount(self, post, record_signal):
        post.return_value = _FakeResponse(200, {"executed": False, "reason": "HOLD - no order"})

        send_signal(
            "KRW-BTC",
            "HOLD",
            "http://trade-core/api/signals",
            strategy="scalping",
            state="bull_high",
            conviction=0.75,
            reason="entry filter passed",
            idempotency_key="fixed-key",
        )

        sent_body = post.call_args.kwargs["data"]
        self.assertIn(b'"strategy":"scalping"', sent_body)
        self.assertIn(b'"state":"bull_high"', sent_body)
        self.assertIn(b'"conviction":0.75', sent_body)
        self.assertIn(b'"reason":"entry filter passed"', sent_body)
        self.assertNotIn(b"amount", sent_body.lower())
        self.assertNotIn(b"position", sent_body.lower())
        record_signal.assert_called_once()

class _FakeResponse:

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class SignalClientSendTest(unittest.TestCase):

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_send_signal_returns_response_when_order_executed(self, post, record_signal):
        payload = {
            "executed": True,
            "orderId": "order-1",
            "side": "BUY",
            "status": "SUBMITTED",
            "dryRun": True,
            "reason": "order executed",
        }
        post.return_value = _FakeResponse(200, payload)

        result = send_signal(
            "KRW-BTC",
            "BUY",
            "http://trade-core/api/signals",
            idempotency_key="fixed-key",
        )

        sent_body = post.call_args.kwargs["data"]
        self.assertIn(b'"idempotencyKey":"fixed-key"', sent_body)
        self.assertEqual(result, payload)
        record_signal.assert_called_once()
        self.assertEqual(record_signal.call_args.args[3], "order-1")

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_send_signal_returns_none_when_risk_rejects_order(self, post, record_signal):
        payload = {"executed": False, "reason": "rejected by risk policy"}
        post.return_value = _FakeResponse(200, payload)

        result = send_signal("KRW-BTC", "BUY", "http://trade-core/api/signals")

        self.assertIsNone(result)
        record_signal.assert_called_once()
        self.assertIsNone(record_signal.call_args.args[3])

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_send_signal_returns_none_when_hold_creates_no_order(self, post, record_signal):
        payload = {"executed": False, "reason": "HOLD - no order"}
        post.return_value = _FakeResponse(200, payload)

        result = send_signal("KRW-BTC", "HOLD", "http://trade-core/api/signals")

        self.assertIsNone(result)
        record_signal.assert_called_once()

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_send_signal_returns_none_when_http_status_fails(self, post, record_signal):
        payload = {"executed": False, "reason": "market data fetch failed"}
        post.return_value = _FakeResponse(502, payload)

        result = send_signal("KRW-BTC", "BUY", "http://trade-core/api/signals")

        self.assertIsNone(result)
        record_signal.assert_called_once()


if __name__ == "__main__":
    unittest.main()

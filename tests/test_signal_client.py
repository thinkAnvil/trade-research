import hashlib
import hmac
import os
import sys
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from common.signal_client import (
    DB_PASSWORD_ENV,
    SIGNAL_LOG_DB_DSN_ENV,
    SIGNAL_LOG_DB_NAME_ENV,
    SIGNAL_SECRET_ENV,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    _canonical_body,
    _ensure_signal_logs_schema,
    _record_signal,
    _signature_headers,
    _signal_log_db_connect_args,
    build_idempotency_key,
    send_signal,
)
from common.signal_receipt import ReceiptOutcome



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
        post.return_value = _FakeResponse(200, {
            "executed": False,
            "submittedNow": False,
            "reconciliationRequired": False,
            "orderId": None,
            "side": None,
            "status": None,
            "dryRun": None,
            "code": "hold",
            "reason": "HOLD - no order",
        })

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
        self.assertFalse(record_signal.call_args.kwargs["executed"])
        self.assertEqual(record_signal.call_args.kwargs["response_code"], "hold")
        self.assertEqual(record_signal.call_args.kwargs["response_reason"], "HOLD - no order")


class SignalLogDbConfigTest(unittest.TestCase):

    @patch.dict(os.environ, {}, clear=True)
    def test_signal_log_db_requires_password_or_dsn(self):
        with self.assertRaisesRegex(ValueError, DB_PASSWORD_ENV):
            _signal_log_db_connect_args()

    @patch.dict(os.environ, {DB_PASSWORD_ENV: "secret-pw"}, clear=True)
    def test_signal_log_db_uses_environment_password_without_fallback_secret(self):
        args, kwargs = _signal_log_db_connect_args()

        self.assertEqual(args, ())
        self.assertEqual(kwargs["password"], "secret-pw")
        self.assertEqual(kwargs["dbname"], "autotrade_btc")
        self.assertNotIn("1459dml", repr(kwargs))

    @patch.dict(os.environ, {SIGNAL_LOG_DB_DSN_ENV: "postgresql://example"}, clear=True)
    def test_signal_log_db_can_use_explicit_dsn(self):
        args, kwargs = _signal_log_db_connect_args()

        self.assertEqual(args, ("postgresql://example",))
        self.assertEqual(kwargs, {})

    @patch.dict(os.environ, {DB_PASSWORD_ENV: "secret-pw", SIGNAL_LOG_DB_NAME_ENV: "autotrade_eth"}, clear=True)
    def test_signal_log_db_name_is_configurable(self):
        _, kwargs = _signal_log_db_connect_args()

        self.assertEqual(kwargs["dbname"], "autotrade_eth")


class SignalLogSchemaTest(unittest.TestCase):

    def test_ensure_signal_logs_schema_creates_table_and_indexes(self):
        cur = _RecordingCursor()

        _ensure_signal_logs_schema(cur)

        statements = "\n".join(statement for statement, _ in cur.calls)
        self.assertIn("CREATE TABLE IF NOT EXISTS signal_logs", statements)
        self.assertIn("ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS http_status INTEGER", statements)
        self.assertIn("ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS executed BOOLEAN", statements)
        self.assertIn("ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS response_code TEXT", statements)
        self.assertIn("ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS response_reason TEXT", statements)
        self.assertIn("ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS receipt_outcome TEXT", statements)
        self.assertIn("ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS request_body_sha256 TEXT", statements)
        self.assertIn("ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS core_response_json JSONB", statements)
        self.assertIn("CREATE INDEX IF NOT EXISTS idx_signal_logs_created_at", statements)
        self.assertIn("CREATE INDEX IF NOT EXISTS idx_signal_logs_market_created_at", statements)

    @patch.dict(os.environ, {DB_PASSWORD_ENV: "secret-pw"}, clear=True)
    def test_record_signal_ensures_schema_before_insert(self):
        fake_psycopg2 = _FakePsycopg2()
        with patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
            _record_signal(
                "KRW-BTC",
                "BUY",
                200,
                "order-1",
                price=100.0,
                state="bull",
                conviction=0.8,
                reason="entry",
                strategy="scalping",
                executed=True,
                response_code="order_executed",
                response_reason="order executed",
            )

        self.assertEqual(fake_psycopg2.connect_kwargs["password"], "secret-pw")
        calls = fake_psycopg2.connection.cursor_obj.calls
        self.assertIn("CREATE TABLE IF NOT EXISTS signal_logs", calls[0][0])
        self.assertIn("INSERT INTO signal_logs", calls[-1][0])
        self.assertEqual(
            calls[-1][1],
            (
                "KRW-BTC",
                "BUY",
                100.0,
                "bull",
                0.8,
                "entry",
                "scalping",
                "order-1",
                200,
                True,
                "order_executed",
                "order executed",
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            ),
        )
        self.assertTrue(fake_psycopg2.connection.closed)


class _FakeResponse:

    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        if isinstance(self._payload, dict) and "schemaVersion" not in self._payload:
            return {"schemaVersion": 1, **self._payload}
        return self._payload



class _RecordingCursor:

    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, statement, params=None):
        self.calls.append((statement, params))


class _FakeConnection:

    def __init__(self):
        self.cursor_obj = _RecordingCursor()
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


class _FakePsycopg2:

    def __init__(self):
        self.connection = _FakeConnection()
        self.connect_args = None
        self.connect_kwargs = None

    def connect(self, *args, **kwargs):
        self.connect_args = args
        self.connect_kwargs = kwargs
        return self.connection


class SignalClientSendTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_filled_order_returns_typed_receipt(self, post, record_signal):
        payload = {
            "executed": True,
            "submittedNow": True,
            "reconciliationRequired": False,
            "orderId": "order-1",
            "side": "BUY",
            "status": "FILLED",
            "dryRun": True,
            "code": "order_executed",
            "reason": "order executed",
        }
        post.return_value = _FakeResponse(200, payload)

        receipt = send_signal(
            "KRW-BTC",
            "BUY",
            "http://trade-core/api/signals",
            idempotency_key="fixed-key",
            execution_state_dir=self.state_dir,
        )

        sent_body = post.call_args.kwargs["data"]
        self.assertIn(b'"idempotencyKey":"fixed-key"', sent_body)
        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_FILLED)
        self.assertTrue(receipt.confirmed_filled)
        self.assertEqual(receipt.core_response.order_id, "order-1")
        self.assertEqual(len(receipt.request_body_sha256), 64)
        record_signal.assert_called_once()
        self.assertEqual(record_signal.call_args.args[3], "order-1")
        self.assertTrue(record_signal.call_args.kwargs["executed"])
        self.assertEqual(
            record_signal.call_args.kwargs["receipt_outcome"],
            ReceiptOutcome.CONFIRMED_FILLED.value,
        )

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_risk_reject_returns_confirmed_no_order_receipt(self, post, record_signal):
        post.return_value = _FakeResponse(200, {
            "executed": False,
            "submittedNow": False,
            "reconciliationRequired": False,
            "orderId": None,
            "side": None,
            "status": None,
            "dryRun": None,
            "code": "risk_rejected",
            "reason": "rejected by risk policy",
        })

        receipt = send_signal(
            "KRW-BTC",
            "BUY",
            "http://trade-core/api/signals",
            execution_state_dir=self.state_dir,
        )

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER)
        record_signal.assert_called_once()
        self.assertIsNone(record_signal.call_args.args[3])
        self.assertFalse(record_signal.call_args.kwargs["executed"])

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_hold_returns_confirmed_no_order_receipt(self, post, record_signal):
        post.return_value = _FakeResponse(200, {
            "executed": False,
            "submittedNow": False,
            "reconciliationRequired": False,
            "orderId": None,
            "side": None,
            "status": None,
            "dryRun": None,
            "code": "hold",
            "reason": "HOLD - no order",
        })

        receipt = send_signal("KRW-BTC", "HOLD", "http://trade-core/api/signals")

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER)
        record_signal.assert_called_once()
        self.assertFalse(record_signal.call_args.kwargs["executed"])

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_known_pre_order_502_returns_confirmed_no_order(self, post, record_signal):
        post.return_value = _FakeResponse(502, {
            "executed": False,
            "submittedNow": False,
            "reconciliationRequired": False,
            "orderId": None,
            "side": None,
            "status": None,
            "dryRun": None,
            "code": "market_data_fetch_failed",
            "reason": "market data fetch failed",
        })

        receipt = send_signal(
            "KRW-BTC",
            "BUY",
            "http://trade-core/api/signals",
            execution_state_dir=self.state_dir,
        )

        self.assertEqual(receipt.outcome, ReceiptOutcome.CONFIRMED_NO_ORDER)
        self.assertEqual(receipt.http_status, 502)
        record_signal.assert_called_once()

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"})
    @patch("common.signal_client._record_signal")
    @patch("common.signal_client.requests.post")
    def test_pending_latches_market_and_second_order_is_blocked(self, post, record_signal):
        post.return_value = _FakeResponse(200, {
            "executed": True,
            "submittedNow": True,
            "reconciliationRequired": False,
            "orderId": "pending-order",
            "side": "BUY",
            "status": "PENDING",
            "dryRun": False,
            "code": "order_executed",
            "reason": "order executed",
        })

        first = send_signal(
            "KRW-BTC",
            "BUY",
            "http://trade-core/api/signals",
            idempotency_key="pending-first",
            execution_state_dir=self.state_dir,
        )
        second = send_signal(
            "KRW-BTC",
            "SELL",
            "http://trade-core/api/signals",
            idempotency_key="blocked-second",
            execution_state_dir=self.state_dir,
        )

        self.assertEqual(first.outcome, ReceiptOutcome.UNRESOLVED)
        self.assertEqual(second.outcome, ReceiptOutcome.BLOCKED)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(record_signal.call_count, 2)



if __name__ == "__main__":
    unittest.main()

import hashlib
import hmac
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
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
)
from tests.legacy_signal_client_test_adapter import (
    send_signal_v2_contract_test_adapter,
)
from common.signal_outbox import OutboxStatus, SignalOutbox
from common.signal_receipt import ReceiptOutcome, SIGNAL_RECEIPT_SCHEMA_VERSION, SignalReceipt, utc_now


class SignalClientSigningTest(unittest.TestCase):

    def test_canonical_body_is_stable(self):
        body = _canonical_body({"market": "KRW-BTC", "action": "BUY"})
        self.assertEqual(body, b'{"action":"BUY","market":"KRW-BTC"}')

    def test_signature_headers_match_exact_body_contract(self):
        body = b'{"action":"BUY","market":"KRW-BTC"}'
        secret = "internal space secret"
        headers = _signature_headers(body, secret, timestamp=123)
        expected = hmac.new(
            secret.encode("utf-8"), b"123." + body, hashlib.sha256
        ).hexdigest()
        self.assertEqual(headers[TIMESTAMP_HEADER], "123")
        self.assertEqual(headers[SIGNATURE_HEADER], expected)
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_signature_requires_secret(self):
        for secret in ("", "   "):
            with self.assertRaisesRegex(ValueError, SIGNAL_SECRET_ENV):
                _signature_headers(b"{}", secret)

    def test_signature_rejects_boundary_whitespace_in_secret(self):
        for secret in (" leading", "trailing ", "\tleading", "trailing\n"):
            with self.subTest(secret=repr(secret)):
                with self.assertRaisesRegex(
                    ValueError, "leading or trailing whitespace"
                ):
                    _signature_headers(b"{}", secret, timestamp=123)


class SignalClientV2WrapperTest(unittest.TestCase):

    @patch.dict(os.environ, {
        SIGNAL_SECRET_ENV: "secret",
        "TRADECORE_PROFILE_ID": "test-btc",
        "TRADECORE_EXECUTION_MODE": "LIVE",
    })
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    @patch("common.signal_sender_v2.deliver_signal_v2")
    def test_complete_v2_identity_delegates_exact_scope_and_transport(
        self,
        deliver,
        post,
        record_signal,
    ):
        deliver.return_value = _blocked_receipt()
        receipt = send_signal_v2_contract_test_adapter("KRW-BTC", "BUY", **_v2_identity())

        self.assertEqual(receipt.outcome, ReceiptOutcome.BLOCKED)
        deliver.assert_called_once()
        kwargs = deliver.call_args.kwargs
        self.assertEqual(kwargs["profile"], "test-btc")
        self.assertEqual(kwargs["execution_mode"], "LIVE")
        self.assertEqual(kwargs["strategy_id"], "avg_rsi")
        self.assertIs(kwargs["http_post"], post)
        record_signal.assert_called_once()

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret", "TRADECORE_PROFILE_ID": "test-btc"}, clear=True)
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    @patch("common.signal_sender_v2.deliver_signal_v2")
    def test_execution_mode_defaults_to_dry_run(self, deliver, post, record_signal):
        deliver.return_value = _blocked_receipt()
        send_signal_v2_contract_test_adapter("KRW-BTC", "BUY", **_v2_identity())
        self.assertEqual(deliver.call_args.kwargs["execution_mode"], "DRY_RUN")

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret"}, clear=True)
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    @patch("common.signal_sender_v2.deliver_signal_v2")
    def test_missing_profile_blocks_before_delegate_and_http(self, deliver, post, record_signal):
        receipt = send_signal_v2_contract_test_adapter("KRW-BTC", "BUY", **_v2_identity())
        self.assertEqual(receipt.outcome, ReceiptOutcome.BLOCKED)
        self.assertEqual(receipt.error_code, "execution_scope_not_configured")
        deliver.assert_not_called()
        post.assert_not_called()

    @patch.dict(os.environ, {SIGNAL_SECRET_ENV: "secret", "TRADECORE_PROFILE_ID": "test-btc"})
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_missing_or_legacy_identity_blocks_before_http(self, post, record_signal):
        missing = send_signal_v2_contract_test_adapter("KRW-BTC", "BUY")
        legacy = send_signal_v2_contract_test_adapter("KRW-BTC", "BUY", idempotency_key="v1", **_v2_identity())
        self.assertEqual(missing.error_code, "signal_schema_upgrade_required")
        self.assertEqual(legacy.error_code, "signal_schema_upgrade_required")
        post.assert_not_called()

    @patch.dict(os.environ, {"TRADECORE_PROFILE_ID": "test-btc"}, clear=True)
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_missing_secret_is_typed_blocked_and_leaves_prepared_outbox(self, post, record_signal):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outbox.sqlite3"
            receipt = send_signal_v2_contract_test_adapter(
                "KRW-BTC",
                "BUY",
                outbox_path=path,
                execution_state_dir=Path(directory) / "state",
                now=datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc),
                **_v2_identity(),
            )
            self.assertEqual(receipt.outcome, ReceiptOutcome.BLOCKED)
            self.assertEqual(receipt.error_code, "signal_signing_failed")
            self.assertEqual(SignalOutbox(path).get(receipt.request_id).status, OutboxStatus.PREPARED)
            post.assert_not_called()

    @patch.dict(os.environ, {
        SIGNAL_SECRET_ENV: " padded-secret ",
        "TRADECORE_PROFILE_ID": "test-btc",
    }, clear=True)
    @patch("common.signal_client._record_signal")
    @patch("tests.legacy_signal_client_test_adapter.requests.post")
    def test_padded_secret_is_typed_blocked_before_http(self, post, record_signal):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outbox.sqlite3"
            receipt = send_signal_v2_contract_test_adapter(
                "KRW-BTC",
                "BUY",
                outbox_path=path,
                execution_state_dir=Path(directory) / "state",
                now=datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc),
                **_v2_identity(),
            )

            self.assertEqual(receipt.outcome, ReceiptOutcome.BLOCKED)
            self.assertEqual(receipt.error_code, "signal_signing_failed")
            self.assertEqual(
                SignalOutbox(path).get(receipt.request_id).status,
                OutboxStatus.PREPARED,
            )
            post.assert_not_called()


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

    @patch.dict(
        os.environ,
        {DB_PASSWORD_ENV: "secret-pw", SIGNAL_LOG_DB_NAME_ENV: "autotrade_eth"},
        clear=True,
    )
    def test_signal_log_db_name_is_configurable(self):
        _, kwargs = _signal_log_db_connect_args()
        self.assertEqual(kwargs["dbname"], "autotrade_eth")


class SignalLogSchemaTest(unittest.TestCase):

    def test_ensure_signal_logs_schema_creates_table_columns_and_indexes(self):
        cursor = _RecordingCursor()
        _ensure_signal_logs_schema(cursor)
        statements = "\n".join(statement for statement, _ in cursor.calls)
        self.assertIn("CREATE TABLE IF NOT EXISTS signal_logs", statements)
        self.assertIn("receipt_outcome TEXT", statements)
        self.assertIn("request_body_sha256 TEXT", statements)
        self.assertIn("core_response_json JSONB", statements)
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
                strategy="avg_rsi",
                executed=True,
                response_code="order_executed",
                response_reason="order executed",
            )

        self.assertEqual(fake_psycopg2.connect_kwargs["password"], "secret-pw")
        calls = fake_psycopg2.connection.cursor_obj.calls
        self.assertIn("CREATE TABLE IF NOT EXISTS signal_logs", calls[0][0])
        self.assertIn("INSERT INTO signal_logs", calls[-1][0])
        self.assertEqual(calls[-1][1][0:9], (
            "KRW-BTC", "BUY", 100.0, "bull", 0.8, "entry", "avg_rsi", "order-1", 200,
        ))
        self.assertTrue(fake_psycopg2.connection.closed)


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


def _v2_identity() -> dict:
    return {
        "strategy_id": "avg_rsi",
        "strategy_version": "2.0.0",
        "config_digest": "sha256:" + "a" * 64,
        "timeframe": "minutes/5",
        "closed_candle_at": "2026-07-23T00:00:00Z",
        "decision_at": "2026-07-23T00:00:20Z",
        "expires_at": "2026-07-23T00:04:59Z",
        "reason_code": "entry_signal",
    }


def _blocked_receipt() -> SignalReceipt:
    return SignalReceipt(
        receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
        outcome=ReceiptOutcome.BLOCKED,
        market="KRW-BTC",
        action="BUY",
        decision_id="",
        request_id="",
        request_body_sha256="",
        received_at=utc_now(),
        http_status=None,
        error_code="test_blocked",
        error_reason="test",
    )


if __name__ == "__main__":
    unittest.main()

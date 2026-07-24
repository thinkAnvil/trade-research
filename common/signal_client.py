"""Trade Research -> Trade Core schemaVersion 2 signal delivery and audit logging.

Production strategy code must use ``DurableCoreDryRunSignalPort``.  The former
public ``send_signal`` symbol was removed in G4 so a strategy module cannot
bypass the common runner.  Historical façade vectors now live in a test-only
adapter outside the production packages.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sys
import time

from common.signal_receipt import SignalReceipt


TRADE_CORE_URL = "http://localhost:8080/api/signals"
SIGNAL_SECRET_ENV = "TRADECORE_SIGNAL_SECRET"
EXECUTION_PROFILE_ENV = "TRADECORE_PROFILE_ID"
EXECUTION_MODE_ENV = "TRADECORE_EXECUTION_MODE"
TIMESTAMP_HEADER = "X-TradeCore-Timestamp"
SIGNATURE_HEADER = "X-TradeCore-Signature"
DB_PASSWORD_ENV = "DB_PASSWORD"
SIGNAL_LOG_DB_DSN_ENV = "SIGNAL_LOG_DB_DSN"
SIGNAL_LOG_DB_HOST_ENV = "SIGNAL_LOG_DB_HOST"
SIGNAL_LOG_DB_PORT_ENV = "SIGNAL_LOG_DB_PORT"
SIGNAL_LOG_DB_NAME_ENV = "SIGNAL_LOG_DB_NAME"
SIGNAL_LOG_DB_USER_ENV = "SIGNAL_LOG_DB_USER"


SIGNAL_LOG_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS signal_logs (
        id BIGSERIAL PRIMARY KEY,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        market TEXT NOT NULL,
        action TEXT NOT NULL,
        price NUMERIC,
        state TEXT,
        conviction DOUBLE PRECISION,
        reason TEXT,
        strategy TEXT,
        order_id TEXT,
        http_status INTEGER NOT NULL,
        executed BOOLEAN,
        response_code TEXT,
        response_reason TEXT,
        receipt_outcome TEXT,
        decision_id TEXT,
        request_id TEXT,
        request_body_sha256 TEXT,
        response_received_at TIMESTAMPTZ,
        response_schema_version INTEGER,
        core_response_json JSONB
    )
    """,
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS market TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS action TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS price NUMERIC",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS state TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS conviction DOUBLE PRECISION",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS reason TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS strategy TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS order_id TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS http_status INTEGER",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS executed BOOLEAN",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS response_code TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS response_reason TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS receipt_outcome TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS decision_id TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS request_id TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS request_body_sha256 TEXT",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS response_received_at TIMESTAMPTZ",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS response_schema_version INTEGER",
    "ALTER TABLE signal_logs ADD COLUMN IF NOT EXISTS core_response_json JSONB",
    """
    CREATE INDEX IF NOT EXISTS idx_signal_logs_created_at
        ON signal_logs (created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_signal_logs_market_created_at
        ON signal_logs (market, created_at DESC)
    """,
)


def _canonical_body(payload: dict) -> bytes:
    """Pure canonical JSON helper retained for authentication unit tests."""

    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _signature_headers(body: bytes, secret: str, timestamp: int | None = None) -> dict[str, str]:
    """Pure HMAC helper; the real sender signs each claimed exact outbox body."""

    if not isinstance(secret, str) or not secret.strip():
        raise ValueError(f"{SIGNAL_SECRET_ENV} is required to sign trade-core signals")
    if secret != secret.strip():
        raise ValueError(
            f"{SIGNAL_SECRET_ENV} must not contain leading or trailing whitespace"
        )
    ts = str(timestamp if timestamp is not None else int(time.time()))
    message = ts.encode("utf-8") + b"." + body
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: ts,
        SIGNATURE_HEADER: signature,
    }


def _signal_secret() -> str:
    return os.environ.get(SIGNAL_SECRET_ENV, "")


def _signal_log_db_connect_args() -> tuple[tuple[str, ...], dict[str, str]]:
    dsn = os.environ.get(SIGNAL_LOG_DB_DSN_ENV)
    if dsn:
        return (dsn,), {}

    password = os.environ.get(DB_PASSWORD_ENV)
    if not password:
        raise ValueError(f"{DB_PASSWORD_ENV} or {SIGNAL_LOG_DB_DSN_ENV} is required to record signal logs")

    return (), {
        "host": os.environ.get(SIGNAL_LOG_DB_HOST_ENV, "localhost"),
        "port": os.environ.get(SIGNAL_LOG_DB_PORT_ENV, "5432"),
        "dbname": os.environ.get(SIGNAL_LOG_DB_NAME_ENV, "autotrade_btc"),
        "user": os.environ.get(SIGNAL_LOG_DB_USER_ENV, "autotrade"),
        "password": password,
    }


def _ensure_signal_logs_schema(cur) -> None:
    for statement in SIGNAL_LOG_SCHEMA_STATEMENTS:
        cur.execute(statement)


def _record_signal(
    market: str,
    action: str,
    http_status: int,
    order_id: str | None,
    price: float | None = None,
    state: str | None = None,
    conviction: float | None = None,
    reason: str | None = None,
    strategy: str | None = None,
    executed: bool | None = None,
    response_code: str | None = None,
    response_reason: str | None = None,
    receipt_outcome: str | None = None,
    decision_id: str | None = None,
    request_id: str | None = None,
    request_body_sha256: str | None = None,
    response_received_at: object | None = None,
    response_schema_version: int | None = None,
    core_response_json: str | None = None,
) -> None:
    try:
        import psycopg2

        args, kwargs = _signal_log_db_connect_args()
        conn = psycopg2.connect(*args, **kwargs)
        try:
            with conn:
                with conn.cursor() as cur:
                    _ensure_signal_logs_schema(cur)
                    cur.execute(
                        """
                        INSERT INTO signal_logs
                            (
                                market, action, price, state, conviction, reason, strategy,
                                order_id, http_status, executed, response_code, response_reason,
                                receipt_outcome, decision_id, request_id, request_body_sha256,
                                response_received_at, response_schema_version, core_response_json
                            )
                        VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                        )
                        """,
                        (
                            market,
                            action,
                            price,
                            state,
                            conviction,
                            reason,
                            strategy,
                            order_id,
                            http_status,
                            executed,
                            response_code,
                            response_reason,
                            receipt_outcome,
                            decision_id,
                            request_id,
                            request_body_sha256,
                            response_received_at,
                            response_schema_version,
                            core_response_json,
                        ),
                    )
        finally:
            conn.close()
    except Exception as exc:
        logging.warning("[SIGNAL-DB] 기록 실패 (무시): %s", exc)


def _record_receipt(
    receipt: SignalReceipt,
    *,
    price: float | None,
    state: str | None,
    conviction: float | None,
    reason: str | None,
    strategy: str | None,
) -> None:
    core = receipt.core_response
    _record_signal(
        receipt.market,
        receipt.action,
        receipt.http_status or 0,
        core.order_id if core is not None else None,
        price,
        state,
        conviction,
        reason,
        strategy,
        executed=core.executed if core is not None else None,
        response_code=core.code if core is not None else receipt.error_code,
        response_reason=core.reason if core is not None else receipt.error_reason,
        receipt_outcome=receipt.outcome.value,
        decision_id=receipt.decision_id,
        request_id=receipt.request_id,
        request_body_sha256=receipt.request_body_sha256,
        response_received_at=receipt.received_at,
        response_schema_version=core.schema_version if core is not None else None,
        core_response_json=(
            json.dumps(dict(core.raw_fields), ensure_ascii=False, sort_keys=True)
            if core is not None
            else None
        ),
    )


if __name__ == "__main__":
    print(
        "[BLOCKED] common.signal_client 직접 실행은 비활성화되었습니다. "
        "Core DryRun 전송은 공통 runner만 사용하세요.",
        file=sys.stderr,
    )
    raise SystemExit(2)

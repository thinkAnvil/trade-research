"""
전략 코어(파이썬) → 매매 코어(자바 trade-core) 매매 신호 전송 + DB 기록.

준비:  trade-core가 떠 있어야 함 (./start.sh)
실행:  .venv/bin/python -m common.signal_client
       .venv/bin/python -m common.signal_client KRW-BTC SELL
결과:  자바가 드라이런 주문을 만들고 응답(JSON)을 출력
"""

import hashlib
import hmac
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

import requests

from common.execution_guard import ExecutionGuardStore, MarketBlockedError
from common.signal_receipt import (
    ReceiptOutcome,
    SIGNAL_RECEIPT_SCHEMA_VERSION,
    SignalReceipt,
    SignalResponseContractError,
    classify_core_signal_response,
    parse_core_signal_response,
    utc_now,
)

log = logging.getLogger(__name__)

TRADE_CORE_URL = "http://localhost:8080/api/signals"
SIGNAL_SECRET_ENV = "TRADECORE_SIGNAL_SECRET"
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
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def build_idempotency_key(
    market: str,
    action: str,
    *,
    strategy: str | None = None,
    signal_time: str | int | float | None = None,
    state: str | None = None,
    reason: str | None = None,
    price: float | None = None,
    conviction: float | None = None,
) -> str:
    """같은 전략 신호 재시도를 같은 주문으로 묶기 위한 안정적인 key를 만든다."""
    source: dict[str, Any] = {
        "market": market,
        "action": action.upper(),
        "strategy": strategy or "manual",
        "signalTime": str(signal_time if signal_time is not None else int(time.time())),
        "state": state,
        "reason": reason,
        "price": round(float(price), 8) if price is not None else None,
        "conviction": round(float(conviction), 6) if conviction is not None else None,
    }
    raw = json.dumps(source, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return "tr-" + hashlib.sha256(raw).hexdigest()[:40]


def _signature_headers(body: bytes, secret: str, timestamp: int | None = None) -> dict[str, str]:
    if not secret or not secret.strip():
        raise ValueError(f"{SIGNAL_SECRET_ENV} is required to sign trade-core signals")

    ts = str(timestamp if timestamp is not None else int(time.time()))
    message = ts.encode("utf-8") + b"." + body
    signature = hmac.new(secret.strip().encode("utf-8"), message, hashlib.sha256).hexdigest()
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
    except Exception as e:
        logging.warning("[SIGNAL-DB] 기록 실패 (무시): %s", e)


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


def _parse_signal_response(resp: Any, *, expected_action: str):
    """응답 JSON을 Core v1 typed response로 검증한다."""
    try:
        payload = resp.json()
    except ValueError as exc:
        raise SignalResponseContractError(
            "invalid_response_json",
            "response body is not valid JSON",
        ) from exc
    return parse_core_signal_response(payload, expected_action=expected_action)


def _decision_id_for_request(market: str, action: str, request_id: str) -> str:
    source = f"{market}|{action}|{request_id}".encode("utf-8")
    return "decision-" + hashlib.sha256(source).hexdigest()[:40]


def _request_receipt(
    *,
    market: str,
    action: str,
    url: str,
    body: bytes,
    headers: dict[str, str],
    decision_id: str,
    request_id: str,
    request_body_sha256: str,
) -> SignalReceipt:
    try:
        resp = requests.post(url, data=body, headers=headers, timeout=10)
    except requests.exceptions.RequestException as exc:
        log.error("[X] trade-core 요청 실패 | error_type=%s", type(exc).__name__)
        return SignalReceipt(
            receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
            outcome=ReceiptOutcome.UNRESOLVED,
            market=market,
            action=action,
            decision_id=decision_id,
            request_id=request_id,
            request_body_sha256=request_body_sha256,
            received_at=utc_now(),
            http_status=None,
            error_code="transport_error",
            error_reason="trade-core request failed",
        )

    http_status = resp.status_code
    log.info("[←] HTTP %s", http_status)
    try:
        core_response = _parse_signal_response(resp, expected_action=action)
    except SignalResponseContractError as exc:
        log.warning("[X] 응답 계약 오류 — code=%s | reason=%s", exc.code, exc.reason)
        return SignalReceipt(
            receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
            outcome=ReceiptOutcome.UNRESOLVED,
            market=market,
            action=action,
            decision_id=decision_id,
            request_id=request_id,
            request_body_sha256=request_body_sha256,
            received_at=utc_now(),
            http_status=http_status,
            error_code=exc.code,
            error_reason=exc.reason,
        )

    outcome = classify_core_signal_response(http_status, core_response)
    log.info(
        "    outcome=%s | code=%s | status=%s | orderId=%s",
        outcome.value,
        core_response.code,
        core_response.status.value if core_response.status is not None else None,
        core_response.order_id,
    )
    return SignalReceipt(
        receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
        outcome=outcome,
        market=market,
        action=action,
        decision_id=decision_id,
        request_id=request_id,
        request_body_sha256=request_body_sha256,
        received_at=utc_now(),
        http_status=http_status,
        core_response=core_response,
        error_code="unresolved_core_result" if outcome is ReceiptOutcome.UNRESOLVED else None,
        error_reason=(
            "core result requires reconciliation"
            if outcome is ReceiptOutcome.UNRESOLVED
            else None
        ),
    )


def send_signal(
    market: str,
    action: str,
    url: str = TRADE_CORE_URL,
    *,
    price: float | None = None,
    state: str | None = None,
    conviction: float | None = None,
    reason: str | None = None,
    strategy: str | None = None,
    idempotency_key: str | None = None,
    signal_time: str | int | float | None = None,
    decision_id: str | None = None,
    execution_state_dir: Path | None = None,
) -> SignalReceipt:
    """trade-core 신호 처리 결과를 항상 typed receipt로 반환한다."""
    normalized_action = action.strip().upper()
    if idempotency_key is None:
        idempotency_key = build_idempotency_key(
            market,
            normalized_action,
            strategy=strategy,
            signal_time=signal_time,
            state=state,
            reason=reason,
            price=price,
            conviction=conviction,
        )
    resolved_decision_id = decision_id or _decision_id_for_request(
        market,
        normalized_action,
        idempotency_key,
    )
    payload = {
        "market": market,
        "action": normalized_action,
        "idempotencyKey": idempotency_key,
    }
    optional_fields = {
        "strategy": strategy,
        "state": state,
        "conviction": conviction,
        "reason": reason,
    }
    payload.update({key: value for key, value in optional_fields.items() if value is not None})
    body = _canonical_body(payload)
    request_body_sha256 = hashlib.sha256(body).hexdigest()
    log.info("[→] 신호 전송: %s  →  %s", payload, url)

    try:
        headers = _signature_headers(body, _signal_secret())
    except ValueError as exc:
        log.error("[X] 신호 서명 실패 — %s", exc)
        receipt = SignalReceipt(
            receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
            outcome=ReceiptOutcome.CONFIRMED_NO_ORDER,
            market=market,
            action=normalized_action,
            decision_id=resolved_decision_id,
            request_id=idempotency_key,
            request_body_sha256=request_body_sha256,
            received_at=utc_now(),
            http_status=None,
            error_code="signal_signing_failed",
            error_reason="signal signing failed before request",
        )
        _record_receipt(
            receipt,
            price=price,
            state=state,
            conviction=conviction,
            reason=reason,
            strategy=strategy,
        )
        return receipt

    guard = ExecutionGuardStore(execution_state_dir)
    is_order_action = normalized_action in {"BUY", "SELL"}

    if is_order_action:
        with guard.market_lock(market):
            try:
                guard.assert_clear(market)
            except MarketBlockedError:
                receipt = SignalReceipt(
                    receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
                    outcome=ReceiptOutcome.BLOCKED,
                    market=market,
                    action=normalized_action,
                    decision_id=resolved_decision_id,
                    request_id=idempotency_key,
                    request_body_sha256=request_body_sha256,
                    received_at=utc_now(),
                    http_status=None,
                    error_code="market_execution_unresolved",
                    error_reason="market has an unresolved execution",
                )
            else:
                guard.mark_submitting(
                    market=market,
                    decision_id=resolved_decision_id,
                    request_id=idempotency_key,
                    request_body_sha256=request_body_sha256,
                )
                receipt = _request_receipt(
                    market=market,
                    action=normalized_action,
                    url=url,
                    body=body,
                    headers=headers,
                    decision_id=resolved_decision_id,
                    request_id=idempotency_key,
                    request_body_sha256=request_body_sha256,
                )
                guard.finish(receipt)
    else:
        receipt = _request_receipt(
            market=market,
            action=normalized_action,
            url=url,
            body=body,
            headers=headers,
            decision_id=resolved_decision_id,
            request_id=idempotency_key,
            request_body_sha256=request_body_sha256,
        )

    _record_receipt(
        receipt,
        price=price,
        state=state,
        conviction=conviction,
        reason=reason,
        strategy=strategy,
    )
    return receipt


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    market = sys.argv[1] if len(sys.argv) > 1 else "KRW-BTC"
    action = sys.argv[2] if len(sys.argv) > 2 else "BUY"
    send_signal(market, action.upper())

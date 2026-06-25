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
from typing import Any

import requests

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
        http_status INTEGER NOT NULL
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
                            (market, action, price, state, conviction, reason, strategy, order_id, http_status)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (market, action, price, state, conviction, reason, strategy, order_id, http_status),
                    )
        finally:
            conn.close()
    except Exception as e:
        logging.warning("[SIGNAL-DB] 기록 실패 (무시): %s", e)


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
) -> dict | None:
    """trade-core REST 엔드포인트로 매매 신호를 푸시하고 주문 생성 성공 시 응답을 반환한다."""
    if idempotency_key is None:
        idempotency_key = build_idempotency_key(
            market,
            action,
            strategy=strategy,
            signal_time=signal_time,
            state=state,
            reason=reason,
            price=price,
            conviction=conviction,
        )
    payload = {
        "market": market,
        "action": action,
        "idempotencyKey": idempotency_key,
    }
    optional_fields = {
        "strategy": strategy,
        "state": state,
        "conviction": conviction,
        "reason": reason,
    }
    payload.update({key: value for key, value in optional_fields.items() if value is not None})
    log.info("[→] 신호 전송: %s  →  %s", payload, url)

    http_status = None
    order_id = None
    resp_json = None

    try:
        body = _canonical_body(payload)
        headers = _signature_headers(body, _signal_secret())
        resp = requests.post(url, data=body, headers=headers, timeout=10)
        http_status = resp.status_code
        log.info("[←] HTTP %s", resp.status_code)
        try:
            resp_json = resp.json()
            log.info("    %s", resp_json)
            order_id = resp_json.get("orderId")
        except ValueError:
            log.info("    %s", resp.text)
    except ValueError as e:
        log.error("[X] 신호 서명 실패 — %s", e)
        _record_signal(market, action, 0, None, price, state, conviction, reason, strategy)
        return None
    except requests.exceptions.ConnectionError:
        log.error("[X] 연결 실패 — trade-core가 떠 있는지 확인하세요 (./start.sh)")
        _record_signal(market, action, 0, None, price, state, conviction, reason, strategy)
        return None

    _record_signal(market, action, http_status, order_id, price, state, conviction, reason, strategy)

    if not resp_json:
        log.warning("[X] 신호 처리 실패 — 응답 JSON 없음")
        return None

    if http_status is None or not 200 <= http_status < 300:
        log.warning("[X] 신호 처리 실패 — HTTP %s | reason=%s", http_status, resp_json.get("reason"))
        return None

    if resp_json.get("executed") is not True:
        log.warning("[X] 주문 미생성 — reason=%s", resp_json.get("reason"))
        return None

    return resp_json


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    market = sys.argv[1] if len(sys.argv) > 1 else "KRW-BTC"
    action = sys.argv[2] if len(sys.argv) > 2 else "BUY"
    send_signal(market, action.upper())

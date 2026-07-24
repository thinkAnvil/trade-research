"""Test-only adapter for historical signal-client façade contract vectors.

Production code intentionally has no callable signal-client façade.  These
tests still exercise the G1/G2 sender vectors through the same low-level
durable sender while the managed runtime remains the sole production caller.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import requests
import common.signal_client as signal_client
import common.signal_sender_v2 as signal_sender_v2
from common.signal_client import (
    EXECUTION_MODE_ENV,
    EXECUTION_PROFILE_ENV,
    TRADE_CORE_URL,
)
from common.signal_receipt import (
    ReceiptOutcome,
    SIGNAL_RECEIPT_SCHEMA_VERSION,
    SignalReceipt,
    utc_now,
)


def send_signal_v2_contract_test_adapter(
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
    execution_profile: str | None = None,
    execution_mode: str | None = None,
    strategy_id: str | None = None,
    strategy_version: str | None = None,
    config_digest: str | None = None,
    timeframe: str | None = None,
    closed_candle_at: str | datetime | None = None,
    decision_at: str | datetime | None = None,
    expires_at: str | datetime | None = None,
    reason_code: str | None = None,
    outbox_path: str | Path | None = None,
    now: datetime | None = None,
) -> SignalReceipt:
    normalized_market = market.strip().upper() if isinstance(market, str) else ""
    normalized_action = action.strip().upper() if isinstance(action, str) else ""
    legacy_identity_supplied = any(
        value is not None
        for value in (idempotency_key, signal_time, decision_id)
    )
    required_identity = (
        strategy_id,
        strategy_version,
        config_digest,
        timeframe,
        closed_candle_at,
        decision_at,
        expires_at,
        reason_code,
    )
    if legacy_identity_supplied or any(value is None for value in required_identity):
        receipt = SignalReceipt(
            receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
            outcome=ReceiptOutcome.BLOCKED,
            market=normalized_market,
            action=normalized_action,
            decision_id="",
            request_id="",
            request_body_sha256="",
            received_at=utc_now(),
            http_status=None,
            error_code="signal_schema_upgrade_required",
            error_reason="exact Trade Signal schemaVersion 2 identity fields are required",
        )
    else:
        resolved_profile = (
            execution_profile
            if execution_profile is not None
            else os.getenv(EXECUTION_PROFILE_ENV)
        )
        resolved_mode = (
            execution_mode
            if execution_mode is not None
            else os.getenv(EXECUTION_MODE_ENV, "DRY_RUN")
        )
        if not _valid_execution_scope(resolved_profile, resolved_mode):
            receipt = SignalReceipt(
                receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
                outcome=ReceiptOutcome.BLOCKED,
                market=normalized_market,
                action=normalized_action,
                decision_id="",
                request_id="",
                request_body_sha256="",
                received_at=utc_now(),
                http_status=None,
                error_code="execution_scope_not_configured",
                error_reason="Trade Signal v2 execution scope is not configured",
            )
        else:
            receipt = signal_sender_v2.deliver_signal_v2(
                market,
                action,
                url,
                profile=resolved_profile,
                execution_mode=resolved_mode,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                config_digest=config_digest,
                timeframe=timeframe,
                closed_candle_at=closed_candle_at,
                decision_at=decision_at,
                expires_at=expires_at,
                reason_code=reason_code,
                secret=signal_client._signal_secret(),
                http_post=requests.post,
                execution_state_dir=execution_state_dir,
                outbox_path=outbox_path,
                now=now,
            )

    signal_client._record_receipt(
        receipt,
        price=price,
        state=state,
        conviction=conviction,
        reason=reason,
        strategy=strategy or strategy_id,
    )
    return receipt


def _valid_execution_scope(profile: object, mode: object) -> bool:
    return (
        isinstance(profile, str)
        and bool(profile.strip())
        and isinstance(mode, str)
        and mode.strip().upper() in {"DRY_RUN", "LIVE"}
    )

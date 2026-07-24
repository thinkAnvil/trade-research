"""Authenticated Trade Core execution-result query and guard reconciliation."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from enum import Enum
from pathlib import Path
from typing import Any

import requests

from common.execution_guard import (
    ExecutionGuardMismatchError,
    ExecutionGuardStatus,
    ExecutionGuardStore,
    MarketExecutionState,
    canonical_market,
)
from common.signal_receipt import CoreOrderStatus, ReceiptOutcome


EXECUTION_RESULT_SCHEMA_VERSION = 1
DEFAULT_QUERY_TIMEOUT_SECONDS = 10
SERVICE_ID_HEADER = "X-TradeCore-Service-Id"
TIMESTAMP_HEADER = "X-TradeCore-Timestamp"
NONCE_HEADER = "X-TradeCore-Nonce"
SIGNATURE_HEADER = "X-TradeCore-Signature"
QUERY_URL_ENV = "TRADECORE_EXECUTION_QUERY_URL"
PROFILE_ENV = "TRADECORE_PROFILE_ID"
MODE_ENV = "TRADECORE_EXECUTION_MODE"
SERVICE_ID_ENV = "TRADECORE_EXECUTION_QUERY_SERVICE_ID"
SECRET_ENV = "TRADECORE_EXECUTION_QUERY_SECRET"
SIGNAL_SECRET_ENV = "TRADECORE_SIGNAL_SECRET"
KNOWN_RESULT_SOURCES = frozenset({
    "DRY_RUN",
    "CORE_LOCAL_PENDING",
    "EXCHANGE_SUBMISSION",
    "EXCHANGE_RECONCILIATION",
    "CORE_CONFIRMED_FAILURE",
    "CORE_TIMEOUT",
    "LEGACY",
})


class ExecutionResolution(str, Enum):
    RESOLVED = "RESOLVED"
    RESOLVED_PARTIAL = "RESOLVED_PARTIAL"
    UNRESOLVED = "UNRESOLVED"


class ExecutionResultContractError(ValueError):
    pass


class ExecutionQueryError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    schema_version: int
    profile: str
    market: str
    mode: str
    order_id: str
    side: str
    client_identifier: str | None
    decision_id: str | None
    status: CoreOrderStatus
    terminal: bool
    resolution: ExecutionResolution
    executed_volume: Decimal
    executed_amount: Decimal
    average_fill_price: Decimal | None
    remaining_volume: Decimal | None
    source: str
    as_of: str
    reconciled_at: str | None


def parse_execution_result(payload: Any) -> ExecutionResult:
    required = {
        "schemaVersion", "profile", "market", "mode", "orderId",
        "side", "clientIdentifier", "decisionId", "status", "terminal", "resolution",
        "executedVolume", "executedAmount", "averageFillPrice", "remainingVolume",
        "source", "asOf", "reconciledAt",
    }
    if not isinstance(payload, dict) or set(payload) != required:
        raise ExecutionResultContractError(
            "execution result fields must match the exact schema"
        )
    if type(payload["schemaVersion"]) is not int or payload["schemaVersion"] != EXECUTION_RESULT_SCHEMA_VERSION:
        raise ExecutionResultContractError("execution result schemaVersion is unsupported")
    profile = _required_string(payload["profile"], "profile")
    market = _required_string(payload["market"], "market")
    mode = _required_string(payload["mode"], "mode")
    if mode not in {"DRY_RUN", "LIVE"}:
        raise ExecutionResultContractError("execution result mode is invalid")
    order_id = _required_string(payload["orderId"], "orderId")
    side = _required_string(payload["side"], "side")
    if side not in {"BUY", "SELL"}:
        raise ExecutionResultContractError("execution result side is invalid")
    client_identifier = _optional_string(payload["clientIdentifier"], "clientIdentifier")
    decision_id = _optional_string(payload["decisionId"], "decisionId")
    try:
        status = CoreOrderStatus(payload["status"])
        resolution = ExecutionResolution(payload["resolution"])
    except (TypeError, ValueError) as exc:
        raise ExecutionResultContractError("execution result enum is invalid") from exc
    if type(payload["terminal"]) is not bool:
        raise ExecutionResultContractError("execution result terminal is invalid")
    terminal = payload["terminal"]
    expected_terminal = status not in {
        CoreOrderStatus.PENDING,
        CoreOrderStatus.PARTIALLY_FILLED,
    }
    if terminal != expected_terminal:
        raise ExecutionResultContractError("execution result terminal contradicts status")

    source = _required_string(payload["source"], "source")
    if source not in KNOWN_RESULT_SOURCES:
        raise ExecutionResultContractError("execution result source is invalid")
    _validate_status_resolution(status, resolution, source)

    executed_volume = _decimal(
        payload["executedVolume"],
        "executedVolume",
        required=True,
    )
    executed_amount = _decimal(
        payload["executedAmount"],
        "executedAmount",
        required=True,
    )
    average_fill_price = _decimal(payload["averageFillPrice"], "averageFillPrice")
    remaining_volume = _decimal(payload["remainingVolume"], "remainingVolume")
    _validate_fill_shape(
        status=status,
        executed_volume=executed_volume,
        executed_amount=executed_amount,
        average_fill_price=average_fill_price,
        remaining_volume=remaining_volume,
    )
    as_of = _iso_timestamp(payload["asOf"], "asOf")
    reconciled_at = _optional_iso_timestamp(
        payload["reconciledAt"],
        "reconciledAt",
    )

    return ExecutionResult(
        schema_version=payload["schemaVersion"],
        profile=profile,
        market=market,
        mode=mode,
        order_id=order_id,
        side=side,
        client_identifier=client_identifier,
        decision_id=decision_id,
        status=status,
        terminal=terminal,
        resolution=resolution,
        executed_volume=executed_volume,
        executed_amount=executed_amount,
        average_fill_price=average_fill_price,
        remaining_volume=remaining_volume,
        source=source,
        as_of=as_of,
        reconciled_at=reconciled_at,
    )


class ExecutionResultClient:

    def __init__(self, *, url: str, profile: str, mode: str,
                 service_id: str, secret: str, timeout: int = DEFAULT_QUERY_TIMEOUT_SECONDS) -> None:
        self.url = _required_string(url, "url")
        self.profile = _required_string(profile, "profile")
        self.mode = _required_string(mode, "mode").upper()
        if self.mode not in {"DRY_RUN", "LIVE"}:
            raise ValueError("mode must be DRY_RUN or LIVE")
        self.service_id = _required_string(service_id, "service_id")
        self.secret = _required_secret(secret, "secret")
        self.timeout = timeout

    def query(self, *, market: str, decision_id: str | None = None,
              client_identifier: str | None = None, order_id: str | None = None) -> ExecutionResult:
        market = canonical_market(market)
        normalized_decision_id = _selector(decision_id, "decision_id")
        normalized_client_identifier = _selector(
            client_identifier,
            "client_identifier",
        )
        normalized_order_id = _selector(order_id, "order_id")
        selectors = (
            normalized_decision_id,
            normalized_client_identifier,
            normalized_order_id,
        )
        if sum(value is not None for value in selectors) != 1:
            raise ValueError("exactly one execution result selector is required")
        payload = {
            "schemaVersion": EXECUTION_RESULT_SCHEMA_VERSION,
            "profile": self.profile,
            "market": market,
            "mode": self.mode,
            "decisionId": normalized_decision_id,
            "clientIdentifier": normalized_client_identifier,
            "orderId": normalized_order_id,
        }
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        signature = _signature(self.secret, self.service_id, timestamp, nonce, body)
        headers = {
            "Content-Type": "application/json",
            SERVICE_ID_HEADER: self.service_id,
            TIMESTAMP_HEADER: timestamp,
            NONCE_HEADER: nonce,
            SIGNATURE_HEADER: signature,
        }
        try:
            response = requests.post(self.url, data=body, headers=headers, timeout=self.timeout)
        except requests.exceptions.RequestException as exc:
            raise ExecutionQueryError("trade-core execution query transport failed") from exc
        if response.status_code != 200:
            raise ExecutionQueryError(f"trade-core execution query returned HTTP {response.status_code}")
        try:
            payload = json.loads(response.text, parse_float=Decimal)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ExecutionResultContractError("execution result JSON is invalid") from exc
        result = parse_execution_result(payload)
        if result.profile != self.profile or result.market != market or result.mode != self.mode:
            raise ExecutionResultContractError("execution result scope mismatch")
        if (
            normalized_decision_id is not None
            and result.decision_id != normalized_decision_id
        ):
            raise ExecutionResultContractError("execution result decisionId selector mismatch")
        if (
            normalized_client_identifier is not None
            and result.client_identifier != normalized_client_identifier
        ):
            raise ExecutionResultContractError(
                "execution result clientIdentifier selector mismatch"
            )
        if normalized_order_id is not None and result.order_id != normalized_order_id:
            raise ExecutionResultContractError("execution result orderId selector mismatch")
        return result


def recover_daemon_execution(
    market: str,
    *,
    signal_url: str = "http://localhost:8080/api/signals",
    query_url: str | None = None,
    profile: str | None = None,
    mode: str | None = None,
    service_id: str | None = None,
    signal_secret: str | None = None,
    query_secret: str | None = None,
    execution_state_dir: Path | None = None,
    outbox_path: str | Path | None = None,
    signal_http_post: Any | None = None,
    now: datetime | None = None,
) -> MarketExecutionState:
    """Retry an exact durable signal first, then query only if still unknown.

    A binding/scope failure is terminal for this recovery call and performs no
    signal or query HTTP.  A typed unresolved result after a valid exact retry
    may use the existing read-only execution query as a second recovery source.
    """

    from common.signal_sender_v2 import recover_guarded_delivery_v2

    resolved_profile = profile if profile is not None else os.getenv(PROFILE_ENV)
    resolved_mode = mode if mode is not None else os.getenv(MODE_ENV)
    resolved_signal_secret = (
        signal_secret
        if signal_secret is not None
        else os.getenv(SIGNAL_SECRET_ENV, "")
    )
    recovery = recover_guarded_delivery_v2(
        market,
        signal_url,
        profile=resolved_profile,
        execution_mode=resolved_mode,
        secret=resolved_signal_secret,
        http_post=signal_http_post or requests.post,
        execution_state_dir=execution_state_dir,
        outbox_path=outbox_path,
        now=now,
    )
    if not (
        recovery.binding_valid
        and recovery.receipt is not None
        and recovery.receipt.outcome is ReceiptOutcome.UNRESOLVED
        and recovery.state.status is ExecutionGuardStatus.UNRESOLVED
    ):
        return recovery.state

    return reconcile_unresolved_execution(
        market,
        signal_url=signal_url,
        query_url=query_url,
        profile=resolved_profile,
        mode=resolved_mode,
        service_id=service_id,
        secret=query_secret,
        execution_state_dir=execution_state_dir,
    )


def reconcile_unresolved_execution(
    market: str,
    *,
    signal_url: str = "http://localhost:8080/api/signals",
    query_url: str | None = None,
    profile: str | None = None,
    mode: str | None = None,
    service_id: str | None = None,
    secret: str | None = None,
    execution_state_dir: Path | None = None,
) -> MarketExecutionState:
    market = canonical_market(market)
    store = ExecutionGuardStore(execution_state_dir)
    with store.market_lock(market):
        state = store.ensure_initialized(market)
        if state.status is not ExecutionGuardStatus.UNRESOLVED:
            return state
        configured_profile = profile or os.getenv(PROFILE_ENV)
        configured_mode = mode or os.getenv(MODE_ENV)
        if (
            configured_profile is not None
            and configured_profile.strip() != state.profile
        ):
            return state
        if (
            configured_mode is not None
            and configured_mode.strip().upper() != state.mode
        ):
            return state
        resolved_profile = state.profile
        resolved_mode = state.mode
        resolved_service_id = service_id or os.getenv(SERVICE_ID_ENV, "trade-research")
        resolved_secret = secret or os.getenv(SECRET_ENV) or os.getenv(SIGNAL_SECRET_ENV)
        resolved_url = query_url or os.getenv(QUERY_URL_ENV) or _query_url(signal_url)
        try:
            client = ExecutionResultClient(
                url=resolved_url,
                profile=_required_string(resolved_profile, "profile"),
                mode=_required_string(resolved_mode, "mode"),
                service_id=resolved_service_id,
                secret=_required_secret(resolved_secret, "secret"),
            )
            result = client.query(
                market=market,
                order_id=state.order_id if state.order_id else None,
                decision_id=None if state.order_id else state.decision_id,
            )
            return store.apply_reconciliation(result, expected_market=market)
        except (
            ExecutionGuardMismatchError,
            ExecutionQueryError,
            ExecutionResultContractError,
            ValueError,
        ):
            return state


def _query_url(signal_url: str) -> str:
    suffix = "/api/signals"
    return signal_url[:-len(suffix)] + "/api/execution-results/query" if signal_url.endswith(suffix) else signal_url.rstrip("/") + "/api/execution-results/query"


def _signature(secret: str, service_id: str, timestamp: str, nonce: str, body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), digestmod=hashlib.sha256)
    for value in (service_id, timestamp, nonce):
        mac.update(value.encode("utf-8"))
        mac.update(b".")
    mac.update(body)
    return mac.hexdigest()


def _required_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExecutionResultContractError(f"{field} must be a non-empty string")
    if value != value.strip():
        raise ExecutionResultContractError(
            f"{field} must not contain leading or trailing whitespace"
        )
    return value


def _required_secret(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExecutionResultContractError(f"{field} must be a non-empty string")
    if value != value.strip():
        raise ExecutionResultContractError(
            f"{field} must not contain leading or trailing whitespace"
        )
    return value


def _optional_string(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _required_string(value, field)


def _selector(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} selector must be a string")
    stripped = value.strip()
    return stripped or None


def _decimal(value: object, field: str, *, required: bool = False) -> Decimal | None:
    if value is None:
        if required:
            raise ExecutionResultContractError(f"{field} is required")
        return None
    if isinstance(value, bool):
        raise ExecutionResultContractError(f"{field} must be numeric")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ExecutionResultContractError(f"{field} must be numeric") from exc
    if not parsed.is_finite() or parsed < 0:
        raise ExecutionResultContractError(
            f"{field} must be finite and non-negative"
        )
    return parsed


def _validate_status_resolution(
    status: CoreOrderStatus,
    resolution: ExecutionResolution,
    source: str,
) -> None:
    expected = {
        CoreOrderStatus.PENDING: ExecutionResolution.UNRESOLVED,
        CoreOrderStatus.PARTIALLY_FILLED: ExecutionResolution.UNRESOLVED,
        CoreOrderStatus.FILLED: ExecutionResolution.RESOLVED,
        CoreOrderStatus.CANCELLED_PARTIALLY_FILLED: (
            ExecutionResolution.RESOLVED_PARTIAL
        ),
        CoreOrderStatus.CANCELLED: ExecutionResolution.RESOLVED,
    }.get(status)
    if status is CoreOrderStatus.FAILED:
        if source == "CORE_CONFIRMED_FAILURE":
            expected = ExecutionResolution.RESOLVED
        elif source == "CORE_TIMEOUT":
            expected = ExecutionResolution.UNRESOLVED
        else:
            raise ExecutionResultContractError(
                "FAILED result source is not authoritative"
            )
    if resolution is not expected:
        raise ExecutionResultContractError(
            "execution result resolution contradicts status/source"
        )


def _validate_fill_shape(
    *,
    status: CoreOrderStatus,
    executed_volume: Decimal,
    executed_amount: Decimal,
    average_fill_price: Decimal | None,
    remaining_volume: Decimal | None,
) -> None:
    has_fill = executed_volume > 0
    if has_fill:
        if executed_amount <= 0 or average_fill_price is None or average_fill_price <= 0:
            raise ExecutionResultContractError(
                "positive execution requires amount and average fill price"
            )
        try:
            with localcontext() as context:
                context.prec = max(
                    50,
                    len(executed_amount.as_tuple().digits)
                    + len(executed_volume.as_tuple().digits)
                    + 16,
                )
                expected_average = (
                    executed_amount / executed_volume
                ).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise ExecutionResultContractError(
                "executed amount/volume cannot produce a valid average price"
            ) from exc
        if average_fill_price != expected_average:
            raise ExecutionResultContractError(
                "average fill price contradicts executed amount/volume"
            )
    elif executed_amount != 0 or average_fill_price is not None:
        raise ExecutionResultContractError(
            "zero execution contradicts amount or average fill price"
        )

    if status is CoreOrderStatus.FILLED:
        if not has_fill or remaining_volume != 0:
            raise ExecutionResultContractError(
                "FILLED result requires positive fill and zero remaining volume"
            )
    elif status in {
        CoreOrderStatus.PARTIALLY_FILLED,
        CoreOrderStatus.CANCELLED_PARTIALLY_FILLED,
    }:
        if not has_fill or remaining_volume is None or remaining_volume <= 0:
            raise ExecutionResultContractError(
                "partial result requires positive fill and remaining volume"
            )
    elif status is CoreOrderStatus.PENDING:
        if has_fill:
            raise ExecutionResultContractError(
                "PENDING result must have zero-fill shape"
            )
    elif status is CoreOrderStatus.CANCELLED:
        if has_fill or remaining_volume is None:
            raise ExecutionResultContractError(
                "CANCELLED result requires zero fill and known remaining volume"
            )
    elif status is CoreOrderStatus.FAILED:
        if has_fill:
            raise ExecutionResultContractError(
                "zero-fill terminal result contains an execution"
            )


def _iso_timestamp(value: object, field: str) -> str:
    text = _required_string(value, field)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ExecutionResultContractError(
            f"{field} must be a timezone-aware ISO timestamp"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ExecutionResultContractError(
            f"{field} must be a timezone-aware ISO timestamp"
        )
    return text


def _optional_iso_timestamp(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _iso_timestamp(value, field)

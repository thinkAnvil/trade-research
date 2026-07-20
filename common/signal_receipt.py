"""Typed trade-core signal receipts and fail-closed outcome classification."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


SIGNAL_RECEIPT_SCHEMA_VERSION = 1
CORE_SIGNAL_SCHEMA_VERSION = 1
CORE_SIGNAL_REQUIRED_FIELDS = frozenset({
    "schemaVersion",
    "executed",
    "submittedNow",
    "reconciliationRequired",
    "orderId",
    "side",
    "status",
    "dryRun",
    "reason",
    "code",
})


class ReceiptOutcome(str, Enum):
    CONFIRMED_FILLED = "CONFIRMED_FILLED"
    CONFIRMED_NO_FILL = "CONFIRMED_NO_FILL"
    CONFIRMED_NO_ORDER = "CONFIRMED_NO_ORDER"
    UNRESOLVED = "UNRESOLVED"
    BLOCKED = "BLOCKED"


class CoreOrderStatus(str, Enum):
    PENDING = "PENDING"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED_PARTIALLY_FILLED = "CANCELLED_PARTIALLY_FILLED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


UNRESOLVED_ORDER_STATUSES = frozenset({
    CoreOrderStatus.PENDING,
    CoreOrderStatus.PARTIALLY_FILLED,
    CoreOrderStatus.CANCELLED_PARTIALLY_FILLED,
})
NO_FILL_ORDER_STATUSES = frozenset({
    CoreOrderStatus.CANCELLED,
    CoreOrderStatus.FAILED,
})
EFFECTIVE_ORDER_STATUSES = frozenset({
    CoreOrderStatus.PENDING,
    CoreOrderStatus.PARTIALLY_FILLED,
    CoreOrderStatus.FILLED,
    CoreOrderStatus.CANCELLED_PARTIALLY_FILLED,
})
DEFINITE_NO_ORDER_CODES = frozenset({
    "no_order",
    "hold",
    "kill_switch",
    "market_data_rejected",
    "risk_rejected",
    "invalid_action",
    "market_not_allowed",
    "idempotency_key_required",
    "market_data_fetch_failed",
    "invalid_request",
    "signal_auth_missing",
    "signal_auth_stale",
    "signal_auth_invalid",
    "signal_auth_not_configured",
})


class SignalResponseContractError(ValueError):

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CoreSignalResponse:
    schema_version: int
    executed: bool
    submitted_now: bool
    reconciliation_required: bool
    order_id: str | None
    side: str | None
    status: CoreOrderStatus | None
    dry_run: bool | None
    reason: str
    code: str
    raw_fields: Mapping[str, Any]
    extra_fields: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class SignalReceipt:
    receipt_schema_version: int
    outcome: ReceiptOutcome
    market: str
    action: str
    decision_id: str
    request_id: str
    request_body_sha256: str
    received_at: datetime
    http_status: int | None
    core_response: CoreSignalResponse | None = None
    error_code: str | None = None
    error_reason: str | None = None

    @property
    def confirmed_filled(self) -> bool:
        return self.outcome is ReceiptOutcome.CONFIRMED_FILLED

    @property
    def unresolved(self) -> bool:
        return self.outcome is ReceiptOutcome.UNRESOLVED

    @property
    def blocked(self) -> bool:
        return self.outcome is ReceiptOutcome.BLOCKED


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_core_signal_response(payload: Any, *, expected_action: str) -> CoreSignalResponse:
    if not isinstance(payload, dict):
        raise SignalResponseContractError(
            "invalid_response_json",
            "response JSON must be an object",
        )

    missing = CORE_SIGNAL_REQUIRED_FIELDS - payload.keys()
    if missing:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "required response fields are missing",
        )

    schema_version = payload["schemaVersion"]
    if type(schema_version) is not int or schema_version != CORE_SIGNAL_SCHEMA_VERSION:
        raise SignalResponseContractError(
            "invalid_response_schema_version",
            "response schemaVersion is unsupported",
        )

    for field in ("executed", "submittedNow", "reconciliationRequired"):
        if type(payload[field]) is not bool:
            raise SignalResponseContractError(
                "invalid_response_contract",
                f"response {field} must be boolean",
            )

    code = payload["code"]
    reason = payload["reason"]
    if not isinstance(code, str) or not code.strip():
        raise SignalResponseContractError(
            "invalid_response_contract",
            "response code is invalid",
        )
    if not isinstance(reason, str) or not reason.strip():
        raise SignalResponseContractError(
            "invalid_response_contract",
            "response reason is invalid",
        )

    order_id = _optional_non_blank_string(payload["orderId"], "orderId")
    side = _optional_non_blank_string(payload["side"], "side")
    status_text = _optional_non_blank_string(payload["status"], "status")
    dry_run = payload["dryRun"]
    if dry_run is not None and type(dry_run) is not bool:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "response dryRun is invalid",
        )

    if side is not None and side not in {"BUY", "SELL"}:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "response side is invalid",
        )
    normalized_action = expected_action.strip().upper()
    if side is not None and normalized_action in {"BUY", "SELL"} and side != normalized_action:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "response side does not match request action",
        )

    try:
        status = CoreOrderStatus(status_text) if status_text is not None else None
    except ValueError as exc:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "response status is unknown",
        ) from exc

    context = (order_id, side, status, dry_run)
    context_present = tuple(value is not None for value in context)
    if any(context_present) and not all(context_present):
        raise SignalResponseContractError(
            "invalid_response_contract",
            "order context is incomplete",
        )

    executed = payload["executed"]
    submitted_now = payload["submittedNow"]
    reconciliation_required = payload["reconciliationRequired"]

    if code in {"order_executed", "existing_order"}:
        if not all(context_present):
            raise SignalResponseContractError(
                "invalid_response_contract",
                "order result code requires order context",
            )
        expected_submitted_now = code == "order_executed"
        if submitted_now != expected_submitted_now:
            raise SignalResponseContractError(
                "invalid_response_contract",
                "order result submission flag is inconsistent",
            )
        if executed != (status in EFFECTIVE_ORDER_STATUSES):
            raise SignalResponseContractError(
                "invalid_response_contract",
                "order result executed flag is inconsistent",
            )
        if reconciliation_required:
            raise SignalResponseContractError(
                "invalid_response_contract",
                "order result cannot require reconciliation",
            )

    if submitted_now and not all(context_present):
        raise SignalResponseContractError(
            "invalid_response_contract",
            "new submission requires order context",
        )
    if submitted_now and reconciliation_required:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "new submission cannot require reconciliation",
        )
    if submitted_now and code != "order_executed":
        raise SignalResponseContractError(
            "invalid_response_contract",
            "new submission code is inconsistent",
        )
    if submitted_now and not executed and status not in NO_FILL_ORDER_STATUSES:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "unsuccessful new submission status is inconsistent",
        )
    if executed and not all(context_present):
        raise SignalResponseContractError(
            "invalid_response_contract",
            "executed response requires order context",
        )
    if executed and status not in EFFECTIVE_ORDER_STATUSES:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "executed response has unsuccessful status",
        )
    if executed and reconciliation_required:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "executed response cannot require reconciliation",
        )
    if executed:
        expected_code = "order_executed" if submitted_now else "existing_order"
        if code != expected_code:
            raise SignalResponseContractError(
                "invalid_response_contract",
                "executed response code is inconsistent",
            )

    raw_fields = dict(payload)
    extra_fields = {
        key: value
        for key, value in payload.items()
        if key not in CORE_SIGNAL_REQUIRED_FIELDS
    }
    return CoreSignalResponse(
        schema_version=schema_version,
        executed=executed,
        submitted_now=submitted_now,
        reconciliation_required=reconciliation_required,
        order_id=order_id,
        side=side,
        status=status,
        dry_run=dry_run,
        reason=reason.strip(),
        code=code.strip(),
        raw_fields=raw_fields,
        extra_fields=extra_fields,
    )


def classify_core_signal_response(
    http_status: int,
    response: CoreSignalResponse,
) -> ReceiptOutcome:
    if response.reconciliation_required:
        return ReceiptOutcome.UNRESOLVED

    if response.status in UNRESOLVED_ORDER_STATUSES:
        return ReceiptOutcome.UNRESOLVED

    if response.status in NO_FILL_ORDER_STATUSES and response.order_id is not None:
        return ReceiptOutcome.CONFIRMED_NO_FILL

    if 200 <= http_status < 300:
        if response.status is CoreOrderStatus.FILLED and response.executed:
            return ReceiptOutcome.CONFIRMED_FILLED
        if response.status is None and response.code in DEFINITE_NO_ORDER_CODES:
            return ReceiptOutcome.CONFIRMED_NO_ORDER

    if response.status is None and response.code in DEFINITE_NO_ORDER_CODES:
        return ReceiptOutcome.CONFIRMED_NO_ORDER

    return ReceiptOutcome.UNRESOLVED


def _optional_non_blank_string(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SignalResponseContractError(
            "invalid_response_contract",
            f"response {field} is invalid",
        )
    return value.strip()

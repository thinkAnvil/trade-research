"""Typed trade-core signal receipts and fail-closed outcome classification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


SIGNAL_RECEIPT_SCHEMA_VERSION = 2
CORE_SIGNAL_SCHEMA_VERSION = 2
CORE_SIGNAL_REQUIRED_FIELDS = frozenset({
    "schemaVersion",
    "executed",
    "submittedNow",
    "replayed",
    "reconciliationRequired",
    "decisionId",
    "deliveryId",
    "correlationId",
    "requestBodySha256",
    "orderId",
    "side",
    "status",
    "dryRun",
    "reason",
    "code",
})
_REQUEST_BODY_SHA256 = re.compile(r"^[0-9a-f]{64}$")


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
    "rejected_min_notional",
    "invalid_action",
    "market_not_allowed",
    "market_data_fetch_failed",
    "invalid_request",
    "signal_auth_missing",
    "signal_auth_stale",
    "signal_auth_invalid",
    "signal_auth_not_configured",
    "signal_schema_upgrade_required",
    "signal_contract_invalid",
    "signal_body_not_canonical",
    "signal_scope_mismatch",
    "signal_time_invalid",
    "signal_decision_id_mismatch",
    "signal_delivery_id_mismatch",
    "signal_expired",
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
    replayed: bool
    reconciliation_required: bool
    decision_id: str
    delivery_id: str
    correlation_id: str
    request_body_sha256: str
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


def parse_core_signal_response(
    payload: Any,
    *,
    expected_action: str,
    expected_decision_id: str | None = None,
    expected_delivery_id: str | None = None,
    expected_request_body_sha256: str | None = None,
) -> CoreSignalResponse:
    """Validate the Core v2 body and, when supplied, exact request correlation."""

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

    unknown = payload.keys() - CORE_SIGNAL_REQUIRED_FIELDS
    if unknown:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "unknown response fields are not allowed",
        )
    schema_version = payload["schemaVersion"]
    if type(schema_version) is not int or schema_version != CORE_SIGNAL_SCHEMA_VERSION:
        raise SignalResponseContractError(
            "invalid_response_schema_version",
            "response schemaVersion is unsupported",
        )

    for field in ("executed", "submittedNow", "replayed", "reconciliationRequired"):
        if type(payload[field]) is not bool:
            raise SignalResponseContractError(
                "invalid_response_contract",
                f"response {field} must be boolean",
            )

    code = _required_non_blank_string(payload["code"], "code")
    reason = _required_non_blank_string(payload["reason"], "reason")
    decision_id = _required_non_blank_string(payload["decisionId"], "decisionId")
    delivery_id = _required_non_blank_string(payload["deliveryId"], "deliveryId")
    correlation_id = _required_non_blank_string(payload["correlationId"], "correlationId")
    request_body_sha256 = _required_non_blank_string(
        payload["requestBodySha256"],
        "requestBodySha256",
    )
    if not _REQUEST_BODY_SHA256.fullmatch(request_body_sha256):
        raise SignalResponseContractError(
            "invalid_response_contract",
            "response requestBodySha256 must be bare lowercase 64-hex",
        )
    if correlation_id != delivery_id:
        raise SignalResponseContractError(
            "response_correlation_mismatch",
            "response correlationId does not match deliveryId",
        )

    expected = (
        ("decisionId", expected_decision_id, decision_id),
        ("deliveryId", expected_delivery_id, delivery_id),
        ("requestBodySha256", expected_request_body_sha256, request_body_sha256),
    )
    for field, expected_value, actual_value in expected:
        if expected_value is not None and actual_value != expected_value:
            raise SignalResponseContractError(
                "response_correlation_mismatch",
                f"response {field} does not match the exact request",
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
    replayed = payload["replayed"]
    reconciliation_required = payload["reconciliationRequired"]

    if replayed and submitted_now:
        raise SignalResponseContractError(
            "invalid_response_contract",
            "a replay cannot be a new submission",
        )

    if code in {"order_executed", "existing_order"}:
        if not all(context_present):
            raise SignalResponseContractError(
                "invalid_response_contract",
                "order result code requires order context",
            )
        if code == "existing_order":
            if submitted_now or executed or not reconciliation_required:
                raise SignalResponseContractError(
                    "invalid_response_contract",
                    "existing order flags are inconsistent",
                )
        elif replayed:
            expected_executed = status in EFFECTIVE_ORDER_STATUSES
            if submitted_now or executed != expected_executed or reconciliation_required:
                raise SignalResponseContractError(
                    "invalid_response_contract",
                    "replayed order flags are inconsistent",
                )
        else:
            expected_executed = status in EFFECTIVE_ORDER_STATUSES
            if not submitted_now or executed != expected_executed or reconciliation_required:
                raise SignalResponseContractError(
                    "invalid_response_contract",
                    "new order result flags are inconsistent",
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
            "executed response flags are inconsistent",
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
        replayed=replayed,
        reconciliation_required=reconciliation_required,
        decision_id=decision_id,
        delivery_id=delivery_id,
        correlation_id=correlation_id,
        request_body_sha256=request_body_sha256,
        order_id=order_id,
        side=side,
        status=status,
        dry_run=dry_run,
        reason=reason,
        code=code,
        raw_fields=raw_fields,
        extra_fields=extra_fields,
    )


def classify_core_signal_response(
    http_status: int,
    response: CoreSignalResponse,
) -> ReceiptOutcome:
    if http_status == 202 or response.code == "idempotency_in_progress":
        return ReceiptOutcome.UNRESOLVED

    if response.code == "existing_order":
        return ReceiptOutcome.UNRESOLVED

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


def _required_non_blank_string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SignalResponseContractError(
            "invalid_response_contract",
            f"response {field} is invalid",
        )
    if value != value.strip():
        raise SignalResponseContractError(
            "invalid_response_contract",
            f"response {field} has non-canonical boundary whitespace",
        )
    return value


def _optional_non_blank_string(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _required_non_blank_string(value, field)

"""Fail-closed Trade Signal v2 delivery over a durable exact-body outbox.

Lock ordering is intentionally stable across every order path:

    delivery lock -> market execution lock

The delivery lock is held from binding/recovery through terminal receipt
persistence.  Therefore only the exact delivery can be recovered after a
process crash, while unrelated IN_FLIGHT rows remain untouched.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from common.execution_guard import (
    ExecutionGuardError,
    ExecutionGuardStatus,
    ExecutionGuardStore,
    MarketExecutionState,
    canonical_market,
)
from common.signal_contract import (
    SignalContractError,
    SignalV2Envelope,
    build_signal_v2,
    hmac_signature,
    parse_signal_v2,
)
from common.signal_outbox import (
    OutboxDispatch,
    OutboxEntry,
    OutboxExpiredUnsent,
    OutboxStatus,
    SignalOutbox,
    SignalOutboxError,
)
from common.signal_receipt import (
    ReceiptOutcome,
    SIGNAL_RECEIPT_SCHEMA_VERSION,
    CoreSignalResponse,
    SignalReceipt,
    SignalResponseContractError,
    classify_core_signal_response,
    parse_core_signal_response,
    utc_now,
)


SIGNAL_OUTBOX_PATH_ENV = "TRADECORE_SIGNAL_OUTBOX_PATH"
DEFAULT_SIGNAL_OUTBOX_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "signal_outbox.sqlite3"
)
TIMESTAMP_HEADER = "X-TradeCore-Timestamp"
SIGNATURE_HEADER = "X-TradeCore-Signature"

HttpPost = Callable[..., Any]
Clock = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class GuardedDeliveryRecovery:
    """Result of retrying one guard-bound durable delivery, if eligible."""

    state: MarketExecutionState
    receipt: SignalReceipt | None
    binding_valid: bool
    error_code: str | None = None


def deliver_signal_v2(
    market: object,
    action: object,
    url: str,
    *,
    profile: object,
    execution_mode: object,
    strategy_id: object,
    strategy_version: object,
    config_digest: object,
    timeframe: object,
    closed_candle_at: object,
    decision_at: object,
    expires_at: object,
    reason_code: object,
    secret: str,
    http_post: HttpPost,
    execution_state_dir: Path | None = None,
    outbox_path: str | Path | None = None,
    now: datetime | None = None,
) -> SignalReceipt:
    """Deliver one v2 signal, retrying only its durable exact-body binding."""

    normalized_market, market_error = _normalized_market(market)
    normalized_action = _normalized_action(action)
    if market_error is not None:
        return _local_receipt(
            market=normalized_market,
            action=normalized_action,
            outcome=ReceiptOutcome.BLOCKED,
            error_code="invalid_market",
            error_reason=market_error,
        )

    resolved_profile = profile.strip() if isinstance(profile, str) else profile
    resolved_mode = (
        execution_mode.strip().upper()
        if isinstance(execution_mode, str)
        else execution_mode
    )
    try:
        envelope = build_signal_v2(
            profile=resolved_profile,  # type: ignore[arg-type]
            execution_mode=resolved_mode,  # type: ignore[arg-type]
            market=normalized_market,
            action=normalized_action,
            strategy_id=strategy_id,  # type: ignore[arg-type]
            strategy_version=strategy_version,  # type: ignore[arg-type]
            config_digest=config_digest,  # type: ignore[arg-type]
            timeframe=timeframe,  # type: ignore[arg-type]
            closed_candle_at=closed_candle_at,  # type: ignore[arg-type]
            decision_at=decision_at,  # type: ignore[arg-type]
            expires_at=expires_at,  # type: ignore[arg-type]
            reason_code=reason_code,  # type: ignore[arg-type]
        )
    except SignalContractError as exc:
        return _local_receipt(
            market=normalized_market,
            action=normalized_action,
            outcome=ReceiptOutcome.BLOCKED,
            error_code=exc.code,
            error_reason=exc.reason,
        )

    checked_now, clock_error = _checked_now(now)
    if clock_error is not None:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code="signal_outbox_state_invalid",
            error_reason=clock_error,
        )
    operation_clock: Clock = (
        (lambda: checked_now)
        if now is not None
        else _utc_whole_second
    )

    database_path = _outbox_path(outbox_path)
    try:
        outbox = SignalOutbox(database_path, clock=operation_clock)
    except Exception:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code="signal_outbox_unavailable",
            error_reason="durable signal outbox is unavailable",
        )

    try:
        with outbox.delivery_lock(envelope.delivery_id):
            operation_now = operation_clock()
            try:
                outbox.prepare(envelope, now=operation_now)
                entry = outbox.recover_delivery(envelope.delivery_id, now=operation_now)
            except SignalOutboxError as exc:
                return _envelope_receipt(
                    envelope,
                    outcome=ReceiptOutcome.BLOCKED,
                    error_code=exc.code,
                    error_reason=exc.reason,
                )
            except Exception:
                return _envelope_receipt(
                    envelope,
                    outcome=ReceiptOutcome.BLOCKED,
                    error_code="signal_outbox_unavailable",
                    error_reason="durable signal outbox is unavailable",
                )
            return _deliver_bound_entry(
                envelope=envelope,
                entry=entry,
                outbox=outbox,
                url=url,
                secret=secret,
                http_post=http_post,
                execution_state_dir=execution_state_dir,
                expected_execution_mode=resolved_mode,
                clock=operation_clock,
            )
    except SignalOutboxError as exc:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code=exc.code,
            error_reason=exc.reason,
        )


def recover_guarded_delivery_v2(
    market: object,
    url: str,
    *,
    profile: object,
    execution_mode: object,
    secret: str,
    http_post: HttpPost,
    execution_state_dir: Path | None = None,
    outbox_path: str | Path | None = None,
    now: datetime | None = None,
) -> GuardedDeliveryRecovery:
    """Retry/restore only the exact delivery named by an UNRESOLVED guard.

    The guard is read once only to discover its durable request ID.  Every
    state-changing check is then serialized in the global lock order:
    delivery lock first, market lock inside ``_deliver_bound_entry``.  The
    sender revalidates the guard and claimed body again immediately before
    transport, so this recovery API cannot bypass the normal send boundary.
    """

    normalized_market = canonical_market(market)
    guard = ExecutionGuardStore(execution_state_dir)
    state = guard.read(normalized_market)
    if state.status is not ExecutionGuardStatus.UNRESOLVED:
        return GuardedDeliveryRecovery(state, None, True)

    request_id = state.request_id
    if request_id is None:
        return GuardedDeliveryRecovery(
            state, None, False, "execution_guard_binding_invalid"
        )

    if (
        not isinstance(profile, str)
        or not profile.strip()
        or profile != profile.strip()
        or profile != state.profile
        or execution_mode not in {"DRY_RUN", "LIVE"}
        or execution_mode != state.mode
    ):
        return GuardedDeliveryRecovery(
            state, None, False, "execution_recovery_scope_mismatch"
        )
    resolved_profile = profile
    resolved_mode = execution_mode

    checked_now, clock_error = _checked_now(now)
    if clock_error is not None:
        return GuardedDeliveryRecovery(
            state, None, False, "signal_outbox_state_invalid"
        )
    operation_clock: Clock = (
        (lambda: checked_now) if now is not None else _utc_whole_second
    )

    try:
        outbox = SignalOutbox(_outbox_path(outbox_path), clock=operation_clock)
    except Exception:
        return GuardedDeliveryRecovery(
            state, None, False, "signal_outbox_unavailable"
        )

    try:
        with outbox.delivery_lock(request_id):
            try:
                entry = outbox.recover_delivery(
                    request_id,
                    now=operation_clock(),
                )
                envelope = parse_signal_v2(entry.body)
            except (SignalOutboxError, SignalContractError):
                return GuardedDeliveryRecovery(
                    state, None, False, "signal_outbox_corrupt"
                )
            except Exception:
                return GuardedDeliveryRecovery(
                    state, None, False, "signal_outbox_unavailable"
                )

            if not _recovery_binding_matches(
                state,
                entry,
                envelope,
                expected_profile=resolved_profile,
                expected_mode=resolved_mode,
            ):
                return GuardedDeliveryRecovery(
                    state, None, False, "execution_recovery_binding_mismatch"
                )

            receipt = _deliver_bound_entry(
                envelope=envelope,
                entry=entry,
                outbox=outbox,
                url=url,
                secret=secret,
                http_post=http_post,
                execution_state_dir=execution_state_dir,
                expected_execution_mode=resolved_mode,
                clock=operation_clock,
                require_unresolved_binding=True,
            )
    except SignalOutboxError:
        return GuardedDeliveryRecovery(
            state, None, False, "signal_outbox_unavailable"
        )

    final_state = guard.read(normalized_market)
    binding_valid = receipt.error_code not in {
        "market_execution_unresolved",
        "signal_outbox_corrupt",
    }
    return GuardedDeliveryRecovery(
        final_state,
        receipt,
        binding_valid,
        None if binding_valid else receipt.error_code,
    )


def _deliver_bound_entry(
    *,
    envelope: SignalV2Envelope,
    entry: OutboxEntry,
    outbox: SignalOutbox,
    url: str,
    secret: str,
    http_post: HttpPost,
    execution_state_dir: Path | None,
    expected_execution_mode: object,
    clock: Clock,
    require_unresolved_binding: bool = False,
) -> SignalReceipt:
    if entry.status is OutboxStatus.EXPIRED_UNSENT:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.CONFIRMED_NO_ORDER,
            error_code="signal_expired",
            error_reason="signal expired before its first transport attempt",
        )

    if entry.status is OutboxStatus.ACKNOWLEDGED:
        try:
            receipt = _acknowledged_receipt(entry, envelope, expected_execution_mode)
        except (SignalOutboxError, SignalResponseContractError, ValueError, TypeError):
            return _envelope_receipt(
                envelope,
                outcome=ReceiptOutcome.BLOCKED,
                error_code="signal_outbox_corrupt",
                error_reason="stored signal receipt is invalid",
            )
        return _restore_guard_from_ack(
            receipt,
            entry,
            envelope,
            execution_state_dir=execution_state_dir,
            require_unresolved_binding=require_unresolved_binding,
        )

    if entry.status not in {OutboxStatus.PREPARED, OutboxStatus.UNRESOLVED}:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code="signal_outbox_state_invalid",
            error_reason="delivery is not in a dispatchable durable state",
        )

    if (
        not isinstance(secret, str)
        or not secret.strip()
        or secret != secret.strip()
    ):
        outcome = (
            ReceiptOutcome.UNRESOLVED
            if entry.attempt_count > 0
            else ReceiptOutcome.BLOCKED
        )
        return _envelope_receipt(
            envelope,
            outcome=outcome,
            error_code="signal_signing_failed",
            error_reason="signal signing failed before request",
        )

    if envelope.payload["action"] in {"BUY", "SELL"}:
        return _deliver_order(
            envelope=envelope,
            entry=entry,
            outbox=outbox,
            url=url,
            secret=secret,
            http_post=http_post,
            execution_state_dir=execution_state_dir,
            expected_execution_mode=expected_execution_mode,
            clock=clock,
            require_unresolved_binding=require_unresolved_binding,
        )
    return _deliver_without_guard(
        envelope=envelope,
        outbox=outbox,
        url=url,
        secret=secret,
        http_post=http_post,
        expected_execution_mode=expected_execution_mode,
        clock=clock,
    )


def _deliver_order(
    *,
    envelope: SignalV2Envelope,
    entry: OutboxEntry,
    outbox: SignalOutbox,
    url: str,
    secret: str,
    http_post: HttpPost,
    execution_state_dir: Path | None,
    expected_execution_mode: object,
    clock: Clock,
    require_unresolved_binding: bool,
) -> SignalReceipt:
    payload = envelope.payload
    market = str(payload["market"])
    guard = ExecutionGuardStore(execution_state_dir)
    try:
        # Stable ordering: caller already owns delivery lock, then takes market lock.
        with guard.market_lock(market):
            state = guard.ensure_initialized(market)
            allowed = (
                entry.attempt_count > 0
                and _guard_binding_matches(state, envelope)
                if require_unresolved_binding
                else _guard_allows_attempt(state, entry, envelope)
            )
            if not allowed:
                return _guard_mismatch_receipt(envelope)

            dispatch_or_receipt = _claim_attempt(
                outbox,
                envelope,
                secret=secret,
                now=clock(),
            )
            if isinstance(dispatch_or_receipt, SignalReceipt):
                return dispatch_or_receipt
            dispatch, headers = dispatch_or_receipt

            try:
                guard.mark_submitting(
                    market=market,
                    action=str(payload["action"]),
                    decision_id=envelope.decision_id,
                    request_id=envelope.delivery_id,
                    request_body_sha256=envelope.request_body_sha256,
                    profile=str(payload["profile"]),
                    mode=str(payload["executionMode"]),
                )
            except Exception:
                _best_effort_unresolved(
                    outbox,
                    dispatch,
                    error_code="execution_guard_unavailable",
                    error_reason="execution guard could not record submission",
                    now=clock(),
                )
                return _envelope_receipt(
                    envelope,
                    outcome=ReceiptOutcome.BLOCKED,
                    error_code="execution_guard_unavailable",
                    error_reason="execution guard could not record submission",
                )

            receipt = _request_receipt(
                envelope=envelope,
                url=url,
                body=dispatch.body,
                headers=headers,
                http_post=http_post,
                expected_execution_mode=expected_execution_mode,
            )
            receipt = _persist_receipt(outbox, dispatch, receipt, now=clock())
            try:
                guard.finish(receipt)
            except Exception:
                return replace(
                    receipt,
                    outcome=ReceiptOutcome.UNRESOLVED,
                    error_code="execution_guard_persist_failed",
                    error_reason="execution guard could not persist the typed receipt",
                )
            return receipt
    except ExecutionGuardError:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code="execution_guard_unavailable",
            error_reason="execution guard is unavailable",
        )


def _deliver_without_guard(
    *,
    envelope: SignalV2Envelope,
    outbox: SignalOutbox,
    url: str,
    secret: str,
    http_post: HttpPost,
    expected_execution_mode: object,
    clock: Clock,
) -> SignalReceipt:
    dispatch_or_receipt = _claim_attempt(
        outbox,
        envelope,
        secret=secret,
        now=clock(),
    )
    if isinstance(dispatch_or_receipt, SignalReceipt):
        return dispatch_or_receipt
    dispatch, headers = dispatch_or_receipt
    receipt = _request_receipt(
        envelope=envelope,
        url=url,
        body=dispatch.body,
        headers=headers,
        http_post=http_post,
        expected_execution_mode=expected_execution_mode,
    )
    return _persist_receipt(outbox, dispatch, receipt, now=clock())


def _claim_attempt(
    outbox: SignalOutbox,
    envelope: SignalV2Envelope,
    *,
    secret: str,
    now: datetime,
) -> tuple[OutboxDispatch, dict[str, str]] | SignalReceipt:
    try:
        headers = _signature_headers(envelope.body, secret)
    except SignalContractError as exc:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code=exc.code,
            error_reason=exc.reason,
        )
    try:
        dispatch = outbox.claim_for_attempt(envelope.delivery_id, now=now)
    except OutboxExpiredUnsent:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.CONFIRMED_NO_ORDER,
            error_code="signal_expired",
            error_reason="signal expired before its first transport attempt",
        )
    except SignalOutboxError as exc:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code=exc.code,
            error_reason=exc.reason,
        )
    except Exception:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code="signal_outbox_unavailable",
            error_reason="durable signal attempt could not be committed",
        )
    if dispatch.body != envelope.body or dispatch.body_sha256 != envelope.request_body_sha256:
        _best_effort_unresolved(
            outbox,
            dispatch,
            error_code="signal_outbox_corrupt",
            error_reason="claimed body does not match its durable binding",
            now=now,
        )
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.BLOCKED,
            error_code="signal_outbox_corrupt",
            error_reason="claimed body does not match its durable binding",
        )
    return dispatch, headers


def _request_receipt(
    *,
    envelope: SignalV2Envelope,
    url: str,
    body: bytes,
    headers: dict[str, str],
    http_post: HttpPost,
    expected_execution_mode: object,
) -> SignalReceipt:
    try:
        response = http_post(url, data=body, headers=headers, timeout=10)
    except requests.exceptions.RequestException:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.UNRESOLVED,
            error_code="transport_error",
            error_reason="trade-core request failed",
        )

    http_status = response.status_code
    try:
        response_payload = response.json()
    except ValueError:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.UNRESOLVED,
            error_code="invalid_response_json",
            error_reason="response body is not valid JSON",
            http_status=http_status,
        )

    try:
        core_response = parse_core_signal_response(
            response_payload,
            expected_action=str(envelope.payload["action"]),
            expected_decision_id=envelope.decision_id,
            expected_delivery_id=envelope.delivery_id,
            expected_request_body_sha256=envelope.request_body_sha256,
        )
    except SignalResponseContractError as exc:
        return _envelope_receipt(
            envelope,
            outcome=ReceiptOutcome.UNRESOLVED,
            error_code=exc.code,
            error_reason=exc.reason,
            http_status=http_status,
        )
    return _typed_core_receipt(
        envelope,
        http_status=http_status,
        core_response=core_response,
        expected_execution_mode=expected_execution_mode,
    )


def _typed_core_receipt(
    envelope: SignalV2Envelope,
    *,
    http_status: int,
    core_response: CoreSignalResponse,
    expected_execution_mode: object,
) -> SignalReceipt:
    outcome = classify_core_signal_response(http_status, core_response)
    if (
        core_response.dry_run is not None
        and isinstance(expected_execution_mode, str)
        and core_response.dry_run != (expected_execution_mode == "DRY_RUN")
    ):
        outcome = ReceiptOutcome.UNRESOLVED
        error_code = "response_scope_mismatch"
        error_reason = "response dryRun does not match the requested execution mode"
    elif outcome is ReceiptOutcome.UNRESOLVED:
        error_code = "unresolved_core_result"
        error_reason = "core result requires reconciliation or exact retry"
    else:
        error_code = None
        error_reason = None

    return SignalReceipt(
        receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
        outcome=outcome,
        market=str(envelope.payload["market"]),
        action=str(envelope.payload["action"]),
        decision_id=envelope.decision_id,
        request_id=envelope.delivery_id,
        request_body_sha256=envelope.request_body_sha256,
        received_at=utc_now(),
        http_status=http_status,
        core_response=core_response,
        error_code=error_code,
        error_reason=error_reason,
    )


def _persist_receipt(
    outbox: SignalOutbox,
    dispatch: OutboxDispatch,
    receipt: SignalReceipt,
    *,
    now: datetime,
) -> SignalReceipt:
    try:
        if _should_acknowledge(receipt):
            core = receipt.core_response
            if core is None or receipt.http_status is None:
                raise ValueError("terminal receipt lacks typed Core correlation")
            outbox.acknowledge(
                dispatch.delivery_id,
                dispatch.attempt_number,
                receipt_code=core.code,
                receipt={
                    "httpStatus": receipt.http_status,
                    "response": dict(core.raw_fields),
                },
                now=now,
            )
        else:
            outbox.record_unresolved(
                dispatch.delivery_id,
                dispatch.attempt_number,
                error_code=receipt.error_code or "unresolved_core_result",
                error_reason=receipt.error_reason or "signal result is unresolved",
                now=now,
            )
    except Exception:
        return replace(
            receipt,
            outcome=ReceiptOutcome.UNRESOLVED,
            error_code="signal_outbox_persist_failed",
            error_reason="durable signal receipt could not be persisted",
        )
    return receipt


def _should_acknowledge(receipt: SignalReceipt) -> bool:
    if receipt.core_response is None or receipt.http_status is None:
        return False
    if receipt.http_status == 202:
        return False
    if 200 <= receipt.http_status < 300:
        return True
    if 400 <= receipt.http_status < 500:
        return True
    return receipt.outcome is not ReceiptOutcome.UNRESOLVED


def _acknowledged_receipt(
    entry: OutboxEntry,
    envelope: SignalV2Envelope,
    expected_execution_mode: object,
) -> SignalReceipt:
    if entry.receipt_body is None:
        raise ValueError("acknowledged outbox entry has no receipt")
    stored = json.loads(entry.receipt_body.decode("utf-8"))
    if not isinstance(stored, dict) or set(stored) != {"httpStatus", "response"}:
        raise ValueError("stored receipt wrapper is invalid")
    http_status = stored["httpStatus"]
    if type(http_status) is not int or not 100 <= http_status <= 599:
        raise ValueError("stored HTTP status is invalid")
    core = parse_core_signal_response(
        stored["response"],
        expected_action=str(envelope.payload["action"]),
        expected_decision_id=envelope.decision_id,
        expected_delivery_id=envelope.delivery_id,
        expected_request_body_sha256=envelope.request_body_sha256,
    )
    return _typed_core_receipt(
        envelope,
        http_status=http_status,
        core_response=core,
        expected_execution_mode=expected_execution_mode,
    )


def _restore_guard_from_ack(
    receipt: SignalReceipt,
    entry: OutboxEntry,
    envelope: SignalV2Envelope,
    *,
    execution_state_dir: Path | None,
    require_unresolved_binding: bool,
) -> SignalReceipt:
    if receipt.action not in {"BUY", "SELL"}:
        return receipt
    guard = ExecutionGuardStore(execution_state_dir)
    try:
        # Stable ordering: caller already owns delivery lock, then takes market lock.
        with guard.market_lock(receipt.market):
            state = guard.ensure_initialized(receipt.market)
            if require_unresolved_binding and not _guard_binding_matches(state, envelope):
                return _guard_mismatch_receipt(envelope)
            if state.status is ExecutionGuardStatus.RESOLVED_FILLED:
                return (
                    receipt
                    if _guard_identity_matches(state, envelope)
                    else _guard_mismatch_receipt(envelope)
                )
            if state.status is ExecutionGuardStatus.CLEAR:
                if receipt.outcome in {
                    ReceiptOutcome.CONFIRMED_NO_ORDER,
                    ReceiptOutcome.CONFIRMED_NO_FILL,
                }:
                    return receipt
            elif not _guard_binding_matches(state, envelope):
                return _guard_mismatch_receipt(envelope)

            guard.mark_submitting(
                market=receipt.market,
                action=receipt.action,
                decision_id=envelope.decision_id,
                request_id=envelope.delivery_id,
                request_body_sha256=envelope.request_body_sha256,
                profile=entry.profile,
                mode=entry.execution_mode,
            )
            guard.finish(receipt)
            return receipt
    except Exception:
        return replace(
            receipt,
            outcome=ReceiptOutcome.UNRESOLVED,
            error_code="execution_guard_persist_failed",
            error_reason="execution guard could not restore acknowledged receipt",
        )


def _guard_allows_attempt(
    state: MarketExecutionState,
    entry: OutboxEntry,
    envelope: SignalV2Envelope,
) -> bool:
    if state.status is ExecutionGuardStatus.CLEAR:
        return True
    return entry.attempt_count > 0 and _guard_binding_matches(state, envelope)


def _guard_binding_matches(
    state: MarketExecutionState,
    envelope: SignalV2Envelope,
) -> bool:
    return (
        state.status is ExecutionGuardStatus.UNRESOLVED
        and _guard_identity_matches(state, envelope)
    )


def _guard_identity_matches(
    state: MarketExecutionState,
    envelope: SignalV2Envelope,
) -> bool:
    payload = envelope.payload
    return (
        state.market == payload["market"]
        and state.action == payload["action"]
        and state.profile == payload["profile"]
        and state.mode == payload["executionMode"]
        and state.decision_id == envelope.decision_id
        and state.request_id == envelope.delivery_id
        and state.request_body_sha256 == envelope.request_body_sha256
    )


def _recovery_binding_matches(
    state: MarketExecutionState,
    entry: OutboxEntry,
    envelope: SignalV2Envelope,
    *,
    expected_profile: str,
    expected_mode: str,
) -> bool:
    payload = envelope.payload
    return (
        state.status is ExecutionGuardStatus.UNRESOLVED
        and state.request_id == entry.delivery_id == envelope.delivery_id
        and state.decision_id == entry.decision_id == envelope.decision_id
        and state.profile == entry.profile == payload["profile"]
        and state.mode == entry.execution_mode == payload["executionMode"]
        and state.market == entry.market == payload["market"]
        and state.action == entry.action == payload["action"]
        and entry.action in {"BUY", "SELL"}
        and state.request_body_sha256
        == entry.body_sha256
        == envelope.request_body_sha256
        and entry.body == envelope.body
        and expected_profile == entry.profile
        and expected_mode == entry.execution_mode
    )


def _guard_mismatch_receipt(envelope: SignalV2Envelope) -> SignalReceipt:
    return _envelope_receipt(
        envelope,
        outcome=ReceiptOutcome.BLOCKED,
        error_code="market_execution_unresolved",
        error_reason="market has a different unresolved execution",
    )


def _best_effort_unresolved(
    outbox: SignalOutbox,
    dispatch: OutboxDispatch,
    *,
    error_code: str,
    error_reason: str,
    now: datetime,
) -> None:
    try:
        outbox.record_unresolved(
            dispatch.delivery_id,
            dispatch.attempt_number,
            error_code=error_code,
            error_reason=error_reason,
            now=now,
        )
    except Exception:
        pass


def _signature_headers(body: bytes, secret: str) -> dict[str, str]:
    timestamp = str(int(time.time()))
    return {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: hmac_signature(secret, timestamp, body),
    }


def _outbox_path(explicit: str | Path | None) -> Path:
    if explicit is not None:
        return Path(explicit)
    configured = os.getenv(SIGNAL_OUTBOX_PATH_ENV)
    return Path(configured) if configured else DEFAULT_SIGNAL_OUTBOX_PATH


def _checked_now(value: datetime | None) -> tuple[datetime, str | None]:
    current = _utc_whole_second() if value is None else value
    if not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
        return datetime.now(timezone.utc).replace(microsecond=0), "delivery clock must be timezone-aware"
    return current.astimezone(timezone.utc).replace(microsecond=0), None


def _utc_whole_second() -> datetime:
    return utc_now().astimezone(timezone.utc).replace(microsecond=0)


def _normalized_market(value: object) -> tuple[str, str | None]:
    try:
        return canonical_market(value), None
    except ExecutionGuardError:
        fallback = value.strip().upper() if isinstance(value, str) else ""
        return fallback, "market must be a non-empty canonical market"


def _normalized_action(value: object) -> str:
    return value.strip().upper() if isinstance(value, str) else ""


def _local_receipt(
    *,
    market: str,
    action: str,
    outcome: ReceiptOutcome,
    error_code: str,
    error_reason: str,
) -> SignalReceipt:
    return SignalReceipt(
        receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
        outcome=outcome,
        market=market,
        action=action,
        decision_id="",
        request_id="",
        request_body_sha256="",
        received_at=utc_now(),
        http_status=None,
        error_code=error_code,
        error_reason=error_reason,
    )


def _envelope_receipt(
    envelope: SignalV2Envelope,
    *,
    outcome: ReceiptOutcome,
    error_code: str,
    error_reason: str,
    http_status: int | None = None,
) -> SignalReceipt:
    return SignalReceipt(
        receipt_schema_version=SIGNAL_RECEIPT_SCHEMA_VERSION,
        outcome=outcome,
        market=str(envelope.payload["market"]),
        action=str(envelope.payload["action"]),
        decision_id=envelope.decision_id,
        request_id=envelope.delivery_id,
        request_body_sha256=envelope.request_body_sha256,
        received_at=utc_now(),
        http_status=http_status,
        error_code=error_code,
        error_reason=error_reason,
    )

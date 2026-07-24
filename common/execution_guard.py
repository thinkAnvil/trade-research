"""Durable market-scoped execution guard for fail-closed signal sending."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from common.signal_receipt import ReceiptOutcome, SignalReceipt

if TYPE_CHECKING:
    from common.execution_result_client import ExecutionResult


EXECUTION_GUARD_SCHEMA_VERSION = 2
LEGACY_EXECUTION_GUARD_SCHEMA_VERSION = 1
EXECUTION_GUARD_STATE_FIELDS = frozenset({
    "schemaVersion", "market", "status", "phase", "updatedAt", "action",
    "profile", "mode", "decisionId", "requestId", "clientIdentifier",
    "requestBodySha256", "receivedAt", "httpStatus", "outcome", "orderId",
    "orderStatus", "responseCode", "errorCode", "resolution",
    "executedVolume", "executedAmount", "averageFillPrice",
    "remainingVolume", "resultSource", "resultAsOf", "reconciledAt",
    "stateCommitAcknowledgedAt",
})
LEGACY_EXECUTION_GUARD_STATE_FIELDS = frozenset({
    "schemaVersion", "market", "status", "phase", "updatedAt", "decisionId",
    "requestId", "requestBodySha256", "receivedAt", "httpStatus", "outcome",
    "orderId", "orderStatus", "responseCode", "errorCode",
})
DEFAULT_EXECUTION_STATE_DIR = Path(__file__).resolve().parent.parent / "data"


class ExecutionGuardStatus(str, Enum):
    CLEAR = "CLEAR"
    UNRESOLVED = "UNRESOLVED"
    RESOLVED_FILLED = "RESOLVED_FILLED"
    RESOLVED_PARTIAL = "RESOLVED_PARTIAL"


class ExecutionGuardPhase(str, Enum):
    IDLE = "IDLE"
    SUBMITTING = "SUBMITTING"
    RESULT_UNKNOWN = "RESULT_UNKNOWN"
    AWAITING_STATE_COMMIT = "AWAITING_STATE_COMMIT"
    RESULT_KNOWN_PARTIAL = "RESULT_KNOWN_PARTIAL"


class ExecutionGuardError(RuntimeError):
    pass


class ExecutionGuardMismatchError(ExecutionGuardError):
    """A valid state/result pair cannot belong to the same submitted execution."""


class MarketBlockedError(ExecutionGuardError):

    def __init__(self, state: "MarketExecutionState") -> None:
        super().__init__(
            f"market {state.market} is blocked by {state.status.value}/{state.phase.value}"
        )
        self.state = state


@dataclass(frozen=True, slots=True)
class MarketExecutionState:
    schema_version: int
    market: str
    status: ExecutionGuardStatus
    phase: ExecutionGuardPhase
    updated_at: str
    action: str | None = None
    profile: str | None = None
    mode: str | None = None
    decision_id: str | None = None
    request_id: str | None = None
    client_identifier: str | None = None
    request_body_sha256: str | None = None
    received_at: str | None = None
    http_status: int | None = None
    outcome: str | None = None
    order_id: str | None = None
    order_status: str | None = None
    response_code: str | None = None
    error_code: str | None = None
    resolution: str | None = None
    executed_volume: str | None = None
    executed_amount: str | None = None
    average_fill_price: str | None = None
    remaining_volume: str | None = None
    result_source: str | None = None
    result_as_of: str | None = None
    reconciled_at: str | None = None
    state_commit_acknowledged_at: str | None = None


class ExecutionGuardStore:

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else DEFAULT_EXECUTION_STATE_DIR

    def state_path(self, market: str) -> Path:
        return self.data_dir / f"execution_state_{_slug(canonical_market(market))}.json"

    def lock_path(self, market: str) -> Path:
        return self.data_dir / f".execution_guard_{_slug(canonical_market(market))}.lock"

    def marker_path(self, market: str) -> Path:
        return self.data_dir / f".execution_guard_{_slug(canonical_market(market))}.initialized"

    @contextmanager
    def market_lock(self, market: str) -> Iterator[None]:
        market = canonical_market(market)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.lock_path(market)
        try:
            with lock_path.open("a+", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            raise ExecutionGuardError(
                f"cannot acquire execution guard lock for {market}"
            ) from exc

    def ensure_initialized(self, market: str) -> MarketExecutionState:
        market = canonical_market(market)
        state_path = self.state_path(market)
        marker_path = self.marker_path(market)

        if not state_path.exists() and marker_path.exists():
            raise ExecutionGuardError(
                f"execution state is missing after initialization for {market}"
            )

        if state_path.exists():
            state = self.read(market)
            if not marker_path.exists():
                self._write_marker(marker_path)
            return state

        state = self._clear_state(market)
        self._write_state(state)
        self._write_marker(marker_path)
        return state

    def read(self, market: str) -> MarketExecutionState:
        market = canonical_market(market)
        path = self.state_path(market)
        if not path.exists():
            if self.marker_path(market).exists():
                raise ExecutionGuardError(
                    f"execution state is missing after initialization for {market}"
                )
            return self._clear_state(market)

        try:
            raw = json.loads(
                path.read_text(encoding="utf-8"),
                object_pairs_hook=_unique_json_object,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ExecutionGuardError(
                f"execution state is unreadable for {market}"
            ) from exc

        state = self._parse_state(raw, expected_market=market)
        if raw.get("schemaVersion") == LEGACY_EXECUTION_GUARD_SCHEMA_VERSION:
            self._write_state(state)
        return state

    def assert_clear(self, market: str) -> MarketExecutionState:
        state = self.ensure_initialized(market)
        if state.status is not ExecutionGuardStatus.CLEAR:
            raise MarketBlockedError(state)
        return state

    def mark_submitting(
        self,
        *,
        market: str,
        action: str,
        decision_id: str,
        request_id: str,
        request_body_sha256: str,
        profile: str,
        mode: str,
    ) -> MarketExecutionState:
        normalized_market = canonical_market(market)
        normalized_action = _order_action(action)
        normalized_profile = _required_non_blank_string(profile, "profile")
        normalized_mode = _required_execution_mode(mode)
        normalized_decision_id = _required_non_blank_string(
            decision_id,
            "decisionId",
        )
        normalized_request_id = _required_non_blank_string(request_id, "requestId")
        client_identifier = _client_identifier_for_request(normalized_request_id)
        normalized_body_hash = _request_body_hash(request_body_sha256)
        state = MarketExecutionState(
            schema_version=EXECUTION_GUARD_SCHEMA_VERSION,
            market=normalized_market,
            status=ExecutionGuardStatus.UNRESOLVED,
            phase=ExecutionGuardPhase.SUBMITTING,
            updated_at=_utc_now_iso(),
            action=normalized_action,
            profile=normalized_profile,
            mode=normalized_mode,
            decision_id=normalized_decision_id,
            request_id=normalized_request_id,
            client_identifier=client_identifier,
            request_body_sha256=normalized_body_hash,
            outcome=ReceiptOutcome.UNRESOLVED.value,
            error_code="submission_in_progress",
        )
        self._write_state(state)
        return state

    def finish(self, receipt: SignalReceipt) -> MarketExecutionState:
        if receipt.outcome is ReceiptOutcome.BLOCKED:
            return self.read(receipt.market)

        current = self.read(receipt.market)
        self._assert_receipt_matches(current, receipt)
        core = receipt.core_response
        if receipt.outcome is ReceiptOutcome.UNRESOLVED:
            status = ExecutionGuardStatus.UNRESOLVED
            phase = ExecutionGuardPhase.RESULT_UNKNOWN
            resolution = None
            error_code = receipt.error_code
        elif receipt.outcome is ReceiptOutcome.CONFIRMED_FILLED:
            status = ExecutionGuardStatus.RESOLVED_FILLED
            phase = ExecutionGuardPhase.AWAITING_STATE_COMMIT
            resolution = "RESOLVED"
            error_code = "strategy_state_commit_required"
        else:
            status = ExecutionGuardStatus.CLEAR
            phase = ExecutionGuardPhase.IDLE
            resolution = (
                "RESOLVED"
                if receipt.outcome is ReceiptOutcome.CONFIRMED_NO_FILL
                else None
            )
            error_code = receipt.error_code

        state = replace(
            current,
            status=status,
            phase=phase,
            updated_at=_utc_now_iso(),
            received_at=_datetime_iso(receipt.received_at),
            http_status=receipt.http_status,
            outcome=receipt.outcome.value,
            order_id=(
                core.order_id
                if core is not None and core.order_id is not None
                else current.order_id
            ),
            order_status=(
                core.status.value
                if core is not None and core.status is not None
                else current.order_status
            ),
            response_code=core.code if core is not None else None,
            error_code=error_code,
            resolution=resolution,
        )

        self._write_state(state)
        return state

    def apply_reconciliation(
        self,
        result: "ExecutionResult",
        *,
        expected_market: str | None = None,
    ) -> MarketExecutionState:
        market = canonical_market(expected_market or result.market)
        current = self.read(market)
        if current.status is not ExecutionGuardStatus.UNRESOLVED:
            return current
        self._assert_result_matches(current, result)

        resolution = result.resolution.value
        if result.status.value == "FILLED":
            status = ExecutionGuardStatus.RESOLVED_FILLED
            phase = ExecutionGuardPhase.AWAITING_STATE_COMMIT
            error_code = "strategy_state_commit_required"
        elif resolution == "RESOLVED_PARTIAL":
            status = ExecutionGuardStatus.RESOLVED_PARTIAL
            phase = ExecutionGuardPhase.RESULT_KNOWN_PARTIAL
            error_code = "terminal_partial_fill_requires_manual_resolution"
        elif resolution == "RESOLVED":
            status = ExecutionGuardStatus.CLEAR
            phase = ExecutionGuardPhase.IDLE
            error_code = None
        else:
            status = ExecutionGuardStatus.UNRESOLVED
            phase = ExecutionGuardPhase.RESULT_UNKNOWN
            error_code = "execution_still_unresolved"

        state = replace(
            current,
            status=status,
            phase=phase,
            updated_at=_utc_now_iso(),
            http_status=200,
            outcome=resolution,
            order_id=result.order_id,
            order_status=result.status.value,
            response_code="execution_reconciled",
            error_code=error_code,
            resolution=resolution,
            executed_volume=str(result.executed_volume),
            executed_amount=str(result.executed_amount),
            average_fill_price=(
                str(result.average_fill_price) if result.average_fill_price is not None else None
            ),
            remaining_volume=(
                str(result.remaining_volume) if result.remaining_volume is not None else None
            ),
            result_source=result.source,
            result_as_of=result.as_of,
            reconciled_at=result.reconciled_at,
        )
        self._write_state(state)
        return state

    def acknowledge_state_commit(
        self,
        *,
        market: str,
        decision_id: str,
        action: str,
    ) -> MarketExecutionState:
        """Clear only the exact filled execution after strategy state is durable."""
        market = canonical_market(market)
        with self.market_lock(market):
            current = self.read(market)
            if (
                current.status is not ExecutionGuardStatus.RESOLVED_FILLED
                or current.phase is not ExecutionGuardPhase.AWAITING_STATE_COMMIT
            ):
                raise ExecutionGuardMismatchError(
                    "execution state is not awaiting a filled state commit"
                )
            if current.decision_id != decision_id:
                raise ExecutionGuardMismatchError(
                    "state commit decisionId does not match execution state"
                )
            if current.action != _order_action(action):
                raise ExecutionGuardMismatchError(
                    "state commit action does not match execution state"
                )

            acknowledged_at = _utc_now_iso()
            state = replace(
                current,
                status=ExecutionGuardStatus.CLEAR,
                phase=ExecutionGuardPhase.IDLE,
                updated_at=acknowledged_at,
                response_code="strategy_state_commit_acknowledged",
                error_code=None,
                state_commit_acknowledged_at=acknowledged_at,
            )
            self._write_state(state)
            return state

    @staticmethod
    def _assert_receipt_matches(
        current: MarketExecutionState,
        receipt: SignalReceipt,
    ) -> None:
        if (
            current.status is not ExecutionGuardStatus.UNRESOLVED
            or current.phase is not ExecutionGuardPhase.SUBMITTING
        ):
            raise ExecutionGuardMismatchError(
                "signal receipt does not follow a submitting execution state"
            )
        expected = (
            ("market", current.market, receipt.market),
            ("action", current.action, receipt.action),
            ("decisionId", current.decision_id, receipt.decision_id),
            ("requestId", current.request_id, receipt.request_id),
            (
                "requestBodySha256",
                current.request_body_sha256,
                receipt.request_body_sha256,
            ),
        )
        for field, stored, received in expected:
            if stored != received:
                raise ExecutionGuardMismatchError(
                    f"signal receipt {field} does not match execution state"
                )

    @staticmethod
    def _assert_result_matches(
        current: MarketExecutionState,
        result: "ExecutionResult",
    ) -> None:
        expected = (
            ("market", current.market, result.market),
            ("side", current.action, result.side),
            ("decisionId", current.decision_id, result.decision_id),
            (
                "clientIdentifier",
                current.client_identifier,
                result.client_identifier,
            ),
        )
        if current.order_id is not None:
            expected += (("orderId", current.order_id, result.order_id),)
        if current.profile is not None:
            expected += (("profile", current.profile, result.profile),)
        if current.mode is not None:
            expected += (("mode", current.mode, result.mode),)
        for field, stored, received in expected:
            if stored != received:
                raise ExecutionGuardMismatchError(
                    f"reconciliation {field} does not match execution state"
                )

    def _clear_state(
        self,
        market: str,
        *,
        receipt: SignalReceipt | None = None,
    ) -> MarketExecutionState:
        market = canonical_market(market)
        core = receipt.core_response if receipt is not None else None
        return MarketExecutionState(
            schema_version=EXECUTION_GUARD_SCHEMA_VERSION,
            market=market,
            status=ExecutionGuardStatus.CLEAR,
            phase=ExecutionGuardPhase.IDLE,
            updated_at=_utc_now_iso(),
            decision_id=receipt.decision_id if receipt is not None else None,
            request_id=receipt.request_id if receipt is not None else None,
            request_body_sha256=receipt.request_body_sha256 if receipt is not None else None,
            received_at=_datetime_iso(receipt.received_at) if receipt is not None else None,
            http_status=receipt.http_status if receipt is not None else None,
            outcome=receipt.outcome.value if receipt is not None else None,
            order_id=core.order_id if core is not None else None,
            order_status=core.status.value if core is not None and core.status is not None else None,
            response_code=core.code if core is not None else None,
            error_code=receipt.error_code if receipt is not None else None,
        )

    def _parse_state(self, raw: object, *, expected_market: str) -> MarketExecutionState:
        if not isinstance(raw, dict):
            raise ExecutionGuardError(
                f"execution state must be a JSON object for {expected_market}"
            )
        schema_version = raw.get("schemaVersion")
        if type(schema_version) is not int:
            raise ExecutionGuardError(
                f"unsupported execution state schema for {expected_market}"
            )
        if schema_version == LEGACY_EXECUTION_GUARD_SCHEMA_VERSION:
            if set(raw) != LEGACY_EXECUTION_GUARD_STATE_FIELDS:
                raise ExecutionGuardError(
                    f"legacy execution state fields are invalid for {expected_market}"
                )
            if raw.get("status") != "CLEAR" or raw.get("phase") != "IDLE":
                raise ExecutionGuardError(
                    f"legacy non-clear execution state cannot be migrated for {expected_market}"
                )
            for field in (
                "decisionId", "requestId", "outcome", "orderId",
                "orderStatus", "responseCode", "errorCode",
            ):
                _optional_non_blank_string(raw.get(field), field)
            legacy_hash = raw.get("requestBodySha256")
            if legacy_hash is not None:
                _request_body_hash(legacy_hash)
            _optional_iso_timestamp(raw.get("receivedAt"), "receivedAt")
            _optional_http_status(raw.get("httpStatus"), expected_market)
            migrated = dict.fromkeys(EXECUTION_GUARD_STATE_FIELDS)
            migrated.update({
                "schemaVersion": EXECUTION_GUARD_SCHEMA_VERSION,
                "market": raw.get("market"),
                "status": "CLEAR",
                "phase": "IDLE",
                "updatedAt": raw.get("updatedAt"),
            })
            raw = migrated
        elif schema_version == EXECUTION_GUARD_SCHEMA_VERSION:
            if set(raw) != EXECUTION_GUARD_STATE_FIELDS:
                raise ExecutionGuardError(
                    f"execution state fields are invalid for {expected_market}"
                )
        else:
            raise ExecutionGuardError(
                f"unsupported execution state schema for {expected_market}"
            )
        if raw.get("market") != expected_market:
            raise ExecutionGuardError(
                f"execution state market mismatch for {expected_market}"
            )
        try:
            status = ExecutionGuardStatus(raw["status"])
            phase = ExecutionGuardPhase(raw["phase"])
        except (KeyError, ValueError, TypeError) as exc:
            raise ExecutionGuardError(
                f"invalid execution state status for {expected_market}"
            ) from exc

        updated_at = _required_iso_timestamp(raw.get("updatedAt"), "updatedAt")

        allowed_phases = {
            ExecutionGuardStatus.CLEAR: {ExecutionGuardPhase.IDLE},
            ExecutionGuardStatus.UNRESOLVED: {
                ExecutionGuardPhase.SUBMITTING,
                ExecutionGuardPhase.RESULT_UNKNOWN,
            },
            ExecutionGuardStatus.RESOLVED_FILLED: {
                ExecutionGuardPhase.AWAITING_STATE_COMMIT,
            },
            ExecutionGuardStatus.RESOLVED_PARTIAL: {
                ExecutionGuardPhase.RESULT_KNOWN_PARTIAL,
            },
        }
        if phase not in allowed_phases[status]:
            raise ExecutionGuardError(
                f"execution state status/phase is inconsistent for {expected_market}"
            )

        if status is not ExecutionGuardStatus.CLEAR:
            for field in (
                "action",
                "profile",
                "mode",
                "decisionId",
                "requestId",
                "clientIdentifier",
                "requestBodySha256",
            ):
                value = raw.get(field)
                if (
                    not isinstance(value, str)
                    or not value.strip()
                    or value != value.strip()
                ):
                    raise ExecutionGuardError(
                        f"blocked execution state {field} is invalid for {expected_market}"
                    )
            if raw["action"] != _order_action(raw["action"]):
                raise ExecutionGuardError(
                    f"blocked execution state action is non-canonical for {expected_market}"
                )
            if raw["mode"] != _required_execution_mode(raw["mode"]):
                raise ExecutionGuardError(
                    f"blocked execution state mode is non-canonical for {expected_market}"
                )
            if raw["requestBodySha256"] != _request_body_hash(
                raw["requestBodySha256"]
            ):
                raise ExecutionGuardError(
                    "blocked execution state requestBodySha256 is non-canonical "
                    f"for {expected_market}"
                )

        request_id = _optional_non_blank_string(raw.get("requestId"), "requestId")
        client_identifier = _optional_non_blank_string(
            raw.get("clientIdentifier"),
            "clientIdentifier",
        )
        if status is not ExecutionGuardStatus.CLEAR and (
            client_identifier != _client_identifier_for_request(request_id)
        ):
            raise ExecutionGuardError(
                f"blocked execution state clientIdentifier is invalid for {expected_market}"
            )

        action = _optional_non_blank_string(raw.get("action"), "action")
        if action is not None:
            action = _order_action(action)
        profile = _optional_non_blank_string(raw.get("profile"), "profile")
        mode = _optional_execution_mode(raw.get("mode"))
        order_status = _optional_non_blank_string(raw.get("orderStatus"), "orderStatus")
        if order_status is not None and order_status not in {
            "PENDING",
            "PARTIALLY_FILLED",
            "FILLED",
            "CANCELLED_PARTIALLY_FILLED",
            "CANCELLED",
            "FAILED",
        }:
            raise ExecutionGuardError(
                f"execution state orderStatus is invalid for {expected_market}"
            )
        resolution = _optional_non_blank_string(raw.get("resolution"), "resolution")
        if resolution is not None and resolution not in {
            "RESOLVED",
            "RESOLVED_PARTIAL",
            "UNRESOLVED",
        }:
            raise ExecutionGuardError(
                f"execution state resolution is invalid for {expected_market}"
            )
        if status is ExecutionGuardStatus.RESOLVED_FILLED and (
            order_status != "FILLED" or resolution != "RESOLVED"
        ):
            raise ExecutionGuardError(
                f"filled execution state result is inconsistent for {expected_market}"
            )
        if status is ExecutionGuardStatus.RESOLVED_PARTIAL and (
            order_status != "CANCELLED_PARTIALLY_FILLED"
            or resolution != "RESOLVED_PARTIAL"
        ):
            raise ExecutionGuardError(
                f"partial execution state result is inconsistent for {expected_market}"
            )

        http_status = _optional_http_status(raw.get("httpStatus"), expected_market)

        return MarketExecutionState(
            schema_version=EXECUTION_GUARD_SCHEMA_VERSION,
            market=raw["market"],
            status=status,
            phase=phase,
            updated_at=updated_at,
            action=action,
            profile=profile,
            mode=mode,
            decision_id=_optional_non_blank_string(raw.get("decisionId"), "decisionId"),
            request_id=request_id,
            client_identifier=client_identifier,
            request_body_sha256=_optional_non_blank_string(
                raw.get("requestBodySha256"),
                "requestBodySha256",
            ),
            received_at=_optional_iso_timestamp(raw.get("receivedAt"), "receivedAt"),
            http_status=http_status,
            outcome=_optional_non_blank_string(raw.get("outcome"), "outcome"),
            order_id=_optional_non_blank_string(raw.get("orderId"), "orderId"),
            order_status=order_status,
            response_code=_optional_non_blank_string(raw.get("responseCode"), "responseCode"),
            error_code=_optional_non_blank_string(raw.get("errorCode"), "errorCode"),
            resolution=resolution,
            executed_volume=_optional_non_blank_string(
                raw.get("executedVolume"),
                "executedVolume",
            ),
            executed_amount=_optional_non_blank_string(
                raw.get("executedAmount"),
                "executedAmount",
            ),
            average_fill_price=_optional_non_blank_string(
                raw.get("averageFillPrice"),
                "averageFillPrice",
            ),
            remaining_volume=_optional_non_blank_string(
                raw.get("remainingVolume"),
                "remainingVolume",
            ),
            result_source=_optional_non_blank_string(
                raw.get("resultSource"),
                "resultSource",
            ),
            result_as_of=_optional_iso_timestamp(raw.get("resultAsOf"), "resultAsOf"),
            reconciled_at=_optional_iso_timestamp(
                raw.get("reconciledAt"),
                "reconciledAt",
            ),
            state_commit_acknowledged_at=_optional_iso_timestamp(
                raw.get("stateCommitAcknowledgedAt"),
                "stateCommitAcknowledgedAt",
            ),
        )

    def _write_state(self, state: MarketExecutionState) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        path = self.state_path(state.market)
        payload = {
            "schemaVersion": state.schema_version,
            "market": state.market,
            "status": state.status.value,
            "phase": state.phase.value,
            "updatedAt": state.updated_at,
            "action": state.action,
            "profile": state.profile,
            "mode": state.mode,
            "decisionId": state.decision_id,
            "requestId": state.request_id,
            "clientIdentifier": state.client_identifier,
            "requestBodySha256": state.request_body_sha256,
            "receivedAt": state.received_at,
            "httpStatus": state.http_status,
            "outcome": state.outcome,
            "orderId": state.order_id,
            "orderStatus": state.order_status,
            "responseCode": state.response_code,
            "errorCode": state.error_code,
            "resolution": state.resolution,
            "executedVolume": state.executed_volume,
            "executedAmount": state.executed_amount,
            "averageFillPrice": state.average_fill_price,
            "remainingVolume": state.remaining_volume,
            "resultSource": state.result_source,
            "resultAsOf": state.result_as_of,
            "reconciledAt": state.reconciled_at,
            "stateCommitAcknowledgedAt": state.state_commit_acknowledged_at,
        }
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            with tmp_path.open("w", encoding="utf-8") as file:
                json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp_path, path)
            _fsync_directory(path.parent)
        except OSError as exc:
            raise ExecutionGuardError(
                f"cannot persist execution state for {state.market}"
            ) from exc
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _write_marker(path: Path) -> None:
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            with tmp_path.open("w", encoding="utf-8") as file:
                file.write("initialized\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp_path, path)
            _fsync_directory(path.parent)
        except OSError as exc:
            raise ExecutionGuardError(
                f"cannot persist execution guard marker: {path}"
            ) from exc
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _slug(value: str) -> str:
    return value.replace("-", "_").replace("/", "_").replace(" ", "_")


def canonical_market(value: object) -> str:
    """Return the one durable key used for a market across guard entrypoints."""
    if not isinstance(value, str) or not value.strip():
        raise ExecutionGuardError("execution state market is invalid")
    return value.strip().upper()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _datetime_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _optional_non_blank_string(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ExecutionGuardError(f"execution state {field} is invalid")
    if value != value.strip():
        raise ExecutionGuardError(
            f"execution state {field} has non-canonical boundary whitespace"
        )
    return value


def _required_non_blank_string(value: object, field: str) -> str:
    parsed = _optional_non_blank_string(value, field)
    if parsed is None:
        raise ExecutionGuardError(f"execution state {field} is required")
    return parsed


def _optional_iso_timestamp(value: object, field: str) -> str | None:
    text = _optional_non_blank_string(value, field)
    if text is None:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ExecutionGuardError(
            f"execution state {field} must be a timezone-aware ISO timestamp"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ExecutionGuardError(
            f"execution state {field} must be a timezone-aware ISO timestamp"
        )
    return text


def _required_iso_timestamp(value: object, field: str) -> str:
    parsed = _optional_iso_timestamp(value, field)
    if parsed is None:
        raise ExecutionGuardError(f"execution state {field} is required")
    return parsed


def _optional_http_status(value: object, market: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 100 <= value <= 599:
        raise ExecutionGuardError(
            f"execution state httpStatus is invalid for {market}"
        )
    return value


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ExecutionGuardError(
                f"execution state contains duplicate field: {key}"
            )
        result[key] = value
    return result


def _order_action(value: object) -> str:
    if not isinstance(value, str) or value.strip().upper() not in {"BUY", "SELL"}:
        raise ExecutionGuardError("execution state action must be BUY or SELL")
    return value.strip().upper()


def _request_body_hash(value: object) -> str:
    parsed = _required_non_blank_string(value, "requestBodySha256")
    if len(parsed) != 64 or any(character not in "0123456789abcdef" for character in parsed):
        raise ExecutionGuardError(
            "execution state requestBodySha256 must be a SHA-256 hex digest"
        )
    return parsed


def _client_identifier_for_request(request_id: object) -> str:
    normalized = _required_non_blank_string(request_id, "requestId")
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return "tc-" + digest[:40]


def _optional_execution_mode(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().upper() not in {"DRY_RUN", "LIVE"}:
        raise ExecutionGuardError("execution state mode must be DRY_RUN or LIVE")
    return value.strip().upper()


def _required_execution_mode(value: object) -> str:
    parsed = _optional_execution_mode(value)
    if parsed is None:
        raise ExecutionGuardError("execution state mode is required")
    return parsed


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def main() -> int:
    parser = argparse.ArgumentParser(description="market execution guard preflight")
    parser.add_argument("--market", required=True)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_EXECUTION_STATE_DIR)
    parser.add_argument("--assert-clear", action="store_true")
    args = parser.parse_args()

    store = ExecutionGuardStore(args.data_dir)
    try:
        with store.market_lock(args.market):
            state = store.assert_clear(args.market)
    except ExecutionGuardError as exc:
        print(f"[BLOCKED] {exc}")
        return 2

    print(
        f"[OK] execution guard clear | market={state.market} "
        f"| status={state.status.value}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

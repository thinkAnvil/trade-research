"""Durable market-scoped execution guard for fail-closed signal sending."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterator

from common.signal_receipt import ReceiptOutcome, SignalReceipt


EXECUTION_GUARD_SCHEMA_VERSION = 1
DEFAULT_EXECUTION_STATE_DIR = Path(__file__).resolve().parent.parent / "data"


class ExecutionGuardStatus(str, Enum):
    CLEAR = "CLEAR"
    UNRESOLVED = "UNRESOLVED"


class ExecutionGuardPhase(str, Enum):
    IDLE = "IDLE"
    SUBMITTING = "SUBMITTING"
    RESULT_UNKNOWN = "RESULT_UNKNOWN"


class ExecutionGuardError(RuntimeError):
    pass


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
    decision_id: str | None = None
    request_id: str | None = None
    request_body_sha256: str | None = None
    received_at: str | None = None
    http_status: int | None = None
    outcome: str | None = None
    order_id: str | None = None
    order_status: str | None = None
    response_code: str | None = None
    error_code: str | None = None


class ExecutionGuardStore:

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir is not None else DEFAULT_EXECUTION_STATE_DIR

    def state_path(self, market: str) -> Path:
        return self.data_dir / f"execution_state_{_slug(market)}.json"

    def lock_path(self, market: str) -> Path:
        return self.data_dir / f".execution_guard_{_slug(market)}.lock"

    def marker_path(self, market: str) -> Path:
        return self.data_dir / f".execution_guard_{_slug(market)}.initialized"

    @contextmanager
    def market_lock(self, market: str) -> Iterator[None]:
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
        path = self.state_path(market)
        if not path.exists():
            if self.marker_path(market).exists():
                raise ExecutionGuardError(
                    f"execution state is missing after initialization for {market}"
                )
            return self._clear_state(market)

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ExecutionGuardError(
                f"execution state is unreadable for {market}"
            ) from exc

        return self._parse_state(raw, expected_market=market)

    def assert_clear(self, market: str) -> MarketExecutionState:
        state = self.ensure_initialized(market)
        if state.status is not ExecutionGuardStatus.CLEAR:
            raise MarketBlockedError(state)
        return state

    def mark_submitting(
        self,
        *,
        market: str,
        decision_id: str,
        request_id: str,
        request_body_sha256: str,
    ) -> MarketExecutionState:
        state = MarketExecutionState(
            schema_version=EXECUTION_GUARD_SCHEMA_VERSION,
            market=market,
            status=ExecutionGuardStatus.UNRESOLVED,
            phase=ExecutionGuardPhase.SUBMITTING,
            updated_at=_utc_now_iso(),
            decision_id=decision_id,
            request_id=request_id,
            request_body_sha256=request_body_sha256,
            outcome=ReceiptOutcome.UNRESOLVED.value,
            error_code="submission_in_progress",
        )
        self._write_state(state)
        return state

    def finish(self, receipt: SignalReceipt) -> MarketExecutionState:
        if receipt.outcome is ReceiptOutcome.BLOCKED:
            return self.read(receipt.market)

        if receipt.outcome is ReceiptOutcome.UNRESOLVED:
            core = receipt.core_response
            state = MarketExecutionState(
                schema_version=EXECUTION_GUARD_SCHEMA_VERSION,
                market=receipt.market,
                status=ExecutionGuardStatus.UNRESOLVED,
                phase=ExecutionGuardPhase.RESULT_UNKNOWN,
                updated_at=_utc_now_iso(),
                decision_id=receipt.decision_id,
                request_id=receipt.request_id,
                request_body_sha256=receipt.request_body_sha256,
                received_at=_datetime_iso(receipt.received_at),
                http_status=receipt.http_status,
                outcome=receipt.outcome.value,
                order_id=core.order_id if core is not None else None,
                order_status=core.status.value if core is not None and core.status is not None else None,
                response_code=core.code if core is not None else None,
                error_code=receipt.error_code,
            )
        else:
            state = self._clear_state(
                receipt.market,
                receipt=receipt,
            )

        self._write_state(state)
        return state

    def _clear_state(
        self,
        market: str,
        *,
        receipt: SignalReceipt | None = None,
    ) -> MarketExecutionState:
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
        if type(raw.get("schemaVersion")) is not int or raw["schemaVersion"] != EXECUTION_GUARD_SCHEMA_VERSION:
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

        updated_at = raw.get("updatedAt")
        if not isinstance(updated_at, str) or not updated_at:
            raise ExecutionGuardError(
                f"execution state updatedAt is invalid for {expected_market}"
            )

        if status is ExecutionGuardStatus.UNRESOLVED:
            for field in ("decisionId", "requestId", "requestBodySha256"):
                value = raw.get(field)
                if not isinstance(value, str) or not value:
                    raise ExecutionGuardError(
                        f"unresolved execution state {field} is invalid for {expected_market}"
                    )

        http_status = raw.get("httpStatus")
        if http_status is not None and type(http_status) is not int:
            raise ExecutionGuardError(
                f"execution state httpStatus is invalid for {expected_market}"
            )

        return MarketExecutionState(
            schema_version=raw["schemaVersion"],
            market=raw["market"],
            status=status,
            phase=phase,
            updated_at=updated_at,
            decision_id=_optional_string(raw.get("decisionId")),
            request_id=_optional_string(raw.get("requestId")),
            request_body_sha256=_optional_string(raw.get("requestBodySha256")),
            received_at=_optional_string(raw.get("receivedAt")),
            http_status=http_status,
            outcome=_optional_string(raw.get("outcome")),
            order_id=_optional_string(raw.get("orderId")),
            order_status=_optional_string(raw.get("orderStatus")),
            response_code=_optional_string(raw.get("responseCode")),
            error_code=_optional_string(raw.get("errorCode")),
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
            "decisionId": state.decision_id,
            "requestId": state.request_id,
            "requestBodySha256": state.request_body_sha256,
            "receivedAt": state.received_at,
            "httpStatus": state.http_status,
            "outcome": state.outcome,
            "orderId": state.order_id,
            "orderStatus": state.order_status,
            "responseCode": state.response_code,
            "errorCode": state.error_code,
        }
        tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            with tmp_path.open("w", encoding="utf-8") as file:
                json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp_path, path)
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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _datetime_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ExecutionGuardError("execution state optional string field has invalid type")
    return value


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

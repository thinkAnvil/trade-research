"""Grafana/Core-compatible atomic process status snapshots."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from strategy_catalog import LaunchIntent
from trade_research.runtime.atomic_json import (
    AtomicJsonError,
    read_json_object,
    require_exact_fields,
    write_json_atomic,
)
from trade_research.runtime.namespace import ExecutionMode, RuntimeScope


PROCESS_STATUS_SCHEMA_VERSION = 2
_STATUS_FIELDS = frozenset({
    "schema_version",
    "strategy",
    "strategy_version",
    "config_digest",
    "profile",
    "market",
    "execution_mode",
    "launch_intent",
    "timeframe",
    "pid",
    "status",
    "mode",
    "send_enabled",
    "updated_at",
    "last_success_at",
    "last_error_at",
    "stale_after_seconds",
    "consecutive_errors",
    "last_decision_action",
    "last_delivery_outcome",
})
_PROCESS_STATES = frozenset({"starting", "running", "success", "error", "stopped"})


class ProcessStatusError(RuntimeError):
    """The local observability snapshot is missing, corrupt or inconsistent."""


@dataclass(frozen=True, slots=True)
class ProcessStatus:
    scope: RuntimeScope
    launch_intent: LaunchIntent
    pid: int
    status: str
    updated_at: datetime
    last_success_at: datetime | None
    last_error_at: datetime | None
    stale_after_seconds: int
    consecutive_errors: int
    last_decision_action: str | None = None
    last_delivery_outcome: str | None = None

    @property
    def send_enabled(self) -> bool:
        return self.launch_intent is not LaunchIntent.EVALUATE_ONLY

    @property
    def legacy_mode(self) -> str:
        return "SEND" if self.send_enabled else "DryRun"


class ProcessStatusPublisher:
    """Stateful writer for one stable (profile, market, executionMode) process slot."""

    def __init__(
        self,
        status_dir: Path,
        scope: RuntimeScope,
        launch_intent: LaunchIntent = LaunchIntent.EVALUATE_ONLY,
        *,
        stale_after_seconds: int = 180,
        pid: int | None = None,
        clock=None,
    ) -> None:
        if not isinstance(launch_intent, LaunchIntent):
            raise ProcessStatusError("launch_intent must be a LaunchIntent")
        if type(stale_after_seconds) is not int or stale_after_seconds < 1:
            raise ProcessStatusError("stale_after_seconds must be positive")
        resolved_pid = os.getpid() if pid is None else pid
        if type(resolved_pid) is not int or resolved_pid < 1:
            raise ProcessStatusError("pid must be positive")

        self.scope = scope
        self.launch_intent = launch_intent
        self.path = scope.process_status_path(Path(status_dir))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        now = _utc(self._clock(), "status clock")

        if self.path.exists():
            existing = self._read_any()
            if (
                existing.scope.process_namespace()
                != scope.process_namespace()
            ):
                raise ProcessStatusError(
                    "existing process status belongs to a different process slot"
                )
        self._state = ProcessStatus(
            scope=scope,
            launch_intent=launch_intent,
            pid=resolved_pid,
            status="starting",
            updated_at=now,
            last_success_at=None,
            last_error_at=None,
            stale_after_seconds=stale_after_seconds,
            consecutive_errors=0,
        )

    def mark_started(self) -> ProcessStatus:
        return self._write(status="running")

    def mark_cycle_started(self) -> ProcessStatus:
        return self._write(status="running")

    def mark_cycle_success(
        self,
        *,
        decision_action: str,
        delivery_outcome: str,
    ) -> ProcessStatus:
        now = _utc(self._clock(), "status clock")
        return self._write(
            now=now,
            status="success",
            last_success_at=now,
            consecutive_errors=0,
            last_decision_action=_required_text(decision_action, "decision_action"),
            last_delivery_outcome=_required_text(delivery_outcome, "delivery_outcome"),
        )

    def mark_cycle_error(
        self,
        *,
        decision_action: str | None = None,
        delivery_outcome: str | None = None,
    ) -> ProcessStatus:
        now = _utc(self._clock(), "status clock")
        return self._write(
            now=now,
            status="error",
            last_error_at=now,
            consecutive_errors=self._state.consecutive_errors + 1,
            last_decision_action=(
                _required_text(decision_action, "decision_action")
                if decision_action is not None
                else self._state.last_decision_action
            ),
            last_delivery_outcome=(
                _required_text(delivery_outcome, "delivery_outcome")
                if delivery_outcome is not None
                else self._state.last_delivery_outcome
            ),
        )

    def mark_stopped(
        self,
        *,
        decision_action: str | None = None,
        delivery_outcome: str | None = None,
    ) -> ProcessStatus:
        return self._write(
            status="stopped",
            last_decision_action=(
                _required_text(decision_action, "decision_action")
                if decision_action is not None
                else self._state.last_decision_action
            ),
            last_delivery_outcome=(
                _required_text(delivery_outcome, "delivery_outcome")
                if delivery_outcome is not None
                else self._state.last_delivery_outcome
            ),
        )

    def read(self) -> ProcessStatus:
        if not self.path.exists():
            raise ProcessStatusError(f"process status does not exist: {self.path}")
        try:
            raw = read_json_object(self.path, description="process status")
            require_exact_fields(raw, _STATUS_FIELDS, description="process status")
            return self._parse(raw)
        except (AtomicJsonError, TypeError, ValueError) as exc:
            raise ProcessStatusError(
                f"process status contract failed: {self.path}"
            ) from exc

    def _write(self, *, now: datetime | None = None, **updates: object) -> ProcessStatus:
        heartbeat = _utc(now or self._clock(), "status clock")
        candidate = replace(self._state, updated_at=heartbeat, **updates)
        _validate_status(candidate)
        try:
            write_json_atomic(
                self.path,
                _status_payload(candidate),
                description="process status",
            )
        except AtomicJsonError as exc:
            raise ProcessStatusError("process status could not be committed") from exc
        self._state = candidate
        return candidate

    def _parse(self, raw: dict[str, Any]) -> ProcessStatus:
        status = self._parse_any(raw)
        if status.scope != self.scope:
            raise AtomicJsonError("process status identity does not match runtime scope")
        if status.launch_intent is not self.launch_intent:
            raise AtomicJsonError("process status launch_intent does not match")
        return status

    def _read_any(self) -> ProcessStatus:
        try:
            raw = read_json_object(self.path, description="process status")
            require_exact_fields(raw, _STATUS_FIELDS, description="process status")
            return self._parse_any(raw)
        except (AtomicJsonError, TypeError, ValueError) as exc:
            raise ProcessStatusError(
                f"process status contract failed: {self.path}"
            ) from exc

    @staticmethod
    def _parse_any(raw: dict[str, Any]) -> ProcessStatus:
        if raw["schema_version"] != PROCESS_STATUS_SCHEMA_VERSION:
            raise AtomicJsonError("process status schema is unsupported")
        try:
            scope = RuntimeScope(
                profile=raw["profile"],
                market=raw["market"],
                execution_mode=ExecutionMode(raw["execution_mode"]),
                strategy_id=raw["strategy"],
                strategy_version=raw["strategy_version"],
                config_digest=raw["config_digest"],
                timeframe=raw["timeframe"],
            )
            launch_intent = LaunchIntent(raw["launch_intent"])
        except (TypeError, ValueError) as exc:
            raise AtomicJsonError("process status identity is invalid") from exc

        expected_send = launch_intent is not LaunchIntent.EVALUATE_ONLY
        if raw["send_enabled"] is not expected_send:
            raise AtomicJsonError("process status send_enabled does not match launch_intent")
        if raw["mode"] != ("SEND" if expected_send else "DryRun"):
            raise AtomicJsonError("process status legacy mode does not match launch_intent")

        status = ProcessStatus(
            scope=scope,
            launch_intent=launch_intent,
            pid=_positive_int(raw["pid"], "pid"),
            status=_required_text(raw["status"], "status"),
            updated_at=_parse_time(raw["updated_at"], "updated_at", required=True),
            last_success_at=_parse_time(raw["last_success_at"], "last_success_at"),
            last_error_at=_parse_time(raw["last_error_at"], "last_error_at"),
            stale_after_seconds=_positive_int(
                raw["stale_after_seconds"],
                "stale_after_seconds",
            ),
            consecutive_errors=_non_negative_int(
                raw["consecutive_errors"],
                "consecutive_errors",
            ),
            last_decision_action=_optional_text(
                raw["last_decision_action"],
                "last_decision_action",
            ),
            last_delivery_outcome=_optional_text(
                raw["last_delivery_outcome"],
                "last_delivery_outcome",
            ),
        )
        _validate_status(status)
        return status


def _status_payload(status: ProcessStatus) -> dict[str, object]:
    return {
        "schema_version": PROCESS_STATUS_SCHEMA_VERSION,
        "strategy": status.scope.strategy_id,
        "strategy_version": status.scope.strategy_version,
        "config_digest": status.scope.config_digest,
        "profile": status.scope.profile,
        "market": status.scope.market,
        "execution_mode": status.scope.execution_mode.value,
        "launch_intent": status.launch_intent.value,
        "timeframe": status.scope.timeframe,
        "pid": status.pid,
        "status": status.status,
        "mode": status.legacy_mode,
        "send_enabled": status.send_enabled,
        "updated_at": _iso(status.updated_at),
        "last_success_at": _iso(status.last_success_at),
        "last_error_at": _iso(status.last_error_at),
        "stale_after_seconds": status.stale_after_seconds,
        "consecutive_errors": status.consecutive_errors,
        "last_decision_action": status.last_decision_action,
        "last_delivery_outcome": status.last_delivery_outcome,
    }


def _validate_status(status: ProcessStatus) -> None:
    if status.status not in _PROCESS_STATES:
        raise ProcessStatusError("process status value is invalid")
    if status.consecutive_errors < 0:
        raise ProcessStatusError("consecutive_errors cannot be negative")
    _utc(status.updated_at, "updated_at")
    if status.last_success_at is not None:
        _utc(status.last_success_at, "last_success_at")
    if status.last_error_at is not None:
        _utc(status.last_error_at, "last_error_at")


def _parse_time(value: object, field: str, *, required: bool = False) -> datetime | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value:
        raise AtomicJsonError(f"process status {field} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AtomicJsonError(f"process status {field} is invalid") from exc
    return _utc(parsed, field)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _utc(value, "timestamp").isoformat().replace("+00:00", "Z")


def _utc(value: object, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ProcessStatusError(f"{field} must be timezone-aware UTC")
    if value.utcoffset() != timezone.utc.utcoffset(value):
        raise ProcessStatusError(f"{field} must use UTC")
    return value.astimezone(timezone.utc)


def _positive_int(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        raise AtomicJsonError(f"process status {field} must be positive")
    return value


def _non_negative_int(value: object, field: str) -> int:
    if type(value) is not int or value < 0:
        raise AtomicJsonError(f"process status {field} cannot be negative")
    return value


def _required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ProcessStatusError(f"{field} must be non-blank canonical text")
    return value


def _optional_text(value: object, field: str) -> str | None:
    if value is None:
        return None
    try:
        return _required_text(value, field)
    except ProcessStatusError as exc:
        raise AtomicJsonError(str(exc)) from exc

"""Fail-closed one-completed-candle checkpoint for the common runner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from trade_research.runtime.atomic_json import (
    AtomicJsonError,
    read_json_object,
    require_exact_fields,
    write_json_atomic,
)
from trade_research.runtime.namespace import RuntimeScope


CYCLE_CHECKPOINT_SCHEMA_VERSION = 1
_FIELDS = frozenset({
    "schema_version",
    "namespace",
    "closed_candle_at",
    "phase",
})
_NAMESPACE_FIELDS = frozenset({
    "kind",
    "profile",
    "market",
    "execution_mode",
    "strategy_id",
    "strategy_version",
    "config_digest",
    "timeframe",
})
_PREPARED = "PREPARED_STATE_COMMIT"
_COMMITTED = "COMMITTED"


class CycleCheckpointError(RuntimeError):
    """A prior candle transition is ambiguous or the checkpoint is corrupt."""


class CandleProcessingStatus(str, Enum):
    NEW = "NEW"
    ALREADY_PROCESSED = "ALREADY_PROCESSED"


@dataclass(frozen=True, slots=True)
class _Checkpoint:
    closed_candle_at: datetime
    phase: str


class CycleCheckpointStore:

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path_for(self, scope: RuntimeScope) -> Path:
        return scope.strategy_state_path(self.root).with_name(
            "cycle_checkpoint.json"
        )

    def assert_resolved(self, scope: RuntimeScope) -> None:
        checkpoint = self._read_optional(scope)
        if checkpoint is not None and checkpoint.phase == _PREPARED:
            raise CycleCheckpointError(
                "previous candle state commit is uncertain and requires review"
            )

    def status_for(
        self,
        scope: RuntimeScope,
        closed_candle_at: datetime,
    ) -> CandleProcessingStatus:
        candidate = _utc_seconds(closed_candle_at)
        checkpoint = self._read_optional(scope)
        if checkpoint is None:
            return CandleProcessingStatus.NEW
        if checkpoint.phase == _PREPARED:
            raise CycleCheckpointError(
                "previous candle state commit is uncertain and requires review"
            )
        if candidate < checkpoint.closed_candle_at:
            raise CycleCheckpointError("closed candle moved behind the committed checkpoint")
        if candidate == checkpoint.closed_candle_at:
            return CandleProcessingStatus.ALREADY_PROCESSED
        return CandleProcessingStatus.NEW

    def prepare_state_commit(
        self,
        scope: RuntimeScope,
        closed_candle_at: datetime,
    ) -> None:
        candidate = _utc_seconds(closed_candle_at)
        if self.status_for(scope, candidate) is not CandleProcessingStatus.NEW:
            raise CycleCheckpointError("candle was already processed")
        self._write(scope, candidate, _PREPARED)

    def complete_state_commit(
        self,
        scope: RuntimeScope,
        closed_candle_at: datetime,
    ) -> None:
        candidate = _utc_seconds(closed_candle_at)
        current = self._read_required(scope)
        if current.phase != _PREPARED or current.closed_candle_at != candidate:
            raise CycleCheckpointError("prepared candle does not match state commit")
        self._write(scope, candidate, _COMMITTED)

    def mark_processed_without_state_commit(
        self,
        scope: RuntimeScope,
        closed_candle_at: datetime,
    ) -> None:
        candidate = _utc_seconds(closed_candle_at)
        if self.status_for(scope, candidate) is not CandleProcessingStatus.NEW:
            raise CycleCheckpointError("candle was already processed")
        self._write(scope, candidate, _COMMITTED)

    def _read_optional(self, scope: RuntimeScope) -> _Checkpoint | None:
        path = self.path_for(scope)
        if not path.exists():
            return None
        return self._read(scope)

    def _read_required(self, scope: RuntimeScope) -> _Checkpoint:
        checkpoint = self._read_optional(scope)
        if checkpoint is None:
            raise CycleCheckpointError("cycle checkpoint is missing")
        return checkpoint

    def _read(self, scope: RuntimeScope) -> _Checkpoint:
        path = self.path_for(scope)
        try:
            raw = read_json_object(path, description="cycle checkpoint")
            require_exact_fields(raw, _FIELDS, description="cycle checkpoint")
            if raw["schema_version"] != CYCLE_CHECKPOINT_SCHEMA_VERSION:
                raise AtomicJsonError("cycle checkpoint schema is unsupported")
            namespace = raw["namespace"]
            if not isinstance(namespace, dict):
                raise AtomicJsonError("cycle checkpoint namespace must be an object")
            require_exact_fields(
                namespace,
                _NAMESPACE_FIELDS,
                description="cycle checkpoint namespace",
            )
            if namespace != scope.state_namespace():
                raise AtomicJsonError("cycle checkpoint namespace mismatch")
            phase = raw["phase"]
            if phase not in {_PREPARED, _COMMITTED}:
                raise AtomicJsonError("cycle checkpoint phase is invalid")
            closed = _parse_timestamp(raw["closed_candle_at"])
            return _Checkpoint(closed_candle_at=closed, phase=phase)
        except (AtomicJsonError, OSError, TypeError, ValueError) as exc:
            raise CycleCheckpointError(
                f"cycle checkpoint contract failed: {path}"
            ) from exc

    def _write(
        self,
        scope: RuntimeScope,
        closed_candle_at: datetime,
        phase: str,
    ) -> None:
        try:
            write_json_atomic(
                self.path_for(scope),
                {
                    "schema_version": CYCLE_CHECKPOINT_SCHEMA_VERSION,
                    "namespace": scope.state_namespace(),
                    "closed_candle_at": _format_timestamp(closed_candle_at),
                    "phase": phase,
                },
                description="cycle checkpoint",
            )
        except AtomicJsonError as exc:
            raise CycleCheckpointError(
                "cycle checkpoint could not be committed"
            ) from exc


def _utc_seconds(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timezone.utc.utcoffset(value)
        or value.microsecond != 0
    ):
        raise CycleCheckpointError(
            "closed_candle_at must be whole-second timezone-aware UTC"
        )
    return value.astimezone(timezone.utc)


def _format_timestamp(value: datetime) -> str:
    return _utc_seconds(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise AtomicJsonError("cycle checkpoint timestamp must be text")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError as exc:
        raise AtomicJsonError("cycle checkpoint timestamp is invalid") from exc
    if _format_timestamp(parsed) != value:
        raise AtomicJsonError("cycle checkpoint timestamp is non-canonical")
    return parsed

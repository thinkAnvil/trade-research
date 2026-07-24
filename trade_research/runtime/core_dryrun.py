"""Fail-closed Core DryRun startup and delivery adapters for reduced G3.

The startup guard resolves only an already-bound G1/G2 delivery, then proves
that the local execution guard and scoped outbox are clear and that Trade Core
reports a fresh authoritative FLAT position.  It never supports Core Live.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from common.execution_guard import (
    ExecutionGuardError,
    DEFAULT_EXECUTION_STATE_DIR,
    ExecutionGuardStatus,
    ExecutionGuardStore,
    MarketExecutionState,
)
from common.execution_result_client import recover_daemon_execution
from common.position_snapshot_client import (
    PositionSnapshot,
    PositionSnapshotClient,
    PositionState,
)
from common.signal_outbox import OutboxEntry, SignalOutbox
from common.signal_receipt import ReceiptOutcome, SignalReceipt
from common.signal_sender_v2 import DEFAULT_SIGNAL_OUTBOX_PATH, deliver_signal_v2
from strategy_api.v1 import ExecutionPosition, ExecutionSnapshot
from trade_research.runtime.namespace import ExecutionMode, RuntimeScope
from trade_research.runtime.ports import CoreSignalCommand


HttpPost = Callable[..., Any]


class CoreDryRunGuardError(RuntimeError):
    """Core DryRun cannot start or continue without an unambiguous scope."""


@dataclass(frozen=True, slots=True)
class CoreDryRunStartupResult:
    execution_state: MarketExecutionState
    position: PositionSnapshot
    pending_delivery_ids: tuple[str, ...]


class CoreDryRunStartupGuard:
    """One explicit send-intent preflight; any ambiguity blocks startup."""

    def __init__(
        self,
        *,
        scope: RuntimeScope,
        signal_url: str,
        service_id: str,
        secret: str,
        position_client: PositionSnapshotClient,
        position_max_age: timedelta,
        execution_state_dir: Path,
        outbox_path: Path,
        query_url: str | None = None,
        legacy_execution_state_dir: Path | None = None,
        legacy_outbox_path: Path | None = None,
        signal_http_post: HttpPost | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        _require_dry_run_scope(scope)
        _required_text(service_id, "service_id")
        _required_text(secret, "secret")
        _require_signal_url(signal_url)
        if position_client.profile != scope.profile:
            raise CoreDryRunGuardError("position client profile does not match scope")
        if position_client.mode != ExecutionMode.DRY_RUN.value:
            raise CoreDryRunGuardError("position client mode must be DRY_RUN")
        if not _same_origin(signal_url, position_client.url):
            raise CoreDryRunGuardError(
                "signal and position endpoints must use the same Core origin"
            )
        if service_id != position_client.service_id:
            raise CoreDryRunGuardError(
                "signal recovery and position query service IDs must match"
            )
        if secret != position_client.secret:
            raise CoreDryRunGuardError(
                "signal recovery and position query secrets must match"
            )

        self.scope = scope
        self.signal_url = signal_url
        self.query_url = query_url
        self.service_id = service_id
        self.secret = secret
        self.position_client = position_client
        self.position_max_age = _positive_timedelta(
            position_max_age,
            "position_max_age",
        )
        self.execution_state_dir = Path(execution_state_dir)
        self.outbox_path = Path(outbox_path)
        self.signal_http_post = signal_http_post or requests.post
        self._clock = clock
        self.legacy_execution_state_dir = Path(
            legacy_execution_state_dir
            if legacy_execution_state_dir is not None
            else DEFAULT_EXECUTION_STATE_DIR
        )
        self.legacy_outbox_path = Path(
            legacy_outbox_path
            if legacy_outbox_path is not None
            else DEFAULT_SIGNAL_OUTBOX_PATH
        )

    def check(self) -> CoreDryRunStartupResult:
        """Recover the old exact delivery, then require clear + no pending + FLAT."""

        operation_now = _utc(
            self._clock() if self._clock is not None else datetime.now(timezone.utc),
            "startup clock",
        )
        if (
            self.legacy_execution_state_dir != self.execution_state_dir
            or self.legacy_outbox_path != self.outbox_path
        ):
            self._verify_execution_store(
                execution_state_dir=self.legacy_execution_state_dir,
                outbox_path=self.legacy_outbox_path,
                operation_now=operation_now,
                initialize=False,
                label="legacy",
            )

        state = self._verify_execution_store(
            execution_state_dir=self.execution_state_dir,
            outbox_path=self.outbox_path,
            operation_now=operation_now,
            initialize=True,
            label="managed",
        )
        if state is None:
            raise CoreDryRunGuardError("managed execution namespace disappeared")

        try:
            if self._clock is None:
                position = self.position_client.require_flat(
                    market=self.scope.market,
                    max_age=self.position_max_age,
                )
            else:
                position = self.position_client.require_flat(
                    market=self.scope.market,
                    max_age=self.position_max_age,
                    now=_utc(self._clock(), "position guard clock"),
                )
        except Exception as exc:
            raise CoreDryRunGuardError(
                "authoritative fresh FLAT position was not proven"
            ) from exc

        return CoreDryRunStartupResult(
            execution_state=state,
            position=position,
            pending_delivery_ids=(),
        )


    def _verify_execution_store(
        self,
        *,
        execution_state_dir: Path,
        outbox_path: Path,
        operation_now: datetime,
        initialize: bool,
        label: str,
    ) -> MarketExecutionState | None:
        guard = ExecutionGuardStore(execution_state_dir)
        store_exists = (
            guard.state_path(self.scope.market).exists()
            or guard.marker_path(self.scope.market).exists()
            or outbox_path.exists()
        )
        if not initialize and not store_exists:
            return None

        try:
            state = (
                guard.ensure_initialized(self.scope.market)
                if initialize
                else guard.read(self.scope.market)
            )
            outbox = SignalOutbox(outbox_path, clock=lambda: operation_now)
        except Exception as exc:
            raise CoreDryRunGuardError(
                f"{label} execution state or durable outbox is unavailable"
            ) from exc

        if state.status is not ExecutionGuardStatus.CLEAR:
            state = recover_daemon_execution(
                self.scope.market,
                signal_url=self.signal_url,
                query_url=self.query_url,
                profile=self.scope.profile,
                mode=self.scope.execution_mode.value,
                service_id=self.service_id,
                signal_secret=self.secret,
                query_secret=self.secret,
                execution_state_dir=execution_state_dir,
                outbox_path=outbox_path,
                signal_http_post=self.signal_http_post,
                now=operation_now,
            )

        if state.status is not ExecutionGuardStatus.CLEAR:
            raise CoreDryRunGuardError(
                f"{label} execution guard is not CLEAR after bounded recovery"
            )

        try:
            pending = _scope_pending(outbox.list_pending(), self.scope)
        except Exception as exc:
            raise CoreDryRunGuardError(
                f"{label} durable outbox cannot be verified"
            ) from exc
        if pending:

            raise CoreDryRunGuardError(
                f"{label} scoped durable outbox still contains pending delivery"
            )
        return state

class CoreDryRunExecutionSnapshotPort:
    """Fresh scoped position input, rechecked before every strategy decision."""

    def __init__(
        self,
        *,
        scope: RuntimeScope,
        position_client: PositionSnapshotClient,
        position_max_age: timedelta,
        execution_state_dir: Path,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        _require_dry_run_scope(scope)
        if position_client.profile != scope.profile:
            raise CoreDryRunGuardError("position client profile does not match scope")
        if position_client.mode != ExecutionMode.DRY_RUN.value:
            raise CoreDryRunGuardError("position client mode must be DRY_RUN")
        self.scope = scope
        self.position_client = position_client
        self.position_max_age = _positive_timedelta(
            position_max_age,
            "position_max_age",
        )
        self.execution_guard = ExecutionGuardStore(Path(execution_state_dir))
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def load_execution_snapshot(
        self,
        *,
        profile: str,
        market: str,
        execution_mode: ExecutionMode,
        evaluated_at: datetime,
    ) -> ExecutionSnapshot:
        if (
            profile != self.scope.profile
            or market != self.scope.market
            or execution_mode is not self.scope.execution_mode
        ):
            raise CoreDryRunGuardError("execution snapshot request scope mismatch")
        _utc(evaluated_at, "evaluated_at")
        try:
            self.execution_guard.assert_clear(market)
            snapshot = self.position_client.query(market=market)
        except Exception as exc:
            raise CoreDryRunGuardError(
                "execution guard or position snapshot cannot be trusted"
            ) from exc

        if not isinstance(snapshot, PositionSnapshot):
            raise CoreDryRunGuardError("position snapshot type is invalid")
        checked_at = _utc(self._clock(), "position freshness clock")
        as_of = _utc(snapshot.as_of, "position snapshot as_of")
        age = checked_at - as_of
        if age < timedelta(0) or age > self.position_max_age:
            raise CoreDryRunGuardError("position snapshot is future-dated or stale")
        if snapshot.position_state is PositionState.UNKNOWN:
            raise CoreDryRunGuardError("position snapshot is UNKNOWN")

        if snapshot.has_open_orders is not False:
            raise CoreDryRunGuardError("position snapshot reports an open order")
        position = (
            ExecutionPosition.FLAT
            if snapshot.position_state is PositionState.FLAT
            else ExecutionPosition.OPEN
        )
        return ExecutionSnapshot(position=position, as_of=as_of)


class DurableCoreDryRunSignalPort:
    """Adapter around the existing exact-body G2 sender and G1 guard."""

    def __init__(
        self,
        *,
        scope: RuntimeScope,
        signal_url: str,
        secret: str,
        signal_expires_after: timedelta,
        position_client: PositionSnapshotClient,
        position_max_age: timedelta,
        execution_state_dir: Path,
        outbox_path: Path,
        http_post: HttpPost | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        _require_dry_run_scope(scope)
        _require_signal_url(signal_url)
        _required_text(secret, "secret")
        self.scope = scope
        if position_client.profile != scope.profile:
            raise CoreDryRunGuardError("position client profile does not match scope")
        if position_client.mode != ExecutionMode.DRY_RUN.value:
            raise CoreDryRunGuardError("position client mode must be DRY_RUN")
        if not _same_origin(signal_url, position_client.url):
            raise CoreDryRunGuardError(
                "signal and position endpoints must share Core origin"
            )
        self.position_client = position_client
        self.position_max_age = _positive_timedelta(
            position_max_age, "position_max_age"
        )
        self.signal_url = signal_url
        self.secret = secret
        self.signal_expires_after = _positive_timedelta(
            signal_expires_after,
            "signal_expires_after",
        )
        self.execution_state_dir = Path(execution_state_dir)
        self.outbox_path = Path(outbox_path)
        self.http_post = http_post or requests.post
        self.execution_guard = ExecutionGuardStore(self.execution_state_dir)
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def deliver(self, command: CoreSignalCommand) -> SignalReceipt:
        _assert_command_scope(command, self.scope)
        self._verify_delivery_gate(command)
        operation_now = _utc(self._clock(), "post-gate delivery clock")
        return deliver_signal_v2(
            command.market,
            command.action.value,
            self.signal_url,
            profile=command.profile,
            execution_mode=command.execution_mode.value,
            strategy_id=command.strategy_id,
            strategy_version=command.strategy_version,
            config_digest=command.config_digest,
            timeframe=command.timeframe,
            closed_candle_at=command.closed_candle_at,
            decision_at=command.decision_at,
            expires_at=command.decision_at + self.signal_expires_after,
            reason_code=command.reason_code,
            secret=self.secret,
            http_post=self.http_post,
            execution_state_dir=self.execution_state_dir,
            outbox_path=self.outbox_path,
            now=operation_now,
        )

    def _verify_delivery_gate(
        self,
        command: CoreSignalCommand,
    ) -> None:
        outbox_checked_at = _utc(self._clock(), "delivery outbox clock")
        try:
            self.execution_guard.assert_clear(command.market)
            outbox = SignalOutbox(
                self.outbox_path,
                clock=lambda: outbox_checked_at,
            )
            pending = _scope_pending(outbox.list_pending(), self.scope)
        except Exception as exc:
            raise CoreDryRunGuardError(
                "delivery guard or durable outbox cannot be trusted"
            ) from exc
        if pending:
            raise CoreDryRunGuardError(
                "delivery blocked because scoped outbox pending is not zero"
            )

        try:
            snapshot = self.position_client.query(market=command.market)
        except Exception as exc:
            raise CoreDryRunGuardError(
                "delivery position snapshot cannot be trusted"
            ) from exc
        if not isinstance(snapshot, PositionSnapshot):
            raise CoreDryRunGuardError("delivery position snapshot type is invalid")
        as_of = _utc(snapshot.as_of, "delivery position as_of")
        position_checked_at = _utc(self._clock(), "delivery position check clock")
        age = position_checked_at - as_of
        if age < timedelta(0) or age > self.position_max_age:
            raise CoreDryRunGuardError(
                "delivery position snapshot is future-dated or stale"
            )
        if snapshot.position_state is PositionState.UNKNOWN:
            raise CoreDryRunGuardError("delivery position snapshot is UNKNOWN")
        if snapshot.has_open_orders is not False:
            raise CoreDryRunGuardError(
                "delivery blocked while Core reports an open order"
            )
        expected = {
            "BUY": PositionState.FLAT,
            "SELL": PositionState.OPEN,
        }.get(command.action.value)
        if expected is None or snapshot.position_state is not expected:
            raise CoreDryRunGuardError(
                "delivery action does not match the fresh Core position"
            )

    def acknowledge_state_commit(self, receipt: SignalReceipt) -> None:
        if (
            not isinstance(receipt, SignalReceipt)
            or receipt.outcome is not ReceiptOutcome.CONFIRMED_FILLED
            or receipt.market != self.scope.market
            or receipt.action not in {"BUY", "SELL"}
            or not receipt.decision_id
        ):
            raise CoreDryRunGuardError(
                "only the exact confirmed fill can acknowledge state commit"
            )
        try:
            self.execution_guard.acknowledge_state_commit(
                market=receipt.market,
                decision_id=receipt.decision_id,
                action=receipt.action,
            )
        except ExecutionGuardError as exc:
            raise CoreDryRunGuardError(
                "strategy state commit could not clear the execution guard"
            ) from exc


def secret_from_environment(name: str) -> str:
    """Resolve a configured secret name without ever accepting a YAML secret."""

    _required_text(name, "secret environment variable name")
    secret = os.environ.get(name)
    if secret is None or not secret or secret != secret.strip():
        raise CoreDryRunGuardError(
            f"required secret environment variable is missing or padded: {name}"
        )
    return secret


def _scope_pending(
    entries: tuple[OutboxEntry, ...],
    scope: RuntimeScope,
) -> tuple[OutboxEntry, ...]:
    return tuple(
        entry
        for entry in entries
        if (
            entry.profile == scope.profile
            and entry.market == scope.market
            and entry.execution_mode == scope.execution_mode.value
        )
    )


def _assert_command_scope(command: object, scope: RuntimeScope) -> None:
    if not isinstance(command, CoreSignalCommand):
        raise CoreDryRunGuardError("signal command type is invalid")
    expected = (
        scope.profile,
        scope.execution_mode,
        scope.market,
        scope.strategy_id,
        scope.strategy_version,
        scope.config_digest,
        scope.timeframe,
    )
    actual = (
        command.profile,
        command.execution_mode,
        command.market,
        command.strategy_id,
        command.strategy_version,
        command.config_digest,
        command.timeframe,
    )
    if actual != expected:
        raise CoreDryRunGuardError("signal command identity does not match scope")


def _require_dry_run_scope(scope: object) -> None:
    if not isinstance(scope, RuntimeScope):
        raise CoreDryRunGuardError("runtime scope is invalid")
    if scope.execution_mode is not ExecutionMode.DRY_RUN:
        raise CoreDryRunGuardError("Core Live is outside the reduced G3 runtime")


def _positive_timedelta(value: object, field: str) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise CoreDryRunGuardError(f"{field} must be a positive timedelta")
    return value


def _required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CoreDryRunGuardError(f"{field} must be non-blank canonical text")
    return value


def _require_signal_url(value: object) -> None:
    text = _required_text(value, "signal_url")
    parsed = urlsplit(text)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/")[-12:] != "/api/signals"
    ):
        raise CoreDryRunGuardError("signal_url must be a safe /api/signals URL")


def _same_origin(left: str, right: str) -> bool:
    first = urlsplit(left)
    second = urlsplit(right)
    return (first.scheme, first.hostname, first.port) == (
        second.scheme,
        second.hostname,
        second.port,
    )


def _utc(value: object, field: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timezone.utc.utcoffset(value)
    ):
        raise CoreDryRunGuardError(f"{field} must be timezone-aware UTC")
    return value.astimezone(timezone.utc)

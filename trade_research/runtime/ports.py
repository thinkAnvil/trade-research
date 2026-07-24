"""Dependency-inverted ports used by the strategy-agnostic common runner."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from common.signal_receipt import SignalReceipt
from strategy_api.v1 import DecisionAction, ExecutionSnapshot, MarketContext
from trade_research.runtime.namespace import ExecutionMode


class MarketDataPort(Protocol):

    def load_closed_market(
        self,
        *,
        market: str,
        timeframe: str,
        evaluated_at: datetime,
    ) -> MarketContext:
        ...


class ExecutionSnapshotPort(Protocol):
    """Loads execution-owned state after any required G1 recovery/clear check.

    A Core DryRun adapter must not return a snapshot while its durable
    execution guard is unreadable, unresolved, partial, or awaiting state
    commit.  The runner therefore cannot silently replace that guard with a
    strategy-owned position field.
    """

    def load_execution_snapshot(
        self,
        *,
        profile: str,
        market: str,
        execution_mode: ExecutionMode,
        evaluated_at: datetime,
    ) -> ExecutionSnapshot:
        ...


@dataclass(frozen=True, slots=True)
class CoreSignalCommand:
    profile: str
    execution_mode: ExecutionMode
    market: str
    action: DecisionAction
    strategy_id: str
    strategy_version: str
    config_digest: str
    timeframe: str
    closed_candle_at: datetime
    decision_at: datetime
    reason_code: str


class CoreSignalPort(Protocol):
    """Adapter boundary around the existing G1/G2 guarded durable sender."""

    def deliver(self, command: CoreSignalCommand) -> SignalReceipt:
        ...

    def acknowledge_state_commit(self, receipt: SignalReceipt) -> None:
        """Clear the G1 filled guard only after durable strategy state commit."""

        ...


class StopToken(Protocol):
    """Read-only process shutdown signal checked at runtime safety boundaries."""

    def is_stop_requested(self) -> bool:
        ...

"""Concrete evaluate-only adapters for the reduced common runtime."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable

import requests

from common.candle_client import fetch_closed_candle_snapshot
from strategy_api.v1 import ExecutionPosition, ExecutionSnapshot, MarketContext
from trade_research.runtime.namespace import ExecutionMode


class UpbitClosedCandleMarketDataPort:
    """Reuses the G2 fail-closed completed-candle source without secrets."""

    def __init__(
        self,
        *,
        count: int,
        request_get: Callable[..., object] = requests.get,
    ) -> None:
        if type(count) is not int or count < 1:
            raise ValueError("candle count must be a positive integer")
        self.count = count
        self.request_get = request_get

    def load_closed_market(
        self,
        *,
        market: str,
        timeframe: str,
        evaluated_at: datetime,
    ) -> MarketContext:
        evaluated_at = _utc(evaluated_at, "evaluated_at")
        snapshot = fetch_closed_candle_snapshot(
            market,
            timeframe,
            self.count + 1,
            request_get=self.request_get,
            clock=lambda: evaluated_at,
        )
        context = snapshot.to_market_context(evaluated_at=evaluated_at)
        if len(context.candles) < self.count:
            raise ValueError(
                "closed-candle source returned fewer completed candles than requested"
            )
        return replace(
            context,
            candles=context.candles[-self.count:],
        )


class StaticExecutionSnapshotPort:
    """Read-only position input for evaluate-only runs; never authorizes send."""

    def __init__(self, position: ExecutionPosition = ExecutionPosition.UNKNOWN) -> None:
        if not isinstance(position, ExecutionPosition):
            raise ValueError("position must be an ExecutionPosition")
        self.position = position

    def load_execution_snapshot(
        self,
        *,
        profile: str,
        market: str,
        execution_mode: ExecutionMode,
        evaluated_at: datetime,
    ) -> ExecutionSnapshot:
        if not isinstance(execution_mode, ExecutionMode):
            raise ValueError("execution_mode must be an ExecutionMode")
        return ExecutionSnapshot(
            position=self.position,
            as_of=_utc(evaluated_at, "evaluated_at"),
        )


def _utc(value: object, field: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timezone.utc.utcoffset(value)
    ):
        raise ValueError(f"{field} must be timezone-aware UTC")
    return value.astimezone(timezone.utc)

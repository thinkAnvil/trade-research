"""Sequential backtest runner for official StrategyPlugin packages.

This module shares the validated StrategyPlugin decision path with the managed
runtime.  Only execution is simulated here; strategy code never receives fees,
slippage, cash, fills, or database capabilities.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from strategy_api.v1 import (
    ClosedCandle,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
    ExecutionPosition,
    ExecutionSnapshot,
    MarketContext,
    StrategyConfig,
    StrategyState,
)
from strategy_catalog import RegisteredStrategy


class SimulationFillPolicy(str, Enum):
    NEXT_CANDLE_OPEN_FULL = "NEXT_CANDLE_OPEN_FULL"


class UnclosedPositionPolicy(str, Enum):
    MARK_TO_MARKET_NO_FORCED_CLOSE = "MARK_TO_MARKET_NO_FORCED_CLOSE"


@dataclass(frozen=True, slots=True)
class SimulationAssumptions:
    fee_pct_per_side: float
    slippage_bps: float
    fill_policy: SimulationFillPolicy = SimulationFillPolicy.NEXT_CANDLE_OPEN_FULL
    unclosed_position_policy: UnclosedPositionPolicy = (
        UnclosedPositionPolicy.MARK_TO_MARKET_NO_FORCED_CLOSE
    )

    def __post_init__(self) -> None:
        _non_negative_finite(self.fee_pct_per_side, "fee_pct_per_side")
        _non_negative_finite(self.slippage_bps, "slippage_bps")
        if not isinstance(self.fill_policy, SimulationFillPolicy):
            raise ValueError("fill_policy must be a SimulationFillPolicy")
        if not isinstance(self.unclosed_position_policy, UnclosedPositionPolicy):
            raise ValueError(
                "unclosed_position_policy must be an UnclosedPositionPolicy"
            )


@dataclass(frozen=True, slots=True)
class SimulatedFill:
    action: DecisionAction
    decision_candle_closed_at: datetime
    filled_at: datetime
    fill_price: float
    fee_pct: float


@dataclass(frozen=True, slots=True)
class PluginBacktestResult:
    evaluations: tuple[EvaluationResult, ...]
    fills: tuple[SimulatedFill, ...]
    final_strategy_state: StrategyState
    final_position: ExecutionPosition
    run_manifest: dict[str, object]


@dataclass(frozen=True, slots=True)
class _PendingDecision:
    evaluation: EvaluationResult
    decision_candle_closed_at: datetime


class PluginBacktestRunner:
    """Evaluate completed candles sequentially with a simulation execution port."""

    def __init__(
        self,
        *,
        registered: RegisteredStrategy,
        market: str,
        timeframe: str,
        candle_window: int,
        assumptions: SimulationAssumptions,
        initial_state: StrategyState | None = None,
    ) -> None:
        if not isinstance(registered, RegisteredStrategy):
            raise ValueError("registered must be a validated RegisteredStrategy")
        if not isinstance(market, str) or not market.strip() or market != market.strip():
            raise ValueError("market must be canonical non-blank text")
        if not isinstance(timeframe, str) or not timeframe.strip():
            raise ValueError("timeframe is required")
        if type(candle_window) is not int or candle_window < 1:
            raise ValueError("candle_window must be a positive integer")
        if not isinstance(assumptions, SimulationAssumptions):
            raise ValueError("assumptions must be SimulationAssumptions")

        expected_schema = registered.manifest.state_schema_version
        state = initial_state or StrategyState(expected_schema, {})
        if state.schema_version != expected_schema:
            raise ValueError("initial strategy state schema does not match manifest")

        self.registered = registered
        self.market = market
        self.timeframe = timeframe
        self.candle_window = candle_window
        self.assumptions = assumptions
        self.initial_state = state

    def run(self, candles: tuple[ClosedCandle, ...]) -> PluginBacktestResult:
        ordered = _validated_candles(candles)
        if len(ordered) < self.candle_window:
            raise ValueError("backtest has fewer candles than its evaluation window")

        state = self.initial_state
        position = ExecutionPosition.FLAT
        pending: _PendingDecision | None = None
        evaluations: list[EvaluationResult] = []
        fills: list[SimulatedFill] = []

        for index in range(self.candle_window - 1, len(ordered)):
            candle = ordered[index]
            if pending is not None:
                fill = _fill_pending(pending, candle, self.assumptions)
                fills.append(fill)
                state = pending.evaluation.next_strategy_state
                position = (
                    ExecutionPosition.OPEN
                    if fill.action is DecisionAction.BUY
                    else ExecutionPosition.FLAT
                )
                pending = None

            window = ordered[index - self.candle_window + 1:index + 1]
            request = EvaluationRequest(
                market=MarketContext(
                    market=self.market,
                    timeframe=self.timeframe,
                    candles=window,
                    source="plugin-backtest",
                    fetched_at=candle.closed_at,
                    evaluated_at=candle.closed_at,
                ),
                execution=ExecutionSnapshot(
                    position=position,
                    as_of=candle.closed_at,
                ),
                strategy_state=state,
                config=StrategyConfig(self.registered.config.values),
            )
            evaluation = self.registered.evaluate(request)
            evaluations.append(evaluation)
            action = evaluation.decision.action

            if action is DecisionAction.HOLD:
                state = evaluation.next_strategy_state
            else:
                expected = (
                    ExecutionPosition.FLAT
                    if action is DecisionAction.BUY
                    else ExecutionPosition.OPEN
                )
                if position is not expected:
                    raise ValueError(
                        "strategy decision contradicts the simulated execution position"
                    )
                pending = _PendingDecision(
                    evaluation=evaluation,
                    decision_candle_closed_at=candle.closed_at,
                )

        return PluginBacktestResult(
            evaluations=tuple(evaluations),
            fills=tuple(fills),
            final_strategy_state=state,
            final_position=position,
            run_manifest=_run_manifest(
                self.registered,
                ordered,
                self.market,
                self.timeframe,
                self.candle_window,
                self.assumptions,
                pending is not None,
            ),
        )


def _fill_pending(
    pending: _PendingDecision,
    candle: ClosedCandle,
    assumptions: SimulationAssumptions,
) -> SimulatedFill:
    action = pending.evaluation.decision.action
    slippage_ratio = assumptions.slippage_bps / 10_000
    multiplier = 1 + slippage_ratio if action is DecisionAction.BUY else 1 - slippage_ratio
    fill_price = candle.open * multiplier
    if not math.isfinite(fill_price) or fill_price <= 0:
        raise ValueError("simulation assumptions produced an invalid fill price")
    return SimulatedFill(
        action=action,
        decision_candle_closed_at=pending.decision_candle_closed_at,
        filled_at=candle.opened_at,
        fill_price=fill_price,
        fee_pct=assumptions.fee_pct_per_side,
    )


def _validated_candles(candles: tuple[ClosedCandle, ...]) -> tuple[ClosedCandle, ...]:
    if not isinstance(candles, tuple) or not candles:
        raise ValueError("candles must be a non-empty tuple")
    if any(not isinstance(candle, ClosedCandle) for candle in candles):
        raise ValueError("candles must contain ClosedCandle values")
    closed = tuple(candle.closed_at for candle in candles)
    if any(left >= right for left, right in zip(closed, closed[1:])):
        raise ValueError("candles must be unique and strictly ordered")
    return candles


def _run_manifest(
    registered: RegisteredStrategy,
    candles: tuple[ClosedCandle, ...],
    market: str,
    timeframe: str,
    candle_window: int,
    assumptions: SimulationAssumptions,
    pending_decision_at_end: bool,
) -> dict[str, object]:
    data_sha256 = _candle_digest(candles)
    return {
        "schema_version": 1,
        "strategy_id": registered.manifest.strategy_id,
        "strategy_version": registered.manifest.strategy_version,
        "config_digest": registered.config.config_digest,
        "market": market,
        "timeframe": timeframe,
        "candle_window": candle_window,
        "data": {
            "revision": f"sha256:{data_sha256}",
            "sha256": data_sha256,
            "count": len(candles),
            "first_opened_at": candles[0].opened_at.isoformat(),
            "last_closed_at": candles[-1].closed_at.isoformat(),
        },
        "execution_assumptions": {
            "fee_pct_per_side": assumptions.fee_pct_per_side,
            "slippage_bps": assumptions.slippage_bps,
            "slippage_requires_measurement": True,
            "fill_policy": assumptions.fill_policy.value,
            "partial_fills_modeled": False,
            "position_model": "SINGLE_LONG",
            "sizing_policy": "FIXED_NOTIONAL_CONVICTION_IS_OBSERVATION_ONLY",
            "unclosed_position_policy": assumptions.unclosed_position_policy.value,
            "pending_decision_at_end": pending_decision_at_end,
        },
    }


def _candle_digest(candles: tuple[ClosedCandle, ...]) -> str:
    canonical = json.dumps(
        [
            {
                "opened_at": candle.opened_at.isoformat(),
                "closed_at": candle.closed_at.isoformat(),
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
            }
            for candle in candles
        ],
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _non_negative_finite(value: object, field: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{field} must be a non-negative finite number")

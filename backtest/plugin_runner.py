"""Deterministic historical backtest runner for official StrategyPlugin packages.

Indicators and strategy inputs remain binary floats. Execution crosses one
explicit boundary into Decimal accounting; strategies never receive cash,
fees, fills, or portfolio capabilities.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path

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
from trade_research.paper_trading import (
    FeeRateSource,
    HistoricalFillPolicy,
    HistoricalGrossMarkPolicy,
    LiquidationMarkPolicy,
    MddEquityBasis,
    OrderComputation,
    OrderOutcome,
    PaperTradingSettings,
    UnclosedPositionPolicy,
    calculate_buy,
    calculate_sell,
)

from .metrics import (
    BUY_AND_HOLD_POLICY_VERSION,
    EXPOSURE_POLICY_VERSION,
    METRIC_FORMULA_VERSION,
    TOTAL_RETURN_EQUITY_BASIS,
    TRADE_PNL_POLICY_VERSION,
    BuyAndHoldBenchmark,
    EquityPoint,
    PerformanceMetrics,
    TradeResult,
    calculate_buy_and_hold_benchmark,
    calculate_equity_point,
    calculate_performance,
    directional_fill_price,
)
from .portfolio import PortfolioInvariantError, PortfolioState


ZERO = Decimal("0")
RUNNER_MODEL_VERSION = "plugin-performance-v1"
ACCOUNTING_CONTRACT_VERSION = "paper-trading-accounting-v1"

# Compatibility import name for callers of the pre-ledger runner. The enum
# member is the frozen PTP-00 policy rather than the old ambiguous name.
SimulationFillPolicy = HistoricalFillPolicy


class ExecutionDirectiveOutcome(str, Enum):
    PENDING = "PENDING"
    PARTIAL_SELL = "PARTIAL_SELL"


class ExecutionEventOutcome(str, Enum):
    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    PENDING = "PENDING"
    REJECTED_INSUFFICIENT_CASH = "REJECTED_INSUFFICIENT_CASH"
    REJECTED_MIN_NOTIONAL = "REJECTED_MIN_NOTIONAL"
    REJECTED_POSITION_CONFLICT = "REJECTED_POSITION_CONFLICT"
    HALTED_CONTRACT_VIOLATION = "HALTED_CONTRACT_VIOLATION"


class BacktestRunStatus(str, Enum):
    COMPLETED = "COMPLETED"
    COMPLETED_WITH_PENDING_DECISION = "COMPLETED_WITH_PENDING_DECISION"
    HALTED_CONTRACT_VIOLATION = "HALTED_CONTRACT_VIOLATION"


@dataclass(frozen=True, slots=True)
class ExecutionDirective:
    """Digest-covered fixture instruction for deterministic pending/partial tests.

    Historical v1 defaults to full fills. A partial amount cannot be inferred
    from OHLC data, so it is accepted only as an explicit SELL instruction.
    """

    decision_candle_closed_at: datetime
    execution_candle_opened_at: datetime
    outcome: ExecutionDirectiveOutcome
    executed_quantity: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, ExecutionDirectiveOutcome):
            raise ValueError("directive outcome must be ExecutionDirectiveOutcome")
        if self.outcome is ExecutionDirectiveOutcome.PENDING:
            if self.executed_quantity is not None:
                raise ValueError("PENDING directive must not have executed_quantity")
            return
        _positive_decimal(self.executed_quantity, "executed_quantity")


@dataclass(frozen=True, slots=True)
class SimulationAssumptions:
    initial_cash_krw: Decimal
    buy_order_notional_krw: Decimal
    bid_fee_rate: Decimal
    ask_fee_rate: Decimal
    min_order_notional_krw: Decimal
    slippage_bps: float
    fee_rate_source: FeeRateSource = FeeRateSource.EXPLICIT_CONFIG
    volume_quantum: Decimal = Decimal("0.00000001")
    fill_policy: HistoricalFillPolicy = (
        HistoricalFillPolicy.NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1
    )
    gross_mark_policy: HistoricalGrossMarkPolicy = (
        HistoricalGrossMarkPolicy.COMPLETED_CANDLE_CLOSE_V1
    )
    unclosed_position_policy: UnclosedPositionPolicy = (
        UnclosedPositionPolicy.MARK_TO_MARKET_NO_FORCED_CLOSE_V1
    )
    execution_directives: tuple[ExecutionDirective, ...] = ()

    def __post_init__(self) -> None:
        # Reuse the frozen cross-language contract as the only settings
        # validation boundary.
        self.accounting_settings
        _non_negative_finite(self.slippage_bps, "slippage_bps")
        if self.slippage_bps >= 10_000:
            raise ValueError("slippage_bps must be less than 10000")
        if not isinstance(self.fill_policy, HistoricalFillPolicy):
            raise ValueError("fill_policy must be HistoricalFillPolicy")
        if not isinstance(self.gross_mark_policy, HistoricalGrossMarkPolicy):
            raise ValueError("gross_mark_policy must be HistoricalGrossMarkPolicy")
        if not isinstance(self.unclosed_position_policy, UnclosedPositionPolicy):
            raise ValueError(
                "unclosed_position_policy must be UnclosedPositionPolicy"
            )
        raw_directives = tuple(self.execution_directives)
        if any(not isinstance(item, ExecutionDirective) for item in raw_directives):
            raise ValueError("execution_directives must contain ExecutionDirective")
        directives = tuple(
            sorted(
                raw_directives,
                key=lambda item: (
                    item.decision_candle_closed_at,
                    item.execution_candle_opened_at,
                ),
            )
        )
        keys = [
            (item.decision_candle_closed_at, item.execution_candle_opened_at)
            for item in directives
        ]
        if len(keys) != len(set(keys)):
            raise ValueError("execution directives must have unique keys")
        object.__setattr__(self, "execution_directives", directives)

    @property
    def accounting_settings(self) -> PaperTradingSettings:
        return PaperTradingSettings(
            initial_cash_krw=self.initial_cash_krw,
            buy_order_notional_krw=self.buy_order_notional_krw,
            bid_fee_rate=self.bid_fee_rate,
            ask_fee_rate=self.ask_fee_rate,
            fee_rate_source=self.fee_rate_source,
            min_order_notional_krw=self.min_order_notional_krw,
            volume_quantum=self.volume_quantum,
        )


@dataclass(frozen=True, slots=True)
class SimulatedFill:
    action: DecisionAction
    decision_candle_closed_at: datetime
    filled_at: datetime
    fill_price_krw: Decimal
    requested_quantity: Decimal
    quantity: Decimal
    gross_amount_krw: Decimal
    fee_rate: Decimal
    fee_amount_krw: Decimal
    cash_delta_krw: Decimal
    asset_delta: Decimal
    portfolio_before: PortfolioState
    portfolio_after: PortfolioState
    strategy_state_committed: bool
    committed_strategy_state_digest: str | None


@dataclass(frozen=True, slots=True)
class ExecutionEvent:
    outcome: ExecutionEventOutcome
    action: DecisionAction
    decision_candle_closed_at: datetime
    occurred_at: datetime
    reason_code: str
    strategy_state_committed: bool
    executed_quantity: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class PendingDecision:
    action: DecisionAction
    decision_candle_closed_at: datetime
    execution_attempt_count: int
    confirmed_partial_quantity: Decimal
    proposed_strategy_state_digest: str


@dataclass(frozen=True, slots=True)
class PluginBacktestResult:
    run_status: BacktestRunStatus
    evaluations: tuple[EvaluationResult, ...]
    execution_events: tuple[ExecutionEvent, ...]
    fills: tuple[SimulatedFill, ...]
    equity_curve: tuple[EquityPoint, ...]
    trades: tuple[TradeResult, ...]
    metrics: PerformanceMetrics
    benchmark: BuyAndHoldBenchmark
    final_strategy_state: StrategyState
    final_portfolio: PortfolioState
    final_position: ExecutionPosition
    pending_decision: PendingDecision | None
    halted_reason_code: str | None
    run_manifest: dict[str, object]

    def canonical_json_bytes(self) -> bytes:
        return _canonical_bytes(self)

    @property
    def result_digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.canonical_json_bytes()).hexdigest()


@dataclass(frozen=True, slots=True)
class _PendingDecision:
    evaluation: EvaluationResult
    decision_candle_closed_at: datetime
    execution_attempt_count: int = 0
    confirmed_partial_quantity: Decimal = ZERO


@dataclass(frozen=True, slots=True)
class _ExecutionResolution:
    portfolio: PortfolioState
    pending: _PendingDecision | None
    fill: SimulatedFill | None
    event: ExecutionEvent
    committed_state: StrategyState | None = None
    halted_reason_code: str | None = None


class PluginBacktestRunner:
    """Evaluate completed candles sequentially through a Decimal ledger."""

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
        portfolio = PortfolioState.initial(self.assumptions.accounting_settings)
        pending: _PendingDecision | None = None
        evaluations: list[EvaluationResult] = []
        fills: list[SimulatedFill] = []
        events: list[ExecutionEvent] = []
        equity_curve: list[EquityPoint] = []
        run_status = BacktestRunStatus.COMPLETED
        halted_reason_code: str | None = None

        for index in range(self.candle_window - 1, len(ordered)):
            candle = ordered[index]
            if pending is not None:
                resolution = _execute_pending(
                    pending,
                    candle,
                    portfolio,
                    self.assumptions,
                )
                portfolio = resolution.portfolio
                pending = resolution.pending
                events.append(resolution.event)
                if resolution.fill is not None:
                    fills.append(resolution.fill)
                if resolution.committed_state is not None:
                    state = resolution.committed_state
                if resolution.halted_reason_code is not None:
                    run_status = BacktestRunStatus.HALTED_CONTRACT_VIOLATION
                    halted_reason_code = resolution.halted_reason_code
                    _record_equity_point(
                        equity_curve,
                        self.assumptions,
                        portfolio,
                        candle,
                    )
                    break
                if pending is not None:
                    # Production execution guards block new strategy evaluation
                    # while a result is pending or partially filled.
                    _record_equity_point(
                        equity_curve,
                        self.assumptions,
                        portfolio,
                        candle,
                    )
                    continue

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
                    position=portfolio.position,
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
                _record_equity_point(
                    equity_curve,
                    self.assumptions,
                    portfolio,
                    candle,
                )
                continue

            expected = (
                ExecutionPosition.FLAT
                if action is DecisionAction.BUY
                else ExecutionPosition.OPEN
            )
            if portfolio.position is not expected:
                reason_code = (
                    "DUPLICATE_BUY_WHILE_OPEN"
                    if action is DecisionAction.BUY
                    else "SELL_WHILE_FLAT"
                )
                events.append(
                    ExecutionEvent(
                        outcome=ExecutionEventOutcome.REJECTED_POSITION_CONFLICT,
                        action=action,
                        decision_candle_closed_at=candle.closed_at,
                        occurred_at=candle.closed_at,
                        reason_code=reason_code,
                        strategy_state_committed=False,
                    )
                )
                run_status = BacktestRunStatus.HALTED_CONTRACT_VIOLATION
                halted_reason_code = reason_code
                _record_equity_point(
                    equity_curve,
                    self.assumptions,
                    portfolio,
                    candle,
                )
                break

            pending = _PendingDecision(
                evaluation=evaluation,
                decision_candle_closed_at=candle.closed_at,
            )
            _record_equity_point(
                equity_curve,
                self.assumptions,
                portfolio,
                candle,
            )

        if pending is not None and run_status is BacktestRunStatus.COMPLETED:
            run_status = BacktestRunStatus.COMPLETED_WITH_PENDING_DECISION

        curve_tuple = tuple(equity_curve)
        trades, metrics = calculate_performance(
            settings=self.assumptions.accounting_settings,
            equity_curve=curve_tuple,
            fills=fills,
            execution_events=events,
        )
        performance_candles = ordered[
            self.candle_window - 1:
            self.candle_window - 1 + len(curve_tuple)
        ]
        benchmark = calculate_buy_and_hold_benchmark(
            settings=self.assumptions.accounting_settings,
            candles=performance_candles,
            slippage_bps=self.assumptions.slippage_bps,
        )
        public_pending = _public_pending(pending)
        manifest = _run_manifest(
            registered=self.registered,
            candles=ordered,
            market=self.market,
            timeframe=self.timeframe,
            candle_window=self.candle_window,
            assumptions=self.assumptions,
            performance_candles=performance_candles,
            initial_state=self.initial_state,
            run_status=run_status,
            pending_decision=public_pending,
            halted_reason_code=halted_reason_code,
        )
        return PluginBacktestResult(
            run_status=run_status,
            evaluations=tuple(evaluations),
            execution_events=tuple(events),
            fills=tuple(fills),
            equity_curve=curve_tuple,
            trades=trades,
            metrics=metrics,
            benchmark=benchmark,
            final_strategy_state=state,
            final_portfolio=portfolio,
            final_position=portfolio.position,
            pending_decision=public_pending,
            halted_reason_code=halted_reason_code,
            run_manifest=manifest,
        )


def _record_equity_point(
    equity_curve: list[EquityPoint],
    assumptions: SimulationAssumptions,
    portfolio: PortfolioState,
    candle: ClosedCandle,
) -> None:
    previous_peak = (
        assumptions.initial_cash_krw
        if not equity_curve
        else equity_curve[-1].peak_equity_krw
    )
    previous_mdd = ZERO if not equity_curve else equity_curve[-1].mdd
    equity_curve.append(
        calculate_equity_point(
            settings=assumptions.accounting_settings,
            portfolio=portfolio,
            candle=candle,
            slippage_bps=assumptions.slippage_bps,
            previous_peak_equity_krw=previous_peak,
            previous_mdd=previous_mdd,
        )
    )


def _execute_pending(
    pending: _PendingDecision,
    candle: ClosedCandle,
    portfolio: PortfolioState,
    assumptions: SimulationAssumptions,
) -> _ExecutionResolution:
    action = pending.evaluation.decision.action
    directive = _directive_for(pending, candle, assumptions)
    attempt = pending.execution_attempt_count + 1
    partial_remains_unresolved = (
        pending.confirmed_partial_quantity > ZERO and directive is None
    )
    if (
        directive is not None
        and directive.outcome is ExecutionDirectiveOutcome.PARTIAL_SELL
        and pending.confirmed_partial_quantity > ZERO
    ):
        return _halted_resolution(
            portfolio,
            pending,
            candle,
            "MULTI_FILL_PARTIAL_REQUIRES_NEW_MODEL_VERSION",
        )
    if (
        directive is not None
        and directive.outcome is ExecutionDirectiveOutcome.PENDING
    ) or partial_remains_unresolved:
        retained = _PendingDecision(
            evaluation=pending.evaluation,
            decision_candle_closed_at=pending.decision_candle_closed_at,
            execution_attempt_count=attempt,
            confirmed_partial_quantity=pending.confirmed_partial_quantity,
        )
        return _ExecutionResolution(
            portfolio=portfolio,
            pending=retained,
            fill=None,
            event=ExecutionEvent(
                outcome=ExecutionEventOutcome.PENDING,
                action=action,
                decision_candle_closed_at=pending.decision_candle_closed_at,
                occurred_at=candle.opened_at,
                reason_code=(
                    "PARTIAL_FILL_REMAINS_UNRESOLVED"
                    if partial_remains_unresolved
                    else "EXECUTION_RESULT_PENDING"
                ),
                strategy_state_committed=False,
            ),
        )

    fill_price = _decimal_fill_price(action, candle.open, assumptions.slippage_bps)
    settings = assumptions.accounting_settings
    if action is DecisionAction.BUY:
        if directive is not None:
            return _halted_resolution(
                portfolio,
                pending,
                candle,
                "PARTIAL_BUY_NOT_SUPPORTED_BY_HISTORICAL_FULL_V1",
            )
        computation = calculate_buy(settings, fill_price)
    else:
        executed = portfolio.strategy_owned_quantity
        if directive is not None:
            assert directive.executed_quantity is not None
            executed = directive.executed_quantity
            if executed >= portfolio.strategy_owned_quantity:
                reason = (
                    "EXECUTION_MODEL_OVERSELL"
                    if executed > portfolio.strategy_owned_quantity
                    else "PARTIAL_SELL_MUST_LEAVE_REMAINING_QUANTITY"
                )
                return _halted_resolution(portfolio, pending, candle, reason)
        try:
            computation = calculate_sell(
                settings,
                portfolio.strategy_owned_quantity,
                fill_price,
                executed,
            )
        except ValueError as exc:
            if "must not exceed" in str(exc):
                return _halted_resolution(
                    portfolio,
                    pending,
                    candle,
                    "EXECUTION_MODEL_OVERSELL",
                )
            raise

    if computation.outcome is OrderOutcome.REJECTED_MIN_NOTIONAL:
        return _ExecutionResolution(
            portfolio=portfolio,
            pending=None,
            fill=None,
            event=_computation_event(
                computation,
                action,
                pending,
                candle,
                ExecutionEventOutcome.REJECTED_MIN_NOTIONAL,
                "REJECTED_MIN_NOTIONAL",
                False,
            ),
        )

    if not portfolio.can_apply(computation):
        return _ExecutionResolution(
            portfolio=portfolio,
            pending=None,
            fill=None,
            event=_computation_event(
                computation,
                action,
                pending,
                candle,
                ExecutionEventOutcome.REJECTED_INSUFFICIENT_CASH,
                "REJECTED_INSUFFICIENT_CASH",
                False,
            ),
        )

    before = portfolio
    try:
        after = portfolio.apply(computation)
    except PortfolioInvariantError:
        return _halted_resolution(
            portfolio,
            pending,
            candle,
            "PORTFOLIO_INVARIANT_VIOLATION",
        )

    is_partial = computation.outcome is OrderOutcome.PARTIALLY_FILLED
    committed_state = None if is_partial else pending.evaluation.next_strategy_state
    retained = (
        _PendingDecision(
            evaluation=pending.evaluation,
            decision_candle_closed_at=pending.decision_candle_closed_at,
            execution_attempt_count=attempt,
            confirmed_partial_quantity=(
                pending.confirmed_partial_quantity + computation.executed_volume
            ),
        )
        if is_partial
        else None
    )
    committed_digest = (
        _state_digest(committed_state) if committed_state is not None else None
    )
    fill = SimulatedFill(
        action=action,
        decision_candle_closed_at=pending.decision_candle_closed_at,
        filled_at=candle.opened_at,
        fill_price_krw=fill_price,
        requested_quantity=computation.requested_volume,
        quantity=computation.executed_volume,
        gross_amount_krw=computation.gross_amount_krw,
        fee_rate=computation.fee_rate,
        fee_amount_krw=computation.fee_amount_krw,
        cash_delta_krw=computation.cash_delta_krw,
        asset_delta=computation.asset_delta,
        portfolio_before=before,
        portfolio_after=after,
        strategy_state_committed=committed_state is not None,
        committed_strategy_state_digest=committed_digest,
    )
    return _ExecutionResolution(
        portfolio=after,
        pending=retained,
        fill=fill,
        event=_computation_event(
            computation,
            action,
            pending,
            candle,
            (
                ExecutionEventOutcome.PARTIALLY_FILLED
                if is_partial
                else ExecutionEventOutcome.FILLED
            ),
            "PARTIALLY_FILLED" if is_partial else "FILLED",
            committed_state is not None,
        ),
        committed_state=committed_state,
    )


def _halted_resolution(
    portfolio: PortfolioState,
    pending: _PendingDecision,
    candle: ClosedCandle,
    reason_code: str,
) -> _ExecutionResolution:
    return _ExecutionResolution(
        portfolio=portfolio,
        pending=None,
        fill=None,
        event=ExecutionEvent(
            outcome=ExecutionEventOutcome.HALTED_CONTRACT_VIOLATION,
            action=pending.evaluation.decision.action,
            decision_candle_closed_at=pending.decision_candle_closed_at,
            occurred_at=candle.opened_at,
            reason_code=reason_code,
            strategy_state_committed=False,
        ),
        halted_reason_code=reason_code,
    )


def _computation_event(
    computation: OrderComputation,
    action: DecisionAction,
    pending: _PendingDecision,
    candle: ClosedCandle,
    outcome: ExecutionEventOutcome,
    reason_code: str,
    committed: bool,
) -> ExecutionEvent:
    return ExecutionEvent(
        outcome=outcome,
        action=action,
        decision_candle_closed_at=pending.decision_candle_closed_at,
        occurred_at=candle.opened_at,
        reason_code=reason_code,
        strategy_state_committed=committed,
        executed_quantity=computation.executed_volume,
    )


def _directive_for(
    pending: _PendingDecision,
    candle: ClosedCandle,
    assumptions: SimulationAssumptions,
) -> ExecutionDirective | None:
    key = (pending.decision_candle_closed_at, candle.opened_at)
    return next(
        (
            item
            for item in assumptions.execution_directives
            if (item.decision_candle_closed_at, item.execution_candle_opened_at) == key
        ),
        None,
    )


def _decimal_fill_price(
    action: DecisionAction,
    candle_open: float,
    slippage_bps: float,
) -> Decimal:
    return directional_fill_price(action, candle_open, slippage_bps)


def _public_pending(pending: _PendingDecision | None) -> PendingDecision | None:
    if pending is None:
        return None
    return PendingDecision(
        action=pending.evaluation.decision.action,
        decision_candle_closed_at=pending.decision_candle_closed_at,
        execution_attempt_count=pending.execution_attempt_count,
        confirmed_partial_quantity=pending.confirmed_partial_quantity,
        proposed_strategy_state_digest=_state_digest(
            pending.evaluation.next_strategy_state
        ),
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
    *,
    registered: RegisteredStrategy,
    candles: tuple[ClosedCandle, ...],
    market: str,
    timeframe: str,
    candle_window: int,
    assumptions: SimulationAssumptions,
    performance_candles: tuple[ClosedCandle, ...],
    initial_state: StrategyState,
    run_status: BacktestRunStatus,
    pending_decision: PendingDecision | None,
    halted_reason_code: str | None,
) -> dict[str, object]:
    data_sha256 = _candle_digest(candles)
    model_digest = _model_digest(assumptions)
    initial_state_digest = _state_digest(initial_state)
    strategy_source_digest = _strategy_source_digest(registered)
    input_digest = _digest(
        {
            "data_digest": f"sha256:{data_sha256}",
            "config_digest": registered.config.config_digest,
            "model_digest": model_digest,
            "initial_state_digest": initial_state_digest,
            "strategy_source_digest": strategy_source_digest,
            "strategy_id": registered.manifest.strategy_id,
            "strategy_version": registered.manifest.strategy_version,
            "market": market,
            "timeframe": timeframe,
            "candle_window": candle_window,
        }
    )
    return {
        "schema_version": 3,
        "runner_model_version": RUNNER_MODEL_VERSION,
        "accounting_contract_version": ACCOUNTING_CONTRACT_VERSION,
        "strategy_id": registered.manifest.strategy_id,
        "strategy_version": registered.manifest.strategy_version,
        "strategy_source_digest": strategy_source_digest,
        "config_digest": registered.config.config_digest,
        "initial_strategy_state_digest": initial_state_digest,
        "model_digest": model_digest,
        "input_digest": input_digest,
        "market": market,
        "timeframe": timeframe,
        "candle_window": candle_window,
        "run_status": run_status.value,
        "halted_reason_code": halted_reason_code,
        "data": {
            "revision": f"sha256:{data_sha256}",
            "sha256": data_sha256,
            "count": len(candles),
            "first_opened_at": candles[0].opened_at.isoformat(),
            "last_closed_at": candles[-1].closed_at.isoformat(),
        },
        "performance_window": {
            "count": len(performance_candles),
            "first_opened_at": performance_candles[0].opened_at.isoformat(),
            "last_closed_at": performance_candles[-1].closed_at.isoformat(),
        },
        "performance_model": {
            "metric_formula_version": METRIC_FORMULA_VERSION,
            "total_return_equity_basis": TOTAL_RETURN_EQUITY_BASIS,
            "gross_mark_policy": assumptions.gross_mark_policy.value,
            "liquidation_mark_policy": (
                LiquidationMarkPolicy.ESTIMATED_SELL_FILL_NET_ASK_FEE_V1.value
            ),
            "mdd_equity_basis": MddEquityBasis.LIQUIDATION_EQUITY_V1.value,
            "exposure_policy_version": EXPOSURE_POLICY_VERSION,
            "trade_pnl_policy_version": TRADE_PNL_POLICY_VERSION,
            "benchmark_policy_version": BUY_AND_HOLD_POLICY_VERSION,
        },
        "execution_assumptions": {
            "initial_cash_krw": str(assumptions.initial_cash_krw),
            "buy_order_notional_krw": str(assumptions.buy_order_notional_krw),
            "bid_fee_rate": str(assumptions.bid_fee_rate),
            "ask_fee_rate": str(assumptions.ask_fee_rate),
            "fee_rate_source": assumptions.fee_rate_source.value,
            "min_order_notional_krw": str(assumptions.min_order_notional_krw),
            "volume_quantum": str(assumptions.volume_quantum),
            "slippage_bps": str(Decimal(str(assumptions.slippage_bps))),
            "slippage_requires_measurement": True,
            "fill_policy": assumptions.fill_policy.value,
            "gross_mark_policy": assumptions.gross_mark_policy.value,
            "partial_fills_modeled": any(
                item.outcome is ExecutionDirectiveOutcome.PARTIAL_SELL
                for item in assumptions.execution_directives
            ),
            "position_model": "SINGLE_LONG_STRATEGY_OWNED",
            "sizing_policy": "FIXED_QUOTE_NOTIONAL",
            "unclosed_position_policy": assumptions.unclosed_position_policy.value,
            "pending_decision_at_end": pending_decision is not None,
        },
    }


def _model_digest(assumptions: SimulationAssumptions) -> str:
    return _digest(
        {
            "runner_model_version": RUNNER_MODEL_VERSION,
            "accounting_contract_version": ACCOUNTING_CONTRACT_VERSION,
            "metric_formula_version": METRIC_FORMULA_VERSION,
            "total_return_equity_basis": TOTAL_RETURN_EQUITY_BASIS,
            "liquidation_mark_policy": LiquidationMarkPolicy.ESTIMATED_SELL_FILL_NET_ASK_FEE_V1,
            "mdd_equity_basis": MddEquityBasis.LIQUIDATION_EQUITY_V1,
            "exposure_policy_version": EXPOSURE_POLICY_VERSION,
            "trade_pnl_policy_version": TRADE_PNL_POLICY_VERSION,
            "benchmark_policy_version": BUY_AND_HOLD_POLICY_VERSION,
            "initial_cash_krw": assumptions.initial_cash_krw,
            "buy_order_notional_krw": assumptions.buy_order_notional_krw,
            "bid_fee_rate": assumptions.bid_fee_rate,
            "ask_fee_rate": assumptions.ask_fee_rate,
            "fee_rate_source": assumptions.fee_rate_source,
            "min_order_notional_krw": assumptions.min_order_notional_krw,
            "volume_quantum": assumptions.volume_quantum,
            "slippage_bps": Decimal(str(assumptions.slippage_bps)),
            "fill_policy": assumptions.fill_policy,
            "gross_mark_policy": assumptions.gross_mark_policy,
            "unclosed_position_policy": assumptions.unclosed_position_policy,
            "execution_directives": assumptions.execution_directives,
        }
    )


def _strategy_source_digest(registered: RegisteredStrategy) -> str:
    source = registered.manifest.source_path
    root = source.parent if source.is_file() else source
    inventory: list[dict[str, str]] = []
    if root.exists():
        for path in sorted(item for item in root.rglob("*") if item.is_file()):
            if "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            inventory.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )
    return _digest(inventory)


def _state_digest(state: StrategyState) -> str:
    return _digest(state)


def _candle_digest(candles: tuple[ClosedCandle, ...]) -> str:
    return hashlib.sha256(_canonical_bytes(candles)).hexdigest()


def _digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        _json_ready(value),
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _json_ready(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("canonical output cannot contain NaN or Infinity")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("canonical output cannot contain non-finite Decimal")
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return value.as_posix()
    if is_dataclass(value):
        return {
            field.name: _json_ready(getattr(value, field.name))
            for field in fields(value)
        }
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("canonical mappings must have string keys")
        return {key: _json_ready(value[key]) for key in sorted(value)}
    if isinstance(value, (tuple, list)):
        return [_json_ready(item) for item in value]
    raise TypeError(f"unsupported canonical value: {type(value).__name__}")


def _positive_decimal(value: object, field: str) -> None:
    if not isinstance(value, Decimal):
        raise TypeError(f"{field} must be Decimal")
    if not value.is_finite() or value <= ZERO:
        raise ValueError(f"{field} must be positive and finite")


def _non_negative_finite(value: object, field: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{field} must be a non-negative finite number")

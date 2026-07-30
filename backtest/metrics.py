"""Deterministic performance metrics for historical plug-in backtests.

All money, quantity, PnL, and ratio calculations cross the execution boundary
as Decimal.  Strategy plug-ins never receive these accounting values.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from enum import Enum
from typing import Protocol

from strategy_api.v1 import ClosedCandle, DecisionAction, ExecutionPosition
from trade_research.paper_trading import (
    OrderOutcome,
    PaperTradingSettings,
    calculate_buy,
    calculate_risk_point,
    calculate_valuation,
)

from .portfolio import PortfolioInvariantError, PortfolioState


ZERO = Decimal("0")
ONE = Decimal("1")
METRIC_FORMULA_VERSION = "paper-trading-performance-v1"
TOTAL_RETURN_EQUITY_BASIS = "FINAL_LIQUIDATION_EQUITY_V1"
EXPOSURE_POLICY_VERSION = "COMPLETED_CANDLE_CLOSE_OPEN_RATIO_V1"
TRADE_PNL_POLICY_VERSION = (
    "NET_SELL_PROCEEDS_MINUS_FEE_INCLUSIVE_ACQUISITION_COST_V1"
)
BUY_AND_HOLD_POLICY_VERSION = (
    "FIXED_QUOTE_NOTIONAL_FIRST_PERFORMANCE_CANDLE_OPEN_BUY_AND_HOLD_V1"
)


class PerformanceInvariantError(ValueError):
    """Raised when fills, points, and the portfolio ledger do not reconcile."""


class BenchmarkEntryOutcome(str, Enum):
    FILLED = "FILLED"
    REJECTED_MIN_NOTIONAL = "REJECTED_MIN_NOTIONAL"
    REJECTED_INSUFFICIENT_CASH = "REJECTED_INSUFFICIENT_CASH"


@dataclass(frozen=True, slots=True)
class EquityPoint:
    candle_opened_at: datetime
    candle_closed_at: datetime
    gross_mark_price_krw: Decimal
    estimated_sell_fill_price_krw: Decimal
    cash_balance_krw: Decimal
    asset_quantity: Decimal
    cumulative_fee_krw: Decimal
    gross_equity_krw: Decimal
    liquidation_gross_amount_krw: Decimal
    liquidation_fee_krw: Decimal
    liquidation_equity_krw: Decimal
    peak_equity_krw: Decimal
    drawdown: Decimal
    mdd: Decimal
    position: ExecutionPosition


@dataclass(frozen=True, slots=True)
class TradeResult:
    opened_at: datetime
    closed_at: datetime
    acquired_quantity: Decimal
    sold_quantity: Decimal
    acquisition_gross_amount_krw: Decimal
    acquisition_fee_krw: Decimal
    acquisition_cost_krw: Decimal
    sale_gross_amount_krw: Decimal
    sale_fee_krw: Decimal
    net_sale_proceeds_krw: Decimal
    net_pnl_krw: Decimal
    net_return: Decimal


@dataclass(frozen=True, slots=True)
class ExecutionOutcomeCount:
    outcome: str
    count: int


@dataclass(frozen=True, slots=True)
class PerformanceMetrics:
    metric_formula_version: str
    total_return_equity_basis: str
    exposure_policy_version: str
    trade_pnl_policy_version: str
    ending_gross_equity_krw: Decimal
    ending_liquidation_equity_krw: Decimal
    gross_total_return: Decimal
    total_return: Decimal
    mdd: Decimal
    total_pnl_krw: Decimal
    realized_pnl_krw: Decimal
    unrealized_pnl_krw: Decimal
    cumulative_fee_krw: Decimal
    fill_count: int
    round_trip_count: int
    winning_round_trip_count: int
    losing_round_trip_count: int
    break_even_round_trip_count: int
    win_rate: Decimal | None
    average_win_pnl_krw: Decimal | None
    average_loss_pnl_krw: Decimal | None
    payoff_ratio: Decimal | None
    exposure: Decimal
    exposure_candle_count: int
    completed_candle_count: int
    unclosed_position: bool
    open_position_cost_basis_krw: Decimal
    rejected_execution_count: int
    pending_execution_event_count: int
    partial_fill_event_count: int
    contract_violation_count: int
    execution_outcome_counts: tuple[ExecutionOutcomeCount, ...]


@dataclass(frozen=True, slots=True)
class BuyAndHoldBenchmark:
    policy_version: str
    sizing_policy: str
    entry_outcome: BenchmarkEntryOutcome
    entry_filled_at: datetime | None
    entry_fill_price_krw: Decimal
    quantity: Decimal
    actual_fee_krw: Decimal
    ending_gross_equity_krw: Decimal
    ending_liquidation_equity_krw: Decimal
    gross_total_return: Decimal
    total_return: Decimal
    mdd: Decimal
    unrealized_pnl_krw: Decimal
    exposure: Decimal
    equity_curve: tuple[EquityPoint, ...]


class _FillLike(Protocol):
    action: DecisionAction
    filled_at: datetime
    quantity: Decimal
    gross_amount_krw: Decimal
    fee_amount_krw: Decimal
    cash_delta_krw: Decimal


class _EventOutcomeLike(Protocol):
    value: str


class _EventLike(Protocol):
    outcome: _EventOutcomeLike


@dataclass(slots=True)
class _OpenLot:
    opened_at: datetime
    acquired_quantity: Decimal
    remaining_quantity: Decimal
    acquisition_gross_amount_krw: Decimal
    acquisition_fee_krw: Decimal
    acquisition_cost_krw: Decimal
    remaining_cost_basis_krw: Decimal
    sale_gross_amount_krw: Decimal = ZERO
    sale_fee_krw: Decimal = ZERO
    net_sale_proceeds_krw: Decimal = ZERO


def directional_fill_price(
    action: DecisionAction,
    source_price: float,
    slippage_bps: float,
) -> Decimal:
    """Apply directional bps slippage using the frozen 38-digit policy."""

    if not isinstance(action, DecisionAction):
        raise TypeError("action must be DecisionAction")
    if (
        isinstance(source_price, bool)
        or not isinstance(source_price, (int, float))
        or not math.isfinite(source_price)
        or source_price <= 0
    ):
        raise ValueError("source_price must be positive and finite")
    if (
        isinstance(slippage_bps, bool)
        or not isinstance(slippage_bps, (int, float))
        or not math.isfinite(slippage_bps)
        or slippage_bps < 0
        or slippage_bps >= 10_000
    ):
        raise ValueError("slippage_bps must be finite and in [0, 10000)")

    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        base = Decimal(str(source_price))
        slippage_rate = Decimal(str(slippage_bps)) / Decimal("10000")
        multiplier = (
            ONE + slippage_rate
            if action is DecisionAction.BUY
            else ONE - slippage_rate
        )
        fill_price = base * multiplier
    if not fill_price.is_finite() or fill_price <= ZERO:
        raise ValueError("directional slippage produced an invalid fill price")
    return fill_price


def calculate_equity_point(
    *,
    settings: PaperTradingSettings,
    portfolio: PortfolioState,
    candle: ClosedCandle,
    slippage_bps: float,
    previous_peak_equity_krw: Decimal,
    previous_mdd: Decimal,
) -> EquityPoint:
    """Value one completed candle close and update liquidation-equity risk."""

    if not isinstance(settings, PaperTradingSettings):
        raise TypeError("settings must be PaperTradingSettings")
    if not isinstance(portfolio, PortfolioState):
        raise TypeError("portfolio must be PortfolioState")
    if not isinstance(candle, ClosedCandle):
        raise TypeError("candle must be ClosedCandle")

    gross_mark_price = Decimal(str(candle.close))
    estimated_sell_fill_price = directional_fill_price(
        DecisionAction.SELL,
        candle.close,
        slippage_bps,
    )
    valuation = calculate_valuation(
        settings,
        portfolio.cash_balance_krw,
        portfolio.strategy_owned_quantity,
        gross_mark_price,
        estimated_sell_fill_price,
    )
    risk = calculate_risk_point(
        previous_peak_equity_krw,
        previous_mdd,
        valuation.liquidation_equity_krw,
    )
    return EquityPoint(
        candle_opened_at=candle.opened_at,
        candle_closed_at=candle.closed_at,
        gross_mark_price_krw=gross_mark_price,
        estimated_sell_fill_price_krw=estimated_sell_fill_price,
        cash_balance_krw=portfolio.cash_balance_krw,
        asset_quantity=portfolio.strategy_owned_quantity,
        cumulative_fee_krw=portfolio.cumulative_fee_krw,
        gross_equity_krw=valuation.gross_equity_krw,
        liquidation_gross_amount_krw=valuation.liquidation_gross_amount_krw,
        liquidation_fee_krw=valuation.liquidation_fee_krw,
        liquidation_equity_krw=valuation.liquidation_equity_krw,
        peak_equity_krw=risk.peak_equity_krw,
        drawdown=risk.drawdown,
        mdd=risk.mdd,
        position=portfolio.position,
    )


def calculate_performance(
    *,
    settings: PaperTradingSettings,
    equity_curve: tuple[EquityPoint, ...],
    fills: Sequence[_FillLike],
    execution_events: Sequence[_EventLike],
) -> tuple[tuple[TradeResult, ...], PerformanceMetrics]:
    """Create fee-inclusive PnL, round-trip statistics, and exposure."""

    if not isinstance(settings, PaperTradingSettings):
        raise TypeError("settings must be PaperTradingSettings")
    if not isinstance(equity_curve, tuple) or not equity_curve:
        raise ValueError("equity_curve must be a non-empty tuple")
    if any(not isinstance(point, EquityPoint) for point in equity_curve):
        raise TypeError("equity_curve must contain EquityPoint")

    trades: list[TradeResult] = []
    realized_pnl = ZERO
    open_lot: _OpenLot | None = None
    total_fill_fee = ZERO

    for fill in fills:
        _validate_fill(fill)
        total_fill_fee = _add(total_fill_fee, fill.fee_amount_krw)
        if fill.action is DecisionAction.BUY:
            if open_lot is not None:
                raise PerformanceInvariantError(
                    "single-long accounting cannot open a second lot"
                )
            acquisition_cost = _subtract(ZERO, fill.cash_delta_krw)
            if acquisition_cost != _add(fill.gross_amount_krw, fill.fee_amount_krw):
                raise PerformanceInvariantError(
                    "BUY cash delta does not reconcile with gross plus fee"
                )
            open_lot = _OpenLot(
                opened_at=fill.filled_at,
                acquired_quantity=fill.quantity,
                remaining_quantity=fill.quantity,
                acquisition_gross_amount_krw=fill.gross_amount_krw,
                acquisition_fee_krw=fill.fee_amount_krw,
                acquisition_cost_krw=acquisition_cost,
                remaining_cost_basis_krw=acquisition_cost,
            )
            continue

        if open_lot is None:
            raise PerformanceInvariantError("SELL fill has no open acquisition lot")
        if fill.quantity > open_lot.remaining_quantity:
            raise PerformanceInvariantError("SELL fill exceeds open lot quantity")

        with localcontext() as context:
            context.prec = 38
            context.rounding = ROUND_HALF_EVEN
            allocated_cost = (
                open_lot.remaining_cost_basis_krw
                if fill.quantity == open_lot.remaining_quantity
                else (
                    open_lot.remaining_cost_basis_krw
                    * fill.quantity
                    / open_lot.remaining_quantity
                )
            )
        net_proceeds = fill.cash_delta_krw
        if net_proceeds != _subtract(fill.gross_amount_krw, fill.fee_amount_krw):
            raise PerformanceInvariantError(
                "SELL cash delta does not reconcile with gross minus fee"
            )
        realized_pnl = _add(realized_pnl, _subtract(net_proceeds, allocated_cost))
        open_lot.remaining_quantity = _subtract(open_lot.remaining_quantity, fill.quantity)
        open_lot.remaining_cost_basis_krw = _subtract(
            open_lot.remaining_cost_basis_krw, allocated_cost
        )
        open_lot.sale_gross_amount_krw = _add(
            open_lot.sale_gross_amount_krw, fill.gross_amount_krw
        )
        open_lot.sale_fee_krw = _add(open_lot.sale_fee_krw, fill.fee_amount_krw)
        open_lot.net_sale_proceeds_krw = _add(
            open_lot.net_sale_proceeds_krw, net_proceeds
        )

        if open_lot.remaining_quantity == ZERO:
            net_pnl = _subtract(
                open_lot.net_sale_proceeds_krw, open_lot.acquisition_cost_krw
            )
            trades.append(
                TradeResult(
                    opened_at=open_lot.opened_at,
                    closed_at=fill.filled_at,
                    acquired_quantity=open_lot.acquired_quantity,
                    sold_quantity=open_lot.acquired_quantity,
                    acquisition_gross_amount_krw=(
                        open_lot.acquisition_gross_amount_krw
                    ),
                    acquisition_fee_krw=open_lot.acquisition_fee_krw,
                    acquisition_cost_krw=open_lot.acquisition_cost_krw,
                    sale_gross_amount_krw=open_lot.sale_gross_amount_krw,
                    sale_fee_krw=open_lot.sale_fee_krw,
                    net_sale_proceeds_krw=open_lot.net_sale_proceeds_krw,
                    net_pnl_krw=net_pnl,
                    net_return=_ratio(
                        net_pnl,
                        open_lot.acquisition_cost_krw,
                    ),
                )
            )
            open_lot = None

    final = equity_curve[-1]
    open_quantity = ZERO if open_lot is None else open_lot.remaining_quantity
    if open_quantity != final.asset_quantity:
        raise PerformanceInvariantError(
            "fill-derived open quantity does not match final equity point"
        )
    if total_fill_fee != final.cumulative_fee_krw:
        raise PerformanceInvariantError(
            "fill-derived fees do not match final portfolio fees"
        )

    open_cost_basis = (
        ZERO if open_lot is None else open_lot.remaining_cost_basis_krw
    )
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        total_pnl = final.liquidation_equity_krw - settings.initial_cash_krw
        if open_lot is None:
            realized_pnl = total_pnl
            unrealized_pnl = ZERO
        else:
            unrealized_pnl = total_pnl - realized_pnl
        reconciled_pnl = realized_pnl + unrealized_pnl
    if reconciled_pnl != total_pnl:
        raise PerformanceInvariantError(
            "realized plus unrealized PnL does not reconcile with liquidation equity: "
            f"realized={realized_pnl}, unrealized={unrealized_pnl}, "
            f"reconciled={reconciled_pnl}, total={total_pnl}, "
            f"cash={final.cash_balance_krw}, costBasis={open_cost_basis}"
        )
    wins = tuple(trade.net_pnl_krw for trade in trades if trade.net_pnl_krw > ZERO)
    losses = tuple(trade.net_pnl_krw for trade in trades if trade.net_pnl_krw < ZERO)
    break_even_count = len(trades) - len(wins) - len(losses)
    average_win = _average(wins)
    average_loss = _average(losses)
    payoff_ratio = (
        None
        if average_win is None or average_loss is None
        else _ratio(average_win, _subtract(ZERO, average_loss))
    )

    exposure_candle_count = sum(
        point.position is ExecutionPosition.OPEN for point in equity_curve
    )
    exposure = _ratio(
        Decimal(exposure_candle_count),
        Decimal(len(equity_curve)),
    )
    outcome_counter = Counter(event.outcome.value for event in execution_events)
    outcome_counts = tuple(
        ExecutionOutcomeCount(outcome, outcome_counter[outcome])
        for outcome in sorted(outcome_counter)
    )

    metrics = PerformanceMetrics(
        metric_formula_version=METRIC_FORMULA_VERSION,
        total_return_equity_basis=TOTAL_RETURN_EQUITY_BASIS,
        exposure_policy_version=EXPOSURE_POLICY_VERSION,
        trade_pnl_policy_version=TRADE_PNL_POLICY_VERSION,
        ending_gross_equity_krw=final.gross_equity_krw,
        ending_liquidation_equity_krw=final.liquidation_equity_krw,
        gross_total_return=_total_return(
            final.gross_equity_krw,
            settings.initial_cash_krw,
        ),
        total_return=_total_return(
            final.liquidation_equity_krw,
            settings.initial_cash_krw,
        ),
        mdd=final.mdd,
        total_pnl_krw=total_pnl,
        realized_pnl_krw=realized_pnl,
        unrealized_pnl_krw=unrealized_pnl,
        cumulative_fee_krw=final.cumulative_fee_krw,
        fill_count=len(fills),
        round_trip_count=len(trades),
        winning_round_trip_count=len(wins),
        losing_round_trip_count=len(losses),
        break_even_round_trip_count=break_even_count,
        win_rate=(
            None
            if not trades
            else _ratio(Decimal(len(wins)), Decimal(len(trades)))
        ),
        average_win_pnl_krw=average_win,
        average_loss_pnl_krw=average_loss,
        payoff_ratio=payoff_ratio,
        exposure=exposure,
        exposure_candle_count=exposure_candle_count,
        completed_candle_count=len(equity_curve),
        unclosed_position=open_lot is not None,
        open_position_cost_basis_krw=open_cost_basis,
        rejected_execution_count=sum(
            count
            for outcome, count in outcome_counter.items()
            if outcome.startswith("REJECTED_")
        ),
        pending_execution_event_count=outcome_counter["PENDING"],
        partial_fill_event_count=outcome_counter["PARTIALLY_FILLED"],
        contract_violation_count=(
            outcome_counter["HALTED_CONTRACT_VIOLATION"]
            + outcome_counter["REJECTED_POSITION_CONFLICT"]
        ),
        execution_outcome_counts=outcome_counts,
    )
    return tuple(trades), metrics


def calculate_buy_and_hold_benchmark(
    *,
    settings: PaperTradingSettings,
    candles: tuple[ClosedCandle, ...],
    slippage_bps: float,
) -> BuyAndHoldBenchmark:
    """Buy one identical fixed quote notional at period start and keep it open."""

    if not isinstance(settings, PaperTradingSettings):
        raise TypeError("settings must be PaperTradingSettings")
    if not isinstance(candles, tuple) or not candles:
        raise ValueError("benchmark candles must be a non-empty tuple")
    if any(not isinstance(candle, ClosedCandle) for candle in candles):
        raise TypeError("benchmark candles must contain ClosedCandle")

    portfolio = PortfolioState.initial(settings)
    entry_price = directional_fill_price(
        DecisionAction.BUY,
        candles[0].open,
        slippage_bps,
    )
    computation = calculate_buy(settings, entry_price)
    entry_outcome = BenchmarkEntryOutcome.FILLED
    entry_filled_at: datetime | None = candles[0].opened_at
    if computation.outcome is OrderOutcome.REJECTED_MIN_NOTIONAL:
        entry_outcome = BenchmarkEntryOutcome.REJECTED_MIN_NOTIONAL
        entry_filled_at = None
    elif not portfolio.can_apply(computation):
        entry_outcome = BenchmarkEntryOutcome.REJECTED_INSUFFICIENT_CASH
        entry_filled_at = None
    else:
        try:
            portfolio = portfolio.apply(computation)
        except PortfolioInvariantError as exc:
            raise PerformanceInvariantError(
                "benchmark portfolio transition violated an invariant"
            ) from exc

    points: list[EquityPoint] = []
    peak = settings.initial_cash_krw
    mdd = ZERO
    for candle in candles:
        point = calculate_equity_point(
            settings=settings,
            portfolio=portfolio,
            candle=candle,
            slippage_bps=slippage_bps,
            previous_peak_equity_krw=peak,
            previous_mdd=mdd,
        )
        points.append(point)
        peak = point.peak_equity_krw
        mdd = point.mdd

    final = points[-1]
    invested = entry_outcome is BenchmarkEntryOutcome.FILLED
    return BuyAndHoldBenchmark(
        policy_version=BUY_AND_HOLD_POLICY_VERSION,
        sizing_policy="FIXED_QUOTE_NOTIONAL",
        entry_outcome=entry_outcome,
        entry_filled_at=entry_filled_at,
        entry_fill_price_krw=entry_price,
        quantity=portfolio.strategy_owned_quantity,
        actual_fee_krw=portfolio.cumulative_fee_krw,
        ending_gross_equity_krw=final.gross_equity_krw,
        ending_liquidation_equity_krw=final.liquidation_equity_krw,
        gross_total_return=_total_return(
            final.gross_equity_krw,
            settings.initial_cash_krw,
        ),
        total_return=_total_return(
            final.liquidation_equity_krw,
            settings.initial_cash_krw,
        ),
        mdd=final.mdd,
        unrealized_pnl_krw=(
            _subtract(final.liquidation_equity_krw, settings.initial_cash_krw)
            if invested
            else ZERO
        ),
        exposure=ONE if invested else ZERO,
        equity_curve=tuple(points),
    )


def _validate_fill(fill: _FillLike) -> None:
    if not isinstance(fill.action, DecisionAction):
        raise TypeError("fill action must be DecisionAction")
    for field in (
        "quantity",
        "gross_amount_krw",
        "fee_amount_krw",
        "cash_delta_krw",
    ):
        value = getattr(fill, field)
        if not isinstance(value, Decimal) or not value.is_finite():
            raise TypeError(f"fill {field} must be finite Decimal")
    if fill.quantity <= ZERO or fill.gross_amount_krw <= ZERO:
        raise PerformanceInvariantError("fill quantity and gross must be positive")
    if fill.fee_amount_krw < ZERO:
        raise PerformanceInvariantError("fill fee must be non-negative")


def _add(*values: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        return sum(values, ZERO)


def _subtract(minuend: Decimal, *subtrahends: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        result = minuend
        for value in subtrahends:
            result -= value
        return result


def _total_return(final_equity: Decimal, initial_cash: Decimal) -> Decimal:
    return _subtract(_ratio(final_equity, initial_cash), ONE)


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal:
    if denominator <= ZERO:
        raise ValueError("ratio denominator must be positive")
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        return numerator / denominator


def _average(values: tuple[Decimal, ...]) -> Decimal | None:
    if not values:
        return None
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        return sum(values, ZERO) / Decimal(len(values))

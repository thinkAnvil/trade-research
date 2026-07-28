"""Pure Decimal formulas fixed by paper-trading-accounting-v1."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from enum import Enum

from .contract import PaperTradingSettings


ZERO = Decimal("0")


class OrderOutcome(str, Enum):
    FILLED = "FILLED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    REJECTED_MIN_NOTIONAL = "REJECTED_MIN_NOTIONAL"


class PositionOutcome(str, Enum):
    FLAT = "FLAT"
    OPEN = "OPEN"
    DUST = "DUST"


@dataclass(frozen=True, slots=True)
class OrderComputation:
    outcome: OrderOutcome
    position: PositionOutcome
    requested_notional_krw: Decimal
    requested_volume: Decimal
    requested_gross_amount_krw: Decimal
    executed_volume: Decimal
    gross_amount_krw: Decimal
    fee_rate: Decimal
    fee_amount_krw: Decimal
    cash_delta_krw: Decimal
    asset_delta: Decimal
    strategy_remaining_volume: Decimal


@dataclass(frozen=True, slots=True)
class Valuation:
    gross_equity_krw: Decimal
    liquidation_gross_amount_krw: Decimal
    liquidation_fee_krw: Decimal
    liquidation_equity_krw: Decimal


@dataclass(frozen=True, slots=True)
class RiskPoint:
    peak_equity_krw: Decimal
    drawdown: Decimal
    mdd: Decimal


def calculate_buy(settings: PaperTradingSettings, fill_price_krw: Decimal) -> OrderComputation:
    _require_settings(settings)
    _require_positive(fill_price_krw, "fillPriceKrw")
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        quote_per_quantum = fill_price_krw * settings.volume_quantum
        quantum_count = (settings.buy_order_notional_krw / quote_per_quantum).to_integral_value(
            rounding=ROUND_DOWN
        )
        requested_volume = quantum_count * settings.volume_quantum
        if requested_volume == 0:
            raise ValueError("buyOrderNotionalKrw produces zero volume")
        requested_gross = fill_price_krw * requested_volume
        if settings.buy_order_notional_krw < settings.min_order_notional_krw:
            return OrderComputation(
                OrderOutcome.REJECTED_MIN_NOTIONAL,
                PositionOutcome.FLAT,
                settings.buy_order_notional_krw,
                requested_volume,
                requested_gross,
                ZERO,
                ZERO,
                settings.bid_fee_rate,
                ZERO,
                ZERO,
                ZERO,
                ZERO,
            )
        fee = requested_gross * settings.bid_fee_rate
        return OrderComputation(
            OrderOutcome.FILLED,
            PositionOutcome.OPEN,
            settings.buy_order_notional_krw,
            requested_volume,
            requested_gross,
            requested_volume,
            requested_gross,
            settings.bid_fee_rate,
            fee,
            -(requested_gross + fee),
            requested_volume,
            requested_volume,
        )


def calculate_sell(
    settings: PaperTradingSettings,
    strategy_owned_remaining_volume: Decimal,
    fill_price_krw: Decimal,
    executed_volume: Decimal,
) -> OrderComputation:
    _require_settings(settings)
    _require_positive(strategy_owned_remaining_volume, "strategyOwnedRemainingVolume")
    _require_positive(fill_price_krw, "fillPriceKrw")
    _require_non_negative(executed_volume, "executedVolume")
    _require_quantum_aligned(
        strategy_owned_remaining_volume, settings.volume_quantum, "strategyOwnedRemainingVolume"
    )
    _require_quantum_aligned(executed_volume, settings.volume_quantum, "executedVolume")

    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        requested_gross = fill_price_krw * strategy_owned_remaining_volume
        if requested_gross < settings.min_order_notional_krw:
            return OrderComputation(
                OrderOutcome.REJECTED_MIN_NOTIONAL,
                PositionOutcome.DUST,
                ZERO,
                strategy_owned_remaining_volume,
                requested_gross,
                ZERO,
                ZERO,
                settings.ask_fee_rate,
                ZERO,
                ZERO,
                ZERO,
                strategy_owned_remaining_volume,
            )
        if executed_volume == 0:
            raise ValueError("executedVolume must be positive for an accepted sell")
        if executed_volume > strategy_owned_remaining_volume:
            raise ValueError("executedVolume must not exceed strategyOwnedRemainingVolume")

        gross = fill_price_krw * executed_volume
        fee = gross * settings.ask_fee_rate
        remaining = strategy_owned_remaining_volume - executed_volume
        outcome = OrderOutcome.FILLED if remaining == 0 else OrderOutcome.PARTIALLY_FILLED
        position = _position_after_sell(
            remaining, fill_price_krw, settings.min_order_notional_krw
        )
        return OrderComputation(
            outcome,
            position,
            ZERO,
            strategy_owned_remaining_volume,
            requested_gross,
            executed_volume,
            gross,
            settings.ask_fee_rate,
            fee,
            gross - fee,
            -executed_volume,
            remaining,
        )


def calculate_valuation(
    settings: PaperTradingSettings,
    cash_balance_krw: Decimal,
    asset_volume: Decimal,
    gross_mark_price_krw: Decimal,
    estimated_sell_fill_price_krw: Decimal,
) -> Valuation:
    _require_settings(settings)
    _require_non_negative(cash_balance_krw, "cashBalanceKrw")
    _require_non_negative(asset_volume, "assetVolume")
    _require_positive(gross_mark_price_krw, "grossMarkPriceKrw")
    _require_positive(estimated_sell_fill_price_krw, "estimatedSellFillPriceKrw")
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        gross_equity = cash_balance_krw + asset_volume * gross_mark_price_krw
        liquidation_gross = asset_volume * estimated_sell_fill_price_krw
        liquidation_fee = liquidation_gross * settings.ask_fee_rate
        return Valuation(
            gross_equity,
            liquidation_gross,
            liquidation_fee,
            cash_balance_krw + liquidation_gross - liquidation_fee,
        )


def calculate_risk_point(
    previous_peak_equity_krw: Decimal,
    previous_mdd: Decimal,
    liquidation_equity_krw: Decimal,
) -> RiskPoint:
    _require_positive(previous_peak_equity_krw, "previousPeakEquityKrw")
    _require_non_negative(liquidation_equity_krw, "liquidationEquityKrw")
    _require_decimal(previous_mdd, "previousMdd")
    if previous_mdd < -1 or previous_mdd > 0:
        raise ValueError("previousMdd must be in [-1, 0]")
    with localcontext() as context:
        context.prec = 38
        context.rounding = ROUND_HALF_EVEN
        peak = max(previous_peak_equity_krw, liquidation_equity_krw)
        drawdown = liquidation_equity_krw / peak - 1
        return RiskPoint(peak, drawdown, min(previous_mdd, drawdown))


def _position_after_sell(
    remaining: Decimal, fill_price: Decimal, min_order_notional: Decimal
) -> PositionOutcome:
    if remaining == 0:
        return PositionOutcome.FLAT
    return (
        PositionOutcome.DUST
        if remaining * fill_price < min_order_notional
        else PositionOutcome.OPEN
    )


def _require_settings(settings: object) -> None:
    if not isinstance(settings, PaperTradingSettings):
        raise ValueError("settings is required")


def _require_decimal(value: object, field: str) -> Decimal:
    if value is None:
        raise ValueError(f"{field} is required")
    if not isinstance(value, Decimal):
        raise TypeError(f"{field} must be Decimal")
    if not value.is_finite():
        raise ValueError(f"{field} must be finite")
    return value


def _require_positive(value: object, field: str) -> None:
    if _require_decimal(value, field) <= 0:
        raise ValueError(f"{field} must be positive")


def _require_non_negative(value: object, field: str) -> None:
    if _require_decimal(value, field) < 0:
        raise ValueError(f"{field} must be non-negative")


def _require_quantum_aligned(value: Decimal, quantum: Decimal, field: str) -> None:
    if value % quantum != 0:
        raise ValueError(f"{field} must be aligned to volumeQuantum")

"""Versioned, Decimal-only accounting contract for backtest and forward Paper Trading."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum


class FeeRateSource(str, Enum):
    EXPLICIT_CONFIG = "EXPLICIT_CONFIG"
    UPBIT_ORDER_CHANCE_SNAPSHOT = "UPBIT_ORDER_CHANCE_SNAPSHOT"
    FIXTURE_TEST_RATE = "FIXTURE_TEST_RATE"


class HistoricalFillPolicy(str, Enum):
    NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1 = (
        "NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1"
    )


class ForwardFillPolicy(str, Enum):
    SIGNAL_RECEIVED_TICKER_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1 = (
        "SIGNAL_RECEIVED_TICKER_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1"
    )


class HistoricalGrossMarkPolicy(str, Enum):
    COMPLETED_CANDLE_CLOSE_V1 = "COMPLETED_CANDLE_CLOSE_V1"


class ForwardGrossMarkPolicy(str, Enum):
    LATEST_PUBLIC_TICKER_V1 = "LATEST_PUBLIC_TICKER_V1"


class LiquidationMarkPolicy(str, Enum):
    ESTIMATED_SELL_FILL_NET_ASK_FEE_V1 = "ESTIMATED_SELL_FILL_NET_ASK_FEE_V1"


class MddEquityBasis(str, Enum):
    LIQUIDATION_EQUITY_V1 = "LIQUIDATION_EQUITY_V1"


class UnclosedPositionPolicy(str, Enum):
    MARK_TO_MARKET_NO_FORCED_CLOSE_V1 = "MARK_TO_MARKET_NO_FORCED_CLOSE_V1"


class RoundingPolicy(str, Enum):
    VOLUME_DOWN_MONEY_EXACT_V1 = "VOLUME_DOWN_MONEY_EXACT_V1"


@dataclass(frozen=True, slots=True)
class PaperTradingPolicies:
    historical_fill: HistoricalFillPolicy
    forward_fill: ForwardFillPolicy
    historical_gross_mark: HistoricalGrossMarkPolicy
    forward_gross_mark: ForwardGrossMarkPolicy
    liquidation_mark: LiquidationMarkPolicy
    mdd_equity_basis: MddEquityBasis
    unclosed_position: UnclosedPositionPolicy
    rounding_policy: RoundingPolicy


@dataclass(frozen=True, slots=True)
class PaperTradingSettings:
    """Fee rates are decimal multipliers: Decimal('0.0005') means 0.05%."""

    initial_cash_krw: Decimal
    buy_order_notional_krw: Decimal
    bid_fee_rate: Decimal
    ask_fee_rate: Decimal
    fee_rate_source: FeeRateSource
    min_order_notional_krw: Decimal
    volume_quantum: Decimal

    def __post_init__(self) -> None:
        _require_positive(self.initial_cash_krw, "initialCashKrw")
        _require_positive(self.buy_order_notional_krw, "buyOrderNotionalKrw")
        _require_rate(self.bid_fee_rate, "bidFeeRate")
        _require_rate(self.ask_fee_rate, "askFeeRate")
        if not isinstance(self.fee_rate_source, FeeRateSource):
            raise ValueError("feeRateSource is required")
        _require_positive(self.min_order_notional_krw, "minOrderNotionalKrw")
        _require_positive(self.volume_quantum, "volumeQuantum")


def _require_decimal(value: object, field: str) -> Decimal:
    if value is None:
        raise ValueError(f"{field} is required")
    if not isinstance(value, Decimal):
        raise TypeError(f"{field} must be Decimal")
    if not value.is_finite():
        raise ValueError(f"{field} must be finite")
    return value


def _require_positive(value: object, field: str) -> None:
    parsed = _require_decimal(value, field)
    if parsed <= 0:
        raise ValueError(f"{field} must be positive")


def _require_rate(value: object, field: str) -> None:
    parsed = _require_decimal(value, field)
    if parsed < 0 or parsed >= 1:
        raise ValueError(f"{field} must be in [0, 1)")

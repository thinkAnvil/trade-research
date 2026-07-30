"""Immutable Decimal portfolio transitions for historical plugin backtests."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN, localcontext

from strategy_api.v1 import ExecutionPosition
from trade_research.paper_trading import (
    OrderComputation,
    OrderOutcome,
    PaperTradingSettings,
)


ZERO = Decimal("0")


class PortfolioInvariantError(ValueError):
    """Raised before an invalid accounting transition can mutate the ledger."""


@dataclass(frozen=True, slots=True)
class PortfolioState:
    cash_balance_krw: Decimal
    asset_quantity: Decimal
    strategy_owned_quantity: Decimal
    cumulative_fee_krw: Decimal
    fill_count: int

    def __post_init__(self) -> None:
        for field in (
            "cash_balance_krw",
            "asset_quantity",
            "strategy_owned_quantity",
            "cumulative_fee_krw",
        ):
            value = getattr(self, field)
            if not isinstance(value, Decimal):
                raise TypeError(f"{field} must be Decimal")
            if not value.is_finite():
                raise PortfolioInvariantError(f"{field} must be finite")
            if value < ZERO:
                raise PortfolioInvariantError(f"{field} must be non-negative")
        if type(self.fill_count) is not int or self.fill_count < 0:
            raise PortfolioInvariantError("fill_count must be a non-negative integer")
        if self.asset_quantity != self.strategy_owned_quantity:
            raise PortfolioInvariantError(
                "historical single-asset portfolio quantity must be strategy-owned"
            )

    @classmethod
    def initial(cls, settings: PaperTradingSettings) -> "PortfolioState":
        if not isinstance(settings, PaperTradingSettings):
            raise TypeError("settings must be PaperTradingSettings")
        return cls(settings.initial_cash_krw, ZERO, ZERO, ZERO, 0)

    @property
    def position(self) -> ExecutionPosition:
        return (
            ExecutionPosition.FLAT
            if self.strategy_owned_quantity == ZERO
            else ExecutionPosition.OPEN
        )

    def can_apply(self, computation: OrderComputation) -> bool:
        if not isinstance(computation, OrderComputation):
            raise TypeError("computation must be OrderComputation")
        with localcontext() as context:
            context.prec = 38
            context.rounding = ROUND_HALF_EVEN
            return self.cash_balance_krw + computation.cash_delta_krw >= ZERO

    def apply(self, computation: OrderComputation) -> "PortfolioState":
        if not isinstance(computation, OrderComputation):
            raise TypeError("computation must be OrderComputation")
        if computation.outcome is OrderOutcome.REJECTED_MIN_NOTIONAL:
            raise PortfolioInvariantError("rejected computation must not be applied")

        with localcontext() as context:
            context.prec = 38
            context.rounding = ROUND_HALF_EVEN
            cash = self.cash_balance_krw + computation.cash_delta_krw
            asset = self.asset_quantity + computation.asset_delta
            strategy_owned = self.strategy_owned_quantity + computation.asset_delta
            cumulative_fee = self.cumulative_fee_krw + computation.fee_amount_krw
        if cash < ZERO:
            raise PortfolioInvariantError("portfolio cash must not become negative")
        if asset < ZERO or strategy_owned < ZERO:
            raise PortfolioInvariantError("portfolio quantity must not become negative")
        if strategy_owned != computation.strategy_remaining_volume:
            raise PortfolioInvariantError(
                "calculation remaining quantity does not match portfolio transition"
            )

        return PortfolioState(
            cash_balance_krw=cash,
            asset_quantity=asset,
            strategy_owned_quantity=strategy_owned,
            cumulative_fee_krw=cumulative_fee,
            fill_count=self.fill_count + 1,
        )

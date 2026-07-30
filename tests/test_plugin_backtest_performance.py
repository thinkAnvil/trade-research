from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from backtest.metrics import (
    BUY_AND_HOLD_POLICY_VERSION,
    METRIC_FORMULA_VERSION,
    BenchmarkEntryOutcome,
)
from backtest.plugin_runner import PluginBacktestRunner, SimulationAssumptions
from strategy_api.v1 import ClosedCandle, DecisionAction, ExecutionPosition
from tests.test_plugin_backtest_runner import _registered
from trade_research.paper_trading import (
    HistoricalGrossMarkPolicy,
    LiquidationMarkPolicy,
    MddEquityBasis,
    UnclosedPositionPolicy,
)


EXPECTED_MDD = Decimal("-0.15654798984139153768747903589055536921")


class PluginBacktestPerformanceTest(unittest.TestCase):

    def test_hand_calculable_path_has_exact_return_mdd_fee_and_trade_stats(self):
        candles = _price_path()
        actions = {
            candles[0].closed_at: DecisionAction.BUY,
            candles[2].closed_at: DecisionAction.SELL,
        }

        result = _runner(actions).run(candles)
        repeated = _runner(actions).run(candles)

        self.assertEqual(len(result.equity_curve), 4)
        self.assertEqual(
            tuple(point.liquidation_equity_krw for point in result.equity_curve),
            (
                Decimal("10000"),
                Decimal("10434.5"),
                Decimal("8801"),
                Decimal("10979"),
            ),
        )
        self.assertEqual(
            tuple(point.position for point in result.equity_curve),
            (
                ExecutionPosition.FLAT,
                ExecutionPosition.OPEN,
                ExecutionPosition.OPEN,
                ExecutionPosition.FLAT,
            ),
        )
        holding_drawdown = result.equity_curve[2]
        self.assertEqual(holding_drawdown.peak_equity_krw, Decimal("10434.5"))
        self.assertEqual(holding_drawdown.drawdown, EXPECTED_MDD)
        self.assertEqual(holding_drawdown.mdd, EXPECTED_MDD)

        metrics = result.metrics
        self.assertEqual(metrics.metric_formula_version, METRIC_FORMULA_VERSION)
        self.assertEqual(metrics.ending_gross_equity_krw, Decimal("10979"))
        self.assertEqual(metrics.ending_liquidation_equity_krw, Decimal("10979"))
        self.assertEqual(metrics.gross_total_return, Decimal("0.0979"))
        self.assertEqual(metrics.total_return, Decimal("0.0979"))
        self.assertEqual(metrics.mdd, EXPECTED_MDD)
        self.assertEqual(metrics.total_pnl_krw, Decimal("979"))
        self.assertEqual(metrics.realized_pnl_krw, Decimal("979"))
        self.assertEqual(metrics.unrealized_pnl_krw, Decimal("0"))
        self.assertEqual(metrics.cumulative_fee_krw, Decimal("121"))
        self.assertEqual(metrics.fill_count, 2)
        self.assertEqual(metrics.round_trip_count, 1)
        self.assertEqual(metrics.winning_round_trip_count, 1)
        self.assertEqual(metrics.losing_round_trip_count, 0)
        self.assertEqual(metrics.break_even_round_trip_count, 0)
        self.assertEqual(metrics.win_rate, Decimal("1"))
        self.assertEqual(metrics.average_win_pnl_krw, Decimal("979"))
        self.assertIsNone(metrics.average_loss_pnl_krw)
        self.assertIsNone(metrics.payoff_ratio)
        self.assertEqual(metrics.exposure, Decimal("0.5"))
        self.assertEqual(metrics.exposure_candle_count, 2)
        self.assertFalse(metrics.unclosed_position)

        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.acquired_quantity, Decimal("55"))
        self.assertEqual(trade.sold_quantity, Decimal("55"))
        self.assertEqual(trade.acquisition_cost_krw, Decimal("5555"))
        self.assertEqual(trade.net_sale_proceeds_krw, Decimal("6534"))
        self.assertEqual(trade.net_pnl_krw, Decimal("979"))

        benchmark = result.benchmark
        self.assertEqual(benchmark.policy_version, BUY_AND_HOLD_POLICY_VERSION)
        self.assertIs(benchmark.entry_outcome, BenchmarkEntryOutcome.FILLED)
        self.assertEqual(benchmark.quantity, Decimal("55"))
        self.assertEqual(benchmark.actual_fee_krw, Decimal("55"))
        self.assertEqual(benchmark.total_return, Decimal("0.0979"))
        self.assertEqual(benchmark.mdd, EXPECTED_MDD)
        self.assertEqual(
            benchmark.equity_curve[2].liquidation_equity_krw,
            Decimal("8801"),
        )

        self.assertEqual(result, repeated)
        self.assertEqual(
            result.canonical_json_bytes(),
            repeated.canonical_json_bytes(),
        )
        self.assertEqual(result.result_digest, repeated.result_digest)

    def test_two_round_trips_report_win_and_loss_averages(self):
        candles = (
            _candle(0, Decimal("100"), Decimal("100")),
            _candle(1, Decimal("100"), Decimal("100")),
            _candle(2, Decimal("110"), Decimal("110")),
            _candle(3, Decimal("100"), Decimal("100")),
            _candle(4, Decimal("91"), Decimal("91")),
        )
        actions = {
            candles[0].closed_at: DecisionAction.BUY,
            candles[1].closed_at: DecisionAction.SELL,
            candles[2].closed_at: DecisionAction.BUY,
            candles[3].closed_at: DecisionAction.SELL,
        }
        result = PluginBacktestRunner(
            registered=_registered(actions),
            market="KRW-BTC",
            timeframe="days",
            candle_window=1,
            assumptions=SimulationAssumptions(
                initial_cash_krw=Decimal("20000"),
                buy_order_notional_krw=Decimal("5500"),
                bid_fee_rate=Decimal("0"),
                ask_fee_rate=Decimal("0"),
                min_order_notional_krw=Decimal("5000"),
                volume_quantum=Decimal("1"),
                slippage_bps=0.0,
            ),
        ).run(candles)

        self.assertEqual(result.metrics.total_pnl_krw, Decimal("55"))
        self.assertEqual(result.metrics.realized_pnl_krw, Decimal("55"))
        self.assertEqual(result.metrics.unrealized_pnl_krw, Decimal("0"))
        self.assertEqual(result.metrics.round_trip_count, 2)
        self.assertEqual(result.metrics.winning_round_trip_count, 1)
        self.assertEqual(result.metrics.losing_round_trip_count, 1)
        self.assertEqual(result.metrics.win_rate, Decimal("0.5"))
        self.assertEqual(result.metrics.average_win_pnl_krw, Decimal("550"))
        self.assertEqual(result.metrics.average_loss_pnl_krw, Decimal("-495"))
        self.assertEqual(
            result.metrics.payoff_ratio,
            Decimal("1.1111111111111111111111111111111111111"),
        )
        self.assertEqual(result.metrics.exposure, Decimal("0.4"))
        self.assertEqual(
            tuple(trade.net_pnl_krw for trade in result.trades),
            (Decimal("550"), Decimal("-495")),
        )


    def test_final_open_position_is_marked_without_forced_close(self):
        candles = _price_path()[:3]
        result = _runner(
            {candles[0].closed_at: DecisionAction.BUY}
        ).run(candles)

        self.assertIs(result.final_position, ExecutionPosition.OPEN)
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(len(result.equity_curve), 3)
        self.assertEqual(
            result.equity_curve[-1].gross_mark_price_krw,
            Decimal("80"),
        )
        self.assertEqual(
            result.equity_curve[-1].estimated_sell_fill_price_krw,
            Decimal("80"),
        )
        self.assertEqual(
            result.equity_curve[-1].gross_equity_krw,
            Decimal("8845"),
        )
        self.assertEqual(
            result.equity_curve[-1].liquidation_equity_krw,
            Decimal("8801"),
        )
        self.assertEqual(result.metrics.total_return, Decimal("-0.1199"))
        self.assertEqual(result.metrics.mdd, EXPECTED_MDD)
        self.assertEqual(result.metrics.total_pnl_krw, Decimal("-1199"))
        self.assertEqual(result.metrics.realized_pnl_krw, Decimal("0"))
        self.assertEqual(result.metrics.unrealized_pnl_krw, Decimal("-1199"))
        self.assertEqual(result.metrics.cumulative_fee_krw, Decimal("55"))
        self.assertEqual(result.metrics.round_trip_count, 0)
        self.assertIsNone(result.metrics.win_rate)
        self.assertIsNone(result.metrics.average_win_pnl_krw)
        self.assertIsNone(result.metrics.average_loss_pnl_krw)
        self.assertTrue(result.metrics.unclosed_position)
        self.assertEqual(
            result.metrics.open_position_cost_basis_krw,
            Decimal("5555"),
        )
        self.assertIs(
            _runner({}).assumptions.gross_mark_policy,
            HistoricalGrossMarkPolicy.COMPLETED_CANDLE_CLOSE_V1,
        )
        self.assertIs(
            _runner({}).assumptions.unclosed_position_policy,
            UnclosedPositionPolicy.MARK_TO_MARKET_NO_FORCED_CLOSE_V1,
        )
        performance_model = result.run_manifest["performance_model"]
        self.assertEqual(
            performance_model["liquidation_mark_policy"],
            LiquidationMarkPolicy.ESTIMATED_SELL_FILL_NET_ASK_FEE_V1.value,
        )
        self.assertEqual(
            performance_model["mdd_equity_basis"],
            MddEquityBasis.LIQUIDATION_EQUITY_V1.value,
        )

    def test_rejects_slippage_that_cannot_produce_a_positive_sell_mark(self):
        with self.assertRaisesRegex(
            ValueError,
            "slippage_bps must be less than 10000",
        ):
            SimulationAssumptions(
                initial_cash_krw=Decimal("10000"),
                buy_order_notional_krw=Decimal("5500"),
                bid_fee_rate=Decimal("0.01"),
                ask_fee_rate=Decimal("0.01"),
                min_order_notional_krw=Decimal("5000"),
                volume_quantum=Decimal("1"),
                slippage_bps=10_000.0,
            )


def _runner(
    actions: dict[datetime, DecisionAction],
) -> PluginBacktestRunner:
    return PluginBacktestRunner(
        registered=_registered(actions),
        market="KRW-BTC",
        timeframe="days",
        candle_window=1,
        assumptions=SimulationAssumptions(
            initial_cash_krw=Decimal("10000"),
            buy_order_notional_krw=Decimal("5500"),
            bid_fee_rate=Decimal("0.01"),
            ask_fee_rate=Decimal("0.01"),
            min_order_notional_krw=Decimal("5000"),
            volume_quantum=Decimal("1"),
            slippage_bps=0.0,
        ),
    )


def _price_path() -> tuple[ClosedCandle, ...]:
    return (
        _candle(0, Decimal("100"), Decimal("100")),
        _candle(1, Decimal("100"), Decimal("110")),
        _candle(2, Decimal("110"), Decimal("80")),
        _candle(3, Decimal("120"), Decimal("120")),
    )


def _candle(
    index: int,
    open_price: Decimal,
    close_price: Decimal,
) -> ClosedCandle:
    opened_at = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=index)
    high = max(open_price, close_price) + Decimal("1")
    low = min(open_price, close_price) - Decimal("1")
    return ClosedCandle(
        opened_at=opened_at,
        closed_at=opened_at + timedelta(days=1),
        open=float(open_price),
        high=float(high),
        low=float(low),
        close=float(close_price),
        volume=1000.0,
    )


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import unittest
from datetime import timedelta
from pathlib import Path

from backtest.plugin_runner import (
    PluginBacktestRunner,
    SimulationAssumptions,
    SimulationFillPolicy,
    UnclosedPositionPolicy,
)
from strategy_api.v1 import (
    DecisionAction,
    EvaluationRequest,
    ExecutionPosition,
    ExecutionSnapshot,
    MarketContext,
    StrategyConfig,
    StrategyState,
)
from strategy_catalog import LaunchIntent, StrategyRegistry
from tests.test_avg_rsi_plugin_golden import _candles


ROOT = Path(__file__).resolve().parents[1]


class PluginBacktestRunnerTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.registered = StrategyRegistry.from_trusted_root(
            ROOT / "strategy_plugins",
            active_strategy_id="avg_rsi",
            intent=LaunchIntent.EVALUATE_ONLY,
        ).get("avg_rsi")
        cls.fixture = __import__("json").loads(
            (
                ROOT
                / "tests"
                / "fixtures"
                / "decisions"
                / "avg_rsi_golden.json"
            ).read_text(encoding="utf-8")
        )

    def test_avg_rsi_backtest_calls_the_same_registered_evaluate_result(self):
        candles = _candles(self.fixture["generator"])
        direct_request = EvaluationRequest(
            market=MarketContext(
                market="KRW-BTC",
                timeframe="days",
                candles=candles,
                source="direct-parity",
                fetched_at=candles[-1].closed_at,
                evaluated_at=candles[-1].closed_at,
            ),
            execution=ExecutionSnapshot(
                position=ExecutionPosition.FLAT,
                as_of=candles[-1].closed_at,
            ),
            strategy_state=StrategyState(1, {}),
            config=StrategyConfig(self.registered.config.values),
        )
        expected = self.registered.evaluate(direct_request)

        result = self._runner().run(candles)

        self.assertEqual(result.evaluations, (expected,))
        self.assertEqual(result.fills, ())
        self.assertIs(result.final_position, ExecutionPosition.FLAT)
        self.assertTrue(
            result.run_manifest["execution_assumptions"]["pending_decision_at_end"]
        )
        self.assertEqual(
            result.run_manifest["data"]["revision"],
            "sha256:" + result.run_manifest["data"]["sha256"],
        )

    def test_next_candle_open_fill_commits_strategy_state_before_next_evaluation(self):
        candles = _candles(self.fixture["generator"])
        final = candles[-1]
        continuation = type(final)(
            opened_at=final.closed_at,
            closed_at=final.closed_at + timedelta(days=1),
            open=final.close,
            high=final.close + 1,
            low=final.close - 1,
            close=final.close,
            volume=final.volume,
        )

        result = self._runner().run(candles + (continuation,))

        self.assertEqual(len(result.fills), 1)
        self.assertIs(result.fills[0].action, DecisionAction.BUY)
        self.assertEqual(result.fills[0].filled_at, continuation.opened_at)
        self.assertIs(result.final_position, ExecutionPosition.OPEN)
        self.assertIn("open_trade_plan", result.final_strategy_state.values)
        self.assertEqual(
            result.run_manifest["execution_assumptions"]["fill_policy"],
            SimulationFillPolicy.NEXT_CANDLE_OPEN_FULL.value,
        )
        self.assertEqual(
            result.run_manifest["execution_assumptions"]["unclosed_position_policy"],
            UnclosedPositionPolicy.MARK_TO_MARKET_NO_FORCED_CLOSE.value,
        )

    def test_assumptions_are_explicit_and_reject_invalid_numeric_values(self):
        for kwargs in (
            {"fee_pct_per_side": -0.1, "slippage_bps": 0.0},
            {"fee_pct_per_side": 0.05, "slippage_bps": float("nan")},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    SimulationAssumptions(**kwargs)

    def _runner(self) -> PluginBacktestRunner:
        return PluginBacktestRunner(
            registered=self.registered,
            market="KRW-BTC",
            timeframe="days",
            candle_window=62,
            assumptions=SimulationAssumptions(
                fee_pct_per_side=0.05,
                slippage_bps=0.0,
            ),
        )


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import math
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from backtest.plugin_runner import PluginBacktestRunner, SimulationAssumptions
from strategy_api.v1 import (
    ClosedCandle,
    ContractViolationCode,
    EvaluationRequest,
    ExecutionPosition,
    ExecutionSnapshot,
    MarketContext,
    StrategyConfig,
    StrategyContractError,
    StrategyState,
    assert_deterministic,
)
from strategy_catalog import LaunchIntent, StrategyRegistry
from tests.strategy_contract_testkit import deny_external_effects


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "decisions" / "scalping_golden.json"


class ScalpingPluginGoldenTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.registered = StrategyRegistry.from_trusted_root(
            ROOT / "strategy_plugins",
            active_strategy_id="scalping",
            intent=LaunchIntent.CORE_DRYRUN,
        ).get("scalping")

    def test_static_legacy_characterization_fixture(self):
        for case in self.fixture["cases"]:
            with self.subTest(case=case["name"]):
                request = _request(
                    self.fixture,
                    case,
                    self.registered.config.values,
                )
                with deny_external_effects():
                    result = assert_deterministic(
                        self.registered.plugin,
                        request,
                    )

                decision = result.decision
                self.assertEqual(decision.action.value, case["expected_action"])
                self.assertEqual(decision.reason_code, case["expected_reason_code"])
                self.assertEqual(decision.reason, case["expected_reason"])
                expected = self.fixture["expected_observations"][case["generator"]]
                for field, value in expected.items():
                    actual = decision.observations[field]
                    if isinstance(value, str):
                        self.assertEqual(actual, value)
                    else:
                        self.assertAlmostEqual(
                            float(actual),
                            float(value),
                            places=12,
                        )
                self.assertEqual(
                    "open_trade_plan" in result.next_strategy_state.values,
                    case["expect_trade_plan"],
                )

    def test_open_execution_without_committed_exit_plan_fails_closed(self):
        case = dict(self.fixture["cases"][1])
        case["trade_plan"] = None
        request = _request(self.fixture, case, self.registered.config.values)

        with self.assertRaises(StrategyContractError) as raised:
            self.registered.evaluate(request)
        self.assertEqual(raised.exception.code, ContractViolationCode.PLUGIN_EXCEPTION)

    def test_news_files_and_randomness_cannot_change_scalping_decision(self):
        case = self.fixture["cases"][0]
        request = _request(self.fixture, case, self.registered.config.values)

        before = self.registered.evaluate(request)
        with deny_external_effects():
            after = self.registered.evaluate(request)

        self.assertEqual(before, after)

    def test_backtest_uses_the_same_registered_scalping_evaluate_result(self):
        case = self.fixture["cases"][0]
        request = _request(self.fixture, case, self.registered.config.values)
        expected = self.registered.evaluate(request)

        result = PluginBacktestRunner(
            registered=self.registered,
            market="KRW-BTC",
            timeframe="minutes/1",
            candle_window=500,
            assumptions=_assumptions(),
        ).run(request.market.candles)

        self.assertEqual(result.evaluations, (expected,))
        self.assertEqual(
            result.run_manifest["execution_assumptions"]["sizing_policy"],
            "FIXED_QUOTE_NOTIONAL",
        )

    def test_backtest_commits_scalping_plan_after_next_open_fill(self):
        case = self.fixture["cases"][0]
        candles = _candles(self.fixture["generators"][case["generator"]])
        final = candles[-1]
        continuation = ClosedCandle(
            opened_at=final.closed_at,
            closed_at=final.closed_at + timedelta(minutes=1),
            open=final.close,
            high=final.close + 1,
            low=final.close - 1,
            close=final.close,
            volume=final.volume,
        )

        result = PluginBacktestRunner(
            registered=self.registered,
            market="KRW-BTC",
            timeframe="minutes/1",
            candle_window=500,
            assumptions=_assumptions(),
        ).run(candles + (continuation,))

        self.assertEqual(len(result.fills), 1)
        self.assertEqual(result.fills[0].action.value, "BUY")
        self.assertEqual(result.fills[0].filled_at, continuation.opened_at)
        self.assertIs(result.final_position, ExecutionPosition.OPEN)
        self.assertIn("open_trade_plan", result.final_strategy_state.values)


def _assumptions() -> SimulationAssumptions:
    return SimulationAssumptions(
        initial_cash_krw=Decimal("100000"),
        buy_order_notional_krw=Decimal("5500"),
        bid_fee_rate=Decimal("0.0005"),
        ask_fee_rate=Decimal("0.0005"),
        min_order_notional_krw=Decimal("5500"),
        volume_quantum=Decimal("0.00000001"),
        slippage_bps=0.0,
    )


def _request(fixture: dict, case: dict, config_values) -> EvaluationRequest:
    candles = _candles(fixture["generators"][case["generator"]])
    evaluated_at = candles[-1].closed_at
    state_values = {}
    plan = case["trade_plan"]
    if plan is not None:
        state_values["open_trade_plan"] = {
            "reference_close": plan["reference_close"],
            "atr_at_signal": plan["atr_at_signal"],
            "started_at": (
                evaluated_at - timedelta(minutes=plan["age_minutes"])
            ).isoformat(),
            "max_hold_minutes": plan["max_hold_minutes"],
            "regime": plan["regime"],
        }
    return EvaluationRequest(
        market=MarketContext(
            market="KRW-BTC",
            timeframe="minutes/1",
            candles=candles,
            source="scalping-golden-v1",
            fetched_at=candles[-1].closed_at,
            evaluated_at=evaluated_at,
        ),
        execution=ExecutionSnapshot(
            position=ExecutionPosition(case["execution_position"]),
            as_of=candles[-1].closed_at,
        ),
        strategy_state=StrategyState(1, state_values),
        config=StrategyConfig(config_values),
    )


def _candles(spec: dict) -> tuple[ClosedCandle, ...]:
    start = datetime.fromisoformat(spec["start_opened_at"]).astimezone(timezone.utc)
    duration = timedelta(minutes=1)
    candles = []
    for index in range(spec["count"]):
        close = (
            spec["base"]
            + spec["drift"] * index
            + spec["amplitude"]
            * math.sin(spec["frequency"] * index + spec["phase"])
        )
        volume = spec["volume"]
        if spec["volume_mode"] == "last_low" and index >= spec["count"] - 3:
            volume = 20.0
        if spec["volume_mode"] == "last_high" and index >= spec["count"] - 3:
            volume = 300.0
        opened_at = start + duration * index
        candles.append(
            ClosedCandle(
                opened_at=opened_at,
                closed_at=opened_at + duration,
                open=close,
                high=close + spec["wick"],
                low=close - spec["wick"],
                close=close,
                volume=volume,
            )
        )
    return tuple(candles)


if __name__ == "__main__":
    unittest.main()

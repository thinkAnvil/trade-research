from __future__ import annotations

import json
import math
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from strategy_api.v1 import (
    ContractViolationCode,
    ClosedCandle,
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
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "decisions" / "avg_rsi_golden.json"
CATALOG_ROOT = ROOT / "strategy_plugins"


class AvgRsiPluginGoldenTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.registered = StrategyRegistry.from_trusted_root(
            CATALOG_ROOT,
            active_strategy_id="avg_rsi",
            intent=LaunchIntent.CORE_DRYRUN,
        ).get("avg_rsi")

    def test_static_legacy_characterization_fixture(self):
        expected = self.fixture["expected_observations"]
        for case in self.fixture["cases"]:
            with self.subTest(case=case["name"]):
                request = _request(self.fixture, case, self.registered.config.values)
                with deny_external_effects():
                    result = assert_deterministic(
                        self.registered.plugin,
                        request,
                    )

                decision = result.decision
                self.assertEqual(decision.action.value, case["expected_action"])
                self.assertEqual(decision.reason_code, case["expected_reason_code"])
                self.assertEqual(decision.reason, case["expected_reason"])
                self.assertEqual(
                    decision.observed_candle_closed_at,
                    request.market.candles[-1].closed_at,
                )
                for field, value in expected.items():
                    self.assertAlmostEqual(
                        float(decision.observations[field]),
                        float(value),
                        places=12,
                    )
                self.assertEqual(
                    "open_trade_plan" in result.next_strategy_state.values,
                    case["expect_trade_plan"],
                )

    def test_open_execution_without_committed_exit_plan_fails_closed(self):
        case = dict(self.fixture["cases"][1])
        case["reference_close"] = None
        request = _request(self.fixture, case, self.registered.config.values)

        with self.assertRaises(StrategyContractError) as raised:
            self.registered.evaluate(request)
        self.assertEqual(raised.exception.code, ContractViolationCode.PLUGIN_EXCEPTION)

    def test_external_news_files_cannot_change_avg_rsi_decision(self):
        case = self.fixture["cases"][0]
        request = _request(self.fixture, case, self.registered.config.values)

        before = self.registered.evaluate(request)
        with deny_external_effects():
            after = self.registered.evaluate(request)

        self.assertEqual(before, after)


def _request(fixture: dict, case: dict, config_values) -> EvaluationRequest:
    candles = _candles(fixture["generator"])
    evaluated_at = candles[-1].closed_at + timedelta(seconds=2)
    state_values = {}
    reference_close = case["reference_close"]
    if reference_close is not None:
        state_values["open_trade_plan"] = {
            "reference_close": reference_close,
            "started_at": (candles[-1].closed_at - timedelta(days=1)).isoformat(),
        }
    return EvaluationRequest(
        market=MarketContext(
            market="KRW-BTC",
            timeframe="days",
            candles=candles,
            source="avg-rsi-golden-v1",
            fetched_at=candles[-1].closed_at + timedelta(seconds=1),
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
    duration = timedelta(days=spec["timeframe_days"])
    candles = []
    for index in range(spec["count"]):
        close = (
            spec["base"]
            + spec["drift"] * index
            + spec["amplitude"]
            * math.sin(spec["frequency"] * index + spec["phase"])
        )
        opened_at = start + duration * index
        candles.append(
            ClosedCandle(
                opened_at=opened_at,
                closed_at=opened_at + duration,
                open=close,
                high=close + spec["wick"],
                low=close - spec["wick"],
                close=close,
                volume=spec["volume"],
            )
        )
    return tuple(candles)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from fixtures.strategy_plugins import (
    AlwaysHoldStrategy,
    ClockReadingStrategy,
    CloseThresholdStrategy,
    EnvironmentReadingStrategy,
    FileReadingStrategy,
    InputMutatingStrategy,
    InvalidActionStrategy,
    NanDecisionStrategy,
    NonDeterministicStrategy,
    PidReadingStrategy,
)
from strategy_api.v1 import (
    ContractViolationCode,
    ClosedCandle,
    DecisionAction,
    EvaluationRequest,
    ExecutionPosition,
    ExecutionSnapshot,
    MarketContext,
    StrategyConfig,
    StrategyContractError,
    StrategyPlugin,
    StrategyState,
    assert_deterministic,
    evaluate_checked,
)
from strategy_contract_testkit import deny_external_effects


class StrategyPluginContractTest(unittest.TestCase):

    def setUp(self) -> None:
        self.request = _request()

    def test_two_strategies_use_the_same_contract_without_common_code_changes(self):
        hold_plugin = AlwaysHoldStrategy()
        threshold_plugin = CloseThresholdStrategy()

        self.assertIsInstance(hold_plugin, StrategyPlugin)
        self.assertIsInstance(threshold_plugin, StrategyPlugin)

        with deny_external_effects():
            hold_result = assert_deterministic(hold_plugin, self.request)
            threshold_result = assert_deterministic(threshold_plugin, self.request)

        self.assertEqual(hold_result.decision.action, DecisionAction.HOLD)
        self.assertEqual(threshold_result.decision.action, DecisionAction.BUY)
        self.assertEqual(threshold_result.next_strategy_state.values["evaluation_count"], 1)
        self.assertNotIn("position", threshold_result.next_strategy_state.values)

    def test_input_is_deeply_read_only_and_mutation_is_rejected(self):
        with self.assertRaises(StrategyContractError) as raised:
            evaluate_checked(InputMutatingStrategy(), self.request)

        self.assertEqual(raised.exception.code, ContractViolationCode.PLUGIN_EXCEPTION)
        self.assertEqual(self.request.config.values["buy_above"], 100.0)
        nested = self.request.config.values["filters"]
        with self.assertRaises(TypeError):
            nested[0]["enabled"] = False  # type: ignore[index]

    def test_invalid_action_and_nan_are_rejected(self):
        for plugin in (InvalidActionStrategy(), NanDecisionStrategy()):
            with self.subTest(plugin=type(plugin).__name__):
                with self.assertRaises(StrategyContractError) as raised:
                    evaluate_checked(plugin, self.request)
                self.assertEqual(raised.exception.code, ContractViolationCode.INVALID_OUTPUT)

    def test_non_deterministic_strategy_is_rejected(self):
        with self.assertRaises(StrategyContractError) as raised:
            assert_deterministic(NonDeterministicStrategy(), self.request)

        self.assertEqual(raised.exception.code, ContractViolationCode.NON_DETERMINISTIC)

    def test_missing_required_candle_field_is_rejected_before_evaluation(self):
        row = _candle_row()
        del row["volume"]

        with self.assertRaisesRegex(ValueError, "volume"):
            ClosedCandle.from_mapping(row)

    def test_incomplete_or_non_finite_candle_is_rejected(self):
        for candle in (
            ClosedCandle(
                opened_at=_utc(0, 5),
                closed_at=_utc(0, 10),
                open=100.0,
                high=110.0,
                low=90.0,
                close=105.0,
                volume=10.0,
            ),
            ClosedCandle(
                opened_at=_utc(0, 0),
                closed_at=_utc(0, 5),
                open=100.0,
                high=110.0,
                low=90.0,
                close=float("nan"),
                volume=10.0,
            ),
        ):
            with self.subTest(candle=candle):
                request = _request(candle=candle)
                with self.assertRaises(StrategyContractError) as raised:
                    evaluate_checked(AlwaysHoldStrategy(), request)
                self.assertEqual(raised.exception.code, ContractViolationCode.INVALID_REQUEST)

    def test_strategy_state_cannot_own_execution_fields(self):
        request = _request(state=StrategyState(1, {"order_id": "order-1"}))

        with self.assertRaises(StrategyContractError) as raised:
            evaluate_checked(AlwaysHoldStrategy(), request)

        self.assertEqual(raised.exception.code, ContractViolationCode.FORBIDDEN_STRATEGY_STATE)

    def test_strategy_config_cannot_smuggle_platform_capabilities(self):
        for values in (
            {"core_url": "http://trade-core/api/signals"},
            {"auth": {"signal_secret": "do-not-pass-to-plugin"}},
            {"runtime": {"execution_mode": "LIVE"}},
        ):
            with self.subTest(values=values):
                request = _request(config=StrategyConfig(values))
                with self.assertRaises(StrategyContractError) as raised:
                    evaluate_checked(AlwaysHoldStrategy(), request)
                self.assertEqual(
                    raised.exception.code,
                    ContractViolationCode.FORBIDDEN_STRATEGY_CONFIG,
                )

    def test_external_file_access_is_rejected_by_minimal_conformance_guard(self):
        with deny_external_effects():
            with self.assertRaises(StrategyContractError) as raised:
                evaluate_checked(FileReadingStrategy(), self.request)

        self.assertEqual(raised.exception.code, ContractViolationCode.PLUGIN_EXCEPTION)

    def test_secret_pid_and_clock_access_are_rejected_by_conformance_guard(self):
        for plugin in (
            EnvironmentReadingStrategy(),
            PidReadingStrategy(),
            ClockReadingStrategy(),
        ):
            with self.subTest(plugin=type(plugin).__name__):
                with deny_external_effects():
                    with self.assertRaises(StrategyContractError) as raised:
                        evaluate_checked(plugin, self.request)
                self.assertEqual(raised.exception.code, ContractViolationCode.PLUGIN_EXCEPTION)

    def test_unknown_api_version_is_rejected_before_strategy_call(self):
        plugin = AlwaysHoldStrategy()
        plugin.api_version = 2

        with self.assertRaises(StrategyContractError) as raised:
            evaluate_checked(plugin, self.request)

        self.assertEqual(raised.exception.code, ContractViolationCode.UNSUPPORTED_API_VERSION)


def _request(
    *,
    candle: ClosedCandle | None = None,
    state: StrategyState | None = None,
    config: StrategyConfig | None = None,
) -> EvaluationRequest:
    return EvaluationRequest(
        market=MarketContext(
            market="KRW-BTC",
            timeframe="minutes/5",
            candles=(candle or ClosedCandle.from_mapping(_candle_row()),),
            source="fixture",
            fetched_at=_utc(0, 5, 1),
            evaluated_at=_utc(0, 5, 2),
        ),
        execution=ExecutionSnapshot(
            position=ExecutionPosition.FLAT,
            as_of=_utc(0, 5),
        ),
        strategy_state=state or StrategyState(1, {"evaluation_count": 0}),
        config=config or StrategyConfig({
            "buy_above": 100.0,
            "filters": [{"enabled": True}],
        }),
    )


def _candle_row() -> dict[str, object]:
    return {
        "opened_at": _utc(0, 0),
        "closed_at": _utc(0, 5),
        "open": 100.0,
        "high": 110.0,
        "low": 90.0,
        "close": 105.0,
        "volume": 10.0,
    }


def _utc(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 7, 20, hour, minute, second, tzinfo=timezone.utc)


if __name__ == "__main__":
    unittest.main()

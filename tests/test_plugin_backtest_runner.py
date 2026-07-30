from __future__ import annotations

import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from pathlib import Path

from backtest.plugin_runner import (
    BacktestRunStatus,
    ExecutionDirective,
    ExecutionDirectiveOutcome,
    ExecutionEventOutcome,
    PluginBacktestRunner,
    SimulationAssumptions,
    SimulationFillPolicy,
    UnclosedPositionPolicy,
)
from strategy_api.v1 import (
    STRATEGY_PLUGIN_API_VERSION,
    ClosedCandle,
    Decision,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
    ExecutionPosition,
    ExecutionSnapshot,
    MarketContext,
    StrategyConfig,
    StrategyState,
)
from strategy_catalog import (
    LaunchIntent,
    RegisteredStrategy,
    StrategyManifest,
    StrategyRegistry,
    ValidatedStrategyConfig,
)
from tests.test_avg_rsi_plugin_golden import _candles
from trade_research.paper_trading import (
    HistoricalFillPolicy,
    calculate_buy,
)


ROOT = Path(__file__).resolve().parents[1]
RATE = Decimal("0.0005")
QUANTUM = Decimal("0.00000001")


class PluginBacktestRunnerTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.registered = StrategyRegistry.from_trusted_root(
            ROOT / "strategy_plugins",
            active_strategy_id="avg_rsi",
            intent=LaunchIntent.EVALUATE_ONLY,
        ).get("avg_rsi")
        cls.fixture = json.loads(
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
        self.assertIs(
            result.run_status,
            BacktestRunStatus.COMPLETED_WITH_PENDING_DECISION,
        )
        self.assertIsNotNone(result.pending_decision)
        self.assertFalse(result.final_strategy_state.values)
        self.assertTrue(
            result.run_manifest["execution_assumptions"][
                "pending_decision_at_end"
            ]
        )
        self.assertEqual(
            result.run_manifest["data"]["revision"],
            "sha256:" + result.run_manifest["data"]["sha256"],
        )

    def test_next_open_fill_records_exact_ledger_and_commits_strategy_state(self):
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
        fill = result.fills[0]
        expected = calculate_buy(
            self._runner().assumptions.accounting_settings,
            Decimal(str(continuation.open)),
        )
        self.assertIs(fill.action, DecisionAction.BUY)
        self.assertEqual(fill.filled_at, continuation.opened_at)
        self.assertEqual(fill.fill_price_krw, Decimal(str(continuation.open)))
        self.assertEqual(fill.quantity, expected.executed_volume)
        self.assertEqual(fill.gross_amount_krw, expected.gross_amount_krw)
        self.assertEqual(fill.fee_amount_krw, expected.fee_amount_krw)
        self.assertEqual(fill.cash_delta_krw, expected.cash_delta_krw)
        self.assertEqual(fill.asset_delta, expected.asset_delta)
        self.assertTrue(fill.strategy_state_committed)
        self.assertIsNotNone(fill.committed_strategy_state_digest)
        with localcontext() as context:
            context.prec = 38
            context.rounding = ROUND_HALF_EVEN
            expected_cash = Decimal("100000") + expected.cash_delta_krw
        self.assertEqual(
            result.final_portfolio.cash_balance_krw,
            expected_cash,
        )
        self.assertEqual(
            result.final_portfolio.strategy_owned_quantity,
            expected.executed_volume,
        )
        self.assertIs(result.final_position, ExecutionPosition.OPEN)
        self.assertIn("open_trade_plan", result.final_strategy_state.values)
        self.assertEqual(
            result.run_manifest["execution_assumptions"]["fill_policy"],
            HistoricalFillPolicy
            .NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1.value,
        )
        self.assertEqual(
            result.run_manifest["execution_assumptions"][
                "unclosed_position_policy"
            ],
            UnclosedPositionPolicy.MARK_TO_MARKET_NO_FORCED_CLOSE_V1.value,
        )

    def test_same_inputs_produce_exact_same_result_bytes_and_digest(self):
        candles = _candles(self.fixture["generator"])

        first = self._runner().run(candles)
        second = self._runner().run(candles)

        self.assertEqual(first, second)
        self.assertEqual(first.canonical_json_bytes(), second.canonical_json_bytes())
        self.assertEqual(first.result_digest, second.result_digest)
        for key in (
            "config_digest",
            "model_digest",
            "input_digest",
            "strategy_source_digest",
            "initial_strategy_state_digest",
        ):
            self.assertEqual(first.run_manifest[key], second.run_manifest[key])

    def test_assumptions_are_explicit_decimal_rates_and_fail_closed(self):
        valid = _assumption_kwargs()
        invalid = (
            {**valid, "initial_cash_krw": Decimal("0")},
            {**valid, "bid_fee_rate": Decimal("-0.0005")},
            {**valid, "ask_fee_rate": Decimal("1")},
            {**valid, "slippage_bps": float("nan")},
        )
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises((TypeError, ValueError)):
                    SimulationAssumptions(**kwargs)
        with self.assertRaises(TypeError):
            SimulationAssumptions(
                **{**valid, "bid_fee_rate": 0.0005}  # type: ignore[arg-type]
            )
        self.assertIs(
            SimulationFillPolicy.NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1,
            HistoricalFillPolicy.NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1,
        )

    def _runner(self) -> PluginBacktestRunner:
        return PluginBacktestRunner(
            registered=self.registered,
            market="KRW-BTC",
            timeframe="days",
            candle_window=62,
            assumptions=SimulationAssumptions(**_assumption_kwargs()),
        )


class PluginPortfolioLedgerBoundaryTest(unittest.TestCase):

    def test_fee_can_make_fixed_notional_buy_reject_for_insufficient_cash(self):
        candles = _simple_candles(2, Decimal("100"))
        result = _runner(
            _registered({candles[0].closed_at: DecisionAction.BUY}),
            SimulationAssumptions(
                **{**_assumption_kwargs(), "initial_cash_krw": Decimal("5500")}
            ),
        ).run(candles)

        self.assertEqual(result.fills, ())
        self.assertEqual(
            result.execution_events[0].outcome,
            ExecutionEventOutcome.REJECTED_INSUFFICIENT_CASH,
        )
        self.assertEqual(result.final_portfolio.cash_balance_krw, Decimal("5500"))
        self.assertEqual(result.final_portfolio.asset_quantity, Decimal("0"))
        self.assertFalse(result.execution_events[0].strategy_state_committed)

    def test_duplicate_buy_halts_without_second_cash_or_asset_change(self):
        candles = _simple_candles(3, Decimal("100"))
        actions = {
            candles[0].closed_at: DecisionAction.BUY,
            candles[1].closed_at: DecisionAction.BUY,
        }

        result = _runner(_registered(actions), _assumptions()).run(candles)

        self.assertIs(result.run_status, BacktestRunStatus.HALTED_CONTRACT_VIOLATION)
        self.assertEqual(result.halted_reason_code, "DUPLICATE_BUY_WHILE_OPEN")
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(result.final_portfolio.fill_count, 1)
        self.assertEqual(
            result.execution_events[-1].outcome,
            ExecutionEventOutcome.REJECTED_POSITION_CONFLICT,
        )

    def test_oversell_directive_halts_without_applying_sell(self):
        candles = _simple_candles(3, Decimal("100"))
        buy = calculate_buy(
            _assumptions().accounting_settings,
            Decimal("100"),
        )
        directive = ExecutionDirective(
            decision_candle_closed_at=candles[1].closed_at,
            execution_candle_opened_at=candles[2].opened_at,
            outcome=ExecutionDirectiveOutcome.PARTIAL_SELL,
            executed_quantity=buy.executed_volume + QUANTUM,
        )
        actions = {
            candles[0].closed_at: DecisionAction.BUY,
            candles[1].closed_at: DecisionAction.SELL,
        }

        result = _runner(
            _registered(actions),
            _assumptions(execution_directives=(directive,)),
        ).run(candles)

        self.assertIs(result.run_status, BacktestRunStatus.HALTED_CONTRACT_VIOLATION)
        self.assertEqual(result.halted_reason_code, "EXECUTION_MODEL_OVERSELL")
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(
            result.final_portfolio.strategy_owned_quantity,
            buy.executed_volume,
        )

    def test_buy_and_sell_min_order_rejections_do_not_mutate_ledger(self):
        buy_candles = _simple_candles(2, Decimal("100"))
        buy_result = _runner(
            _registered({buy_candles[0].closed_at: DecisionAction.BUY}),
            SimulationAssumptions(
                **{
                    **_assumption_kwargs(),
                    "buy_order_notional_krw": Decimal("5499"),
                }
            ),
        ).run(buy_candles)
        self.assertEqual(buy_result.fills, ())
        self.assertEqual(
            buy_result.execution_events[0].outcome,
            ExecutionEventOutcome.REJECTED_MIN_NOTIONAL,
        )
        self.assertEqual(
            buy_result.final_portfolio.cash_balance_krw,
            Decimal("100000"),
        )

        sell_candles = _simple_candles(3, Decimal("100"))
        sell_candles = (
            sell_candles[0],
            sell_candles[1],
            _candle(2, Decimal("99")),
        )
        actions = {
            sell_candles[0].closed_at: DecisionAction.BUY,
            sell_candles[1].closed_at: DecisionAction.SELL,
        }
        sell_result = _runner(_registered(actions), _assumptions()).run(sell_candles)
        self.assertEqual(len(sell_result.fills), 1)
        self.assertEqual(
            sell_result.execution_events[-1].outcome,
            ExecutionEventOutcome.REJECTED_MIN_NOTIONAL,
        )
        self.assertIs(sell_result.final_position, ExecutionPosition.OPEN)

    def test_partial_sell_applies_confirmed_delta_but_keeps_state_uncommitted(self):
        candles = _simple_candles(4, Decimal("100"))
        candles = (
            candles[0],
            candles[1],
            _candle(2, Decimal("110")),
            _candle(3, Decimal("120")),
        )
        partial_quantity = Decimal("10")
        directive = ExecutionDirective(
            decision_candle_closed_at=candles[1].closed_at,
            execution_candle_opened_at=candles[2].opened_at,
            outcome=ExecutionDirectiveOutcome.PARTIAL_SELL,
            executed_quantity=partial_quantity,
        )
        actions = {
            candles[0].closed_at: DecisionAction.BUY,
            candles[1].closed_at: DecisionAction.SELL,
        }

        result = _runner(
            _registered(actions),
            _assumptions(execution_directives=(directive,)),
        ).run(candles)

        self.assertIs(
            result.run_status,
            BacktestRunStatus.COMPLETED_WITH_PENDING_DECISION,
        )
        self.assertEqual(len(result.fills), 2)
        partial = result.fills[-1]
        self.assertIs(partial.action, DecisionAction.SELL)
        self.assertEqual(partial.quantity, partial_quantity)
        self.assertFalse(partial.strategy_state_committed)
        self.assertIsNone(partial.committed_strategy_state_digest)
        self.assertEqual(
            result.final_portfolio.strategy_owned_quantity,
            result.fills[0].quantity - partial_quantity,
        )
        assert result.pending_decision is not None
        self.assertEqual(
            result.pending_decision.confirmed_partial_quantity,
            partial_quantity,
        )
        self.assertEqual(result.pending_decision.execution_attempt_count, 2)
        self.assertEqual(
            result.execution_events[-1].reason_code,
            "PARTIAL_FILL_REMAINS_UNRESOLVED",
        )
        self.assertEqual(len(result.evaluations), 2)
        self.assertEqual(
            result.final_strategy_state.values["last_action"],
            DecisionAction.BUY.value,
        )

    def test_pending_execution_is_reported_separately_from_position(self):
        candles = _simple_candles(2, Decimal("100"))
        directive = ExecutionDirective(
            decision_candle_closed_at=candles[0].closed_at,
            execution_candle_opened_at=candles[1].opened_at,
            outcome=ExecutionDirectiveOutcome.PENDING,
        )

        result = _runner(
            _registered({candles[0].closed_at: DecisionAction.BUY}),
            _assumptions(execution_directives=(directive,)),
        ).run(candles)

        self.assertEqual(result.fills, ())
        self.assertIs(result.final_position, ExecutionPosition.FLAT)
        self.assertIsNotNone(result.pending_decision)
        assert result.pending_decision is not None
        self.assertEqual(result.pending_decision.execution_attempt_count, 1)
        self.assertEqual(
            result.execution_events[-1].outcome,
            ExecutionEventOutcome.PENDING,
        )
        self.assertFalse(result.final_strategy_state.values)


class _CandleActionStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def __init__(self, actions: dict[datetime, DecisionAction]) -> None:
        self.actions = dict(actions)

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        latest = request.market.candles[-1]
        action = self.actions.get(latest.closed_at, DecisionAction.HOLD)
        return EvaluationResult(
            decision=Decision(
                action=action,
                reason_code=f"FIXTURE_{action.value}",
                reason=f"fixture returns {action.value}",
                observed_candle_closed_at=latest.closed_at,
            ),
            next_strategy_state=StrategyState(
                request.strategy_state.schema_version,
                {
                    "last_action": action.value,
                    "last_candle_at": latest.closed_at.isoformat(),
                },
            ),
        )


def _registered(actions: dict[datetime, DecisionAction]) -> RegisteredStrategy:
    canonical = "{}"
    return RegisteredStrategy(
        manifest=StrategyManifest(
            manifest_version=1,
            api_version=1,
            strategy_id="fixture_candle_action",
            strategy_version="1.0.0-test",
            entrypoint="tests.test_plugin_backtest_runner:_CandleActionStrategy",
            state_schema_version=1,
            supported_actions=(
                DecisionAction.BUY,
                DecisionAction.SELL,
                DecisionAction.HOLD,
            ),
            required_columns=("closed_at",),
            live_allowed=False,
            test_only=True,
            config_schema={},
            source_path=ROOT / "strategy_plugins" / "fixture_hold" / "manifest.yaml",
        ),
        config=ValidatedStrategyConfig(
            values={},
            canonical_json=canonical,
            config_digest=(
                "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            ),
            source_path=ROOT / "strategy_plugins" / "fixture_hold" / "config.yaml",
        ),
        plugin=_CandleActionStrategy(actions),
    )


def _runner(
    registered: RegisteredStrategy,
    assumptions: SimulationAssumptions,
) -> PluginBacktestRunner:
    return PluginBacktestRunner(
        registered=registered,
        market="KRW-BTC",
        timeframe="days",
        candle_window=1,
        assumptions=assumptions,
    )


def _assumption_kwargs() -> dict[str, object]:
    return {
        "initial_cash_krw": Decimal("100000"),
        "buy_order_notional_krw": Decimal("5500"),
        "bid_fee_rate": RATE,
        "ask_fee_rate": RATE,
        "min_order_notional_krw": Decimal("5500"),
        "slippage_bps": 0.0,
        "volume_quantum": QUANTUM,
    }


def _assumptions(
    *,
    execution_directives: tuple[ExecutionDirective, ...] = (),
) -> SimulationAssumptions:
    return SimulationAssumptions(
        **_assumption_kwargs(),
        execution_directives=execution_directives,
    )


def _simple_candles(count: int, price: Decimal) -> tuple[ClosedCandle, ...]:
    return tuple(_candle(index, price) for index in range(count))


def _candle(index: int, price: Decimal) -> ClosedCandle:
    opened = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=index)
    numeric = float(price)
    return ClosedCandle(
        opened_at=opened,
        closed_at=opened + timedelta(days=1),
        open=numeric,
        high=numeric + 1,
        low=numeric - 1,
        close=numeric,
        volume=1000.0,
    )


if __name__ == "__main__":
    unittest.main()

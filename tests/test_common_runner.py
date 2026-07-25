from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from common.signal_receipt import ReceiptOutcome, SignalReceipt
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
    StrategyState,
)
from strategy_catalog import (
    LaunchIntent,
    RegisteredStrategy,
    StrategyManifest,
    StrategyRegistry,
    ValidatedStrategyConfig,
)
from trade_research.runtime import (
    CommonRunnerError,
    CommonStrategyRunner,
    ExecutionMode,
    ProcessStatusPublisher,
    RunnerStopRequested,
    RuntimeScope,
    StrategyStateStore,
)
from trade_research.runtime.cycle_checkpoint import CycleCheckpointError


NOW = datetime(2026, 7, 23, 1, 20, tzinfo=timezone.utc)
CLOSED_AT = NOW - timedelta(minutes=10)


class CommonStrategyRunnerTest(unittest.TestCase):

    def test_two_catalog_strategies_use_identical_runner_path_without_id_branching(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            threshold, _, _ = _catalog()
            hold = RegisteredStrategy(
                manifest=replace(
                    threshold.manifest,
                    strategy_id="generic_hold",
                    supported_actions=(DecisionAction.HOLD,),
                ),
                config=replace(
                    threshold.config,
                    config_digest="sha256:" + "d" * 64,
                ),
                plugin=_AlwaysHoldStrategy(),
            )
            registry = StrategyRegistry._from_validated({
                threshold.manifest.strategy_id: threshold,
                hold.manifest.strategy_id: hold,
            })
            actions = []

            for registered in (threshold, hold):
                scope = RuntimeScope.from_registered(
                    registered,
                    profile="paper-main",
                    market="KRW-BTC",
                    execution_mode=ExecutionMode.DRY_RUN,
                    timeframe="minutes/10",
                )
                publisher = ProcessStatusPublisher(
                    root / "status", scope, pid=1234, clock=lambda: NOW,
                )
                runner = CommonStrategyRunner(
                    registry=registry,
                    scope=scope,
                    market_data=_MarketData(),
                    execution_snapshots=_Executions(),
                    state_store=StrategyStateStore(root / "runtime"),
                    status_publisher=publisher,
                    initial_state=StrategyState(1, {"evaluation_count": 0}),
                    clock=lambda: NOW,
                )
                actions.append(runner.run_once().evaluation.decision.action)

            self.assertEqual(actions, [DecisionAction.BUY, DecisionAction.HOLD])

    def test_default_evaluate_only_uses_catalog_and_never_calls_signal_port(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.EVALUATE_ONLY,
                persist_evaluate_state=True,
            )

            result = harness.runner.run_once()

            self.assertEqual(result.evaluation.decision.action, DecisionAction.BUY)
            self.assertTrue(result.state_committed)
            self.assertIsNone(result.delivery)
            self.assertEqual(harness.signal.calls, [])
            state = harness.store.load(harness.scope, expected_schema_version=1)
            self.assertEqual(state.values["evaluation_count"], 1)
            status = harness.publisher.read()
            self.assertEqual(status.last_decision_action, "BUY")
            self.assertEqual(status.last_delivery_outcome, "NOT_SENT_EVALUATE_ONLY")
            self.assertFalse(status.send_enabled)

    def test_default_evaluate_preview_never_creates_or_updates_strategy_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(Path(temporary), launch_intent=LaunchIntent.EVALUATE_ONLY)

            result = harness.runner.run_once()

            self.assertFalse(result.state_committed)
            self.assertFalse(harness.store.path_for(harness.scope).exists())
            self.assertFalse(harness.store.marker_path_for(harness.scope).exists())
            self.assertEqual(harness.signal.calls, [])

    def test_core_dryrun_delivers_through_port_then_commits_before_ack(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                outcome=ReceiptOutcome.CONFIRMED_FILLED,
            )

            result = harness.runner.run_once()

            self.assertTrue(result.state_committed)
            self.assertEqual(len(harness.signal.calls), 1)
            command = harness.signal.calls[0]
            self.assertEqual(command.strategy_id, "generic_threshold")
            self.assertEqual(command.execution_mode, ExecutionMode.DRY_RUN)
            self.assertEqual(command.action, DecisionAction.BUY)
            self.assertEqual(command.config_digest, harness.scope.config_digest)
            self.assertEqual(harness.signal.acknowledged_state_counts, [1])
            self.assertEqual(
                harness.signal.acknowledged_checkpoint_phases,
                ["PREPARED_STATE_COMMIT"],
            )
            checkpoint = json.loads(
                harness.runner.cycle_checkpoints.path_for(harness.scope).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(checkpoint["phase"], "COMMITTED")
            status = harness.publisher.read()
            self.assertTrue(status.send_enabled)
            self.assertEqual(status.last_delivery_outcome, "CONFIRMED_FILLED")

    def test_state_save_failure_leaves_prepared_and_blocks_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                outcome=ReceiptOutcome.CONFIRMED_FILLED,
            )
            harness.store.load_or_initialize(
                harness.scope,
                expected_schema_version=1,
                initial_state=StrategyState(1, {"evaluation_count": 0}),
            )

            with patch.object(
                harness.store,
                "save",
                side_effect=RuntimeError("disk failed"),
            ):
                with self.assertRaisesRegex(RuntimeError, "disk failed"):
                    harness.runner.run_once()

            checkpoint = json.loads(
                harness.runner.cycle_checkpoints.path_for(harness.scope).read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(checkpoint["phase"], "PREPARED_STATE_COMMIT")
            with self.assertRaises(CycleCheckpointError):
                harness.runner.assert_startable_state()
            with self.assertRaises(CycleCheckpointError):
                harness.runner.run_once()
            self.assertEqual(harness.plugin.calls, 1)
            self.assertEqual(len(harness.signal.calls), 1)
            self.assertEqual(harness.signal.acknowledged_state_counts, [])

    def test_same_closed_candle_is_not_evaluated_or_delivered_twice(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                outcome=ReceiptOutcome.CONFIRMED_NO_ORDER,
            )
            ticks = iter((
                NOW,
                NOW,
                NOW + timedelta(minutes=1),
                NOW + timedelta(minutes=1),
            ))
            harness.runner._clock = lambda: next(ticks)

            first = harness.runner.run_once()
            second = harness.runner.run_once()

            self.assertEqual(first.evaluation.decision.action, DecisionAction.BUY)
            self.assertEqual(len(harness.signal.calls), 1)
            self.assertEqual(harness.signal.calls[0].decision_at, CLOSED_AT)
            self.assertEqual(harness.plugin.calls, 1)
            self.assertEqual(harness.executions.calls, 1)
            self.assertEqual(
                second.evaluation.decision.reason_code,
                "ALREADY_PROCESSED_CANDLE",
            )
            self.assertFalse(second.state_committed)
            self.assertIsNone(second.delivery)
            self.assertEqual(
                harness.publisher.read().last_delivery_outcome,
                "NOT_SENT_ALREADY_PROCESSED_CANDLE",
            )

    def test_stateful_hold_cannot_turn_into_buy_on_same_closed_candle(self):
        with tempfile.TemporaryDirectory() as temporary:
            plugin = _HoldThenBuyStrategy()
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                plugin=plugin,
            )

            first = harness.runner.run_once()
            second = harness.runner.run_once()

            self.assertEqual(first.evaluation.decision.action, DecisionAction.HOLD)
            self.assertEqual(second.evaluation.decision.action, DecisionAction.HOLD)
            self.assertEqual(
                second.evaluation.decision.reason_code,
                "ALREADY_PROCESSED_CANDLE",
            )
            self.assertEqual(plugin.calls, 1)
            self.assertEqual(harness.executions.calls, 1)
            self.assertEqual(harness.signal.calls, [])
            state = harness.store.load(harness.scope, expected_schema_version=1)
            self.assertEqual(state.values["evaluation_count"], 1)

    def test_unresolved_delivery_does_not_commit_or_ack_strategy_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                outcome=ReceiptOutcome.UNRESOLVED,
            )

            result = harness.runner.run_once()

            self.assertFalse(result.state_committed)
            self.assertEqual(harness.signal.acknowledged_state_counts, [])
            state = harness.store.load(harness.scope, expected_schema_version=1)
            self.assertEqual(state.values["evaluation_count"], 0)
            self.assertEqual(
                harness.publisher.read().last_delivery_outcome,
                "UNRESOLVED",
            )
            self.assertEqual(harness.publisher.read().status, "error")
            self.assertEqual(harness.publisher.read().consecutive_errors, 1)

    def test_delivery_failure_never_advances_last_success_timestamp(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                outcome=ReceiptOutcome.CONFIRMED_NO_ORDER,
            )
            harness.runner.run_once()
            before = harness.publisher.read()
            self.assertEqual(before.last_success_at, NOW)

            failed_at = NOW + timedelta(minutes=10)
            harness.market_data.closed_at += timedelta(minutes=10)
            harness.publisher._clock = lambda: failed_at
            harness.runner._clock = lambda: failed_at
            with patch.object(
                harness.signal,
                "deliver",
                side_effect=RuntimeError("injected delivery failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "injected delivery failure"):
                    harness.runner.run_once()

            after = harness.publisher.read()
            self.assertEqual(after.status, "error")
            self.assertEqual(after.last_success_at, before.last_success_at)
            self.assertEqual(after.last_error_at, failed_at)

    def test_blocked_delivery_is_process_error_and_does_not_commit(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                outcome=ReceiptOutcome.BLOCKED,
            )

            result = harness.runner.run_once()

            self.assertFalse(result.state_committed)
            self.assertEqual(harness.signal.acknowledged_state_counts, [])
            self.assertEqual(harness.publisher.read().status, "error")
            self.assertEqual(harness.publisher.read().last_delivery_outcome, "BLOCKED")

    def test_definitive_no_fill_or_no_order_is_normal_but_does_not_commit(self):
        for outcome in (
            ReceiptOutcome.CONFIRMED_NO_FILL,
            ReceiptOutcome.CONFIRMED_NO_ORDER,
        ):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                harness = _Harness(
                    Path(temporary),
                    launch_intent=LaunchIntent.CORE_DRYRUN,
                    outcome=outcome,
                )

                result = harness.runner.run_once()

                self.assertFalse(result.state_committed)
                state = harness.store.load(harness.scope, expected_schema_version=1)
                self.assertEqual(state.values["evaluation_count"], 0)
                self.assertEqual(harness.publisher.read().status, "success")
                self.assertEqual(
                    harness.publisher.read().last_delivery_outcome,
                    outcome.value,
                )

    def test_stop_before_cycle_creates_no_decision_state_or_delivery(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                stop_token=_SequenceStopToken(True),
            )

            with self.assertRaises(RunnerStopRequested):
                harness.runner.run_once()

            self.assertEqual(harness.plugin.calls, 0)
            self.assertEqual(harness.signal.calls, [])
            self.assertFalse(harness.store.path_for(harness.scope).exists())
            status = harness.publisher.read()
            self.assertEqual(status.status, "stopped")
            self.assertIsNone(status.last_success_at)
            self.assertIsNone(status.last_error_at)

    def test_stop_rechecked_immediately_before_core_delivery(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                stop_token=_SequenceStopToken(False, True),
            )

            with self.assertRaises(RunnerStopRequested):
                harness.runner.run_once()

            self.assertEqual(harness.plugin.calls, 1)
            self.assertEqual(harness.signal.calls, [])
            state = harness.store.load(harness.scope, expected_schema_version=1)
            self.assertEqual(state.values["evaluation_count"], 0)
            status = harness.publisher.read()
            self.assertEqual(status.status, "stopped")
            self.assertEqual(status.last_decision_action, "BUY")
            self.assertEqual(status.last_delivery_outcome, "NOT_SENT_STOP_REQUESTED")
            self.assertIsNone(status.last_success_at)
            self.assertIsNone(status.last_error_at)

    def test_hold_never_calls_signal_port_even_with_core_dryrun_intent(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                close=50.0,
            )

            result = harness.runner.run_once()

            self.assertEqual(result.evaluation.decision.action, DecisionAction.HOLD)
            self.assertTrue(result.state_committed)
            self.assertEqual(harness.signal.calls, [])
            self.assertEqual(
                harness.publisher.read().last_delivery_outcome,
                "NOT_SENT_HOLD",
            )

    def test_market_scope_mismatch_fails_before_evaluation_or_send(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(Path(temporary))
            harness.market_data.return_market = "KRW-ETH"

            with self.assertRaises(CommonRunnerError):
                harness.runner.run_once()

            self.assertEqual(harness.signal.calls, [])
            self.assertEqual(harness.plugin.calls, 0)
            self.assertEqual(harness.publisher.read().status, "error")

    def test_corrupt_strategy_state_blocks_before_plugin_and_delivery(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
            )
            harness.store.load_or_initialize(
                harness.scope,
                expected_schema_version=1,
                initial_state=StrategyState(1, {"evaluation_count": 0}),
            )
            harness.store.path_for(harness.scope).write_text("{broken", encoding="utf-8")

            with self.assertRaises(Exception):
                harness.runner.assert_startable_state()
            with self.assertRaises(Exception):
                harness.runner.run_once()

            self.assertEqual(harness.plugin.calls, 0)
            self.assertEqual(harness.signal.calls, [])

    def test_initialized_marker_without_state_blocks_readiness(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
            )
            harness.store.load_or_initialize(
                harness.scope,
                expected_schema_version=1,
                initial_state=StrategyState(1, {"evaluation_count": 0}),
            )
            harness.store.path_for(harness.scope).unlink()

            with self.assertRaises(Exception):
                harness.runner.assert_startable_state()

            self.assertEqual(harness.plugin.calls, 0)
            self.assertEqual(harness.signal.calls, [])

    def test_committed_checkpoint_without_state_blocks_start_and_cycle(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
                close=50.0,
            )
            harness.runner.run_once()
            harness.store.path_for(harness.scope).unlink()
            harness.store.marker_path_for(harness.scope).unlink()

            with self.assertRaisesRegex(
                CommonRunnerError,
                "checkpoint exists without",
            ):
                harness.runner.assert_startable_state()
            with self.assertRaisesRegex(
                CommonRunnerError,
                "checkpoint exists without",
            ):
                harness.runner.run_once()

            self.assertEqual(harness.plugin.calls, 1)
            self.assertEqual(harness.signal.calls, [])

    def test_mismatched_receipt_cannot_commit_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            harness = _Harness(
                Path(temporary),
                launch_intent=LaunchIntent.CORE_DRYRUN,
            )
            harness.signal.receipt_market = "KRW-ETH"

            with self.assertRaises(CommonRunnerError):
                harness.runner.run_once()

            state = harness.store.load(harness.scope, expected_schema_version=1)
            self.assertEqual(state.values["evaluation_count"], 0)
            self.assertEqual(harness.signal.acknowledged_state_counts, [])

    def test_core_send_requires_port_and_live_is_platform_blocked(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registered, registry, _ = _catalog()
            scope = RuntimeScope.from_registered(
                registered,
                profile="paper-main",
                market="KRW-BTC",
                execution_mode=ExecutionMode.DRY_RUN,
                timeframe="minutes/10",
            )
            publisher = ProcessStatusPublisher(
                root / "status",
                scope,
                LaunchIntent.CORE_DRYRUN,
                pid=1234,
                clock=lambda: NOW,
            )
            common = dict(
                registry=registry,
                scope=scope,
                market_data=_MarketData(),
                execution_snapshots=_Executions(),
                state_store=StrategyStateStore(root / "runtime"),
                status_publisher=publisher,
                clock=lambda: NOW,
            )

            with self.assertRaises(CommonRunnerError):
                CommonStrategyRunner(
                    **common,
                    launch_intent=LaunchIntent.CORE_DRYRUN,
                )

            live_publisher = ProcessStatusPublisher(
                root / "live-status",
                scope,
                LaunchIntent.CORE_LIVE,
                pid=1234,
                clock=lambda: NOW,
            )
            with self.assertRaises(CommonRunnerError):
                CommonStrategyRunner(
                    **{**common, "status_publisher": live_publisher},
                    launch_intent=LaunchIntent.CORE_LIVE,
                    signal_port=_SignalPort(
                        StrategyStateStore(root / "runtime"), scope,
                    ),
                )


class _CountingThresholdStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def __init__(self) -> None:
        self.calls = 0

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        self.calls += 1
        latest = request.market.candles[-1]
        threshold = float(request.config.values["buy_above"])
        action = DecisionAction.BUY if latest.close >= threshold else DecisionAction.HOLD
        values = dict(request.strategy_state.values)
        values["evaluation_count"] = int(values.get("evaluation_count", 0)) + 1
        return EvaluationResult(
            decision=Decision(
                action=action,
                reason_code="THRESHOLD_REACHED" if action is DecisionAction.BUY else "WAITING",
                reason="generic threshold fixture",
                observed_candle_closed_at=latest.closed_at,
            ),
            next_strategy_state=StrategyState(request.strategy_state.schema_version, values),
        )


class _AlwaysHoldStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        latest = request.market.candles[-1]
        return EvaluationResult(
            decision=Decision(
                action=DecisionAction.HOLD,
                reason_code="ALWAYS_HOLD",
                reason="generic hold fixture",
                observed_candle_closed_at=latest.closed_at,
            ),
            next_strategy_state=request.strategy_state,
        )



class _HoldThenBuyStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def __init__(self) -> None:
        self.calls = 0

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        self.calls += 1
        latest = request.market.candles[-1]
        count = int(request.strategy_state.values.get("evaluation_count", 0))
        action = DecisionAction.HOLD if count == 0 else DecisionAction.BUY
        return EvaluationResult(
            decision=Decision(
                action=action,
                reason_code="FIRST_HOLD" if count == 0 else "LATER_BUY",
                reason="stateful duplicate-candle fixture",
                observed_candle_closed_at=latest.closed_at,
            ),
            next_strategy_state=StrategyState(
                request.strategy_state.schema_version,
                {"evaluation_count": count + 1},
            ),
        )

class _MarketData:

    def __init__(self, close: float = 120.0) -> None:
        self.close = close
        self.closed_at = CLOSED_AT
        self.return_market = "KRW-BTC"

    def load_closed_market(self, *, market, timeframe, evaluated_at):
        return MarketContext(
            market=self.return_market,
            timeframe=timeframe,
            candles=(ClosedCandle(
                opened_at=self.closed_at - timedelta(minutes=10),
                closed_at=self.closed_at,
                open=self.close,
                high=self.close,
                low=self.close,
                close=self.close,
                volume=1.0,
            ),),
            source="fixture",
            fetched_at=self.closed_at,
            evaluated_at=evaluated_at,
        )


class _Executions:

    def __init__(self) -> None:
        self.calls = 0

    def load_execution_snapshot(
        self, *, profile, market, execution_mode, evaluated_at,
    ):
        self.calls += 1
        return ExecutionSnapshot(
            position=ExecutionPosition.FLAT,
            as_of=evaluated_at,
        )


class _SignalPort:

    def __init__(
        self,
        store: StrategyStateStore,
        scope: RuntimeScope,
        outcome: ReceiptOutcome = ReceiptOutcome.CONFIRMED_FILLED,
    ) -> None:
        self.store = store
        self.scope = scope
        self.outcome = outcome
        self.calls = []
        self.acknowledged_state_counts = []
        self.acknowledged_checkpoint_phases = []
        self.receipt_market = scope.market

    def deliver(self, command):
        self.calls.append(command)
        return SignalReceipt(
            receipt_schema_version=2,
            outcome=self.outcome,
            market=self.receipt_market,
            action=command.action.value,
            decision_id="decision-1",
            request_id="delivery-1",
            request_body_sha256="a" * 64,
            received_at=NOW,
            http_status=200,
        )

    def acknowledge_state_commit(self, receipt):
        state = self.store.load(self.scope, expected_schema_version=1)
        self.acknowledged_state_counts.append(state.values["evaluation_count"])
        checkpoint = json.loads(
            self.store.path_for(self.scope).with_name(
                "cycle_checkpoint.json"
            ).read_text(encoding="utf-8")
        )
        self.acknowledged_checkpoint_phases.append(checkpoint["phase"])


class _Harness:

    def __init__(
        self,
        root: Path,
        *,
        launch_intent: LaunchIntent = LaunchIntent.EVALUATE_ONLY,
        outcome: ReceiptOutcome = ReceiptOutcome.CONFIRMED_FILLED,
        close: float = 120.0,
        persist_evaluate_state: bool = False,
        stop_token=None,
        plugin=None,
    ) -> None:
        registered, registry, plugin = _catalog(plugin)
        self.plugin = plugin
        self.scope = RuntimeScope.from_registered(
            registered,
            profile="paper-main",
            market="KRW-BTC",
            execution_mode=ExecutionMode.DRY_RUN,
            timeframe="minutes/10",
        )
        self.store = StrategyStateStore(root / "runtime")
        self.publisher = ProcessStatusPublisher(
            root / "status",
            self.scope,
            launch_intent,
            pid=1234,
            clock=lambda: NOW,
        )
        self.market_data = _MarketData(close)
        self.executions = _Executions()
        self.signal = _SignalPort(self.store, self.scope, outcome)
        self.runner = CommonStrategyRunner(
            registry=registry,
            scope=self.scope,
            market_data=self.market_data,
            execution_snapshots=self.executions,
            state_store=self.store,
            status_publisher=self.publisher,
            launch_intent=launch_intent,
            signal_port=self.signal,
            initial_state=StrategyState(1, {"evaluation_count": 0}),
            persist_evaluate_state=persist_evaluate_state,
            stop_token=stop_token,
            clock=lambda: NOW,
        )


class _SequenceStopToken:

    def __init__(self, *values: bool) -> None:
        self.values = values
        self.index = 0

    def is_stop_requested(self) -> bool:
        index = min(self.index, len(self.values) - 1)
        self.index += 1
        return self.values[index]


def _catalog(plugin=None):
    plugin = plugin or _CountingThresholdStrategy()
    digest = "sha256:" + "c" * 64
    manifest = StrategyManifest(
        manifest_version=1,
        api_version=1,
        strategy_id="generic_threshold",
        strategy_version="1.0.0",
        entrypoint="tests.fixture:Plugin",
        state_schema_version=1,
        supported_actions=(DecisionAction.BUY, DecisionAction.HOLD),
        required_columns=("closed_at", "close"),
        live_allowed=False,
        test_only=False,
        config_schema={},
        source_path=Path("tests/fixture/manifest.yaml"),
    )
    registered = RegisteredStrategy(
        manifest=manifest,
        config=ValidatedStrategyConfig(
            values={"buy_above": 100.0},
            canonical_json='{\"buy_above\":100}',
            config_digest=digest,
            source_path=Path("tests/fixture/config.yaml"),
        ),
        plugin=plugin,
    )
    return registered, StrategyRegistry._from_validated({manifest.strategy_id: registered}), plugin


if __name__ == "__main__":
    unittest.main()

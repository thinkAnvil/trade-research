"""A strategy-agnostic single-cycle runner for the reduced G3 scope."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone

from common.signal_receipt import ReceiptOutcome, SignalReceipt
from strategy_api.v1 import (
    Decision,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
    StrategyConfig,
    StrategyState,
)
from strategy_catalog import LaunchIntent, StrategyRegistry
from strategy_catalog.policy import validate_launch_policy
from trade_research.runtime.namespace import ExecutionMode, RuntimeScope
from trade_research.runtime.cycle_checkpoint import (
    CandleProcessingStatus,
    CycleCheckpointStore,
)
from trade_research.runtime.ports import (
    CoreSignalCommand,
    CoreSignalPort,
    ExecutionSnapshotPort,
    MarketDataPort,
    StopToken,
)
from trade_research.runtime.state_store import StrategyStateStore
from trade_research.runtime.status import ProcessStatusPublisher


class CommonRunnerError(RuntimeError):
    """The common runtime cannot safely evaluate, commit, or deliver a cycle."""


class RunnerStopRequested(CommonRunnerError):
    """Graceful process shutdown won before a new cycle or Core delivery."""


@dataclass(frozen=True, slots=True)
class RunnerCycleResult:
    evaluation: EvaluationResult
    state_committed: bool
    delivery: SignalReceipt | None
    launch_intent: LaunchIntent


class CommonStrategyRunner:

    def __init__(
        self,
        *,
        registry: StrategyRegistry,
        effective_config_digest: str | None = None,
        scope: RuntimeScope,
        market_data: MarketDataPort,
        execution_snapshots: ExecutionSnapshotPort,
        state_store: StrategyStateStore,
        status_publisher: ProcessStatusPublisher,
        cycle_checkpoints: CycleCheckpointStore | None = None,
        launch_intent: LaunchIntent = LaunchIntent.EVALUATE_ONLY,
        signal_port: CoreSignalPort | None = None,
        initial_state: StrategyState | None = None,
        persist_evaluate_state: bool = False,
        stop_token: StopToken | None = None,
        clock=None,
    ) -> None:
        if not isinstance(launch_intent, LaunchIntent):
            raise CommonRunnerError("launch_intent must be a LaunchIntent")
        if launch_intent is LaunchIntent.CORE_LIVE:
            raise CommonRunnerError("Core Live is outside the reduced G3 runtime")
        if launch_intent is LaunchIntent.CORE_DRYRUN:
            if scope.execution_mode is not ExecutionMode.DRY_RUN:
                raise CommonRunnerError("core-dryrun requires DRY_RUN execution scope")
            if signal_port is None:
                raise CommonRunnerError("core-dryrun requires a guarded Core signal port")
        if status_publisher.scope != scope:
            raise CommonRunnerError("process status scope does not match runner scope")
        if status_publisher.launch_intent is not launch_intent:
            raise CommonRunnerError("process status launch intent does not match runner")
        if type(persist_evaluate_state) is not bool:
            raise CommonRunnerError("persist_evaluate_state must be boolean")

        try:
            registered = registry.get(scope.strategy_id)
            scope.assert_registered(
                registered,
                effective_config_digest=effective_config_digest,
            )
            validate_launch_policy(registered.manifest, launch_intent)
        except Exception as exc:
            raise CommonRunnerError("selected strategy is not valid for this runtime") from exc

        expected_schema = registered.manifest.state_schema_version
        if initial_state is not None and initial_state.schema_version != expected_schema:
            raise CommonRunnerError("initial strategy state schema does not match manifest")

        self.registered = registered
        self.scope = scope
        self.market_data = market_data
        self.execution_snapshots = execution_snapshots
        self.state_store = state_store
        self.status = status_publisher
        self.launch_intent = launch_intent
        self.signal_port = signal_port
        self.cycle_checkpoints = cycle_checkpoints or CycleCheckpointStore(
            state_store.root
        )
        self.initial_state = initial_state or StrategyState(expected_schema, {})
        self.persist_evaluate_state = persist_evaluate_state
        self.stop_token = stop_token or _NeverStopToken()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def assert_startable_state(self) -> None:
        checkpoint_path = self.cycle_checkpoints.path_for(self.scope)
        self.cycle_checkpoints.assert_resolved(self.scope)
        state_path = self.state_store.path_for(self.scope)
        marker_path = self.state_store.marker_path_for(self.scope)
        if not state_path.exists() and not marker_path.exists():
            if checkpoint_path.exists():
                raise CommonRunnerError(
                    "cycle checkpoint exists without its strategy state"
                )
            return
        self.state_store.load(
            self.scope,
            expected_schema_version=self.registered.manifest.state_schema_version,
        )

    def run_once(self) -> RunnerCycleResult:
        decision: Decision | None = None
        delivery: SignalReceipt | None = None
        delivery_outcome: str | None = None

        if self.stop_token.is_stop_requested():
            self.status.mark_stopped(delivery_outcome="NOT_SENT_STOP_REQUESTED")
            raise RunnerStopRequested("stop requested before cycle start")
        self.status.mark_cycle_started()
        try:
            self.assert_startable_state()
            evaluated_at = _utc(self._clock(), "runner clock")
            market = self.market_data.load_closed_market(
                market=self.scope.market,
                timeframe=self.scope.timeframe,
                evaluated_at=evaluated_at,
            )
            if market.market != self.scope.market or market.timeframe != self.scope.timeframe:
                raise CommonRunnerError("market data scope does not match runner scope")
            if not market.candles:
                raise CommonRunnerError("market data has no completed candle")
            processed_candle_at = _utc(
                market.candles[-1].closed_at,
                "latest closed candle",
            )
            if processed_candle_at.microsecond != 0:
                raise CommonRunnerError(
                    "latest closed candle must use whole-second precision"
                )

            if (
                self.launch_intent is not LaunchIntent.EVALUATE_ONLY
                or self.persist_evaluate_state
            ):
                checkpoint_status = self.cycle_checkpoints.status_for(
                    self.scope,
                    processed_candle_at,
                )
                if checkpoint_status is CandleProcessingStatus.ALREADY_PROCESSED:
                    state = self._load_state()
                    evaluation = EvaluationResult(
                        decision=Decision(
                            action=DecisionAction.HOLD,
                            reason_code="ALREADY_PROCESSED_CANDLE",
                            reason="completed candle was already processed",
                            observed_candle_closed_at=processed_candle_at,
                        ),
                        next_strategy_state=state,
                    )
                    decision = evaluation.decision
                    delivery_outcome = "NOT_SENT_ALREADY_PROCESSED_CANDLE"
                    self.status.mark_cycle_success(
                        decision_action=decision.action.value,
                        delivery_outcome=delivery_outcome,
                    )
                    return RunnerCycleResult(
                        evaluation=evaluation,
                        state_committed=False,
                        delivery=None,
                        launch_intent=self.launch_intent,
                    )

            execution = self.execution_snapshots.load_execution_snapshot(
                profile=self.scope.profile,
                market=self.scope.market,
                execution_mode=self.scope.execution_mode,
                evaluated_at=market.evaluated_at,
            )
            evaluation_at = _utc(self._clock(), "runner evaluation clock")
            if (
                evaluation_at < market.evaluated_at
                or evaluation_at < execution.as_of
            ):
                raise CommonRunnerError(
                    "evaluation clock precedes an input snapshot"
                )
            market = replace(market, evaluated_at=evaluation_at)
            state = self._load_state()
            request = EvaluationRequest(
                market=market,
                execution=execution,
                strategy_state=state,
                config=StrategyConfig(self.registered.config.values),
            )
            evaluation = self.registered.evaluate(request)
            decision = evaluation.decision

            if self.launch_intent is LaunchIntent.EVALUATE_ONLY:
                if self.persist_evaluate_state:
                    self._commit_cycle_state(
                        evaluation.next_strategy_state,
                        processed_candle_at,
                    )
                    state_committed = True
                else:
                    state_committed = False
                delivery_outcome = "NOT_SENT_EVALUATE_ONLY"
            elif decision.action is DecisionAction.HOLD:
                self._commit_cycle_state(
                    evaluation.next_strategy_state,
                    processed_candle_at,
                )
                state_committed = True
                delivery_outcome = "NOT_SENT_HOLD"
            else:
                if self.signal_port is None:
                    raise CommonRunnerError("Core signal port disappeared after startup")
                if self.stop_token.is_stop_requested():
                    delivery_outcome = "NOT_SENT_STOP_REQUESTED"
                    self.status.mark_stopped(
                        decision_action=decision.action.value,
                        delivery_outcome=delivery_outcome,
                    )
                    raise RunnerStopRequested("stop requested before Core delivery")
                delivery = self.signal_port.deliver(
                    _signal_command(self.scope, decision)
                )
                _validate_receipt(delivery, self.scope.market, decision.action)
                delivery_outcome = delivery.outcome.value
                if delivery.outcome is ReceiptOutcome.CONFIRMED_FILLED:
                    self._commit_cycle_state(
                        evaluation.next_strategy_state,
                        processed_candle_at,
                        delivery=delivery,
                    )
                    state_committed = True
                elif delivery.outcome not in {
                    ReceiptOutcome.UNRESOLVED,
                    ReceiptOutcome.BLOCKED,
                }:
                    self.cycle_checkpoints.mark_processed_without_state_commit(
                        self.scope,
                        processed_candle_at,
                    )
                    state_committed = False
                else:
                    state_committed = False

            if delivery is not None and delivery.outcome in {
                ReceiptOutcome.UNRESOLVED,
                ReceiptOutcome.BLOCKED,
            }:
                self.status.mark_cycle_error(
                    decision_action=decision.action.value,
                    delivery_outcome=delivery_outcome,
                )
            else:
                self.status.mark_cycle_success(
                    decision_action=decision.action.value,
                    delivery_outcome=delivery_outcome,
                )
            return RunnerCycleResult(
                evaluation=evaluation,
                state_committed=state_committed,
                delivery=delivery,
                launch_intent=self.launch_intent,
            )
        except RunnerStopRequested:
            raise
        except Exception:
            self.status.mark_cycle_error(
                decision_action=decision.action.value if decision is not None else None,
                delivery_outcome=delivery_outcome,
            )
            raise

    def _load_state(self) -> StrategyState:
        expected_schema = self.registered.manifest.state_schema_version
        if (
            self.launch_intent is LaunchIntent.EVALUATE_ONLY
            and not self.persist_evaluate_state
        ):
            path = self.state_store.path_for(self.scope)
            marker = self.state_store.marker_path_for(self.scope)
            if path.exists():
                return self.state_store.load(
                    self.scope,
                    expected_schema_version=expected_schema,
                )
            if marker.exists():
                return self.state_store.load_or_initialize(
                    self.scope,
                    expected_schema_version=expected_schema,
                    initial_state=self.initial_state,
                )
            return self.initial_state
        return self.state_store.load_or_initialize(
            self.scope,
            expected_schema_version=expected_schema,
            initial_state=self.initial_state,
        )

    def _commit(self, state: StrategyState) -> None:
        self.state_store.save(
            self.scope,
            state,
            expected_schema_version=self.registered.manifest.state_schema_version,
        )

    def _commit_cycle_state(
        self,
        state: StrategyState,
        closed_candle_at: datetime,
        *,
        delivery: SignalReceipt | None = None,
    ) -> None:
        self.cycle_checkpoints.prepare_state_commit(
            self.scope,
            closed_candle_at,
        )
        self._commit(state)
        if delivery is not None:
            if self.signal_port is None:
                raise CommonRunnerError(
                    "Core signal port disappeared before state acknowledgement"
                )
            self.signal_port.acknowledge_state_commit(delivery)
        self.cycle_checkpoints.complete_state_commit(
            self.scope,
            closed_candle_at,
        )


def _signal_command(
    scope: RuntimeScope,
    decision: Decision,
) -> CoreSignalCommand:
    wire_decision_at = _utc(
        decision.observed_candle_closed_at,
        "signal observed_candle_closed_at",
    ).replace(microsecond=0)
    return CoreSignalCommand(
        profile=scope.profile,
        execution_mode=scope.execution_mode,
        market=scope.market,
        action=decision.action,
        strategy_id=scope.strategy_id,
        strategy_version=scope.strategy_version,
        config_digest=scope.config_digest,
        timeframe=scope.timeframe,
        closed_candle_at=decision.observed_candle_closed_at,
        decision_at=wire_decision_at,
        reason_code=decision.reason_code.lower(),
    )


def _validate_receipt(
    receipt: object,
    expected_market: str,
    expected_action: DecisionAction,
) -> None:
    if not isinstance(receipt, SignalReceipt):
        raise CommonRunnerError("Core signal port returned an invalid receipt")
    if receipt.market != expected_market or receipt.action != expected_action.value:
        raise CommonRunnerError("Core signal receipt scope does not match the decision")
    if not isinstance(receipt.outcome, ReceiptOutcome):
        raise CommonRunnerError("Core signal receipt outcome is invalid")
    _utc(receipt.received_at, "receipt received_at")


def _utc(value: object, field: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timezone.utc.utcoffset(value)
    ):
        raise CommonRunnerError(f"{field} must be timezone-aware UTC")
    return value.astimezone(timezone.utc)


class _NeverStopToken:

    def is_stop_requested(self) -> bool:
        return False

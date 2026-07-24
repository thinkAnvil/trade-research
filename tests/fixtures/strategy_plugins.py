"""Valid and deliberately invalid StrategyPlugin API v1 fixtures."""

from __future__ import annotations

import os
import time

from strategy_api.v1 import (
    STRATEGY_PLUGIN_API_VERSION,
    Decision,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
    ExecutionPosition,
    StrategyState,
)


class AlwaysHoldStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        latest = request.market.candles[-1]
        return EvaluationResult(
            decision=Decision(
                action=DecisionAction.HOLD,
                reason_code="ALWAYS_HOLD",
                reason="fixture always holds",
                observed_candle_closed_at=latest.closed_at,
                observations={"close": latest.close},
            ),
            next_strategy_state=request.strategy_state,
        )


class CloseThresholdStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        latest = request.market.candles[-1]
        threshold = float(request.config.values["buy_above"])
        if request.execution.position is ExecutionPosition.FLAT and latest.close >= threshold:
            action = DecisionAction.BUY
            reason_code = "CLOSE_AT_OR_ABOVE_THRESHOLD"
            reason = "latest close reached the configured threshold"
        elif request.execution.position is ExecutionPosition.OPEN and latest.close < threshold:
            action = DecisionAction.SELL
            reason_code = "CLOSE_BELOW_THRESHOLD"
            reason = "latest close fell below the configured threshold"
        else:
            action = DecisionAction.HOLD
            reason_code = "THRESHOLD_NOT_CROSSED"
            reason = "threshold condition was not met"

        next_values = dict(request.strategy_state.values)
        next_values["evaluation_count"] = int(next_values.get("evaluation_count", 0)) + 1
        next_values["last_observed_candle"] = latest.closed_at.isoformat()
        return EvaluationResult(
            decision=Decision(
                action=action,
                reason_code=reason_code,
                reason=reason,
                observed_candle_closed_at=latest.closed_at,
                conviction=1.0,
                observations={"close": latest.close, "threshold": threshold},
            ),
            next_strategy_state=StrategyState(
                schema_version=request.strategy_state.schema_version,
                values=next_values,
            ),
        )


class InvalidActionStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        return EvaluationResult(
            decision=Decision(
                action="WAIT",  # type: ignore[arg-type]
                reason_code="INVALID_ACTION_FIXTURE",
                reason="deliberately invalid",
                observed_candle_closed_at=request.market.candles[-1].closed_at,
            ),
            next_strategy_state=request.strategy_state,
        )


class NanDecisionStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        return EvaluationResult(
            decision=Decision(
                action=DecisionAction.BUY,
                reason_code="NON_FINITE_FIXTURE",
                reason="deliberately invalid",
                observed_candle_closed_at=request.market.candles[-1].closed_at,
                conviction=float("nan"),
            ),
            next_strategy_state=request.strategy_state,
        )


class InputMutatingStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        request.config.values["buy_above"] = 0  # type: ignore[index]
        raise AssertionError("read-only mapping unexpectedly accepted mutation")


class NonDeterministicStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def __init__(self) -> None:
        self.calls = 0

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        self.calls += 1
        return EvaluationResult(
            decision=Decision(
                action=DecisionAction.HOLD,
                reason_code="CALL_COUNTER",
                reason=f"call {self.calls}",
                observed_candle_closed_at=request.market.candles[-1].closed_at,
                observations={"call": self.calls},
            ),
            next_strategy_state=request.strategy_state,
        )


class FileReadingStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        with open("/dev/null", encoding="utf-8") as stream:
            stream.read()
        return AlwaysHoldStrategy().evaluate(request)


class EnvironmentReadingStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        os.getenv("TRADECORE_SIGNAL_SECRET")
        return AlwaysHoldStrategy().evaluate(request)


class PidReadingStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        os.getpid()
        return AlwaysHoldStrategy().evaluate(request)


class ClockReadingStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        time.time()
        return AlwaysHoldStrategy().evaluate(request)


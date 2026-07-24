"""Deterministic test-only HOLD StrategyPlugin."""

from strategy_api.v1 import (
    STRATEGY_PLUGIN_API_VERSION,
    Decision,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
)


class FixtureHoldStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        latest = request.market.candles[-1]
        return EvaluationResult(
            decision=Decision(
                action=DecisionAction.HOLD,
                reason_code="FIXTURE_ALWAYS_HOLD",
                reason="test-only fixture always holds",
                observed_candle_closed_at=latest.closed_at,
            ),
            next_strategy_state=request.strategy_state,
        )

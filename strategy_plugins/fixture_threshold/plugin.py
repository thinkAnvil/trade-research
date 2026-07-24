"""Deterministic test-only threshold StrategyPlugin."""

from strategy_api.v1 import (
    STRATEGY_PLUGIN_API_VERSION,
    Decision,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
)


class FixtureThresholdStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        latest = request.market.candles[-1]
        buy_above = float(request.config.values["buy_above"])
        if latest.close >= buy_above:
            action = DecisionAction.BUY
            reason_code = "FIXTURE_THRESHOLD_REACHED"
            reason = "fixture close reached its configured threshold"
        else:
            action = DecisionAction.HOLD
            reason_code = "FIXTURE_THRESHOLD_NOT_REACHED"
            reason = "fixture close remains below its configured threshold"
        return EvaluationResult(
            decision=Decision(
                action=action,
                reason_code=reason_code,
                reason=reason,
                observed_candle_closed_at=latest.closed_at,
            ),
            next_strategy_state=request.strategy_state,
        )

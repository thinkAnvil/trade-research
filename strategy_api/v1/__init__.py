"""Version 1 of the pure Trade Research strategy plug-in API."""

from strategy_api.v1.errors import ContractViolationCode, StrategyContractError
from strategy_api.v1.model import (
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
from strategy_api.v1.protocol import StrategyPlugin
from strategy_api.v1.validation import (
    assert_deterministic,
    evaluate_checked,
    validate_request,
    validate_result,
    validate_strategy_config,
)

__all__ = [
    "STRATEGY_PLUGIN_API_VERSION",
    "ClosedCandle",
    "ContractViolationCode",
    "Decision",
    "DecisionAction",
    "EvaluationRequest",
    "EvaluationResult",
    "ExecutionPosition",
    "ExecutionSnapshot",
    "MarketContext",
    "StrategyConfig",
    "StrategyContractError",
    "StrategyPlugin",
    "StrategyState",
    "assert_deterministic",
    "evaluate_checked",
    "validate_request",
    "validate_result",
    "validate_strategy_config",
]

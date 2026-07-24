"""Stable failures raised when a strategy violates API v1."""

from __future__ import annotations

from enum import Enum


class ContractViolationCode(str, Enum):
    INVALID_PLUGIN = "INVALID_PLUGIN"
    UNSUPPORTED_API_VERSION = "UNSUPPORTED_API_VERSION"
    INVALID_REQUEST = "INVALID_REQUEST"
    INVALID_OUTPUT = "INVALID_OUTPUT"
    FORBIDDEN_STRATEGY_CONFIG = "FORBIDDEN_STRATEGY_CONFIG"
    FORBIDDEN_STRATEGY_STATE = "FORBIDDEN_STRATEGY_STATE"
    INPUT_MUTATION = "INPUT_MUTATION"
    NON_DETERMINISTIC = "NON_DETERMINISTIC"
    PLUGIN_EXCEPTION = "PLUGIN_EXCEPTION"


class StrategyContractError(ValueError):
    """A fail-closed contract violation with a machine-readable code."""

    def __init__(self, code: ContractViolationCode, message: str) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message


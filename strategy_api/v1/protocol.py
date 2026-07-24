"""The dependency-inverted port implemented by every strategy plug-in."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from strategy_api.v1.model import EvaluationRequest, EvaluationResult


@runtime_checkable
class StrategyPlugin(Protocol):
    """Pure strategy decision port.

    Implementations must not perform HTTP, DB or file I/O, read secrets or
    process state, sleep, or own order/fill state. All variable inputs must be
    supplied through ``EvaluationRequest``.
    """

    api_version: int

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        ...


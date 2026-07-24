"""Immutable values returned by the validated strategy catalog."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from strategy_api.v1 import (
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
    StrategyPlugin,
    assert_deterministic,
    evaluate_checked,
)
from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError


class LaunchIntent(str, Enum):
    EVALUATE_ONLY = "evaluate-only"
    CORE_DRYRUN = "core-dryrun"
    CORE_LIVE = "core-live"


@dataclass(frozen=True, slots=True)
class StrategyManifest:
    manifest_version: int
    api_version: int
    strategy_id: str
    strategy_version: str
    entrypoint: str
    state_schema_version: int
    supported_actions: tuple[DecisionAction, ...]
    required_columns: tuple[str, ...]
    live_allowed: bool
    test_only: bool
    config_schema: Mapping[str, object]
    source_path: Path


@dataclass(frozen=True, slots=True)
class ValidatedStrategyConfig:
    values: Mapping[str, object]
    canonical_json: str
    config_digest: str
    source_path: Path


@dataclass(frozen=True, slots=True)
class RegisteredStrategy:
    manifest: StrategyManifest
    config: ValidatedStrategyConfig
    plugin: StrategyPlugin

    def evaluate(
        self,
        request: EvaluationRequest,
        *,
        require_determinism: bool = False,
    ) -> EvaluationResult:
        """Evaluate through both the API contract and manifest action declaration."""

        result = (
            assert_deterministic(self.plugin, request)
            if require_determinism
            else evaluate_checked(self.plugin, request)
        )
        if result.decision.action not in self.manifest.supported_actions:
            raise StrategyCatalogError(
                CatalogErrorCode.UNDECLARED_ACTION,
                "strategy returned an action not declared by its manifest",
            )
        return result

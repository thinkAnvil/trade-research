"""Fail-fast discovery and validation for trusted local strategy plug-ins."""

from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError
from strategy_catalog.model import (
    LaunchIntent,
    RegisteredStrategy,
    StrategyManifest,
    ValidatedStrategyConfig,
)
from strategy_catalog.registry import StrategyRegistry

__all__ = [
    "CatalogErrorCode",
    "LaunchIntent",
    "RegisteredStrategy",
    "StrategyCatalogError",
    "StrategyManifest",
    "StrategyRegistry",
    "ValidatedStrategyConfig",
]

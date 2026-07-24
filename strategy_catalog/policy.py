"""Startup intent checks that run before a strategy can send anything."""

from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError
from strategy_catalog.model import LaunchIntent, StrategyManifest


def validate_launch_policy(manifest: StrategyManifest, intent: LaunchIntent) -> None:
    if manifest.test_only and intent is not LaunchIntent.EVALUATE_ONLY:
        raise StrategyCatalogError(
            CatalogErrorCode.SEND_FORBIDDEN,
            "test-only strategy cannot use a Core send intent",
        )
    if intent is LaunchIntent.CORE_LIVE and not manifest.live_allowed:
        raise StrategyCatalogError(
            CatalogErrorCode.SEND_FORBIDDEN,
            "strategy manifest does not allow Core live intent",
        )

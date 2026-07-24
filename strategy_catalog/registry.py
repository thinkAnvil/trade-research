"""Atomic registry construction from a trusted local package root."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from strategy_catalog.config import load_strategy_config
from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError
from strategy_catalog.loader import TrustedStrategyLoader
from strategy_catalog.manifest import load_manifest
from strategy_catalog.model import LaunchIntent, RegisteredStrategy
from strategy_catalog.policy import validate_launch_policy


class StrategyRegistry:
    _items: Mapping[str, RegisteredStrategy]

    def __init__(self) -> None:
        raise TypeError("use StrategyRegistry.from_trusted_root()")

    @classmethod
    def _from_validated(cls, items: Mapping[str, RegisteredStrategy]) -> "StrategyRegistry":
        registry = object.__new__(cls)
        registry._items = MappingProxyType(dict(items))
        return registry

    @classmethod
    def from_trusted_root(
        cls,
        trusted_root: Path,
        *,
        config_overrides: Mapping[str, Path] | None = None,
        active_strategy_id: str | None = None,
        intent: LaunchIntent = LaunchIntent.EVALUATE_ONLY,
    ) -> "StrategyRegistry":
        if not isinstance(intent, LaunchIntent):
            raise StrategyCatalogError(
                CatalogErrorCode.INVALID_LAUNCH_INTENT,
                "intent must be a LaunchIntent value",
            )
        root = trusted_root.resolve()
        if not root.is_dir() or not (root / "__init__.py").is_file():
            raise StrategyCatalogError(
                CatalogErrorCode.CATALOG_NOT_FOUND,
                "trusted strategy root must be a local Python package",
            )
        manifest_paths = sorted(root.glob("*/manifest.yaml"))
        if not manifest_paths:
            raise StrategyCatalogError(
                CatalogErrorCode.CATALOG_EMPTY,
                "trusted strategy root contains no manifest.yaml files",
            )

        for path in manifest_paths:
            _require_trusted_catalog_path(path, root)
        manifests = [load_manifest(path) for path in manifest_paths]
        by_id = {}
        for manifest in manifests:
            if manifest.strategy_id in by_id:
                raise StrategyCatalogError(
                    CatalogErrorCode.DUPLICATE_STRATEGY_ID,
                    f"duplicate strategy_id: {manifest.strategy_id}",
                )
            by_id[manifest.strategy_id] = manifest

        if active_strategy_id is not None:
            if not isinstance(active_strategy_id, str) or not active_strategy_id.strip():
                raise StrategyCatalogError(
                    CatalogErrorCode.UNKNOWN_STRATEGY,
                    "active strategy_id must be non-blank text",
                )
            try:
                active_manifest = by_id[active_strategy_id]
            except KeyError as exc:
                raise StrategyCatalogError(
                    CatalogErrorCode.UNKNOWN_STRATEGY,
                    f"unknown active strategy_id: {active_strategy_id}",
                ) from exc
            validate_launch_policy(active_manifest, intent)
        elif intent is not LaunchIntent.EVALUATE_ONLY:
            raise StrategyCatalogError(
                CatalogErrorCode.INVALID_LAUNCH_INTENT,
                "a Core send intent requires an explicit active_strategy_id",
            )

        overrides = dict(config_overrides or {})
        unknown_overrides = set(overrides) - set(by_id)
        if unknown_overrides:
            raise StrategyCatalogError(
                CatalogErrorCode.UNKNOWN_STRATEGY,
                f"config override targets unknown strategy: {sorted(unknown_overrides)}",
            )

        selected_ids = (
            tuple(by_id)
            if active_strategy_id is None
            else (active_strategy_id,)
        )
        if active_strategy_id is not None:
            inactive_overrides = set(overrides) - {active_strategy_id}
            if inactive_overrides:
                raise StrategyCatalogError(
                    CatalogErrorCode.CONFIG_INVALID,
                    "runtime config overrides may target only the active strategy",
                )

        validated_configs = {}
        for strategy_id in selected_ids:
            manifest = by_id[strategy_id]
            config_path = overrides.get(strategy_id, manifest.source_path.parent / "config.yaml")
            if not isinstance(config_path, Path):
                raise StrategyCatalogError(
                    CatalogErrorCode.CONFIG_INVALID,
                    "strategy config path must be pathlib.Path",
                )
            if strategy_id not in overrides:
                _require_within_default_config(config_path, manifest.source_path.parent)
            validated_configs[strategy_id] = load_strategy_config(manifest, config_path)

        loader = TrustedStrategyLoader(root)
        loaded = {
            strategy_id: RegisteredStrategy(
                manifest=by_id[strategy_id],
                config=validated_configs[strategy_id],
                plugin=loader.load(by_id[strategy_id]),
            )
            for strategy_id in selected_ids
        }
        return cls._from_validated(loaded)

    def get(self, strategy_id: str) -> RegisteredStrategy:
        try:
            return self._items[strategy_id]
        except KeyError as exc:
            raise StrategyCatalogError(
                CatalogErrorCode.UNKNOWN_STRATEGY,
                f"unknown strategy_id: {strategy_id}",
            ) from exc

    def strategy_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._items))


def _require_trusted_catalog_path(path: Path, trusted_root: Path) -> None:
    try:
        path.resolve().relative_to(trusted_root)
    except ValueError as exc:
        raise StrategyCatalogError(
            CatalogErrorCode.UNTRUSTED_PACKAGE,
            "strategy manifest leaves the trusted local package root",
        ) from exc


def _require_within_default_config(config_path: Path, package_dir: Path) -> None:
    try:
        config_path.resolve().relative_to(package_dir.resolve())
    except ValueError as exc:
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_INVALID,
            "default config path leaves its trusted strategy package",
        ) from exc

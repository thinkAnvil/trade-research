"""Behavior config schema validation and canonical SHA-256 identity."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from pathlib import Path

from jsonschema import Draft202012Validator

from strategy_api.v1 import StrategyConfig, StrategyContractError, validate_strategy_config
from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError
from strategy_catalog.model import StrategyManifest, ValidatedStrategyConfig
from strategy_catalog.yaml_loader import load_yaml_mapping


CONFIG_DIGEST_ALGORITHM = "sha256"


def load_strategy_config(
    manifest: StrategyManifest,
    path: Path,
) -> ValidatedStrategyConfig:
    raw = load_yaml_mapping(
        path,
        missing_code=CatalogErrorCode.CONFIG_NOT_FOUND,
        description="strategy behavior config",
    )
    schema = _thaw(manifest.config_schema)
    validator = Draft202012Validator(schema)
    errors = sorted(
        validator.iter_errors(raw),
        key=lambda error: (
            tuple(str(item) for item in error.absolute_path),
            tuple(str(item) for item in error.absolute_schema_path),
        ),
    )
    if errors:
        error = errors[0]
        field = ".".join(str(item) for item in error.absolute_path) or "<root>"
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_INVALID,
            f"behavior config failed {error.validator} validation at {field}",
        )

    try:
        behavior_config = StrategyConfig(raw)
        validate_strategy_config(behavior_config)
    except (StrategyContractError, TypeError, ValueError) as exc:
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_INVALID,
            "behavior config violates the StrategyPlugin API boundary",
        ) from exc

    canonical_value = _canonicalize(behavior_config.values)
    try:
        canonical_json = json.dumps(
            canonical_value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_INVALID,
            "behavior config cannot be canonicalized as JSON",
        ) from exc
    digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    return ValidatedStrategyConfig(
        values=behavior_config.values,
        canonical_json=canonical_json,
        config_digest=f"{CONFIG_DIGEST_ALGORITHM}:{digest}",
        source_path=path.resolve(),
    )


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _thaw(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw(child) for child in value]
    return value


def _canonicalize(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _canonicalize(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [_canonicalize(child) for child in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite behavior config cannot be canonicalized")
        if value == 0 or value.is_integer():
            return int(value)
    return value

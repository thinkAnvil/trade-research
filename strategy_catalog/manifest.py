"""Parsing and strict validation of strategy manifest version 1."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import NoReturn

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from strategy_api.v1 import (
    STRATEGY_PLUGIN_API_VERSION,
    DecisionAction,
    StrategyConfig,
    StrategyContractError,
    validate_strategy_config,
)
from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError
from strategy_catalog.model import StrategyManifest
from strategy_catalog.yaml_loader import load_yaml_mapping


STRATEGY_MANIFEST_VERSION = 1
_STRATEGY_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9]\d*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    rf"(?:-{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*)?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_ENTRYPOINT = re.compile(
    r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*$",
    re.ASCII,
)
_CANDLE_COLUMNS = frozenset({
    "opened_at", "closed_at", "open", "high", "low", "close", "volume",
})
_FIELDS = frozenset({
    "manifest_version",
    "api_version",
    "strategy_id",
    "strategy_version",
    "entrypoint",
    "state_schema_version",
    "supported_actions",
    "required_columns",
    "live_allowed",
    "test_only",
    "config_schema",
})
_SCHEMA_KEYWORDS = frozenset({
    "$schema",
    "type",
    "additionalProperties",
    "properties",
    "required",
    "items",
    "enum",
    "const",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "allOf",
    "anyOf",
    "oneOf",
    "not",
    "description",
    "title",
})


def load_manifest(path: Path) -> StrategyManifest:
    raw = load_yaml_mapping(
        path,
        missing_code=CatalogErrorCode.MANIFEST_INVALID,
        description="strategy manifest",
    )
    missing = _FIELDS - set(raw)
    unknown = set(raw) - _FIELDS
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing fields: {sorted(missing)}")
        if unknown:
            details.append(f"unknown fields: {sorted(unknown)}")
        _fail("; ".join(details))

    manifest_version = _positive_int(raw["manifest_version"], "manifest_version")
    if manifest_version != STRATEGY_MANIFEST_VERSION:
        raise StrategyCatalogError(
            CatalogErrorCode.UNSUPPORTED_MANIFEST_VERSION,
            f"manifest version must be {STRATEGY_MANIFEST_VERSION}",
        )

    api_version = _positive_int(raw["api_version"], "api_version")
    if api_version != STRATEGY_PLUGIN_API_VERSION:
        raise StrategyCatalogError(
            CatalogErrorCode.UNSUPPORTED_API_VERSION,
            f"strategy API version must be {STRATEGY_PLUGIN_API_VERSION}",
        )

    strategy_id = _string(raw["strategy_id"], "strategy_id")
    if not _STRATEGY_ID.fullmatch(strategy_id):
        _fail("strategy_id must be lower snake_case with at most 64 characters")

    strategy_version = _string(raw["strategy_version"], "strategy_version")
    if not _SEMVER.fullmatch(strategy_version):
        _fail("strategy_version must be Semantic Versioning text")

    entrypoint = _string(raw["entrypoint"], "entrypoint")
    if not _ENTRYPOINT.fullmatch(entrypoint):
        raise StrategyCatalogError(
            CatalogErrorCode.ENTRYPOINT_INVALID,
            "entrypoint must use package.module:ClassName syntax",
        )

    state_schema_version = _positive_int(
        raw["state_schema_version"], "state_schema_version",
    )
    supported_actions = _actions(raw["supported_actions"])
    required_columns = _columns(raw["required_columns"])

    live_allowed = _boolean(raw["live_allowed"], "live_allowed")
    test_only = _boolean(raw["test_only"], "test_only")
    if test_only and live_allowed:
        _fail("test-only strategies cannot declare live_allowed=true")

    schema = _config_schema(raw["config_schema"])
    return StrategyManifest(
        manifest_version=manifest_version,
        api_version=api_version,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        entrypoint=entrypoint,
        state_schema_version=state_schema_version,
        supported_actions=supported_actions,
        required_columns=required_columns,
        live_allowed=live_allowed,
        test_only=test_only,
        config_schema=_freeze_mapping(schema),
        source_path=path.resolve(),
    )


def _actions(value: object) -> tuple[DecisionAction, ...]:
    items = _string_list(value, "supported_actions")
    try:
        actions = tuple(DecisionAction(item) for item in items)
    except ValueError:
        _fail("supported_actions contains an unknown action")
    if len(set(actions)) != len(actions):
        _fail("supported_actions contains a duplicate action")
    return actions


def _columns(value: object) -> tuple[str, ...]:
    columns = _string_list(value, "required_columns")
    if len(set(columns)) != len(columns):
        _fail("required_columns contains a duplicate column")
    unknown = set(columns) - _CANDLE_COLUMNS
    if unknown:
        _fail(f"required_columns contains unsupported API v1 columns: {sorted(unknown)}")
    return columns


def _config_schema(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema must be a string-keyed JSON Schema mapping",
        )
    if _contains_reference(value):
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "external and dynamic schema references are not allowed",
        )
    try:
        Draft202012Validator.check_schema(value)
    except SchemaError as exc:
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema is not valid JSON Schema 2020-12",
        ) from exc
    if value.get("type") != "object":
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema root type must be object",
        )
    if value.get("additionalProperties") is not False:
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema must set additionalProperties=false",
        )
    properties = value.get("properties")
    if not isinstance(properties, dict):
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema properties must be a mapping",
        )
    required = value.get("required", [])
    if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema required must be a string list",
        )
    if len(set(required)) != len(required) or not set(required).issubset(properties):
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema required fields must be unique declared properties",
        )
    _validate_schema_node(value)
    return value


def _validate_schema_node(schema: object, path: str = "config_schema") -> None:
    if not isinstance(schema, Mapping):
        _schema_fail(f"{path} must use an explicit mapping schema")
    unknown = set(schema) - _SCHEMA_KEYWORDS
    if unknown:
        _schema_fail(f"{path} contains unsupported or misspelled keywords: {sorted(unknown)}")

    declared_type = schema.get("type")
    declared_types = (
        set(declared_type)
        if isinstance(declared_type, list)
        else {declared_type} if isinstance(declared_type, str) else set()
    )
    is_object = "object" in declared_types or "properties" in schema
    if is_object:
        if "object" not in declared_types:
            _schema_fail(f"{path} with properties must declare type=object")
        if schema.get("additionalProperties") is not False:
            _schema_fail(f"{path} object must set additionalProperties=false")
        properties = schema.get("properties")
        if not isinstance(properties, Mapping):
            _schema_fail(f"{path} object properties must be a mapping")
        required = schema.get("required", [])
        if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
            _schema_fail(f"{path} required must be a string list")
        if len(set(required)) != len(required) or not set(required).issubset(properties):
            _schema_fail(f"{path} required fields must be unique declared properties")
        for name, child in properties.items():
            if not isinstance(name, str) or not name.strip():
                _schema_fail(f"{path} property names must be non-blank strings")
            _reject_platform_schema_field(name)
            _validate_schema_node(child, f"{path}.properties.{name}")
    elif "additionalProperties" in schema or "properties" in schema or "required" in schema:
        _schema_fail(f"{path} uses object keywords without type=object")

    if "array" in declared_types and "items" not in schema:
        _schema_fail(f"{path} array must declare an items schema")
    if "items" in schema:
        _validate_schema_node(schema["items"], f"{path}.items")

    for keyword in ("allOf", "anyOf", "oneOf"):
        if keyword in schema:
            children = schema[keyword]
            if not isinstance(children, list) or not children:
                _schema_fail(f"{path}.{keyword} must be a non-empty schema list")
            for index, child in enumerate(children):
                _validate_schema_node(child, f"{path}.{keyword}[{index}]")
    if "not" in schema:
        _validate_schema_node(schema["not"], f"{path}.not")


def _reject_platform_schema_field(name: str) -> None:
    try:
        validate_strategy_config(StrategyConfig({name: None}))
    except StrategyContractError as exc:
        raise StrategyCatalogError(
            CatalogErrorCode.CONFIG_SCHEMA_INVALID,
            "config_schema declares a platform-owned or secret field",
        ) from exc


def _schema_fail(message: str) -> NoReturn:
    raise StrategyCatalogError(CatalogErrorCode.CONFIG_SCHEMA_INVALID, message)


def _contains_reference(value: object) -> bool:
    if isinstance(value, Mapping):
        if "$ref" in value or "$dynamicRef" in value:
            return True
        return any(_contains_reference(child) for child in value.values())
    if isinstance(value, list):
        return any(_contains_reference(child) for child in value)
    return False


def _freeze_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    return MappingProxyType({key: _freeze_value(child) for key, child in value.items()})


def _freeze_value(value: object) -> object:
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, list):
        return tuple(_freeze_value(child) for child in value)
    return value


def _positive_int(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        _fail(f"{field} must be a positive integer")
    return value


def _boolean(value: object, field: str) -> bool:
    if type(value) is not bool:
        _fail(f"{field} must be boolean")
    return value


def _string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        _fail(f"{field} must be non-blank trimmed text")
    return value


def _string_list(value: object, field: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or not value:
        _fail(f"{field} must be a non-empty string list")
    return tuple(_string(item, field) for item in value)


def _fail(message: str) -> NoReturn:
    raise StrategyCatalogError(CatalogErrorCode.MANIFEST_INVALID, message)

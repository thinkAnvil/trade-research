"""Stable, non-secret failure codes for strategy catalog validation."""

from __future__ import annotations

from enum import Enum


class CatalogErrorCode(str, Enum):
    CATALOG_NOT_FOUND = "CATALOG_NOT_FOUND"
    CATALOG_EMPTY = "CATALOG_EMPTY"
    YAML_INVALID = "YAML_INVALID"
    YAML_DUPLICATE_KEY = "YAML_DUPLICATE_KEY"
    MANIFEST_INVALID = "MANIFEST_INVALID"
    UNSUPPORTED_MANIFEST_VERSION = "UNSUPPORTED_MANIFEST_VERSION"
    UNSUPPORTED_API_VERSION = "UNSUPPORTED_API_VERSION"
    DUPLICATE_STRATEGY_ID = "DUPLICATE_STRATEGY_ID"
    UNKNOWN_STRATEGY = "UNKNOWN_STRATEGY"
    INVALID_LAUNCH_INTENT = "INVALID_LAUNCH_INTENT"
    UNTRUSTED_PACKAGE = "UNTRUSTED_PACKAGE"
    CONFIG_NOT_FOUND = "CONFIG_NOT_FOUND"
    CONFIG_SCHEMA_INVALID = "CONFIG_SCHEMA_INVALID"
    CONFIG_INVALID = "CONFIG_INVALID"
    ENTRYPOINT_INVALID = "ENTRYPOINT_INVALID"
    UNTRUSTED_ENTRYPOINT = "UNTRUSTED_ENTRYPOINT"
    ENTRYPOINT_LOAD_FAILED = "ENTRYPOINT_LOAD_FAILED"
    PLUGIN_CONTRACT_INVALID = "PLUGIN_CONTRACT_INVALID"
    SEND_FORBIDDEN = "SEND_FORBIDDEN"
    UNDECLARED_ACTION = "UNDECLARED_ACTION"


class StrategyCatalogError(ValueError):
    """A fail-closed catalog error with a machine-readable code."""

    def __init__(self, code: CatalogErrorCode, message: str) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message

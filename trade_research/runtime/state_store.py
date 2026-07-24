"""Atomic, strategy-scoped StrategyState persistence."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from strategy_api.v1 import StrategyState
from trade_research.runtime.atomic_json import (
    AtomicJsonError,
    read_json_object,
    require_exact_fields,
    write_json_atomic,
)
from trade_research.runtime.namespace import RuntimeScope


STRATEGY_STATE_DOCUMENT_VERSION = 1
_DOCUMENT_FIELDS = frozenset({"schema_version", "namespace", "strategy_state"})
_NAMESPACE_FIELDS = frozenset({
    "kind",
    "profile",
    "market",
    "execution_mode",
    "strategy_id",
    "strategy_version",
    "config_digest",
    "timeframe",
})
_STATE_FIELDS = frozenset({"schema_version", "values"})
_MARKER_FIELDS = frozenset({"schema_version", "namespace"})
_EXECUTION_OWNED_STATE_KEYS = frozenset({
    "position",
    "positionafter",
    "entryprice",
    "averageentryprice",
    "entrytime",
    "openedat",
    "stopprice",
    "orderid",
    "orderstatus",
    "fillstatus",
    "executedvolume",
    "remainingvolume",
    "clientidentifier",
    "deliveryid",
    "executionmode",
    "dryrun",
    "reconciliationrequired",
})


class StrategyStateStoreError(RuntimeError):
    """Strategy state is absent after initialization or violates its contract."""


class StrategyStateStore:

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def path_for(self, scope: RuntimeScope) -> Path:
        return scope.strategy_state_path(self.root)

    def marker_path_for(self, scope: RuntimeScope) -> Path:
        return self.path_for(scope).with_name(".initialized.json")

    def load_or_initialize(
        self,
        scope: RuntimeScope,
        *,
        expected_schema_version: int,
        initial_state: StrategyState | None = None,
    ) -> StrategyState:
        _require_schema_version(expected_schema_version)
        path = self.path_for(scope)
        marker = self.marker_path_for(scope)

        if marker.exists():
            self._read_marker(scope)
            if not path.exists():
                raise StrategyStateStoreError(
                    f"strategy state is missing after initialization: {path}"
                )
            return self.load(scope, expected_schema_version=expected_schema_version)

        if path.exists():
            state = self.load(scope, expected_schema_version=expected_schema_version)
            self._write_marker(scope)
            return state

        state = initial_state or StrategyState(expected_schema_version, {})
        self.save(scope, state, expected_schema_version=expected_schema_version)
        return state

    def load(
        self,
        scope: RuntimeScope,
        *,
        expected_schema_version: int,
    ) -> StrategyState:
        _require_schema_version(expected_schema_version)
        path = self.path_for(scope)
        if not path.exists():
            raise StrategyStateStoreError(f"strategy state does not exist: {path}")
        marker = self.marker_path_for(scope)
        if marker.exists():
            self._read_marker(scope)
        try:
            raw = read_json_object(path, description="strategy state")
            require_exact_fields(raw, _DOCUMENT_FIELDS, description="strategy state")
            if raw["schema_version"] != STRATEGY_STATE_DOCUMENT_VERSION:
                raise AtomicJsonError("strategy state document schema is unsupported")
            _require_namespace(raw["namespace"], scope, "strategy state")

            state_raw = raw["strategy_state"]
            if not isinstance(state_raw, Mapping):
                raise AtomicJsonError("strategy_state must be an object")
            require_exact_fields(state_raw, _STATE_FIELDS, description="strategy_state")
            state_schema = state_raw["schema_version"]
            if type(state_schema) is not int or state_schema != expected_schema_version:
                raise AtomicJsonError("strategy state schema does not match the manifest")
            values = state_raw["values"]
            if not isinstance(values, Mapping):
                raise AtomicJsonError("strategy state values must be an object")
            _reject_execution_owned_values(values)
            return StrategyState(schema_version=state_schema, values=values)
        except (AtomicJsonError, TypeError, ValueError) as exc:
            raise StrategyStateStoreError(f"strategy state contract failed: {path}") from exc

    def save(
        self,
        scope: RuntimeScope,
        state: StrategyState,
        *,
        expected_schema_version: int,
    ) -> None:
        _require_schema_version(expected_schema_version)
        if not isinstance(state, StrategyState):
            raise StrategyStateStoreError("state must be StrategyState")
        if state.schema_version != expected_schema_version:
            raise StrategyStateStoreError("strategy state schema does not match the manifest")
        try:
            _reject_execution_owned_values(state.values)
        except AtomicJsonError as exc:
            raise StrategyStateStoreError(
                "execution-owned fields are forbidden in strategy state"
            ) from exc

        marker = self.marker_path_for(scope)
        if marker.exists():
            self._read_marker(scope)

        payload = {
            "schema_version": STRATEGY_STATE_DOCUMENT_VERSION,
            "namespace": scope.state_namespace(),
            "strategy_state": {
                "schema_version": state.schema_version,
                "values": state.values,
            },
        }
        try:
            write_json_atomic(
                self.path_for(scope),
                payload,
                description="strategy state",
            )
            if not marker.exists():
                self._write_marker(scope)
        except AtomicJsonError as exc:
            raise StrategyStateStoreError("strategy state could not be committed") from exc

    def _read_marker(self, scope: RuntimeScope) -> None:
        marker = self.marker_path_for(scope)
        try:
            raw = read_json_object(marker, description="strategy state marker")
            require_exact_fields(raw, _MARKER_FIELDS, description="strategy state marker")
            if raw["schema_version"] != STRATEGY_STATE_DOCUMENT_VERSION:
                raise AtomicJsonError("strategy state marker schema is unsupported")
            _require_namespace(raw["namespace"], scope, "strategy state marker")
        except AtomicJsonError as exc:
            raise StrategyStateStoreError(
                f"strategy state initialization marker is invalid: {marker}"
            ) from exc

    def _write_marker(self, scope: RuntimeScope) -> None:
        try:
            write_json_atomic(
                self.marker_path_for(scope),
                {
                    "schema_version": STRATEGY_STATE_DOCUMENT_VERSION,
                    "namespace": scope.state_namespace(),
                },
                description="strategy state marker",
            )
        except AtomicJsonError as exc:
            raise StrategyStateStoreError(
                "strategy state initialization marker could not be committed"
            ) from exc


def _require_namespace(value: object, scope: RuntimeScope, description: str) -> None:
    if not isinstance(value, Mapping):
        raise AtomicJsonError(f"{description} namespace must be an object")
    require_exact_fields(value, _NAMESPACE_FIELDS, description=f"{description} namespace")
    if dict(value) != scope.state_namespace():
        raise AtomicJsonError(f"{description} namespace does not match the runtime scope")


def _require_schema_version(value: object) -> None:
    if type(value) is not int or value < 1:
        raise StrategyStateStoreError("expected state schema version must be positive")


def _reject_execution_owned_values(value: object, path: str = "state") -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", key.lower())
            if normalized in _EXECUTION_OWNED_STATE_KEYS:
                raise AtomicJsonError(f"execution-owned strategy state field: {path}.{key}")
            _reject_execution_owned_values(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _reject_execution_owned_values(child, f"{path}[{index}]")

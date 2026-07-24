"""Immutable data transfer objects for the pure StrategyPlugin API v1."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import TypeAlias


STRATEGY_PLUGIN_API_VERSION = 1

JsonScalar: TypeAlias = str | int | float | bool | None
JsonValue: TypeAlias = JsonScalar | Mapping[str, "JsonValue"] | tuple["JsonValue", ...]


class DecisionAction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


class ExecutionPosition(str, Enum):
    FLAT = "FLAT"
    OPEN = "OPEN"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class ClosedCandle:
    opened_at: datetime
    closed_at: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @classmethod
    def from_mapping(cls, row: Mapping[str, object]) -> "ClosedCandle":
        required = {
            "opened_at", "closed_at", "open", "high", "low", "close", "volume",
        }
        missing = required - set(row)
        if missing:
            raise ValueError(f"closed candle fields are missing: {sorted(missing)}")
        return cls(
            opened_at=row["opened_at"],  # type: ignore[arg-type]
            closed_at=row["closed_at"],  # type: ignore[arg-type]
            open=row["open"],  # type: ignore[arg-type]
            high=row["high"],  # type: ignore[arg-type]
            low=row["low"],  # type: ignore[arg-type]
            close=row["close"],  # type: ignore[arg-type]
            volume=row["volume"],  # type: ignore[arg-type]
        )


@dataclass(frozen=True, slots=True)
class MarketContext:
    market: str
    timeframe: str
    candles: tuple[ClosedCandle, ...]
    source: str
    fetched_at: datetime
    evaluated_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "candles", tuple(self.candles))


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    position: ExecutionPosition
    as_of: datetime
    average_entry_price: float | None = None
    opened_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class StrategyState:
    schema_version: int
    values: Mapping[str, JsonValue]

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", _freeze_mapping(self.values))


@dataclass(frozen=True, slots=True)
class StrategyConfig:
    values: Mapping[str, JsonValue]

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", _freeze_mapping(self.values))


@dataclass(frozen=True, slots=True)
class EvaluationRequest:
    market: MarketContext
    execution: ExecutionSnapshot
    strategy_state: StrategyState
    config: StrategyConfig


@dataclass(frozen=True, slots=True)
class Decision:
    action: DecisionAction
    reason_code: str
    reason: str
    observed_candle_closed_at: datetime
    conviction: float | None = None
    observations: Mapping[str, JsonValue] = MappingProxyType({})

    def __post_init__(self) -> None:
        object.__setattr__(self, "observations", _freeze_mapping(self.observations))


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    decision: Decision
    next_strategy_state: StrategyState


def _freeze_mapping(values: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    if not isinstance(values, Mapping):
        raise TypeError("strategy data must be a mapping")
    keys = list(values)
    if any(not isinstance(key, str) or not key.strip() for key in keys):
        raise ValueError("strategy data keys must be non-empty strings")
    frozen: dict[str, JsonValue] = {}
    for key in sorted(keys):
        frozen[key] = _freeze_json(values[key])
    return MappingProxyType(frozen)


def _freeze_json(value: JsonValue) -> JsonValue:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("strategy data cannot contain NaN or Infinity")
        return value
    if isinstance(value, Mapping):
        return _freeze_mapping(value)
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item) for item in value)
    raise TypeError(f"strategy data is not JSON-compatible: {type(value).__name__}")


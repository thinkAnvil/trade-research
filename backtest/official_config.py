"""Strict, versioned configuration for the official historical backtest CLI."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from strategy_api.v1 import StrategyState
from strategy_catalog.errors import CatalogErrorCode, StrategyCatalogError
from strategy_catalog.yaml_loader import load_yaml_mapping
from trade_research.paper_trading import (
    FeeRateSource,
    HistoricalFillPolicy,
    HistoricalGrossMarkPolicy,
    LiquidationMarkPolicy,
    MddEquityBasis,
    UnclosedPositionPolicy,
)

from .metrics import (
    BUY_AND_HOLD_POLICY_VERSION,
    EXPOSURE_POLICY_VERSION,
    METRIC_FORMULA_VERSION,
    TOTAL_RETURN_EQUITY_BASIS,
    TRADE_PNL_POLICY_VERSION,
)
from .plugin_runner import (
    ACCOUNTING_CONTRACT_VERSION,
    RUNNER_MODEL_VERSION,
    SimulationAssumptions,
)


BACKTEST_CONFIG_SCHEMA_VERSION = 1
ARTIFACT_SCHEMA_VERSION = 1
DATA_FORMAT = "UPBIT_KST_OPEN_CSV_V1"
GAP_POLICY = "REJECT_GAPS_V1"
SIZING_POLICY = "FIXED_QUOTE_NOTIONAL"
SLIPPAGE_POLICY = "DIRECTIONAL_BPS_BUY_PLUS_SELL_MINUS_V1"
_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
_MARKET_PATTERN = re.compile(r"[A-Z0-9]+-[A-Z0-9]+")
_ZERO = Decimal("0")


class BacktestConfigError(ValueError):
    """Stable validation failure raised before strategy code is loaded."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class CandleDataConfig:
    format: str
    path: Path
    configured_path: str
    revision: str
    gap_policy: str


@dataclass(frozen=True, slots=True)
class StrategyBacktestConfig:
    strategy_id: str
    strategy_version: str
    config_path: Path
    configured_config_path: str
    config_revision: str
    initial_state: StrategyState


@dataclass(frozen=True, slots=True)
class OfficialBacktestConfig:
    source_path: Path
    source_revision: str
    effective_config_revision: str
    effective_config: Mapping[str, object]
    schema_version: int
    artifact_schema_version: int
    market: str
    timeframe: str
    candle_window: int
    data: CandleDataConfig
    strategy: StrategyBacktestConfig
    assumptions: SimulationAssumptions

    @classmethod
    def load(cls, path: Path) -> "OfficialBacktestConfig":
        if not isinstance(path, Path):
            raise BacktestConfigError("CONFIG_PATH_INVALID", "config path must be pathlib.Path")
        resolved = path.resolve()
        try:
            raw = load_yaml_mapping(
                resolved,
                missing_code=CatalogErrorCode.CONFIG_NOT_FOUND,
                description="official backtest config",
            )
        except StrategyCatalogError as exc:
            raise BacktestConfigError(exc.code.value, exc.message) from exc

        _exact_fields(
            raw,
            "<root>",
            {
                "schema_version",
                "artifact_schema_version",
                "market",
                "timeframe",
                "candle_window",
                "data",
                "strategy",
                "accounting",
                "execution_model",
                "performance_model",
            },
        )
        schema_version = _integer(raw["schema_version"], "schema_version", minimum=1)
        _expected(
            schema_version,
            BACKTEST_CONFIG_SCHEMA_VERSION,
            "schema_version",
        )
        artifact_schema_version = _integer(
            raw["artifact_schema_version"],
            "artifact_schema_version",
            minimum=1,
        )
        _expected(
            artifact_schema_version,
            ARTIFACT_SCHEMA_VERSION,
            "artifact_schema_version",
        )

        market = _text(raw["market"], "market")
        if not _MARKET_PATTERN.fullmatch(market):
            raise BacktestConfigError(
                "FIELD_INVALID",
                "market must be canonical uppercase QUOTE-BASE text",
            )
        timeframe = _text(raw["timeframe"], "timeframe")
        candle_window = _integer(
            raw["candle_window"],
            "candle_window",
            minimum=1,
        )

        data = _parse_data(raw["data"], resolved.parent)
        strategy = _parse_strategy(raw["strategy"], resolved.parent)
        assumptions = _parse_models(
            raw["accounting"],
            raw["execution_model"],
            raw["performance_model"],
        )

        source_bytes = resolved.read_bytes()
        source_revision = _sha256(source_bytes)
        effective_value = _json_value(raw, "<root>")
        effective_bytes = json.dumps(
            effective_value,
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        effective_revision = _sha256(effective_bytes)
        return cls(
            source_path=resolved,
            source_revision=source_revision,
            effective_config_revision=effective_revision,
            effective_config=effective_value,
            schema_version=schema_version,
            artifact_schema_version=artifact_schema_version,
            market=market,
            timeframe=timeframe,
            candle_window=candle_window,
            data=data,
            strategy=strategy,
            assumptions=assumptions,
        )


def _parse_data(value: object, base: Path) -> CandleDataConfig:
    raw = _mapping(value, "data")
    _exact_fields(raw, "data", {"format", "path", "revision", "gap_policy"})
    data_format = _text(raw["format"], "data.format")
    _expected(data_format, DATA_FORMAT, "data.format")
    configured_path = _text(raw["path"], "data.path")
    revision = _digest(raw["revision"], "data.revision")
    gap_policy = _text(raw["gap_policy"], "data.gap_policy")
    _expected(gap_policy, GAP_POLICY, "data.gap_policy")
    return CandleDataConfig(
        format=data_format,
        path=(base / configured_path).resolve(),
        configured_path=configured_path,
        revision=revision,
        gap_policy=gap_policy,
    )


def _parse_strategy(value: object, base: Path) -> StrategyBacktestConfig:
    raw = _mapping(value, "strategy")
    _exact_fields(
        raw,
        "strategy",
        {
            "strategy_id",
            "strategy_version",
            "config_path",
            "config_revision",
            "initial_state",
        },
    )
    initial = _mapping(raw["initial_state"], "strategy.initial_state")
    _exact_fields(
        initial,
        "strategy.initial_state",
        {"schema_version", "values"},
    )
    state_schema_version = _integer(
        initial["schema_version"],
        "strategy.initial_state.schema_version",
        minimum=1,
    )
    state_values = _mapping(
        initial["values"],
        "strategy.initial_state.values",
    )
    try:
        state = StrategyState(state_schema_version, state_values)
        _json_value(state_values, "strategy.initial_state.values")
    except (TypeError, ValueError) as exc:
        raise BacktestConfigError(
            "FIELD_INVALID",
            "strategy.initial_state violates the StrategyPlugin JSON boundary",
        ) from exc

    configured_config_path = _text(
        raw["config_path"],
        "strategy.config_path",
    )
    return StrategyBacktestConfig(
        strategy_id=_text(raw["strategy_id"], "strategy.strategy_id"),
        strategy_version=_text(
            raw["strategy_version"],
            "strategy.strategy_version",
        ),
        config_path=(base / configured_config_path).resolve(),
        configured_config_path=configured_config_path,
        config_revision=_digest(
            raw["config_revision"],
            "strategy.config_revision",
        ),
        initial_state=state,
    )


def _parse_models(
    accounting_value: object,
    execution_value: object,
    performance_value: object,
) -> SimulationAssumptions:
    accounting = _mapping(accounting_value, "accounting")
    _exact_fields(
        accounting,
        "accounting",
        {
            "initial_cash_krw",
            "buy_order_notional_krw",
            "min_order_notional_krw",
            "bid_fee_rate",
            "ask_fee_rate",
            "fee_rate_source",
            "volume_quantum",
            "sizing_policy",
        },
    )
    sizing_policy = _text(accounting["sizing_policy"], "accounting.sizing_policy")
    _expected(sizing_policy, SIZING_POLICY, "accounting.sizing_policy")
    fee_rate_source = _enum(
        FeeRateSource,
        accounting["fee_rate_source"],
        "accounting.fee_rate_source",
    )

    execution = _mapping(execution_value, "execution_model")
    _exact_fields(
        execution,
        "execution_model",
        {
            "slippage_bps",
            "slippage_policy",
            "fill_policy",
            "unclosed_position_policy",
        },
    )
    slippage_policy = _text(
        execution["slippage_policy"],
        "execution_model.slippage_policy",
    )
    _expected(slippage_policy, SLIPPAGE_POLICY, "execution_model.slippage_policy")
    slippage_decimal = _decimal_text(
        execution["slippage_bps"],
        "execution_model.slippage_bps",
        positive=False,
    )
    if slippage_decimal >= Decimal("10000"):
        raise BacktestConfigError(
            "FIELD_INVALID",
            "execution_model.slippage_bps must be less than 10000",
        )
    slippage_bps = float(slippage_decimal)
    if not math.isfinite(slippage_bps) or Decimal(str(slippage_bps)) != slippage_decimal:
        raise BacktestConfigError(
            "FIELD_INVALID",
            "execution_model.slippage_bps is not exactly representable by the runner",
        )

    performance = _mapping(performance_value, "performance_model")
    _exact_fields(
        performance,
        "performance_model",
        {
            "runner_model_version",
            "accounting_contract_version",
            "metric_formula_version",
            "total_return_equity_basis",
            "gross_mark_policy",
            "liquidation_mark_policy",
            "mdd_equity_basis",
            "exposure_policy_version",
            "trade_pnl_policy_version",
            "benchmark_policy_version",
        },
    )
    expected_versions: dict[str, str] = {
        "runner_model_version": RUNNER_MODEL_VERSION,
        "accounting_contract_version": ACCOUNTING_CONTRACT_VERSION,
        "metric_formula_version": METRIC_FORMULA_VERSION,
        "total_return_equity_basis": TOTAL_RETURN_EQUITY_BASIS,
        "liquidation_mark_policy": (
            LiquidationMarkPolicy.ESTIMATED_SELL_FILL_NET_ASK_FEE_V1.value
        ),
        "mdd_equity_basis": MddEquityBasis.LIQUIDATION_EQUITY_V1.value,
        "exposure_policy_version": EXPOSURE_POLICY_VERSION,
        "trade_pnl_policy_version": TRADE_PNL_POLICY_VERSION,
        "benchmark_policy_version": BUY_AND_HOLD_POLICY_VERSION,
    }
    for field, expected in expected_versions.items():
        actual = _text(performance[field], f"performance_model.{field}")
        _expected(actual, expected, f"performance_model.{field}")

    gross_mark_policy = _enum(
        HistoricalGrossMarkPolicy,
        performance["gross_mark_policy"],
        "performance_model.gross_mark_policy",
    )
    fill_policy = _enum(
        HistoricalFillPolicy,
        execution["fill_policy"],
        "execution_model.fill_policy",
    )
    unclosed_position_policy = _enum(
        UnclosedPositionPolicy,
        execution["unclosed_position_policy"],
        "execution_model.unclosed_position_policy",
    )
    try:
        return SimulationAssumptions(
            initial_cash_krw=_decimal_text(
                accounting["initial_cash_krw"],
                "accounting.initial_cash_krw",
            ),
            buy_order_notional_krw=_decimal_text(
                accounting["buy_order_notional_krw"],
                "accounting.buy_order_notional_krw",
            ),
            min_order_notional_krw=_decimal_text(
                accounting["min_order_notional_krw"],
                "accounting.min_order_notional_krw",
            ),
            bid_fee_rate=_decimal_text(
                accounting["bid_fee_rate"],
                "accounting.bid_fee_rate",
                positive=False,
            ),
            ask_fee_rate=_decimal_text(
                accounting["ask_fee_rate"],
                "accounting.ask_fee_rate",
                positive=False,
            ),
            fee_rate_source=fee_rate_source,
            volume_quantum=_decimal_text(
                accounting["volume_quantum"],
                "accounting.volume_quantum",
            ),
            slippage_bps=slippage_bps,
            fill_policy=fill_policy,
            gross_mark_policy=gross_mark_policy,
            unclosed_position_policy=unclosed_position_policy,
        )
    except (TypeError, ValueError) as exc:
        raise BacktestConfigError(
            "FIELD_INVALID",
            f"accounting or execution model is invalid: {exc}",
        ) from exc


def _mapping(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise BacktestConfigError("FIELD_INVALID", f"{field} must be a string-keyed mapping")
    return value


def _exact_fields(
    value: Mapping[str, object],
    field: str,
    expected: set[str],
) -> None:
    unknown = sorted(set(value) - expected)
    if unknown:
        raise BacktestConfigError(
            "UNKNOWN_FIELD",
            f"{field} contains unknown fields: {unknown}",
        )
    missing = sorted(expected - set(value))
    if missing:
        raise BacktestConfigError(
            "MISSING_FIELD",
            f"{field} is missing required fields: {missing}",
        )


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise BacktestConfigError(
            "FIELD_INVALID",
            f"{field} must be canonical non-blank text",
        )
    return value


def _integer(value: object, field: str, *, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise BacktestConfigError(
            "FIELD_INVALID",
            f"{field} must be an integer greater than or equal to {minimum}",
        )
    return value


def _decimal_text(
    value: object,
    field: str,
    *,
    positive: bool = True,
) -> Decimal:
    text = _text(value, field)
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise BacktestConfigError(
            "FIELD_INVALID",
            f"{field} must be a decimal string",
        ) from exc
    if not parsed.is_finite() or (parsed <= _ZERO if positive else parsed < _ZERO):
        condition = "positive" if positive else "non-negative"
        raise BacktestConfigError(
            "FIELD_INVALID",
            f"{field} must be a finite {condition} decimal string",
        )
    return parsed


def _digest(value: object, field: str) -> str:
    text = _text(value, field)
    if not _DIGEST_PATTERN.fullmatch(text):
        raise BacktestConfigError(
            "REVISION_INVALID",
            f"{field} must be lowercase sha256:<64 hex>",
        )
    return text


def _enum(enum_type: type, value: object, field: str):
    text = _text(value, field)
    try:
        return enum_type(text)
    except ValueError as exc:
        raise BacktestConfigError(
            "UNKNOWN_POLICY",
            f"{field} is not a supported policy",
        ) from exc


def _expected(actual: object, expected: object, field: str) -> None:
    if actual != expected:
        raise BacktestConfigError(
            "VERSION_MISMATCH",
            f"{field} expected {expected!r}, got {actual!r}",
        )


def _sha256(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _json_value(value: object, field: str) -> object:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise BacktestConfigError(
                "FIELD_INVALID",
                f"{field} contains NaN or Infinity",
            )
        return value
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise BacktestConfigError(
                "FIELD_INVALID",
                f"{field} contains a non-string mapping key",
            )
        return {key: _json_value(value[key], f"{field}.{key}") for key in sorted(value)}
    if isinstance(value, (tuple, list)):
        return [_json_value(item, field) for item in value]
    raise BacktestConfigError(
        "FIELD_INVALID",
        f"{field} contains unsupported YAML type {type(value).__name__}",
    )

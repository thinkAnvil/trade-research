"""Fail-closed validation and deterministic evaluation for API v1 plug-ins."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import datetime, timedelta
from enum import Enum

from strategy_api.v1.errors import ContractViolationCode, StrategyContractError
from strategy_api.v1.model import (
    STRATEGY_PLUGIN_API_VERSION,
    ClosedCandle,
    Decision,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
    ExecutionPosition,
    StrategyConfig,
    StrategyState,
)
from strategy_api.v1.protocol import StrategyPlugin


_REASON_CODE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_FORBIDDEN_STATE_KEYS = frozenset({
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
_FORBIDDEN_CONFIG_KEYS = frozenset({
    "coreurl",
    "tradecoreurl",
    "endpoint",
    "httpendpoint",
    "secret",
    "signalsecret",
    "apikey",
    "accesskey",
    "secretkey",
    "password",
    "dbpassword",
    "dsn",
    "databaseurl",
    "profile",
    "coremode",
    "executionmode",
    "dryrun",
    "livemode",
    "liveallowed",
    "sendmode",
    "filepath",
    "statepath",
    "logpath",
    "pid",
    "interval",
    "sleepseconds",
    "timeout",
    "retrycount",
    "orderamount",
    "orderamountkrw",
    "positionsize",
    "positionpct",
})


def evaluate_checked(plugin: StrategyPlugin, request: EvaluationRequest) -> EvaluationResult:
    """Evaluate once after validating both sides of the plug-in boundary."""

    _validate_plugin(plugin)
    validate_request(request)
    request_before = _canonical_json(request)
    try:
        result = plugin.evaluate(request)
    except StrategyContractError:
        raise
    except Exception as exc:
        raise StrategyContractError(
            ContractViolationCode.PLUGIN_EXCEPTION,
            f"strategy raised {type(exc).__name__}",
        ) from exc
    if _canonical_json(request) != request_before:
        raise StrategyContractError(
            ContractViolationCode.INPUT_MUTATION,
            "strategy mutated its evaluation input",
        )
    validate_result(request, result)
    return result


def assert_deterministic(plugin: StrategyPlugin, request: EvaluationRequest) -> EvaluationResult:
    """Require equal canonical results for two evaluations of the same input."""

    first = evaluate_checked(plugin, request)
    second = evaluate_checked(plugin, request)
    if _canonical_json(first) != _canonical_json(second):
        raise StrategyContractError(
            ContractViolationCode.NON_DETERMINISTIC,
            "same request produced different strategy results",
        )
    return first


def validate_request(request: EvaluationRequest) -> None:
    if not isinstance(request, EvaluationRequest):
        _raise(ContractViolationCode.INVALID_REQUEST, "request must be EvaluationRequest")

    context = request.market
    if not _non_blank(context.market) or not _non_blank(context.timeframe):
        _raise(ContractViolationCode.INVALID_REQUEST, "market and timeframe are required")
    if not _non_blank(context.source):
        _raise(ContractViolationCode.INVALID_REQUEST, "market data source is required")
    _require_utc(context.fetched_at, "fetched_at", ContractViolationCode.INVALID_REQUEST)
    _require_utc(context.evaluated_at, "evaluated_at", ContractViolationCode.INVALID_REQUEST)
    if context.fetched_at > context.evaluated_at:
        _raise(ContractViolationCode.INVALID_REQUEST, "fetched_at cannot follow evaluated_at")
    if not context.candles:
        _raise(ContractViolationCode.INVALID_REQUEST, "at least one closed candle is required")

    previous_close: datetime | None = None
    for candle in context.candles:
        _validate_candle(candle, context.fetched_at)
        if previous_close is not None and candle.closed_at <= previous_close:
            _raise(
                ContractViolationCode.INVALID_REQUEST,
                "closed candles must be unique and strictly ordered",
            )
        previous_close = candle.closed_at

    snapshot = request.execution
    if not isinstance(snapshot.position, ExecutionPosition):
        _raise(ContractViolationCode.INVALID_REQUEST, "execution position is invalid")
    _require_utc(snapshot.as_of, "execution as_of", ContractViolationCode.INVALID_REQUEST)
    if snapshot.as_of > context.evaluated_at:
        _raise(ContractViolationCode.INVALID_REQUEST, "execution snapshot is from the future")
    if snapshot.position is not ExecutionPosition.OPEN:
        if snapshot.average_entry_price is not None or snapshot.opened_at is not None:
            _raise(
                ContractViolationCode.INVALID_REQUEST,
                "FLAT or UNKNOWN snapshot cannot contain open-position details",
            )
    if snapshot.average_entry_price is not None:
        _require_finite_number(
            snapshot.average_entry_price,
            "average_entry_price",
            ContractViolationCode.INVALID_REQUEST,
            positive=True,
        )
    if snapshot.opened_at is not None:
        _require_utc(snapshot.opened_at, "position opened_at", ContractViolationCode.INVALID_REQUEST)
        if snapshot.opened_at > snapshot.as_of:
            _raise(ContractViolationCode.INVALID_REQUEST, "position opened_at follows snapshot")

    if type(request.strategy_state.schema_version) is not int \
            or request.strategy_state.schema_version < 1:
        _raise(ContractViolationCode.INVALID_REQUEST, "state schema version must be positive")
    _reject_execution_state(request.strategy_state)
    _validate_json_numbers(request.strategy_state.values, ContractViolationCode.INVALID_REQUEST)
    validate_strategy_config(request.config)


def validate_strategy_config(config: object) -> None:
    """Validate behavior-only config independently of a full evaluation request."""

    if not isinstance(config, StrategyConfig):
        _raise(ContractViolationCode.INVALID_REQUEST, "config must be StrategyConfig")
    _reject_platform_config(config.values)
    _validate_json_numbers(config.values, ContractViolationCode.INVALID_REQUEST)


def validate_result(request: EvaluationRequest, result: EvaluationResult) -> None:
    if not isinstance(result, EvaluationResult):
        _raise(ContractViolationCode.INVALID_OUTPUT, "result must be EvaluationResult")
    if not isinstance(result.decision, Decision):
        _raise(ContractViolationCode.INVALID_OUTPUT, "result decision must be Decision")

    decision = result.decision
    if not isinstance(decision.action, DecisionAction):
        _raise(ContractViolationCode.INVALID_OUTPUT, "decision action is invalid")
    if not isinstance(decision.reason_code, str) or not _REASON_CODE.fullmatch(decision.reason_code):
        _raise(ContractViolationCode.INVALID_OUTPUT, "reason_code must be stable uppercase text")
    if not _non_blank(decision.reason):
        _raise(ContractViolationCode.INVALID_OUTPUT, "decision reason is required")
    _require_utc(
        decision.observed_candle_closed_at,
        "observed_candle_closed_at",
        ContractViolationCode.INVALID_OUTPUT,
    )
    if decision.observed_candle_closed_at != request.market.candles[-1].closed_at:
        _raise(
            ContractViolationCode.INVALID_OUTPUT,
            "decision must identify the latest supplied closed candle",
        )
    if decision.conviction is not None:
        _require_finite_number(
            decision.conviction,
            "conviction",
            ContractViolationCode.INVALID_OUTPUT,
        )
    _validate_json_numbers(decision.observations, ContractViolationCode.INVALID_OUTPUT)

    if not isinstance(result.next_strategy_state, StrategyState):
        _raise(ContractViolationCode.INVALID_OUTPUT, "next state must be StrategyState")
    if result.next_strategy_state.schema_version != request.strategy_state.schema_version:
        _raise(
            ContractViolationCode.INVALID_OUTPUT,
            "evaluate cannot change the strategy state schema version",
        )
    _reject_execution_state(result.next_strategy_state)
    _validate_json_numbers(result.next_strategy_state.values, ContractViolationCode.INVALID_OUTPUT)


def _validate_plugin(plugin: object) -> None:
    if not isinstance(plugin, StrategyPlugin):
        _raise(ContractViolationCode.INVALID_PLUGIN, "object does not implement StrategyPlugin")
    if type(plugin.api_version) is not int or plugin.api_version != STRATEGY_PLUGIN_API_VERSION:
        _raise(
            ContractViolationCode.UNSUPPORTED_API_VERSION,
            f"strategy API version must be {STRATEGY_PLUGIN_API_VERSION}",
        )


def _validate_candle(candle: ClosedCandle, fetched_at: datetime) -> None:
    if not isinstance(candle, ClosedCandle):
        _raise(ContractViolationCode.INVALID_REQUEST, "candles must be ClosedCandle objects")
    _require_utc(candle.opened_at, "candle opened_at", ContractViolationCode.INVALID_REQUEST)
    _require_utc(candle.closed_at, "candle closed_at", ContractViolationCode.INVALID_REQUEST)
    if candle.opened_at >= candle.closed_at:
        _raise(ContractViolationCode.INVALID_REQUEST, "candle must close after it opens")
    if candle.closed_at > fetched_at:
        _raise(ContractViolationCode.INVALID_REQUEST, "incomplete candle is not allowed")
    for field in ("open", "high", "low", "close"):
        _require_finite_number(
            getattr(candle, field), field, ContractViolationCode.INVALID_REQUEST, positive=True,
        )
    _require_finite_number(
        candle.volume, "volume", ContractViolationCode.INVALID_REQUEST, non_negative=True,
    )
    if candle.high < max(candle.open, candle.close) or candle.low > min(candle.open, candle.close):
        _raise(ContractViolationCode.INVALID_REQUEST, "candle OHLC relationship is invalid")
    if candle.low > candle.high:
        _raise(ContractViolationCode.INVALID_REQUEST, "candle low exceeds high")


def _reject_execution_state(state: StrategyState) -> None:
    _reject_keys(
        state.values,
        path="state",
        forbidden=_FORBIDDEN_STATE_KEYS,
        code=ContractViolationCode.FORBIDDEN_STRATEGY_STATE,
        description="execution-owned field is forbidden in strategy state",
    )


def _reject_platform_config(values: Mapping[str, object]) -> None:
    _reject_keys(
        values,
        path="config",
        forbidden=_FORBIDDEN_CONFIG_KEYS,
        code=ContractViolationCode.FORBIDDEN_STRATEGY_CONFIG,
        description="platform-owned field is forbidden in strategy config",
    )


def _reject_keys(
    values: Mapping[str, object],
    *,
    path: str,
    forbidden: frozenset[str],
    code: ContractViolationCode,
    description: str,
) -> None:
    for field_path, key in _walk_keys(values, path):
        normalized = re.sub(r"[^a-z0-9]", "", key.lower())
        if normalized in forbidden:
            _raise(code, f"{description}: {field_path}")


def _walk_keys(value: object, path: str = "state"):
    if isinstance(value, Mapping):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            yield child_path, key
            yield from _walk_keys(child, child_path)
    elif isinstance(value, tuple):
        for index, child in enumerate(value):
            yield from _walk_keys(child, f"{path}[{index}]")


def _validate_json_numbers(value: object, code: ContractViolationCode) -> None:
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _raise(code, "strategy data cannot contain NaN or Infinity")
        return
    if isinstance(value, Mapping):
        for child in value.values():
            _validate_json_numbers(child, code)
        return
    if isinstance(value, tuple):
        for child in value:
            _validate_json_numbers(child, code)
        return
    _raise(code, f"strategy data is not JSON-compatible: {type(value).__name__}")


def _require_utc(value: object, field: str, code: ContractViolationCode) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None \
            or value.utcoffset() != timedelta(0):
        _raise(code, f"{field} must be a UTC timezone-aware datetime")


def _require_finite_number(
    value: object,
    field: str,
    code: ContractViolationCode,
    *,
    positive: bool = False,
    non_negative: bool = False,
) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(float(value)):
        _raise(code, f"{field} must be finite numeric data")
    if positive and value <= 0:
        _raise(code, f"{field} must be positive")
    if non_negative and value < 0:
        _raise(code, f"{field} cannot be negative")


def _canonical_json(value: object) -> str:
    return json.dumps(
        _canonical_value(value),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _canonical_value(value: object):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        return {field.name: _canonical_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _canonical_value(child) for key, child in sorted(value.items())}
    if isinstance(value, (tuple, list)):
        return [_canonical_value(child) for child in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite value cannot be canonicalized")
        return value
    raise TypeError(f"unsupported canonical value: {type(value).__name__}")


def _non_blank(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _raise(code: ContractViolationCode, message: str) -> None:
    raise StrategyContractError(code, message)


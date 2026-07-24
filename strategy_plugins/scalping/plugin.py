"""Pure single-position Scalping strategy decision plug-in."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

import pandas as pd

from strategy_api.v1 import (
    STRATEGY_PLUGIN_API_VERSION,
    Decision,
    DecisionAction,
    EvaluationRequest,
    EvaluationResult,
    ExecutionPosition,
    StrategyState,
)


_STATE_NAMES = frozenset({
    "up_high",
    "up_mid",
    "up_low",
    "down_high",
    "down_mid",
    "down_low",
    "flat_high",
    "flat_mid",
    "flat_low",
})
_STRATEGY_NAMES = frozenset({
    "hold",
    "rsi_reversal",
    "bb_breakout",
    "trend_follow",
})


class ScalpingStrategy:
    """Scalping implementation of the pure StrategyPlugin API v1."""

    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        config = _Config(request.config.values)
        frame = _calculate_frame(_to_frame(request), config)
        latest = frame.iloc[-1]
        latest_candle = request.market.candles[-1]
        state_values = _state_values(request.strategy_state)
        current_plan = state_values.get("open_trade_plan")

        regime = _optional_text(latest.get("state"))
        raw_signal = _optional_text(latest.get("signal"))
        close = _finite_value(latest.get("close"), "close")
        conviction = _finite_value(latest.get("conviction"), "conviction")
        atr_value = _optional_finite_value(latest.get("atr"))
        position = request.execution.position

        action = DecisionAction.HOLD
        reason_code = "SCALPING_NO_SIGNAL"
        reason = "진입 또는 청산 신호 없음"
        next_plan: Mapping[str, object] | None = (
            current_plan if isinstance(current_plan, Mapping) else None
        )

        if position is ExecutionPosition.UNKNOWN:
            reason_code = "EXECUTION_POSITION_UNKNOWN"
            reason = "권위 있는 포지션을 확인할 수 없어 판단을 보류"
        elif position is ExecutionPosition.OPEN:
            plan = _required_open_trade_plan(state_values)
            next_plan = plan
            reference_close = _positive_number(plan, "reference_close")
            atr_at_signal = _positive_number(plan, "atr_at_signal")
            stop_price = (
                reference_close
                - config.atr_stop["multiplier"] * atr_at_signal
            )
            started_at = _utc_from_iso(plan["started_at"], "started_at")
            held_minutes = (
                request.market.evaluated_at - started_at
            ).total_seconds() / 60
            if held_minutes < 0:
                raise ValueError("Scalping open trade plan starts in the future")

            max_hold = plan["max_hold_minutes"]
            if close <= stop_price:
                action = DecisionAction.SELL
                reason_code = "SCALPING_ATR_STOP"
                reason = (
                    f"ATR손절 | 손절가={stop_price:,.0f} "
                    f"| 현재가={close:,.0f}"
                )
                next_plan = None
            elif max_hold is not None and held_minutes >= max_hold:
                action = DecisionAction.SELL
                reason_code = "SCALPING_TIMEOUT"
                reason = (
                    f"시간초과 | 보유={held_minutes:.0f}분 "
                    f"| 한도={max_hold}분"
                )
                next_plan = None
            elif raw_signal == "SELL":
                action = DecisionAction.SELL
                reason_code = "SCALPING_STRATEGY_SELL"
                reason = f"전략신호 | state={regime or 'unknown'}"
                next_plan = None
            else:
                reason_code = "SCALPING_POSITION_HELD"
                reason = "보유 유지"
        else:
            next_plan = None
            if raw_signal == "BUY":
                if regime is None:
                    raise ValueError("Scalping BUY requires a classified regime")
                if atr_value is None or atr_value <= 0:
                    raise ValueError("Scalping BUY requires a positive ATR")
                state_config = config.state(regime)
                action = DecisionAction.BUY
                reason_code = "SCALPING_STRATEGY_BUY"
                reason = f"state={regime} conviction={conviction:.2f}"
                next_plan = {
                    "reference_close": close,
                    "atr_at_signal": atr_value,
                    "started_at": request.market.evaluated_at.isoformat(),
                    "max_hold_minutes": state_config.get("max_hold_minutes"),
                    "regime": regime,
                }
            elif raw_signal == "SELL":
                reason_code = "SCALPING_SELL_WHILE_FLAT"
                reason = "청산 신호가 있으나 권위 포지션은 FLAT"

        next_values: dict[str, object] = {
            "last_action": action.value,
            "last_candle_at": latest_candle.closed_at.isoformat(),
        }
        if next_plan is not None:
            next_values["open_trade_plan"] = dict(next_plan)

        return EvaluationResult(
            decision=Decision(
                action=action,
                reason_code=reason_code,
                reason=reason,
                observed_candle_closed_at=latest_candle.closed_at,
                conviction=conviction,
                observations={
                    "close": close,
                    "regime": regime,
                    "raw_signal": raw_signal,
                    "rsi": _optional_finite_value(latest.get("rsi")),
                    "atr": atr_value,
                    "volume_ratio": _optional_finite_value(
                        latest.get("volume_ratio")
                    ),
                    "ma_fast": _optional_finite_value(latest.get("ma_fast")),
                    "ma_slow": _optional_finite_value(latest.get("ma_slow")),
                    "bb_width": _optional_finite_value(latest.get("bb_width")),
                    "execution_position": position.value,
                },
            ),
            next_strategy_state=StrategyState(
                schema_version=request.strategy_state.schema_version,
                values=next_values,
            ),
        )


class _Config:

    def __init__(self, values: Mapping[str, object]) -> None:
        if set(values) != {
            "trend", "states", "strategies", "atr_stop", "conviction",
        }:
            raise ValueError("Scalping config root fields are invalid")
        self.trend = _object(values, "trend")
        self.strategies = _object(values, "strategies")
        self.atr_stop = _object(values, "atr_stop")
        self.conviction = _object(values, "conviction")
        self.states = _states(values["states"])
        self._validate()

    def state(self, name: str) -> Mapping[str, object]:
        try:
            return self.states[name]
        except KeyError as exc:
            raise ValueError(f"Scalping regime is not configured: {name}") from exc

    def strategy(self, name: str) -> Mapping[str, object]:
        value = self.strategies.get(name)
        if not isinstance(value, Mapping):
            raise ValueError(f"Scalping strategy parameters are missing: {name}")
        return value

    def _validate(self) -> None:
        trend_positive_ints = (
            "price_lookback",
            "volume_ma_period",
            "min_state_hold",
            "trend_filter_ma",
            "bear_filter_ma",
        )
        for field in trend_positive_ints:
            _positive_int(self.trend, field)
        for field in (
            "price_up_pct",
            "price_down_pct",
            "volume_high_ratio",
            "volume_low_ratio",
        ):
            _non_negative_number(self.trend, field)

        _positive_int(self.atr_stop, "period")
        _positive_number(self.atr_stop, "multiplier")
        conviction_fields = (
            "volume_min",
            "volume_max",
            "total_min",
            "total_max",
            "trend_follow_bb_min",
            "trend_follow_bb_max",
        )
        for field in conviction_fields:
            _non_negative_number(self.conviction, field)
        _positive_int(self.conviction, "trend_follow_bb_period")

        if set(self.states) != _STATE_NAMES:
            raise ValueError("Scalping states must declare the exact nine regimes")
        for name, state in self.states.items():
            strategy = state.get("strategy")
            if strategy not in _STRATEGY_NAMES:
                raise ValueError(f"Scalping state {name} strategy is invalid")
            if type(state.get("active")) is not bool:
                raise ValueError(f"Scalping state {name} active must be boolean")
            if state["active"] and strategy == "hold":
                raise ValueError(f"Scalping active state {name} cannot use hold")
            if not state["active"] and strategy != "hold":
                raise ValueError(f"Scalping inactive state {name} must use hold")
            max_hold = state.get("max_hold_minutes")
            if max_hold is not None and (type(max_hold) is not int or max_hold < 1):
                raise ValueError(
                    f"Scalping state {name} max_hold_minutes must be positive"
                )


def _calculate_frame(frame: pd.DataFrame, config: _Config) -> pd.DataFrame:
    output = frame.copy()
    trend = config.trend
    rsi_config = config.strategy("rsi_reversal")
    bb_config = config.strategy("bb_breakout")
    ma_config = config.strategy("trend_follow")

    output["price_chg_pct"] = (
        output["close"].pct_change(_positive_int(trend, "price_lookback")) * 100
    )
    volume_period = _positive_int(trend, "volume_ma_period")
    output["volume_ma"] = output["volume"].rolling(volume_period).mean()
    output["volume_ratio"] = output["volume"] / output["volume_ma"]

    rsi_period = _positive_int(rsi_config, "period")
    delta = output["close"].diff()
    gain = delta.clip(lower=0).rolling(rsi_period).mean()
    loss = (-delta.clip(upper=0)).rolling(rsi_period).mean()
    relative_strength = gain / loss.replace(0, float("nan"))
    output["rsi"] = 100 - 100 / (1 + relative_strength)

    bb_period = _positive_int(bb_config, "period")
    std_dev = _positive_number(bb_config, "std_dev")
    squeeze_window = _positive_int(bb_config, "squeeze_window")
    middle = output["close"].rolling(bb_period).mean()
    standard_deviation = output["close"].rolling(bb_period).std()
    output["bb_upper"] = middle + std_dev * standard_deviation
    output["bb_lower"] = middle - std_dev * standard_deviation
    width = (output["bb_upper"] - output["bb_lower"]) / middle
    output["bb_width"] = width
    output["bb_squeeze"] = width == width.rolling(squeeze_window).min()
    output["bb_upper_prev"] = output["bb_upper"].shift(1)
    output["bb_lower_prev"] = output["bb_lower"].shift(1)

    fast = _positive_int(ma_config, "fast_ma")
    slow = _positive_int(ma_config, "slow_ma")
    output["ma_fast"] = output["close"].rolling(fast).mean()
    output["ma_slow"] = output["close"].rolling(slow).mean()
    output["golden_cross"] = (
        (output["ma_fast"].shift(1) <= output["ma_slow"].shift(1))
        & (output["ma_fast"] > output["ma_slow"])
    )
    output["dead_cross"] = (
        (output["ma_fast"].shift(1) >= output["ma_slow"].shift(1))
        & (output["ma_fast"] < output["ma_slow"])
    )

    high_low = output["high"] - output["low"]
    high_previous_close = (output["high"] - output["close"].shift(1)).abs()
    low_previous_close = (output["low"] - output["close"].shift(1)).abs()
    true_range = pd.concat(
        (high_low, high_previous_close, low_previous_close),
        axis=1,
    ).max(axis=1)
    output["atr"] = true_range.rolling(
        _positive_int(config.atr_stop, "period")
    ).mean()
    output["ma_trend"] = output["close"].rolling(
        _positive_int(trend, "trend_filter_ma")
    ).mean()
    output["ma_bear"] = output["close"].rolling(
        _positive_int(trend, "bear_filter_ma")
    ).mean()

    output = _detect_states(output, config)
    output = _apply_stability(output, config)
    output = _calculate_conviction(output, config)
    output = _generate_signals(output, config)
    output = _apply_trend_filters(output, config)
    return output


def _detect_states(frame: pd.DataFrame, config: _Config) -> pd.DataFrame:
    output = frame.copy()
    trend = config.trend

    def price_direction(change):
        if pd.isna(change):
            return None
        if change >= _non_negative_number(trend, "price_up_pct"):
            return "up"
        if change <= -_non_negative_number(trend, "price_down_pct"):
            return "down"
        return "flat"

    def volume_level(ratio):
        if pd.isna(ratio):
            return None
        if ratio >= _non_negative_number(trend, "volume_high_ratio"):
            return "high"
        if ratio <= _non_negative_number(trend, "volume_low_ratio"):
            return "low"
        return "mid"

    output["price_dir"] = output["price_chg_pct"].map(price_direction)
    output["vol_level"] = output["volume_ratio"].map(volume_level)
    output["raw_state"] = output.apply(
        lambda row: (
            f"{row['price_dir']}_{row['vol_level']}"
            if row["price_dir"] and row["vol_level"]
            else None
        ),
        axis=1,
    )
    return output


def _apply_stability(frame: pd.DataFrame, config: _Config) -> pd.DataFrame:
    output = frame.copy()
    minimum_hold = _positive_int(config.trend, "min_state_hold")
    raw = output["raw_state"].tolist()
    effective = [None] * len(raw)
    for index in range(len(raw)):
        if index == 0:
            effective[index] = raw[index]
            continue
        window = raw[max(0, index - minimum_hold + 1):index + 1]
        all_same = (
            len(set(value for value in window if value)) == 1
            and None not in window
        )
        effective[index] = raw[index] if all_same else effective[index - 1]
    output["state"] = effective
    return output


def _calculate_conviction(frame: pd.DataFrame, config: _Config) -> pd.DataFrame:
    output = frame.copy()
    conviction = config.conviction
    volume_multiplier = output["volume_ratio"].clip(
        _non_negative_number(conviction, "volume_min"),
        _non_negative_number(conviction, "volume_max"),
    )
    bb_average = output["bb_width"].rolling(
        _positive_int(conviction, "trend_follow_bb_period")
    ).mean()
    bb_multiplier = (output["bb_width"] / bb_average).clip(
        _non_negative_number(conviction, "trend_follow_bb_min"),
        _non_negative_number(conviction, "trend_follow_bb_max"),
    )
    raw = volume_multiplier.copy()
    trend_states = {
        name
        for name, state in config.states.items()
        if state["strategy"] == "trend_follow"
    }
    mask = output["state"].isin(trend_states)
    raw[mask] = (volume_multiplier * bb_multiplier)[mask]
    output["conviction"] = raw.clip(
        _non_negative_number(conviction, "total_min"),
        _non_negative_number(conviction, "total_max"),
    ).fillna(1.0)
    return output


def _generate_signals(frame: pd.DataFrame, config: _Config) -> pd.DataFrame:
    output = frame.copy()
    output["signal"] = None
    for index, row in output.iterrows():
        regime = row.get("state")
        if not regime or regime not in config.states:
            continue
        state = config.state(regime)
        if not state["active"]:
            continue
        output.at[index, "signal"] = _signal_for(row, state, config)
    return output


def _signal_for(
    row: pd.Series,
    state: Mapping[str, object],
    config: _Config,
) -> str | None:
    strategy = state["strategy"]
    parameters = config.strategy(strategy)
    if strategy == "rsi_reversal":
        oversold = state.get("rsi_oversold") or parameters["oversold"]
        overbought = state.get("rsi_overbought") or parameters["overbought"]
        rsi = row.get("rsi")
        if pd.isna(rsi):
            return None
        if rsi < oversold:
            return "BUY"
        if rsi > overbought:
            return "SELL"
    elif strategy == "bb_breakout":
        if not row.get("bb_squeeze"):
            return None
        if row["close"] > row["bb_upper_prev"]:
            return "BUY"
        if row["close"] < row["bb_lower_prev"]:
            return "SELL"
    elif strategy == "trend_follow":
        if row.get("golden_cross"):
            return "BUY"
        if row.get("dead_cross"):
            return "SELL"
    return None


def _apply_trend_filters(frame: pd.DataFrame, config: _Config) -> pd.DataFrame:
    output = frame.copy()
    below_trend = output["close"] < output["ma_trend"]
    trend_not_ready = output["ma_trend"].isna()
    output.loc[
        (below_trend | trend_not_ready) & (output["signal"] == "BUY"),
        "signal",
    ] = None

    bear_ready = output["ma_bear"].notna()
    below_bear = bear_ready & (output["close"] < output["ma_bear"])
    output.loc[
        below_bear & (output["signal"] == "BUY"),
        "signal",
    ] = None
    return output


def _to_frame(request: EvaluationRequest) -> pd.DataFrame:
    return pd.DataFrame.from_records(
        (
            {
                "date": candle.closed_at,
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
            }
            for candle in request.market.candles
        )
    )


def _states(value: object) -> dict[str, Mapping[str, object]]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError("Scalping states must be a list")
    states: dict[str, Mapping[str, object]] = {}
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("Scalping state entries must be objects")
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("Scalping state name is required")
        if name in states:
            raise ValueError(f"Scalping state is duplicated: {name}")
        states[name] = {key: child for key, child in item.items() if key != "name"}
    return states


def _state_values(state: StrategyState) -> Mapping[str, object]:
    allowed = {"last_action", "last_candle_at", "open_trade_plan"}
    unknown = set(state.values) - allowed
    if unknown:
        raise ValueError(f"Scalping strategy state has unknown fields: {sorted(unknown)}")
    plan = state.values.get("open_trade_plan")
    if plan is not None and not isinstance(plan, Mapping):
        raise ValueError("Scalping open_trade_plan must be an object")
    return state.values


def _required_open_trade_plan(values: Mapping[str, object]) -> Mapping[str, object]:
    plan = values.get("open_trade_plan")
    if not isinstance(plan, Mapping):
        raise ValueError(
            "Scalping OPEN execution requires a committed strategy exit plan"
        )
    if set(plan) != {
        "reference_close",
        "atr_at_signal",
        "started_at",
        "max_hold_minutes",
        "regime",
    }:
        raise ValueError("Scalping open_trade_plan fields are invalid")
    _positive_number(plan, "reference_close")
    _positive_number(plan, "atr_at_signal")
    _utc_from_iso(plan["started_at"], "started_at")
    max_hold = plan["max_hold_minutes"]
    if max_hold is not None and (type(max_hold) is not int or max_hold < 1):
        raise ValueError("Scalping max_hold_minutes must be positive or null")
    regime = plan["regime"]
    if not isinstance(regime, str) or regime not in _STATE_NAMES:
        raise ValueError("Scalping open trade plan regime is invalid")
    return plan


def _object(values: Mapping[str, object], field: str) -> Mapping[str, object]:
    value = values.get(field)
    if not isinstance(value, Mapping):
        raise ValueError(f"Scalping config {field} must be an object")
    return value


def _positive_int(values: Mapping[str, object], field: str) -> int:
    value = values.get(field)
    if type(value) is not int or value < 1:
        raise ValueError(f"Scalping {field} must be a positive integer")
    return value


def _positive_number(values: Mapping[str, object], field: str) -> float:
    value = values.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Scalping {field} must be a positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"Scalping {field} must be a positive finite number")
    return number


def _non_negative_number(values: Mapping[str, object], field: str) -> float:
    value = values.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Scalping {field} must be non-negative")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"Scalping {field} must be non-negative and finite")
    return number


def _finite_value(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Scalping {field} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"Scalping {field} must be finite")
    return number


def _optional_finite_value(value: object) -> float | None:
    if value is None or pd.isna(value):
        return None
    return _finite_value(value, "observation")


def _optional_text(value: object) -> str | None:
    if value is None or pd.isna(value):
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("Scalping text observation is invalid")
    return value


def _utc_from_iso(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"Scalping {field} must be ISO timestamp text")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ValueError(f"Scalping {field} must be timezone-aware UTC")
    return parsed.astimezone(timezone.utc)

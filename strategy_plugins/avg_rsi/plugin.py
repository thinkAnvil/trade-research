"""Pure AVG-RSI strategy decision plug-in.

The plug-in deliberately owns only behavior.  Completed candles, the
authoritative execution position, behavior config, and strategy-only memory
are supplied by the common runtime.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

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


@dataclass(frozen=True, slots=True)
class _Config:
    fast_ma: int
    slow_ma: int
    rsi_period: int
    atr_period: int
    volume_period: int
    stop_loss_pct: float
    take_profit_pct: float
    max_atr_pct: float
    min_volume_ratio: float
    allow_trend_entry: bool

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "_Config":
        return cls(
            fast_ma=_positive_int(values, "fast_ma"),
            slow_ma=_positive_int(values, "slow_ma"),
            rsi_period=_positive_int(values, "rsi_period"),
            atr_period=_positive_int(values, "atr_period"),
            volume_period=_positive_int(values, "volume_period"),
            stop_loss_pct=_bounded_ratio(values, "stop_loss_pct"),
            take_profit_pct=_bounded_ratio(values, "take_profit_pct"),
            max_atr_pct=_bounded_ratio(values, "max_atr_pct"),
            min_volume_ratio=_non_negative_number(values, "min_volume_ratio"),
            allow_trend_entry=_boolean(values, "allow_trend_entry"),
        )


class AvgRsiStrategy:
    """AVG-RSI implementation of the pure StrategyPlugin API v1."""

    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request: EvaluationRequest) -> EvaluationResult:
        config = _Config.from_mapping(request.config.values)
        frame = _add_indicators(_to_frame(request), config)
        if len(frame) < config.slow_ma + 2:
            raise ValueError(
                f"AVG-RSI requires at least {config.slow_ma + 2} completed candles"
            )

        previous = frame.iloc[-2]
        latest = frame.iloc[-1]
        _require_ready(previous)
        _require_ready(latest)

        latest_candle = request.market.candles[-1]
        close = float(latest["close"])
        fast_ma = float(latest["fast_ma"])
        slow_ma = float(latest["slow_ma"])
        rsi = float(latest["rsi"])
        atr_pct = float(latest["atr_pct"])
        volume_ratio = float(latest["volume_ratio"])
        position = request.execution.position
        state_values = _state_values(request.strategy_state)

        golden_cross = (
            previous["fast_ma"] <= previous["slow_ma"]
            and latest["fast_ma"] > latest["slow_ma"]
        )
        dead_cross = (
            previous["fast_ma"] >= previous["slow_ma"]
            and latest["fast_ma"] < latest["slow_ma"]
        )
        trend_is_up = latest["fast_ma"] > latest["slow_ma"] and close > slow_ma
        volatility_ok = atr_pct <= config.max_atr_pct
        liquidity_ok = volume_ratio >= config.min_volume_ratio
        rsi_ok_for_buy = 45 <= rsi <= 70

        action = DecisionAction.HOLD
        reason = "조건 미충족"
        reason_code = "CONDITIONS_NOT_MET"
        next_plan: Mapping[str, object] | None = None

        if position is ExecutionPosition.UNKNOWN:
            reason = "권위 있는 포지션을 확인할 수 없어 판단을 보류"
            reason_code = "EXECUTION_POSITION_UNKNOWN"
        elif position is ExecutionPosition.OPEN:
            plan = _required_open_trade_plan(state_values)
            reference_close = _positive_number(plan, "reference_close")
            stop_hit = close <= reference_close * (1 - config.stop_loss_pct)
            take_hit = close >= reference_close * (1 + config.take_profit_pct)
            next_plan = plan

            if stop_hit:
                action = DecisionAction.SELL
                reason = f"손절: 진입가 대비 -{config.stop_loss_pct * 100:.1f}% 이탈"
                reason_code = "STOP_LOSS"
                next_plan = None
            elif take_hit:
                action = DecisionAction.SELL
                reason = f"익절: 진입가 대비 +{config.take_profit_pct * 100:.1f}% 도달"
                reason_code = "TAKE_PROFIT"
                next_plan = None
            elif dead_cross:
                action = DecisionAction.SELL
                reason = (
                    f"데드크로스: MA{config.fast_ma}가 "
                    f"MA{config.slow_ma} 아래로 전환"
                )
                reason_code = "DEAD_CROSS"
                next_plan = None
            else:
                reason = "보유 유지"
                reason_code = "POSITION_HELD"
        else:
            entry_signal = golden_cross or (
                config.allow_trend_entry and trend_is_up
            )
            if entry_signal and volatility_ok and liquidity_ok and rsi_ok_for_buy:
                action = DecisionAction.BUY
                if golden_cross:
                    reason = (
                        f"골든크로스: MA{config.fast_ma}가 "
                        f"MA{config.slow_ma} 위로 전환"
                    )
                    reason_code = "GOLDEN_CROSS"
                else:
                    reason = "상승 추세 진입 허용"
                    reason_code = "TREND_ENTRY"
                next_plan = {
                    "reference_close": close,
                    "started_at": request.market.evaluated_at.isoformat(),
                }
            elif entry_signal and not volatility_ok:
                reason = (
                    f"변동성 과다: ATR {atr_pct * 100:.1f}% "
                    f"> 한도 {config.max_atr_pct * 100:.1f}%"
                )
                reason_code = "VOLATILITY_FILTERED"
            elif entry_signal and not liquidity_ok:
                reason = f"거래량 부족: 평균 대비 {volume_ratio:.2f}배"
                reason_code = "LIQUIDITY_FILTERED"
            elif entry_signal and not rsi_ok_for_buy:
                reason = f"RSI 필터 제외: {rsi:.1f}"
                reason_code = "RSI_FILTERED"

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
                observations={
                    "close": close,
                    "fast_ma": fast_ma,
                    "slow_ma": slow_ma,
                    "rsi": rsi,
                    "atr_pct": atr_pct,
                    "volume_ratio": volume_ratio,
                    "execution_position": position.value,
                },
            ),
            next_strategy_state=StrategyState(
                schema_version=request.strategy_state.schema_version,
                values=next_values,
            ),
        )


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


def _add_indicators(frame: pd.DataFrame, config: _Config) -> pd.DataFrame:
    output = frame.copy()
    output["fast_ma"] = output["close"].rolling(config.fast_ma).mean()
    output["slow_ma"] = output["close"].rolling(config.slow_ma).mean()

    delta = output["close"].diff()
    gain = delta.clip(lower=0).rolling(config.rsi_period).mean()
    loss = (-delta.clip(upper=0)).rolling(config.rsi_period).mean()
    relative_strength = gain / loss.replace(0, pd.NA)
    output["rsi"] = 100 - (100 / (1 + relative_strength))

    previous_close = output["close"].shift(1)
    true_range = pd.concat(
        (
            output["high"] - output["low"],
            (output["high"] - previous_close).abs(),
            (output["low"] - previous_close).abs(),
        ),
        axis=1,
    ).max(axis=1)
    output["atr"] = true_range.rolling(config.atr_period).mean()
    output["atr_pct"] = output["atr"] / output["close"]
    output["volume_ma"] = output["volume"].rolling(config.volume_period).mean()
    output["volume_ratio"] = output["volume"] / output["volume_ma"]
    return output


def _require_ready(row: pd.Series) -> None:
    fields = ("fast_ma", "slow_ma", "rsi", "atr_pct", "volume_ratio")
    if row[list(fields)].isna().any():
        raise ValueError("AVG-RSI indicators are not ready for the latest candles")


def _state_values(state: StrategyState) -> Mapping[str, object]:
    values = state.values
    allowed = {"last_action", "last_candle_at", "open_trade_plan"}
    unknown = set(values) - allowed
    if unknown:
        raise ValueError(f"AVG-RSI strategy state has unknown fields: {sorted(unknown)}")
    plan = values.get("open_trade_plan")
    if plan is not None and not isinstance(plan, Mapping):
        raise ValueError("AVG-RSI open_trade_plan must be an object")
    return values


def _required_open_trade_plan(values: Mapping[str, object]) -> Mapping[str, object]:
    plan = values.get("open_trade_plan")
    if not isinstance(plan, Mapping):
        raise ValueError(
            "AVG-RSI OPEN execution requires a committed strategy exit plan"
        )
    if set(plan) != {"reference_close", "started_at"}:
        raise ValueError("AVG-RSI open_trade_plan fields are invalid")
    _positive_number(plan, "reference_close")
    started_at = plan["started_at"]
    if not isinstance(started_at, str):
        raise ValueError("AVG-RSI open trade plan started_at must be text")
    parsed = datetime.fromisoformat(started_at)
    if parsed.tzinfo is None:
        raise ValueError("AVG-RSI open trade plan started_at must include timezone")
    return plan


def _positive_int(values: Mapping[str, object], field: str) -> int:
    value = values.get(field)
    if type(value) is not int or value < 1:
        raise ValueError(f"AVG-RSI config {field} must be a positive integer")
    return value


def _positive_number(values: Mapping[str, object], field: str) -> float:
    value = values.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"AVG-RSI {field} must be a positive number")
    return float(value)


def _non_negative_number(values: Mapping[str, object], field: str) -> float:
    value = values.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"AVG-RSI config {field} must be non-negative")
    return float(value)


def _bounded_ratio(values: Mapping[str, object], field: str) -> float:
    value = _non_negative_number(values, field)
    if value >= 1:
        raise ValueError(f"AVG-RSI config {field} must be less than 1")
    return value


def _boolean(values: Mapping[str, object], field: str) -> bool:
    value = values.get(field)
    if type(value) is not bool:
        raise ValueError(f"AVG-RSI config {field} must be boolean")
    return value


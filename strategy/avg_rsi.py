"""
간단하지만 실제 운용 구조를 닮은 퀀트 전략 코어.

역할:
  - 저장된 캔들 CSV를 읽어 지표를 계산한다.
  - 전략 규칙과 리스크 필터로 BUY / SELL / HOLD를 판단한다.
  - 상태 파일에 현재 포지션과 진입가를 저장해 중복 매매를 피한다.
  - --send 옵션을 붙였을 때만 trade-core(POST /api/signals)로 신호를 보낸다.

준비:
  .venv/bin/python -m common.candle_client   # data/KRW-BTC_days.csv 생성/갱신

실행:
  .venv/bin/python -m strategy.avg_rsi
  .venv/bin/python -m strategy.avg_rsi --market KRW-BTC --allow-trend-entry
  .venv/bin/python -m strategy.avg_rsi --send

주의:
  예제 전략이며 투자 조언이 아닙니다. 실거래 전에는 장기간 백테스트,
  페이퍼 트레이딩, 주문 수량/잔고/슬리피지/장애 대응 검증이 필요합니다.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

import pandas as pd

from common.execution_guard import ExecutionGuardStore, MarketBlockedError
from common.signal_client import TRADE_CORE_URL, send_signal

Action = Literal["BUY", "SELL", "HOLD"]
Position = Literal["FLAT", "LONG"]

DATA_DIR = Path(__file__).parent.parent / "data"


@dataclass
class StrategyConfig:
    market: str = "KRW-BTC"
    fast_ma: int = 20
    slow_ma: int = 60
    rsi_period: int = 14
    atr_period: int = 14
    volume_period: int = 20
    stop_loss_pct: float = 0.08
    take_profit_pct: float = 0.18
    max_atr_pct: float = 0.09
    min_volume_ratio: float = 0.70
    allow_trend_entry: bool = False


@dataclass
class StrategyState:
    position: Position = "FLAT"
    entry_price: float | None = None
    last_action: Action = "HOLD"
    last_signal_date: str | None = None


@dataclass
class StrategyDecision:
    market: str
    action: Action
    reason: str
    date: str
    close: float
    fast_ma: float
    slow_ma: float
    rsi: float
    atr_pct: float
    volume_ratio: float
    position_before: Position
    position_after: Position
    entry_price: float | None


def load_data(market: str, data_dir: Path) -> pd.DataFrame:
    csv_path = data_dir / f"{market}_days.csv"
    if not csv_path.exists():
        raise FileNotFoundError(
            f"캔들 CSV가 없습니다: {csv_path}\n"
            "먼저 `.venv/bin/python -m common.candle_client`로 데이터를 받아주세요."
        )

    df = pd.read_csv(csv_path)
    required = {"date", "open", "high", "low", "close", "volume"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"CSV에 필요한 칼럼이 없습니다: {sorted(missing)}")

    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values("date").reset_index(drop=True)


def add_indicators(df: pd.DataFrame, config: StrategyConfig) -> pd.DataFrame:
    out = df.copy()
    out["fast_ma"] = out["close"].rolling(config.fast_ma).mean()
    out["slow_ma"] = out["close"].rolling(config.slow_ma).mean()

    delta = out["close"].diff()
    gain = delta.clip(lower=0).rolling(config.rsi_period).mean()
    loss = (-delta.clip(upper=0)).rolling(config.rsi_period).mean()
    rs = gain / loss.replace(0, pd.NA)
    out["rsi"] = 100 - (100 / (1 + rs))

    prev_close = out["close"].shift(1)
    true_range = pd.concat(
        [
            out["high"] - out["low"],
            (out["high"] - prev_close).abs(),
            (out["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    out["atr"] = true_range.rolling(config.atr_period).mean()
    out["atr_pct"] = out["atr"] / out["close"]

    out["volume_ma"] = out["volume"].rolling(config.volume_period).mean()
    out["volume_ratio"] = out["volume"] / out["volume_ma"]
    return out


def state_path_for(market: str, data_dir: Path) -> Path:
    return data_dir / f"strategy_state_{market}.json"


def load_state(path: Path) -> StrategyState:
    if not path.exists():
        return StrategyState()

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    state = StrategyState(
        position=raw.get("position", "FLAT"),
        entry_price=raw.get("entry_price"),
        last_action=raw.get("last_action", "HOLD"),
        last_signal_date=raw.get("last_signal_date"),
    )
    if state.position not in {"FLAT", "LONG"}:
        raise ValueError(f"상태 파일의 position 값이 잘못되었습니다: {state.position}")
    if state.last_action not in {"BUY", "SELL", "HOLD"}:
        raise ValueError(f"상태 파일의 last_action 값이 잘못되었습니다: {state.last_action}")
    return state


def save_state(path: Path, state: StrategyState) -> None:
    path.parent.mkdir(exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(asdict(state), f, ensure_ascii=False, indent=2)


def is_ready(row: pd.Series) -> bool:
    fields = ["fast_ma", "slow_ma", "rsi", "atr_pct", "volume_ratio"]
    return not row[fields].isna().any()


def decide(
    df: pd.DataFrame, config: StrategyConfig, state: StrategyState
) -> tuple[StrategyDecision, StrategyState]:
    if len(df) < config.slow_ma + 2:
        raise ValueError(f"판단에 필요한 데이터가 부족합니다. 최소 {config.slow_ma + 2}개 이상 필요합니다.")

    prev = df.iloc[-2]
    last = df.iloc[-1]
    if not is_ready(last) or not is_ready(prev):
        raise ValueError("최근 캔들의 지표가 아직 계산되지 않았습니다. 데이터를 더 확보해주세요.")

    date = last["date"].isoformat()
    close = float(last["close"])
    fast_ma = float(last["fast_ma"])
    slow_ma = float(last["slow_ma"])
    rsi = float(last["rsi"])
    atr_pct = float(last["atr_pct"])
    volume_ratio = float(last["volume_ratio"])

    golden_cross = prev["fast_ma"] <= prev["slow_ma"] and last["fast_ma"] > last["slow_ma"]
    dead_cross = prev["fast_ma"] >= prev["slow_ma"] and last["fast_ma"] < last["slow_ma"]
    trend_is_up = last["fast_ma"] > last["slow_ma"] and close > slow_ma
    volatility_ok = atr_pct <= config.max_atr_pct
    liquidity_ok = volume_ratio >= config.min_volume_ratio
    rsi_ok_for_buy = 45 <= rsi <= 70

    next_state = StrategyState(**asdict(state))
    action: Action = "HOLD"
    reason = "조건 미충족"

    if state.position == "LONG":
        entry_price = state.entry_price or close
        stop_hit = close <= entry_price * (1 - config.stop_loss_pct)
        take_hit = close >= entry_price * (1 + config.take_profit_pct)

        if stop_hit:
            action = "SELL"
            reason = f"손절: 진입가 대비 -{config.stop_loss_pct * 100:.1f}% 이탈"
        elif take_hit:
            action = "SELL"
            reason = f"익절: 진입가 대비 +{config.take_profit_pct * 100:.1f}% 도달"
        elif dead_cross:
            action = "SELL"
            reason = f"데드크로스: MA{config.fast_ma}가 MA{config.slow_ma} 아래로 전환"
        else:
            reason = "보유 유지"

        if action == "SELL":
            next_state.position = "FLAT"
            next_state.entry_price = None

    else:
        entry_signal = golden_cross or (config.allow_trend_entry and trend_is_up)
        if entry_signal and volatility_ok and liquidity_ok and rsi_ok_for_buy:
            action = "BUY"
            if golden_cross:
                reason = f"골든크로스: MA{config.fast_ma}가 MA{config.slow_ma} 위로 전환"
            else:
                reason = "상승 추세 진입 허용"
            next_state.position = "LONG"
            next_state.entry_price = close
        elif entry_signal and not volatility_ok:
            reason = f"변동성 과다: ATR {atr_pct * 100:.1f}% > 한도 {config.max_atr_pct * 100:.1f}%"
        elif entry_signal and not liquidity_ok:
            reason = f"거래량 부족: 평균 대비 {volume_ratio:.2f}배"
        elif entry_signal and not rsi_ok_for_buy:
            reason = f"RSI 필터 제외: {rsi:.1f}"

    next_state.last_action = action
    next_state.last_signal_date = date

    decision = StrategyDecision(
        market=config.market,
        action=action,
        reason=reason,
        date=date,
        close=close,
        fast_ma=fast_ma,
        slow_ma=slow_ma,
        rsi=rsi,
        atr_pct=atr_pct,
        volume_ratio=volume_ratio,
        position_before=state.position,
        position_after=next_state.position,
        entry_price=next_state.entry_price,
    )
    return decision, next_state


def print_decision(decision: StrategyDecision, state_path: Path, will_send: bool) -> None:
    print("=" * 64)
    print(f"전략 코어 판단 | {decision.market} | {decision.date}")
    print("-" * 64)
    print(f"액션: {decision.action}  ({'trade-core 전송 예정' if will_send else '드라이런'})")
    print(f"사유: {decision.reason}")
    print(f"포지션: {decision.position_before} -> {decision.position_after}")
    print(f"종가: {decision.close:,.0f} 원")
    print(f"MA: fast={decision.fast_ma:,.0f}, slow={decision.slow_ma:,.0f}")
    print(f"RSI: {decision.rsi:.1f}")
    print(f"ATR: {decision.atr_pct * 100:.2f}%")
    print(f"거래량: 최근 평균 대비 {decision.volume_ratio:.2f}배")
    if decision.entry_price:
        print(f"진입가: {decision.entry_price:,.0f} 원")
    print(f"상태 파일: {state_path}")
    print("=" * 64)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CSV 캔들 기반 퀀트 전략 코어")
    parser.add_argument("--market", default="KRW-BTC", help="마켓 코드. 기본값: KRW-BTC")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="캔들 CSV가 있는 폴더")
    parser.add_argument("--trade-core-url", default=TRADE_CORE_URL, help="trade-core /api/signals URL")
    parser.add_argument("--send", action="store_true", help="BUY/SELL 신호를 trade-core로 전송")
    parser.add_argument("--send-hold", action="store_true", help="HOLD도 trade-core로 전송")
    parser.add_argument("--allow-trend-entry", action="store_true", help="이미 상승 추세면 첫 실행 진입 허용")
    parser.add_argument("--reset-state", action="store_true", help="저장된 포지션 상태를 무시하고 FLAT에서 판단")
    parser.add_argument("--no-save-state", action="store_true", help="판단 후 상태 파일을 저장하지 않음")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    config = StrategyConfig(market=args.market, allow_trend_entry=args.allow_trend_entry)
    state_path = state_path_for(config.market, args.data_dir)

    if args.send:
        guard = ExecutionGuardStore(state_path.parent)
        with guard.market_lock(config.market):
            try:
                guard.assert_clear(config.market)
            except MarketBlockedError as exc:
                print(f"[BLOCKED] 미확정 주문이 있어 전략 판단을 중단합니다: {exc}")
                return

    df = add_indicators(load_data(config.market, args.data_dir), config)
    state = StrategyState() if args.reset_state else load_state(state_path)
    decision, next_state = decide(df, config, state)

    should_send = args.send and (decision.action in {"BUY", "SELL"} or args.send_hold)
    print_decision(decision, state_path, should_send)
    signal_result = None

    if should_send:
        signal_result = send_signal(
            decision.market,
            decision.action,
            args.trade_core_url,
            price=float(decision.close),
            reason=decision.reason,
            strategy="avg_rsi",
            signal_time=decision.date,
            execution_state_dir=state_path.parent,
        )
    elif args.send and decision.action == "HOLD":
        print("[i] HOLD는 기본적으로 전송하지 않습니다. 필요하면 --send-hold를 붙이세요.")

    order_receipt_unconfirmed = (
        should_send
        and decision.action in {"BUY", "SELL"}
        and not signal_result.confirmed_filled
    )
    if order_receipt_unconfirmed:
        print(
            "[WARN] 완전체결 미확인 — 포지션 상태 저장을 보류합니다. "
            f"| outcome={signal_result.outcome.value}"
        )

    if not args.no_save_state and not order_receipt_unconfirmed:
        save_state(state_path, next_state)
        print(f"[OK] 상태 저장 완료 -> {state_path}")


if __name__ == "__main__":
    main()

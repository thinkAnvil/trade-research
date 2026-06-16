"""
초단기(스캘핑) 전략 — 1분봉 전용.

trend_matrix 전략의 RSI 역추세 + MA 추세추종 + 볼린저 돌파 로직을
1분봉에 맞게 파라미터를 재조정한 완전 독립 전략.
설정은 config_scalping.yaml 에서만 읽는다.

실행:
    .venv/bin/python -m backtest.strategies.scalping
    .venv/bin/python -m backtest.strategies.scalping --show-states
    .venv/bin/python -m backtest.strategies.scalping --start 2024-10-01 --end 2024-10-07
"""

import argparse
from pathlib import Path

import pandas as pd

from backtest.config_loader import Config
from backtest.strategies.engine import BaseStrategy

# trend_matrix의 config.yaml 대신 scalping 전용 yaml을 로드
_SCALPING_CONFIG_PATH = Path(__file__).parent.parent / "config_scalping.yaml"
scfg = Config(_SCALPING_CONFIG_PATH)


class ScalpingStrategy(BaseStrategy):

    name = "scalping"

    def __init__(self, market=None, unit=None):
        market = market or scfg.market.symbol
        unit   = unit   or scfg.market.unit
        super().__init__(market, unit)

    # ──────────────────────────────────────────────────────
    # generate_signals: 5단계 파이프라인
    # ──────────────────────────────────────────────────────

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        df = self._add_indicators(df)
        df = self._detect_raw_state(df)
        df = self._apply_stability(df)
        df = self._generate_by_state(df)
        df = self._apply_trend_filter(df)
        return df

    # ──────────────────────────────────────────────────────
    # 1단계: 지표 계산 (1분봉 최적화 파라미터 사용)
    # ──────────────────────────────────────────────────────

    def _add_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        t     = scfg.trend
        s_rsi = scfg.strategy_params("rsi_reversal")
        s_bb  = scfg.strategy_params("bb_breakout")
        s_ma  = scfg.strategy_params("trend_follow")

        # 가격 방향 판단: 최근 N봉 누적 수익률
        df["price_chg_pct"] = df["close"].pct_change(t.price_lookback) * 100

        # 거래량 비율
        df["volume_ma"]    = df["volume"].rolling(t.volume_ma_period).mean()
        df["volume_ratio"] = df["volume"] / df["volume_ma"]

        # RSI (period=7: 1분봉은 14가 너무 느림)
        period = s_rsi["period"]
        delta  = df["close"].diff()
        gain   = delta.clip(lower=0).rolling(period).mean()
        loss   = (-delta.clip(upper=0)).rolling(period).mean()
        rs     = gain / loss.replace(0, float("nan"))
        df["rsi"] = 100 - 100 / (1 + rs)

        # 볼린저밴드 (period=10, std_dev=1.8: 좁은 밴드로 작은 수축도 포착)
        bb_p  = s_bb["period"]
        std_d = s_bb["std_dev"]
        sq_w  = s_bb["squeeze_window"]
        mid   = df["close"].rolling(bb_p).mean()
        std   = df["close"].rolling(bb_p).std()

        df["bb_upper"] = mid + std_d * std
        df["bb_lower"] = mid - std_d * std

        bw     = (df["bb_upper"] - df["bb_lower"]) / mid
        bw_min = bw.rolling(sq_w).min()
        df["bb_squeeze"] = bw == bw_min

        df["bb_upper_prev"] = df["bb_upper"].shift(1)
        df["bb_lower_prev"] = df["bb_lower"].shift(1)

        # MA 교차 (fast=5, slow=20: 1분봉 기준 단기 추세)
        fast = s_ma["fast_ma"]
        slow = s_ma["slow_ma"]
        df["ma_fast"] = df["close"].rolling(fast).mean()
        df["ma_slow"] = df["close"].rolling(slow).mean()

        df["golden_cross"] = (
            (df["ma_fast"].shift(1) <= df["ma_slow"].shift(1)) &
            (df["ma_fast"] > df["ma_slow"])
        )
        df["dead_cross"] = (
            (df["ma_fast"].shift(1) >= df["ma_slow"].shift(1)) &
            (df["ma_fast"] < df["ma_slow"])
        )

        # 장기 추세 필터 MA (60봉 = 1시간)
        f_ma = t.trend_filter_ma
        if f_ma:
            df["ma_trend"] = df["close"].rolling(f_ma).mean()
        else:
            df["ma_trend"] = None

        return df

    # ──────────────────────────────────────────────────────
    # 2단계: 원시 상태 감지
    # ──────────────────────────────────────────────────────

    def _detect_raw_state(self, df: pd.DataFrame) -> pd.DataFrame:
        t = scfg.trend

        def price_dir(chg):
            if pd.isna(chg):
                return None
            if chg >= t.price_up_pct:
                return "up"
            if chg <= -t.price_down_pct:
                return "down"
            return "flat"

        def vol_level(ratio):
            if pd.isna(ratio):
                return None
            if ratio >= t.volume_high_ratio:
                return "high"
            if ratio <= t.volume_low_ratio:
                return "low"
            return "mid"

        df["price_dir"] = df["price_chg_pct"].map(price_dir)
        df["vol_level"] = df["volume_ratio"].map(vol_level)
        df["raw_state"] = df.apply(
            lambda r: f"{r['price_dir']}_{r['vol_level']}"
            if r["price_dir"] and r["vol_level"] else None,
            axis=1,
        )
        return df

    # ──────────────────────────────────────────────────────
    # 3단계: 안정성 필터 (min_state_hold=2: 5분봉보다 빠른 전환)
    # ──────────────────────────────────────────────────────

    def _apply_stability(self, df: pd.DataFrame) -> pd.DataFrame:
        min_hold  = scfg.trend.min_state_hold
        raw       = df["raw_state"].tolist()
        effective = [None] * len(raw)

        for i in range(len(raw)):
            if i == 0:
                effective[i] = raw[i]
                continue

            window   = raw[max(0, i - min_hold + 1): i + 1]
            all_same = (
                len(set(w for w in window if w)) == 1
                and None not in window
            )
            effective[i] = raw[i] if all_same else effective[i - 1]

        df["state"] = effective
        return df

    # ──────────────────────────────────────────────────────
    # 4단계: 상태별 신호 생성
    # ──────────────────────────────────────────────────────

    def _generate_by_state(self, df: pd.DataFrame) -> pd.DataFrame:
        df["signal"] = None

        for i, row in df.iterrows():
            state_name = row.get("state")
            if not state_name or state_name not in scfg.all_states():
                continue

            state = scfg.state(state_name)
            if not state.active:
                continue

            df.at[i, "signal"] = self._signal_for(row, state)

        return df

    def _signal_for(self, row: pd.Series, state):
        strategy = state.strategy
        params   = scfg.strategy_params(strategy)

        if strategy == "rsi_reversal":
            oversold   = state.rsi_oversold   or params.get("oversold",   25)
            overbought = state.rsi_overbought or params.get("overbought", 75)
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

    # ──────────────────────────────────────────────────────
    # 5단계: 장기 추세 필터 (60봉 MA 기준)
    # ──────────────────────────────────────────────────────

    def _apply_trend_filter(self, df: pd.DataFrame) -> pd.DataFrame:
        if not scfg.trend.trend_filter_ma:
            return df

        below_trend  = df["close"] < df["ma_trend"]
        ma_not_ready = df["ma_trend"].isna()
        block        = below_trend | ma_not_ready

        df.loc[block & (df["signal"] == "BUY"), "signal"] = None
        return df


# ──────────────────────────────────────────────────────
# 상태 분포 출력 유틸
# ──────────────────────────────────────────────────────

def show_states(market=None, unit=None):
    from common.store import load_candles

    strategy = ScalpingStrategy(market, unit)
    df = load_candles(strategy.market, strategy.unit)
    if df.empty:
        print("[!] 캔들 데이터 없음. 먼저 backtest.collect 실행하세요.")
        return

    df = strategy._add_indicators(df)
    df = strategy._detect_raw_state(df)
    df = strategy._apply_stability(df)

    print(f"\n[상태 분포] {strategy.market} {strategy.unit} — {len(df)}봉")
    print("-" * 40)

    counts = df["state"].value_counts()
    total  = counts.sum()

    for state, cnt in counts.items():
        bar   = "█" * int(cnt / total * 30)
        s_cfg = scfg.all_states().get(state)
        note  = s_cfg.strategy if s_cfg and s_cfg.active else "거래 안 함"
        print(f"  {state:<14} {cnt:>4}봉 ({cnt/total*100:4.1f}%) {bar}  [{note}]")

    print("-" * 40)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--show-states", action="store_true")
    parser.add_argument("--market", default=None)
    parser.add_argument("--unit",   default=None)
    parser.add_argument("--start",  default=None, help="백테스트 시작일 (예: 2024-10-01)")
    parser.add_argument("--end",    default=None, help="백테스트 종료일 (예: 2024-10-07)")
    args = parser.parse_args()

    if args.show_states:
        show_states(args.market, args.unit)
    else:
        from common.store import init_db
        init_db()
        ScalpingStrategy(args.market, args.unit).run(
            start=args.start, end=args.end
        )

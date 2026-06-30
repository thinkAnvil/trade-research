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
from backtest.strategies.engine import BaseStrategy, FEE

# trend_matrix의 config.yaml 대신 scalping 전용 yaml을 로드
_SCALPING_CONFIG_PATH = Path(__file__).parent.parent / "config_scalping.yaml"
scfg = Config(_SCALPING_CONFIG_PATH)

_mock_news_block_pct: int = 0
# CLI --news-block 으로 override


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
        df = self._calc_conviction(df)
        df = self._generate_by_state(df)
        df = self._apply_trend_filter(df)
        df = self._apply_mock_news_filter(df)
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
        df["bb_width"]   = bw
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

        # ATR (True Range 이동평균)
        atr_cfg = scfg.atr_stop
        if atr_cfg:
            hl  = df["high"] - df["low"]
            hpc = (df["high"] - df["close"].shift(1)).abs()
            lpc = (df["low"]  - df["close"].shift(1)).abs()
            tr  = pd.concat([hl, hpc, lpc], axis=1).max(axis=1)
            df["atr"] = tr.rolling(atr_cfg.period).mean()
        else:
            df["atr"] = None

        # 단기 추세 필터 MA (60봉 = 1시간)
        f_ma = t.trend_filter_ma
        if f_ma:
            df["ma_trend"] = df["close"].rolling(f_ma).mean()
        else:
            df["ma_trend"] = None

        # 하락장 필터 MA (480봉 = 8시간)
        b_ma = t.bear_filter_ma
        if b_ma:
            df["ma_bear"] = df["close"].rolling(b_ma).mean()
        else:
            df["ma_bear"] = None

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
    # 4단계: 확신 배율 계산 (거래량 × BB 폭)
    # ──────────────────────────────────────────────────────

    def _calc_conviction(self, df: pd.DataFrame) -> pd.DataFrame:
        c = scfg.conviction
        if c is None:
            df["conviction"] = 1.0
            return df

        # 거래량 배율 (모든 전략 공통)
        vol_mult = df["volume_ratio"].clip(c.volume_min, c.volume_max)

        # trend_follow 전용 BB 확장 배율
        bb_avg  = df["bb_width"].rolling(c.trend_follow_bb_period).mean()
        bb_mult = (df["bb_width"] / bb_avg).clip(
            c.trend_follow_bb_min, c.trend_follow_bb_max
        )

        # 기본값: volume만 적용
        raw = vol_mult.copy()

        # trend_follow 상태에만 BB 배율 추가
        trend_states = {
            name for name, sc in scfg.all_states().items()
            if sc.strategy == "trend_follow"
        }
        trend_mask = df["state"].isin(trend_states)
        raw[trend_mask] = (vol_mult * bb_mult)[trend_mask]

        df["conviction"] = raw.clip(c.total_min, c.total_max).fillna(1.0)
        return df

    # ──────────────────────────────────────────────────────
    # 6단계: 상태별 신호 생성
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
    # 7단계: 추세 필터 (단기 60봉 + 하락장 480봉)
    # ──────────────────────────────────────────────────────

    def _apply_trend_filter(self, df: pd.DataFrame) -> pd.DataFrame:
        # 단기 필터: 60봉 MA 아래면 BUY 차단 (MA 미준비 시도 차단)
        if scfg.trend.trend_filter_ma:
            below_trend  = df["close"] < df["ma_trend"]
            ma_not_ready = df["ma_trend"].isna()
            df.loc[(below_trend | ma_not_ready) & (df["signal"] == "BUY"), "signal"] = None

        # 하락장 필터: 480봉 MA 아래면 BUY 차단 (MA 미준비 시에는 허용)
        if scfg.trend.bear_filter_ma:
            ma_ready    = df["ma_bear"].notna()
            below_bear  = ma_ready & (df["close"] < df["ma_bear"])
            df.loc[below_bear & (df["signal"] == "BUY"), "signal"] = None

        return df

    def _apply_mock_news_filter(self, df: pd.DataFrame) -> pd.DataFrame:
        """뉴스 필터 모의 — BUY 신호 중 block_pct%를 고정 시드로 차단.
        통과한 BUY는 news_positive=True 로 마킹 → _simulate에서 max_hold 무제한 적용."""
        import numpy as np
        block_pct = _mock_news_block_pct or scfg.mock_news_block_pct
        df["news_positive"] = False
        if not block_pct:
            return df
        rng     = np.random.default_rng(42)
        buy_idx = df.index[df["signal"] == "BUY"].tolist()
        n_block = round(len(buy_idx) * block_pct / 100)
        if n_block == 0:
            return df
        blocked = set(rng.choice(buy_idx, size=n_block, replace=False).tolist())
        passing = [i for i in buy_idx if i not in blocked]
        df.loc[list(blocked), "signal"] = None
        df.loc[passing, "news_positive"] = True
        print(f"[mock_news] BUY {len(buy_idx)}개 중 {n_block}개 차단, {len(passing)}개 통과 ({block_pct}%)")
        return df

    # ──────────────────────────────────────────────────────
    # 시뮬레이션 (부모 오버라이드) — 확신 배율을 pnl에 반영
    # ──────────────────────────────────────────────────────

    def _simulate(self, df: pd.DataFrame):
        signals_log   = []
        trades_log    = []
        positions     = []
        cash          = 1.0
        # 가용 자본 (전체 자본 = 1.0 기준)

        equity_curve  = []
        # 바(bar)별 포트폴리오 시가평가액

        def _close_position(pos, xp, result_label, remark):
            nonlocal cash
            ep          = pos["entry_price"]
            actual      = pos["actual_size"]
            raw_pnl     = (xp - ep) / ep - 2 * FEE
            port_pnl    = raw_pnl * actual
            # 포트폴리오 기여분

            cash       += actual * (1 + raw_pnl)
            # 자본 회수

            trades_log.append({
                "entry_time":  pos["entry_time"],
                "exit_time":   str(row["date"]),
                "entry_price": ep,
                "exit_price":  round(xp, 0),
                "pnl_pct":     round(port_pnl * 100, 4),
                "result":      "WIN" if port_pnl > 0 else result_label,
            })
            signals_log.append({
                "time":   str(row["date"]),
                "signal": result_label,
                "price":  xp,
                "remark": remark,
            })

        for _, row in df.iterrows():
            sig        = row.get("signal")
            conviction = float(row.get("conviction") or 1.0)

            # ── 포지션별 TIMEOUT / STOP 체크 ────────────────
            remaining = []
            for pos in positions:
                ep     = pos["entry_price"]
                closed = False

                max_hold = pos.get("max_hold_minutes")
                if max_hold is not None:
                    held = (row["date"] - pos["entry_time_dt"]).total_seconds() / 60
                    if held >= max_hold:
                        xp = row["close"]
                        _close_position(pos, xp, "TIMEOUT",
                                        f"hold={held:.0f}m")
                        closed = True

                if not closed:
                    stop_price = pos.get("stop_price")
                    if stop_price is not None and row["low"] <= stop_price:
                        _close_position(pos, stop_price, "STOP",
                                        f"atr_stop={(ep-stop_price)/ep*100:.2f}%")
                        closed = True

                if not closed:
                    remaining.append(pos)

            positions = remaining

            # ── BUY: 잔여 현금 내에서 새 포지션 추가 ────────
            if sig == "BUY":
                atr_val    = row.get("atr")
                atr_cfg    = scfg.atr_stop
                stop_price = None
                if atr_cfg and atr_val is not None and pd.notna(atr_val):
                    stop_price = row["close"] - atr_cfg.multiplier * atr_val
                state_name   = row.get("state")
                max_hold     = None
                position_pct = 100
                if state_name and state_name in scfg.all_states():
                    st           = scfg.state(state_name)
                    max_hold     = st.max_hold_minutes
                    position_pct = st.position_pct
                position_size = min((position_pct / 100) * conviction, 1.0)
                news_positive = bool(row.get("news_positive", False))
                if news_positive:
                    max_hold = None
                # 잔여 현금 이상은 투입 불가 (레버리지 없음)
                actual_size = min(position_size, max(cash, 0.0))
                if actual_size <= 0:
                    pass
                    # 현금 소진 시 진입 스킵

                else:
                    cash -= actual_size
                    positions.append({
                        "entry_time":       str(row["date"]),
                        "entry_time_dt":    row["date"],
                        "entry_price":      row["close"],
                        "conviction":       conviction,
                        "position_size":    position_size,
                        "actual_size":      actual_size,
                        "stop_price":       stop_price,
                        "max_hold_minutes": max_hold,
                    })
                    hold_note = "unlimited" if news_positive else f"{max_hold}m"
                    signals_log.append({
                        "time":   str(row["date"]),
                        "signal": "BUY",
                        "price":  row["close"],
                        "remark": f"size={actual_size:.2f} hold={hold_note} open={len(positions)}",
                    })

            # ── SELL: 보유 중인 모든 포지션 청산 ────────────
            elif sig == "SELL" and positions:
                xp = row["close"]
                n  = len(positions)
                for pos in positions:
                    _close_position(pos, xp, "SELL", f"closed {n} positions")
                positions = []

            # ── 바(bar) 시가평가 equity 기록 ─────────────────
            open_mtm = sum(
                pos["actual_size"] * (row["close"] / pos["entry_price"])
                for pos in positions
            )
            equity_curve.append(cash + open_mtm)

        self._equity_curve = equity_curve
        # _calc_summary에서 사용

        return signals_log, trades_log

    def _calc_summary(self, trades: list[dict]) -> dict:
        """equity_curve 기반 포트폴리오 수익률/MDD 계산."""
        curve = getattr(self, "_equity_curve", None)
        if not curve:
            return super()._calc_summary(trades)

        total_return = (curve[-1] - 1.0) * 100
        peak = 1.0
        mdd  = 0.0
        for v in curve:
            peak = max(peak, v)
            mdd  = min(mdd, (v - peak) / peak * 100)

        wins = sum(1 for t in trades if t["pnl_pct"] > 0)
        n    = len(trades)
        return {
            "total_trades": n,
            "win_rate":     round(wins / n * 100, 1) if n else 0.0,
            "total_return": round(total_return, 2),
            "mdd":          round(mdd, 2),
        }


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
    parser.add_argument("--config",     default=None, help="설정 yaml 파일 경로 (기본: config_scalping.yaml)")
    parser.add_argument("--news-block", type=int,    default=None, metavar="PCT", help="뉴스 필터 모의 — BUY 신호 차단 % (0~100)")
    parser.add_argument("--show-states", action="store_true")
    parser.add_argument("--market", default=None)
    parser.add_argument("--unit",   default=None)
    parser.add_argument("--start",  default=None, help="백테스트 시작일 (예: 2024-10-01)")
    parser.add_argument("--end",    default=None, help="백테스트 종료일 (예: 2024-10-07)")
    args = parser.parse_args()

    if args.config:
        scfg = Config(Path(args.config))
        # 모듈 전역 scfg 덮어쓰기

    if args.news_block is not None:
        _mock_news_block_pct = args.news_block
        # 모듈 전역 변수 덮어쓰기

    if args.show_states:
        show_states(args.market, args.unit)
    else:
        from common.store import init_db
        init_db()
        ScalpingStrategy(args.market, args.unit).run(
            start=args.start, end=args.end
        )

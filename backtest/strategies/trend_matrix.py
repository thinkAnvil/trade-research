"""
추세 매트릭스 전략 (1단계 핵심).

가격 방향(상승/하락/횡보) × 거래량 수준(많음/보통/적음) 으로
9가지 시장 상태를 감지하고, 각 상태에 맞는 전략과 파라미터를
config.yaml에서 읽어 신호를 생성한다.

실행:
    .venv/bin/python -m backtest.strategies.trend_matrix
    .venv/bin/python -m backtest.strategies.trend_matrix --show-states
"""

import argparse

import pandas as pd

from backtest.config_loader import cfg, StateConfig
# 설정값 싱글톤

from backtest.strategies.engine import BaseStrategy
# 공통 백테스트 엔진


class TrendMatrixStrategy(BaseStrategy):

    name = "trend_matrix"
    # DB 저장 시 사용되는 전략 이름

    def __init__(self, market=None, unit=None):
        # market/unit을 따로 안 넘기면 config.yaml의 기본값 사용
        market = market or cfg.market.symbol
        unit   = unit   or cfg.market.unit
        # 부모 클래스(BaseStrategy) 초기화. stop_loss는 상태별로 다르므로 여기선 None
        super().__init__(market, unit)

    # ──────────────────────────────────────────────────────
    # generate_signals: BaseStrategy가 호출하는 진입점
    # 4단계 파이프라인을 순서대로 실행하고 df를 반환한다
    # ──────────────────────────────────────────────────────

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        df = self._add_indicators(df)
        # 1단계: RSI, MA, 볼린저 등 지표 계산

        df = self._detect_raw_state(df)
        # 2단계: 봉마다 원시 상태 감지

        df = self._apply_stability(df)
        # 3단계: 휩소 방지 (연속 N봉 확인)

        df = self._generate_by_state(df)
        # 4단계: 확정 상태에 맞는 신호 생성

        df = self._apply_trend_filter(df)
        # 5단계: 장기 추세 필터 (하락장 BUY 차단)

        return df

    # ──────────────────────────────────────────────────────
    # 1단계: 지표 계산
    # 나중에 신호 생성 시 바로 꺼내 쓸 수 있도록 미리 모두 계산해둔다
    # ──────────────────────────────────────────────────────

    def _add_indicators(self, df: pd.DataFrame) -> pd.DataFrame:
        # config.yaml에서 각 전략의 파라미터를 읽어온다
        t     = cfg.trend
        # 추세 감지 기준

        s_rsi = cfg.strategy_params("rsi_reversal")
        # RSI 전략 기본값

        s_bb  = cfg.strategy_params("bb_breakout")
        # 볼린저 전략 기본값

        s_ma  = cfg.strategy_params("trend_follow")
        # MA 추세추종 기본값

        # ── 가격 방향 판단용: 최근 N봉 누적 수익률 ──────────────
        # pct_change(5): 5봉 전 종가 대비 현재 종가의 변화율(%)
        # 예) 5봉 전 100만원, 현재 103만원 → 3.0%
        df["price_chg_pct"] = df["close"].pct_change(t.price_lookback) * 100

        # ── 거래량 비율 ──────────────────────────────────────────
        # 현재 거래량이 최근 20봉 평균 대비 몇 배인지
        # 예) 평균 100BTC, 현재 250BTC → volume_ratio = 2.5 → "많음"
        df["volume_ma"]    = df["volume"].rolling(t.volume_ma_period).mean()
        df["volume_ratio"] = df["volume"] / df["volume_ma"]

        # ── RSI (Relative Strength Index) ────────────────────────
        # 최근 N봉 중 상승한 평균 / 하락한 평균의 비율로 과매수/과매도를 판단
        period = s_rsi["period"]
        # 기본 14봉

        delta  = df["close"].diff()
        # 봉마다 종가 변화량

        gain   = delta.clip(lower=0).rolling(period).mean()
        # 오른 봉들의 평균 상승폭

        loss   = (-delta.clip(upper=0)).rolling(period).mean()
        # 내린 봉들의 평균 하락폭

        rs     = gain / loss.replace(0, float("nan"))
        # 0으로 나누기 방지

        df["rsi"] = 100 - 100 / (1 + rs)
        # RSI 해석: 70 이상 → 과매수(너무 많이 오름), 30 이하 → 과매도(너무 많이 내림)

        # ── 볼린저밴드 ──────────────────────────────────────────
        bb_p  = s_bb["period"]
        # 기본 20봉

        std_d = s_bb["std_dev"]
        # 기본 표준편차 2배

        sq_w  = s_bb["squeeze_window"]
        # 수축 감지 윈도우 5봉

        mid   = df["close"].rolling(bb_p).mean()
        # 중간선 (20봉 이동평균)

        std   = df["close"].rolling(bb_p).std()
        # 표준편차

        df["bb_upper"] = mid + std_d * std
        # 상단선 = 중간 + 2σ

        df["bb_lower"] = mid - std_d * std
        # 하단선 = 중간 - 2σ

        # 밴드폭 = (상단 - 하단) / 중간. 작을수록 변동성이 줄어든 것 (수축)
        bw     = (df["bb_upper"] - df["bb_lower"]) / mid
        # 최근 5봉 중 밴드폭이 최소인 봉 = 수축 직전 상태
        bw_min = bw.rolling(sq_w).min()
        df["bb_squeeze"] = bw == bw_min
        # True인 봉이 수축 발생 봉

        # 신호 생성 시 이전 봉의 밴드 기준으로 돌파 여부를 판단하기 위해 shift
        df["bb_upper_prev"] = df["bb_upper"].shift(1)
        df["bb_lower_prev"] = df["bb_lower"].shift(1)

        # ── MA 교차 ──────────────────────────────────────────────
        fast = s_ma["fast_ma"]
        # 빠른 이동평균 (기본 20봉)

        slow = s_ma["slow_ma"]
        # 느린 이동평균 (기본 60봉)

        df["ma_fast"] = df["close"].rolling(fast).mean()
        df["ma_slow"] = df["close"].rolling(slow).mean()

        # 골든크로스: 이전 봉에선 fast ≤ slow 였는데 현재 봉에서 fast > slow 로 전환
        # → 단기 평균이 장기 평균을 위로 뚫고 올라옴 = 상승 신호
        df["golden_cross"] = (
            (df["ma_fast"].shift(1) <= df["ma_slow"].shift(1)) &
            (df["ma_fast"] > df["ma_slow"])
        )
        # 데드크로스: 반대 방향. fast가 slow 아래로 내려옴 = 하락 신호
        df["dead_cross"] = (
            (df["ma_fast"].shift(1) >= df["ma_slow"].shift(1)) &
            (df["ma_fast"] < df["ma_slow"])
        )

        # ── 장기 추세 필터용 MA ───────────────────────────────────
        f_ma = t.trend_filter_ma
        if f_ma:
            df["ma_trend"] = df["close"].rolling(f_ma).mean()
        else:
            df["ma_trend"] = None
            # 필터 비활성화 시 None으로 표시

        return df

    # ──────────────────────────────────────────────────────
    # 2단계: 원시 상태 감지
    # 각 봉의 가격 방향 + 거래량 수준을 조합해 상태 이름을 붙인다
    # ──────────────────────────────────────────────────────

    def _detect_raw_state(self, df: pd.DataFrame) -> pd.DataFrame:
        t = cfg.trend
        # 기준값 로드

        def price_dir(chg):
            """가격 변화율(%) → 방향 문자열"""
            if pd.isna(chg):
                return None
                # 지표가 아직 계산 안 된 초기 봉

            if chg >= t.price_up_pct:
                # 예) +0.3% 이상

                return "up"
            if chg <= -t.price_down_pct:
                # 예) -0.3% 이하

                return "down"
            return "flat"
            # 그 사이 → 횡보

        def vol_level(ratio):
            """거래량 비율 → 수준 문자열"""
            if pd.isna(ratio):
                return None
            if ratio >= t.volume_high_ratio:
                # 예) 평균의 2배 이상

                return "high"
            if ratio <= t.volume_low_ratio:
                # 예) 평균의 0.5배 이하

                return "low"
            return "mid"
            # 그 사이 → 보통

        # 각 봉에 가격 방향과 거래량 수준을 컬럼으로 추가
        df["price_dir"] = df["price_chg_pct"].map(price_dir)
        df["vol_level"] = df["volume_ratio"].map(vol_level)

        # 두 값을 합쳐 최종 상태 이름 생성
        # 예) price_dir="flat", vol_level="mid" → raw_state="flat_mid"
        # 둘 중 하나라도 None이면 None (초기 봉 등 지표 미계산 구간)
        df["raw_state"] = df.apply(
            lambda r: f"{r['price_dir']}_{r['vol_level']}"
            if r["price_dir"] and r["vol_level"] else None,
            axis=1,
        )
        return df

    # ──────────────────────────────────────────────────────
    # 3단계: 안정성 필터 (휩소 방지)
    #
    # "휩소(Whipsaw)": 상태가 짧게 왔다 갔다 해서 전략이 계속 바뀌는 현상
    # 예) flat→up→flat→up→flat (매번 다른 전략으로 전환)
    #
    # 해결책: min_state_hold봉 연속 같은 상태여야만 실제로 전환
    # 그 전까지는 이전 상태를 유지 (관성 부여)
    # ──────────────────────────────────────────────────────

    def _apply_stability(self, df: pd.DataFrame) -> pd.DataFrame:
        min_hold  = cfg.trend.min_state_hold
        # 기본 3봉

        raw       = df["raw_state"].tolist()
        # 원시 상태 리스트

        effective = [None] * len(raw)
        # 확정 상태 리스트 (결과물)

        for i in range(len(raw)):
            if i == 0:
                # 첫 봉은 비교할 이전 봉이 없으므로 그대로 사용
                effective[i] = raw[i]
                continue

            # 현재 봉을 포함해 최근 min_hold개 봉의 상태를 확인
            # 예) min_hold=3, i=10 → raw[8], raw[9], raw[10]
            window   = raw[max(0, i - min_hold + 1): i + 1]

            # 윈도우 안의 상태가 전부 같고 None이 없으면 → 상태 전환 확정
            all_same = (
                len(set(w for w in window if w)) == 1
                # 고유 상태가 1가지

                and None not in window
                # None 없음

            )

            if all_same:
                effective[i] = raw[i]
                # 새 상태로 전환

            else:
                effective[i] = effective[i - 1]
                # 이전 확정 상태 유지

        df["state"] = effective
        # 확정된 상태를 새 컬럼으로 추가

        return df

    # ──────────────────────────────────────────────────────
    # 4단계: 상태별 신호 생성
    # 각 봉의 확정 상태를 보고, 해당 상태의 전략으로 BUY/SELL/None 결정
    # ──────────────────────────────────────────────────────

    def _generate_by_state(self, df: pd.DataFrame) -> pd.DataFrame:
        df["signal"] = None
        # 기본값은 신호 없음

        for i, row in df.iterrows():
            state_name = row.get("state")

            # 상태가 없거나 config에 없는 이름이면 건너뜀
            if not state_name or state_name not in cfg.all_states():
                continue

            state = cfg.state(state_name)

            # active=False면 거래 안 함 (hold 전략이거나 position_pct=0)
            if not state.active:
                continue

            # 해당 상태의 전략으로 신호를 계산해서 넣음
            df.at[i, "signal"] = self._signal_for(row, state)

        return df

    def _signal_for(self, row: pd.Series, state: StateConfig):
        """
        상태 설정(state)과 해당 봉의 지표값(row)을 보고
        BUY / SELL / None 중 하나를 반환한다.
        """
        strategy = state.strategy
        # 전략 기본 파라미터 로드 (config.yaml의 strategies: 섹션)
        params   = cfg.strategy_params(strategy)

        if strategy == "rsi_reversal":
            # 상태별 RSI 기준이 있으면 그것을 우선 사용, 없으면 전략 기본값 사용
            # 예) down_low 상태는 rsi_oversold=20 으로 더 극단적인 값 사용
            oversold   = state.rsi_oversold   or params.get("oversold",   30)
            overbought = state.rsi_overbought or params.get("overbought", 70)
            rsi = row.get("rsi")
            if pd.isna(rsi):
                return None
                # 지표 미계산 구간은 신호 없음

            if rsi < oversold:
                # 너무 많이 내렸다 → 반등 기대 → 매수

                return "BUY"
            if rsi > overbought:
                # 너무 많이 올랐다 → 되돌림 기대 → 매도

                return "SELL"

        elif strategy == "bb_breakout":
            # 수축(squeeze)이 발생한 봉에서만 신호 생성
            # 수축 = 변동성이 줄어든 상태 → 곧 큰 움직임이 올 것을 기대
            if not row.get("bb_squeeze"):
                return None
                # 수축 아니면 신호 없음

            # 이전 봉의 상단밴드를 현재 종가가 넘으면 → 상방 돌파 → 매수
            if row["close"] > row["bb_upper_prev"]:
                return "BUY"
            # 이전 봉의 하단밴드 아래로 내려가면 → 하방 이탈 → 매도(청산)
            if row["close"] < row["bb_lower_prev"]:
                return "SELL"

        elif strategy == "trend_follow":
            # 골든크로스 발생 봉 → 추세 시작으로 보고 매수
            if row.get("golden_cross"):
                return "BUY"
            # 데드크로스 발생 봉 → 추세 전환으로 보고 청산
            if row.get("dead_cross"):
                return "SELL"

        return None
        # 위 조건 모두 해당 없으면 신호 없음

    # ──────────────────────────────────────────────────────
    # 5단계: 장기 추세 필터
    # 종가가 장기 MA 아래에 있으면 BUY 신호를 모두 None으로 지운다.
    # 하락장에서 단기적으로 "상승처럼 보이는 구간"에 진입하는 것을 방지.
    # ──────────────────────────────────────────────────────

    def _apply_trend_filter(self, df: pd.DataFrame) -> pd.DataFrame:
        # trend_filter_ma가 0이거나 None이면 필터를 쓰지 않는다
        if not cfg.trend.trend_filter_ma:
            return df

        # ma_trend가 NaN인 봉(초기 워밍업 구간)도 BUY 차단
        # 종가 < 장기 MA → 하락 추세로 판단 → BUY 신호 제거
        below_trend = df["close"] < df["ma_trend"]
        ma_not_ready = df["ma_trend"].isna()
        block = below_trend | ma_not_ready

        # BUY 신호만 차단. 보유 중인 포지션의 SELL/STOP은 건드리지 않는다
        df.loc[block & (df["signal"] == "BUY"), "signal"] = None
        return df


# ──────────────────────────────────────────────────────
# 상태 분포 출력 유틸
# 전략을 돌리기 전에 "어떤 상태가 얼마나 나타나는지" 먼저 확인할 때 사용
# ──────────────────────────────────────────────────────

def show_states(market=None, unit=None):
    from common.store import load_candles

    strategy = TrendMatrixStrategy(market, unit)

    # DB에서 캔들 로드
    df = load_candles(strategy.market, strategy.unit)
    if df.empty:
        print("[!] 캔들 데이터 없음. 먼저 backtest.collect 실행하세요.")
        return

    # 지표 계산 → 상태 감지 → 안정성 필터까지만 실행 (신호 생성 전)
    df = strategy._add_indicators(df)
    df = strategy._detect_raw_state(df)
    df = strategy._apply_stability(df)

    print(f"\n[상태 분포] {strategy.market} {strategy.unit} — {len(df)}봉")
    print("-" * 40)

    counts = df["state"].value_counts()
    total  = counts.sum()

    for state, cnt in counts.items():
        # 비율에 비례한 막대 시각화 (최대 30칸)
        bar   = "█" * int(cnt / total * 30)
        s_cfg = cfg.all_states().get(state)
        note  = s_cfg.strategy if s_cfg and s_cfg.active else "거래 안 함"
        print(f"  {state:<14} {cnt:>4}봉 ({cnt/total*100:4.1f}%) {bar}  [{note}]")

    print("-" * 40)


# ──────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--show-states", action="store_true",
                        help="백테스트 없이 상태 분포만 출력")
    parser.add_argument("--market", default=None, help="종목 코드 (기본: config.yaml 값)")
    parser.add_argument("--unit",   default=None, help="캔들 단위 (기본: config.yaml 값)")
    parser.add_argument("--start",  default=None, help="백테스트 시작일 (예: 2024-10-01)")
    parser.add_argument("--end",    default=None, help="백테스트 종료일 (예: 2024-12-31)")
    args = parser.parse_args()

    if args.show_states:
        show_states(args.market, args.unit)
    else:
        from common.store import init_db
        init_db()
        TrendMatrixStrategy(args.market, args.unit).run(
            start=args.start, end=args.end
        )

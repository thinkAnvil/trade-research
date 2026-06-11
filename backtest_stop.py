"""
손절(stop-loss) 효과 비교 백테스트.

같은 MA 교차 전략을 두 가지로 돌려 비교한다:
  (A) 손절 없음 : 골든크로스에 사고, 데드크로스에만 판다
  (B) 손절 있음 : 위와 같되, 산 가격보다 STOP% 떨어지면 즉시 판다

실행:  .venv/bin/python backtest_stop.py
결과:  성과 비교 출력 + data/KRW-BTC_stop.png

⚠️ 과거 가정 결과일 뿐 미래 수익을 보장하지 않음.
"""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

# ── 설정값 ──────────────────────────────
MARKET = "KRW-BTC"
SHORT_MA = 20
LONG_MA = 60
FEE = 0.0005     # 거래당 수수료 0.05%
STOP = 0.10      # 손절선: 산 가격보다 10% 빠지면 매도

DATA_DIR = Path(__file__).parent / "data"


def load_data(market: str) -> pd.DataFrame:
    df = pd.read_csv(DATA_DIR / f"{market}_days.csv")
    df["date"] = pd.to_datetime(df["date"])
    df["ma_short"] = df["close"].rolling(SHORT_MA).mean()
    df["ma_long"] = df["close"].rolling(LONG_MA).mean()
    df["signal"] = (df["ma_short"] > df["ma_long"]).astype(int)
    return df


def simulate(df: pd.DataFrame, use_stop: bool) -> pd.Series:
    """
    하루하루 매매를 흉내 내서 '날마다 보유 여부(position)'를 만든다.
    use_stop=True 면 손절 규칙을 적용한다.

    [왜 for 반복문인가]
    손절은 '내가 얼마에 샀는지(entry)'를 기억해야 판단할 수 있다.
    이렇게 '이전 상태를 기억해 다음 결정에 쓰는' 계산은 pandas 한 줄로는 안 되고,
    날짜를 순서대로 밟으며 상태 변수를 갱신해야 한다 -> 그래서 반복문을 쓴다.
    (반대로 이동평균/수익률처럼 각 줄을 독립적으로 계산하는 건 pandas 한 줄이 낫다.)
    """
    # 반복문에서 close[t] 처럼 번호로 하나씩 꺼내 쓰려고 리스트로 변환한다.
    close = df["close"].to_list()
    signal = df["signal"].to_list()
    n = len(df)

    # ── 날짜를 밟는 동안 '기억'해 들고 다니는 상태 변수들 ──
    holding = False     # 지금 코인을 들고 있나? (True/False)
    entry = 0.0         # 산 가격. 손절선(entry*0.9)을 계산하려고 기억해 둔다
    position = [0] * n  # 결과 기록용. [0,0,0,...] n개. 그날 보유했으면 1로 채운다

    for t in range(n):  # t = 0일차, 1일차, ... 마지막 날까지 하루씩
        # 오늘의 보유 상태는 '어제 장 마감 때 정해진' 것이다 (미래 훔쳐보기 방지).
        # 1 if holding else 0  =  holding이 True면 1, 아니면 0 (삼항식)
        position[t] = 1 if holding else 0

        # ── 오늘 막 '크로스가 발생한 날'인지 판정 ──
        # signal==1 인 모든 날이 아니라, 위/아래로 '막 뚫은 그 순간'만 잡는다.
        # and = 두 조건이 모두 참일 때만 True
        golden = signal[t] == 1 and signal[t - 1] == 0  # 어제 0 -> 오늘 1 (골든크로스)
        dead = signal[t] == 0 and signal[t - 1] == 1    # 어제 1 -> 오늘 0 (데드크로스)

        # ── 오늘 종가를 확인한 뒤, '내일' 상태를 결정한다 (상태에 따라 두 갈래) ──
        if holding:  # [보유 중] 언제 팔까?
            # entry*(1-STOP) = 산값의 90%. 종가가 이 손절선 이하로 떨어졌나?
            # (use_stop이 False면 손절 규칙 자체를 끈다)
            stop_hit = use_stop and close[t] <= entry * (1 - STOP)
            if stop_hit or dead:
                holding = False  # 손절선에 닿았거나 데드크로스 -> 매도
        else:  # [현금 보유] 언제 살까?
            if golden:
                holding = True   # 골든크로스 -> 매수
                entry = close[t]  # ★ 산 가격을 기억해 둬야 나중에 손절선을 잴 수 있다

    # 다 채운 position 리스트를 pandas Series로 돌려준다 (뒤에서 수익률 계산에 사용).
    return pd.Series(position, index=df.index)


def equity_and_stats(df: pd.DataFrame, position: pd.Series):
    """
    보유 여부(position)로부터 자산곡선과 성과지표를 계산한다.
    (여기는 pandas 한 줄 계산들 - 각 줄을 독립적으로 처리하므로 반복문이 필요 없다)
    """
    # 시장의 일별 수익률: 오늘 종가 / 어제 종가 - 1
    market_ret = df["close"].pct_change().fillna(0)
    # 포지션이 바뀐 날(0->1 또는 1->0)이 곧 매매한 날. diff로 변화를 잡고 abs로 부호 무시
    trade = position.diff().abs().fillna(0)        # 매매가 일어난 날 = 1
    # 전략 수익 = 보유 중(1)일 때만 시장 수익을 먹고, 매매한 날엔 수수료를 뺀다
    strat_ret = position * market_ret - trade * FEE
    # 자산곡선: 1원에서 시작해 매일 (1+수익)을 누적으로 곱한다
    equity = (1 + strat_ret).cumprod()

    # 최대 낙폭(MDD): 그때까지의 고점(cummax) 대비 가장 깊었던 낙폭(%)
    mdd = (equity / equity.cummax() - 1).min() * 100
    total = (equity.iloc[-1] - 1) * 100  # 최종 자산배수 -> 총수익률(%)
    n_trades = int(trade.sum())          # 매매한 날을 다 더하면 총 매매 횟수
    return equity, total, mdd, n_trades


def main():
    df = load_data(MARKET)

    # 같은 simulate 함수를 use_stop 값만 바꿔 두 번 호출한다.
    # -> 손절 여부 빼고는 완전히 같은 조건이라 비교가 공정하다.
    pos_base = simulate(df, use_stop=False)   # (A) 손절 없음
    pos_stop = simulate(df, use_stop=True)    # (B) 손절 있음

    # 함수가 여러 값(자산곡선, 총수익, MDD, 매매횟수)을 한꺼번에 돌려주고,
    # 그걸 여러 변수에 한 번에 나눠 받는다.
    eq_base, tot_b, mdd_b, n_b = equity_and_stats(df, pos_base)
    eq_stop, tot_s, mdd_s, n_s = equity_and_stats(df, pos_stop)

    print("=" * 52)
    print(f"종목 {MARKET}  전략 MA{SHORT_MA}x{LONG_MA}  손절선 {STOP*100:.0f}%")
    print(f"기간 {df['date'].iloc[0].date()} ~ {df['date'].iloc[-1].date()}")
    print("-" * 52)
    print(f"(A) 손절없음  총수익 {tot_b:+6.1f}%   MDD {mdd_b:6.1f}%   매매 {n_b}회")
    print(f"(B) 손절있음  총수익 {tot_s:+6.1f}%   MDD {mdd_s:6.1f}%   매매 {n_s}회")
    print("=" * 52)

    plt.figure(figsize=(12, 6))
    plt.plot(df["date"], eq_base, label="No Stop-loss")
    plt.plot(df["date"], eq_stop, label=f"Stop-loss {int(STOP*100)}%")
    plt.axhline(1.0, color="gray", linewidth=0.8, linestyle="--")
    plt.title(f"{MARKET} - Stop-loss Effect (start = 1.0)")
    plt.xlabel("Date")
    plt.ylabel("Equity (x)")
    plt.legend()
    plt.grid(alpha=0.3)
    plt.tight_layout()
    out_path = DATA_DIR / f"{MARKET}_stop.png"
    plt.savefig(out_path, dpi=120)
    print(f"[OK] 비교 차트 저장 -> {out_path}")


if __name__ == "__main__":
    main()

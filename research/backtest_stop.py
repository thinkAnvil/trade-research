"""
손절(stop-loss) 효과 비교 백테스트.

같은 MA 교차 전략을 두 가지로 돌려 비교한다:
  (A) 손절 없음 : 골든크로스에 사고, 데드크로스에만 판다
  (B) 손절 있음 : 위와 같되, 산 가격보다 STOP% 떨어지면 즉시 판다

실행:  .venv/bin/python -m research.backtest_stop
결과:  성과 비교 출력 + data/KRW-BTC_stop.png

⚠️ 과거 가정 결과일 뿐 미래 수익을 보장하지 않음.
"""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

MARKET = "KRW-BTC"
SHORT_MA = 20
LONG_MA = 60
FEE = 0.0005     # 거래당 수수료 0.05%
STOP = 0.10      # 손절선: 산 가격보다 10% 빠지면 매도

DATA_DIR = Path(__file__).parent.parent / "data"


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
    close = df["close"].to_list()
    signal = df["signal"].to_list()
    n = len(df)

    holding = False
    entry = 0.0
    position = [0] * n

    for t in range(n):
        position[t] = 1 if holding else 0

        golden = signal[t] == 1 and signal[t - 1] == 0
        dead = signal[t] == 0 and signal[t - 1] == 1

        if holding:
            stop_hit = use_stop and close[t] <= entry * (1 - STOP)
            if stop_hit or dead:
                holding = False
        else:
            if golden:
                holding = True
                entry = close[t]

    return pd.Series(position, index=df.index)


def equity_and_stats(df: pd.DataFrame, position: pd.Series):
    """보유 여부(position)로부터 자산곡선과 성과지표를 계산한다."""
    market_ret = df["close"].pct_change().fillna(0)
    trade = position.diff().abs().fillna(0)
    strat_ret = position * market_ret - trade * FEE
    equity = (1 + strat_ret).cumprod()
    mdd = (equity / equity.cummax() - 1).min() * 100
    total = (equity.iloc[-1] - 1) * 100
    n_trades = int(trade.sum())
    return equity, total, mdd, n_trades


def main():
    df = load_data(MARKET)

    pos_base = simulate(df, use_stop=False)
    pos_stop = simulate(df, use_stop=True)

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

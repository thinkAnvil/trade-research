"""
이동평균 교차(골든/데드크로스) 전략 백테스트.

준비:  먼저 common.candle_client 로 data/ 에 csv가 있어야 함
실행:  .venv/bin/python -m research.backtest
결과:  성과 요약 출력 + data/KRW-BTC_backtest.png (자산 곡선)

⚠️ 여기 나오는 수익률은 '과거에 이렇게 했다면'이라는 가정 결과일 뿐,
   미래 수익을 보장하지 않습니다.
"""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

MARKET = "KRW-BTC"
SHORT_MA = 20
LONG_MA = 60
FEE = 0.0005       # 거래당 수수료 0.05% (Upbit 원화마켓 공시 기준)

DATA_DIR = Path(__file__).parent.parent / "data"


def load_data(market: str) -> pd.DataFrame:
    df = pd.read_csv(DATA_DIR / f"{market}_days.csv")
    df["date"] = pd.to_datetime(df["date"])
    return df


def run_backtest(df: pd.DataFrame) -> pd.DataFrame:
    """전략 신호와 일별 수익을 계산해 표에 채워 넣는다."""
    df["ma_short"] = df["close"].rolling(SHORT_MA).mean()
    df["ma_long"] = df["close"].rolling(LONG_MA).mean()
    df["signal"] = (df["ma_short"] > df["ma_long"]).astype(int)
    df["position"] = df["signal"].shift(1).fillna(0)
    df["market_ret"] = df["close"].pct_change().fillna(0)
    df["strat_ret"] = df["position"] * df["market_ret"]
    df["trade"] = df["position"].diff().abs().fillna(0)
    df["strat_ret"] = df["strat_ret"] - df["trade"] * FEE
    df["strat_equity"] = (1 + df["strat_ret"]).cumprod()
    df["hold_equity"] = (1 + df["market_ret"]).cumprod()
    return df


def max_drawdown(equity: pd.Series) -> float:
    """고점 대비 최대 낙폭(MDD, %)."""
    peak = equity.cummax()
    drawdown = equity / peak - 1
    return drawdown.min() * 100


def print_summary(df: pd.DataFrame):
    n_trades = int(df["trade"].sum())
    strat_final = df["strat_equity"].iloc[-1]
    hold_final = df["hold_equity"].iloc[-1]

    print("=" * 46)
    print(f"종목: {MARKET}   전략: MA{SHORT_MA} x MA{LONG_MA} 교차")
    print(f"기간: {df['date'].iloc[0].date()} ~ {df['date'].iloc[-1].date()}")
    print(f"매매 횟수: {n_trades} 회  (수수료 {FEE*100:.2f}%/회 반영)")
    print("-" * 46)
    print(f"[전략]      총수익률 {(strat_final-1)*100:+.1f}%   MDD {max_drawdown(df['strat_equity']):.1f}%")
    print(f"[보유만]    총수익률 {(hold_final-1)*100:+.1f}%   MDD {max_drawdown(df['hold_equity']):.1f}%")
    print("=" * 46)


def draw_equity(df: pd.DataFrame):
    plt.figure(figsize=(12, 6))
    plt.plot(df["date"], df["strat_equity"], label=f"Strategy (MA{SHORT_MA}x{LONG_MA})")
    plt.plot(df["date"], df["hold_equity"], label="Buy & Hold", linewidth=1)
    plt.axhline(1.0, color="gray", linewidth=0.8, linestyle="--")
    plt.title(f"{MARKET} Backtest - Equity Curve (start = 1.0)")
    plt.xlabel("Date")
    plt.ylabel("Equity (x)")
    plt.legend()
    plt.grid(alpha=0.3)
    plt.tight_layout()
    out_path = DATA_DIR / f"{MARKET}_backtest.png"
    plt.savefig(out_path, dpi=120)
    print(f"[OK] 자산곡선 저장 -> {out_path}")


def main():
    df = load_data(MARKET)
    df = run_backtest(df)
    print_summary(df)
    draw_equity(df)


if __name__ == "__main__":
    main()

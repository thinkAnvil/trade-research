"""
이동평균 교차(골든/데드크로스) 전략 백테스트.

준비:  먼저 fetch_candles.py 로 data/ 에 csv가 있어야 함
실행:  .venv/bin/python backtest.py
결과:  성과 요약 출력 + data/KRW-BTC_backtest.png (자산 곡선)

⚠️ 여기 나오는 수익률은 '과거에 이렇게 했다면'이라는 가정 결과일 뿐,
   미래 수익을 보장하지 않습니다.
"""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

# ── 설정값 ──────────────────────────────
MARKET = "KRW-BTC"
SHORT_MA = 20      # 단기 이동평균
LONG_MA = 60       # 장기 이동평균
FEE = 0.0005       # 거래당 수수료 0.05% (Upbit 원화마켓 공시 기준)

DATA_DIR = Path(__file__).parent / "data"


def load_data(market: str) -> pd.DataFrame:
    df = pd.read_csv(DATA_DIR / f"{market}_days.csv")
    df["date"] = pd.to_datetime(df["date"])
    return df


def run_backtest(df: pd.DataFrame) -> pd.DataFrame:
    """전략 신호와 일별 수익을 계산해 표에 채워 넣는다."""
    # 1) 이동평균 2개
    df["ma_short"] = df["close"].rolling(SHORT_MA).mean()
    df["ma_long"] = df["close"].rolling(LONG_MA).mean()

    # 2) 신호: 단기선이 장기선 위면 1(보유 희망), 아니면 0(현금)
    df["signal"] = (df["ma_short"] > df["ma_long"]).astype(int)

    # 3) 실제 포지션: '어제' 신호대로 오늘 보유 (미래 훔쳐보기 방지)
    df["position"] = df["signal"].shift(1).fillna(0)

    # 4) 시장의 일별 수익률 (오늘 종가 / 어제 종가 - 1)
    df["market_ret"] = df["close"].pct_change().fillna(0)

    # 5) 전략 수익률 = 보유 중일 때만 시장 수익을 얻음
    df["strat_ret"] = df["position"] * df["market_ret"]

    # 6) 매매가 일어난 날(포지션이 바뀐 날)엔 수수료 차감
    df["trade"] = df["position"].diff().abs().fillna(0)  # 0->1 또는 1->0 이면 1
    df["strat_ret"] = df["strat_ret"] - df["trade"] * FEE

    # 7) 누적 자산 (1원으로 시작했다고 보고 곱해 나감)
    df["strat_equity"] = (1 + df["strat_ret"]).cumprod()
    df["hold_equity"] = (1 + df["market_ret"]).cumprod()  # 비교용: 사서 들고만 있기
    return df


def max_drawdown(equity: pd.Series) -> float:
    """고점 대비 최대 낙폭(MDD, %). 자산이 정점에서 얼마나 빠졌나."""
    peak = equity.cummax()          # 그 시점까지의 최고 자산
    drawdown = equity / peak - 1    # 고점 대비 현재 낙폭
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
    plt.axhline(1.0, color="gray", linewidth=0.8, linestyle="--")  # 본전(1.0) 기준선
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

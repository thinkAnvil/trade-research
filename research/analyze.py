"""
받아둔 캔들 데이터를 분석하고 차트를 그린다.

준비:  먼저 common.candle_client 를 실행해 data/ 에 csv가 있어야 함
실행:  .venv/bin/python -m research.analyze
결과:  data/KRW-BTC_chart.png  차트 이미지 생성 + 기본 통계 출력
"""

from pathlib import Path

import matplotlib
matplotlib.use("Agg")  # 화면 없는 서버에서도 이미지 파일로 저장 가능하게
import matplotlib.pyplot as plt
import pandas as pd

MARKET = "KRW-BTC"
SHORT_MA = 20
LONG_MA = 60

DATA_DIR = Path(__file__).parent.parent / "data"


def load_data(market: str) -> pd.DataFrame:
    """data/ 폴더의 csv를 읽어 표로 돌려준다."""
    csv_path = DATA_DIR / f"{market}_days.csv"
    df = pd.read_csv(csv_path)
    df["date"] = pd.to_datetime(df["date"])
    return df


def add_moving_averages(df: pd.DataFrame) -> pd.DataFrame:
    """이동평균선 2개를 새 칼럼으로 추가한다."""
    df[f"ma{SHORT_MA}"] = df["close"].rolling(SHORT_MA).mean()
    df[f"ma{LONG_MA}"] = df["close"].rolling(LONG_MA).mean()
    return df


def print_stats(df: pd.DataFrame):
    """기본 통계를 화면에 출력한다."""
    first = df.iloc[0]
    last = df.iloc[-1]
    change = (last["close"] / first["close"] - 1) * 100

    print("=" * 40)
    print(f"종목: {MARKET}")
    print(f"기간: {first['date'].date()} ~ {last['date'].date()}  ({len(df)}일)")
    print(f"시작가: {first['close']:,.0f} 원")
    print(f"최근가: {last['close']:,.0f} 원")
    print(f"기간 등락률: {change:+.1f} %")
    print(f"기간 최고가: {df['high'].max():,.0f} 원")
    print(f"기간 최저가: {df['low'].min():,.0f} 원")
    print("=" * 40)


def draw_chart(df: pd.DataFrame):
    """종가 + 이동평균선 2개를 한 그래프에 그려 png로 저장한다."""
    plt.figure(figsize=(12, 6))
    plt.plot(df["date"], df["close"], label="Close", linewidth=1)
    plt.plot(df["date"], df[f"ma{SHORT_MA}"], label=f"MA{SHORT_MA}", linewidth=1.2)
    plt.plot(df["date"], df[f"ma{LONG_MA}"], label=f"MA{LONG_MA}", linewidth=1.2)
    plt.title(f"{MARKET} Price & Moving Averages")
    plt.xlabel("Date")
    plt.ylabel("Price (KRW)")
    plt.legend()
    plt.grid(alpha=0.3)
    plt.tight_layout()
    out_path = DATA_DIR / f"{MARKET}_chart.png"
    plt.savefig(out_path, dpi=120)
    print(f"[OK] 차트 저장 -> {out_path}")


def main():
    df = load_data(MARKET)
    df = add_moving_averages(df)
    print_stats(df)
    draw_chart(df)


if __name__ == "__main__":
    main()

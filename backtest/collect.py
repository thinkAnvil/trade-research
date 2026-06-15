"""
캔들을 수집해서 SQLite에 저장한다.
unit과 count를 생략하면 config.yaml의 기본값을 사용한다.

실행:
    .venv/bin/python -m backtest.collect
    .venv/bin/python -m backtest.collect --market KRW-ETH --count 2000
    .venv/bin/python -m backtest.collect --unit minutes/1 --count 43200
"""

import argparse

from backtest.config_loader import cfg
from common.candle_client import fetch_candles
from common.store import init_db, save_candles


def main(market: str, unit: str, count: int, to: str = None):
    init_db()
    df = fetch_candles(market, unit, count, end=to)
    save_candles(df, market, unit)
    start = df["date"].iloc[0]
    end   = df["date"].iloc[-1]
    print(f"[완료] {market} {unit} {len(df)}개 수집 ({start} ~ {end}) → trade.db 저장")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Upbit 캔들 수집")
    parser.add_argument("--market", default=cfg.market.symbol)
    parser.add_argument("--unit",   default=cfg.market.unit)
    parser.add_argument("--count",  type=int, default=cfg.market.candle_count)
    parser.add_argument("--to",     default=None,
                        help="수집 종료 시점 (이 시각 이전 캔들). 예: 2024-12-31T23:59:00")
    args = parser.parse_args()
    main(args.market, args.unit, args.count, args.to)

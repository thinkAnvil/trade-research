"""Fail-closed placeholder for the retired synthetic alternating strategy.

The old helper emitted BUY/SELL without market evidence. Trade Signal v2
requires a validated closed candle and complete decision identity, so this
entry point now reports BLOCKED and performs no HTTP request. It must not be
used for live trading.
"""

from __future__ import annotations

import argparse
import logging
import sys

from common.signal_client import TRADE_CORE_URL


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="비검증 synthetic 신호는 v2에서 BLOCKED 처리됩니다",
    )
    parser.add_argument("--market", default="KRW-BTC")
    parser.add_argument("--interval", type=int, default=15)
    parser.add_argument("--trade-core-url", default=TRADE_CORE_URL)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging()
    logging.warning(
        "[TEST] synthetic 전략 비활성화 | 마켓=%s | 엔드포인트=%s",
        args.market,
        args.trade_core_url,
    )
    logging.error(
        "[BLOCKED] validated closed-candle identity가 없어 "
        "Trade Signal v2 HTTP 전송을 수행하지 않습니다"
    )


if __name__ == "__main__":
    main()

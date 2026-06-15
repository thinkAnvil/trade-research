"""
테스트 전용 전략: BUY → SELL → BUY → SELL 순서로 번갈아 신호를 보낸다.

파이프라인 전체(신호 수신 → 리스크 검증 → 주문 → DB 저장)가 정상 동작하는지
확인할 때 사용한다. 실거래에는 절대 사용하지 않는다.

실행:
  .venv/bin/python -m strategy.test_strategy
  .venv/bin/python -m strategy.test_strategy --market KRW-ETH --trade-core-url http://localhost:8081/api/signals
  .venv/bin/python -m strategy.test_strategy --interval 15

옵션:
  --market          마켓 코드 (기본값: KRW-BTC)
  --interval        사이클 간격(초) (기본값: 15)
  --trade-core-url  매매 코어 엔드포인트 (기본값: http://localhost:8080/api/signals)
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time

from common.signal_client import TRADE_CORE_URL, send_signal

_STOP = False


def _handle_signal(signum, frame):
    global _STOP
    logging.info("종료 신호 수신 (%s) — 다음 슬립 후 종료합니다.", signum)
    _STOP = True


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="테스트 전용 전략 데몬")
    parser.add_argument("--market", default="KRW-BTC")
    parser.add_argument("--interval", type=int, default=15, help="사이클 간격(초)")
    parser.add_argument("--trade-core-url", default=TRADE_CORE_URL)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    actions = ["BUY", "SELL"]
    cycle = 0

    logging.info(
        "[TEST] 데몬 시작 | 마켓=%s | 간격=%ds | 엔드포인트=%s",
        args.market, args.interval, args.trade_core_url,
    )
    logging.warning("[TEST] 이 전략은 테스트 전용입니다. 실거래 모드에서 사용하지 마세요.")

    while not _STOP:
        action = actions[cycle % 2]
        logging.info("[TEST] 사이클=%d | 액션=%s", cycle + 1, action)

        send_signal(args.market, action, args.trade_core_url)

        cycle += 1

        logging.info("다음 사이클까지 %d초 대기...", args.interval)
        time.sleep(args.interval)

    logging.info("[TEST] 데몬 종료.")


if __name__ == "__main__":
    main()

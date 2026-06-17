"""
스캘핑 전략 라이브 데몬 — 1분봉 실시간 신호를 trade-core로 푸시.

실행:
  .venv/bin/python -m strategy.scalping.live              # DryRun (신호 전송 안 함)
  .venv/bin/python -m strategy.scalping.live --send       # 실제 전송
  .venv/bin/python -m strategy.scalping.live --send --interval 60
  .venv/bin/python -m strategy.scalping.live --config backtest/config_scalping_v1.yaml

흐름:
  1. Upbit에서 최근 2880 1분봉 수집
  2. generate_signals 파이프라인 실행 (지표 계산 → 상태 감지 → 필터 → conviction)
  3. 마지막 봉의 신호(BUY / SELL / None) 확인
  4. BUY 또는 SELL이면 trade-core REST로 푸시
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

import pandas as pd

from common.candle_client import fetch_candles
from common.signal_client import TRADE_CORE_URL, send_signal

_STOP = False


def _handle_signal(signum, frame):
    global _STOP
    logging.info("종료 신호 수신 (%s) — 다음 슬립 후 종료합니다.", signum)
    _STOP = True


def setup_logging(log_dir: Path, market: str) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"scalping_{market.replace('-', '_')}.log"
    fmt     = "%(asctime)s [%(levelname)s] %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )
    logging.info("로그 파일: %s", log_file)


def run_cycle(strategy, cfg, send: bool, trade_core_url: str) -> None:
    market = cfg.market.symbol
    unit   = cfg.market.unit
    count  = cfg.market.candle_count

    logging.info("--- 사이클 시작: %s %s ---", market, unit)

    df = fetch_candles(market, unit, count)
    df["date"] = pd.to_datetime(df["date"])
    df = strategy.generate_signals(df)

    last       = df.iloc[-1]
    sig        = last.get("signal")
    state      = last.get("state", "unknown")
    conviction = float(last.get("conviction") or 1.0)

    logging.info(
        "상태=%-10s | conviction=%.2f | 종가=%s | 신호=%s",
        state, conviction, f"{last['close']:,.0f}", sig or "HOLD",
    )

    if sig in ("BUY", "SELL"):
        if send:
            send_signal(market, sig, trade_core_url)
        else:
            logging.info("DryRun — 전송 생략 (--send 없음)")
    else:
        logging.info("신호 없음 — 대기")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="스캘핑 전략 라이브 데몬")
    parser.add_argument("--send",           action="store_true",
                        help="BUY/SELL 신호를 trade-core로 전송")
    parser.add_argument("--interval",       type=int, default=60,
                        help="사이클 간격(초). 0이면 1회 실행 후 종료 (기본값: 60)")
    parser.add_argument("--config",         default=None,
                        help="설정 yaml 파일 경로 (기본값: backtest/config_scalping.yaml)")
    parser.add_argument("--log-dir",        type=Path,
                        default=Path(__file__).parent.parent.parent / "logs")
    parser.add_argument("--trade-core-url", default=TRADE_CORE_URL)
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    # config 로드 (backtest와 동일한 Config 클래스 사용)
    from backtest.config_loader import Config
    from backtest.strategies.scalping import _SCALPING_CONFIG_PATH
    import backtest.strategies.scalping as _scalping_mod

    cfg_path = Path(args.config) if args.config else _SCALPING_CONFIG_PATH
    _scalping_mod.scfg = Config(cfg_path)
    cfg = _scalping_mod.scfg

    from backtest.strategies.scalping import ScalpingStrategy

    setup_logging(args.log_dir, cfg.market.symbol)
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    strategy = ScalpingStrategy()
    mode     = "SEND" if args.send else "DryRun"

    logging.info(
        "데몬 시작 | 마켓=%s | 단위=%s | 봉수=%d | 간격=%ds | 모드=%s | 설정=%s",
        cfg.market.symbol, cfg.market.unit, cfg.market.candle_count,
        args.interval, mode, cfg_path.name,
    )

    while True:
        try:
            run_cycle(strategy, cfg, args.send, args.trade_core_url)
        except Exception as e:
            logging.error("사이클 오류 (계속 실행): %s", e, exc_info=True)

        if args.interval == 0 or _STOP:
            break

        logging.info("다음 사이클까지 %ds 대기...", args.interval)
        time.sleep(args.interval)

        if _STOP:
            break

    logging.info("데몬 종료.")


if __name__ == "__main__":
    main()

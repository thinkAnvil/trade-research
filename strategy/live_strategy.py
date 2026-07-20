"""
상시 데몬: 주기적으로 시세를 조회하고 BUY/SELL/HOLD 신호를 trade-core로 푸시.

실행:
  .venv/bin/python -m strategy.live_strategy                    # DryRun (신호 전송 안 함)
  .venv/bin/python -m strategy.live_strategy --send             # 실제 전송
  .venv/bin/python -m strategy.live_strategy --market KRW-ETH --interval 3600

옵션:
  --market         마켓 코드 (기본값: KRW-BTC)
  --unit           캔들 단위: days / minutes/60 / minutes/240 (기본값: days)
  --count          캔들 개수 (기본값: 400)
  --interval       사이클 간격(초). 0이면 1회 실행 후 종료 (기본값: 86400)
  --send           BUY/SELL 신호를 trade-core로 전송
  --send-hold      HOLD도 전송
  --allow-trend-entry  이미 상승 추세면 첫 실행 진입 허용
  --reset-state    상태 파일 무시하고 FLAT에서 시작
  --log-dir        로그 파일 저장 폴더 (기본값: logs/)
  --trade-core-url trade-core 엔드포인트 (기본값: http://localhost:8080/api/signals)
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
from common.news_filter import apply as news_filter
from common.execution_guard import ExecutionGuardStore, MarketBlockedError
from common.signal_client import TRADE_CORE_URL, send_signal
from common.strategy_status import StrategyStatusWriter
from strategy.avg_rsi import (
    StrategyConfig,
    StrategyState,
    add_indicators,
    decide,
    load_state,
    save_state,
    state_path_for,
)

_STOP = False


def _handle_signal(signum, frame):
    global _STOP
    logging.info("종료 신호 수신 (%s) — 다음 슬립 후 종료합니다.", signum)
    _STOP = True


def setup_logging(log_dir: Path, market: str) -> None:
    # 파일 기록은 systemd(StandardOutput=append:.../live_*.log)가 담당한다.
    # 여기서 FileHandler를 따로 두면 동일 파일에 systemd 리다이렉트와 이중 기록되어
    # 로그가 2배로 찍힌다. 따라서 파이썬은 stdout으로만 출력한다(12-factor 로그 원칙).
    # StreamHandler는 레코드마다 flush하므로 stdout 버퍼링 지연 없이 실시간 기록된다.
    log_dir.mkdir(parents=True, exist_ok=True)
    # systemd가 쓸 로그 디렉토리 보장

    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"

    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        datefmt=datefmt,
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    logging.info("로깅 시작 (stdout→systemd 파일 캡처) | 마켓=%s", market)


def run_cycle(
    config: StrategyConfig,
    state_path: Path,
    unit: str,
    count: int,
    send: bool,
    send_hold: bool,
    trade_core_url: str,
) -> None:
    logging.info("--- 사이클 시작: %s ---", config.market)

    if send:
        guard = ExecutionGuardStore(state_path.parent)
        with guard.market_lock(config.market):
            try:
                guard.assert_clear(config.market)
            except MarketBlockedError as exc:
                logging.warning("미확정 주문으로 전략 판단 차단: %s", exc)
                return


    df_raw = fetch_candles(config.market, unit, count)
    df_raw["date"] = pd.to_datetime(df_raw["date"])
    df = add_indicators(df_raw, config)

    state = load_state(state_path)
    decision, next_state = decide(df, config, state)

    filtered_action, filter_reason = news_filter(decision.action)
    if filtered_action != decision.action:
        logging.info("뉴스 필터 적용: %s → %s | %s", decision.action, filtered_action, filter_reason)
        decision.action = filtered_action
        next_state = state
        decision.position_after = state.position
        decision.entry_price = state.entry_price
        decision.reason = f"{decision.reason} | news filter: {filter_reason}"

    logging.info(
        "액션=%s | 사유=%s | 포지션=%s→%s | 종가=%s | RSI=%.1f | ATR=%.2f%% | 거래량=%.2fx",
        decision.action,
        decision.reason,
        decision.position_before,
        decision.position_after,
        f"{decision.close:,.0f}",
        decision.rsi,
        decision.atr_pct * 100,
        decision.volume_ratio,
    )
    if decision.entry_price:
        logging.info("진입가=%s", f"{decision.entry_price:,.0f}")

    should_send = send and (decision.action in {"BUY", "SELL"} or send_hold)
    signal_result = None

    if should_send:
        signal_result = send_signal(
            decision.market,
            decision.action,
            trade_core_url,
            price=float(decision.close),
            reason=decision.reason,
            strategy="live_strategy",
            signal_time=decision.date,
            execution_state_dir=state_path.parent,
        )
    elif send and decision.action == "HOLD":
        logging.info("HOLD — 전송 생략 (--send-hold 없음)")
    else:
        logging.info("DryRun — trade-core 전송 생략")

    if (
        should_send
        and decision.action in {"BUY", "SELL"}
        and not signal_result.confirmed_filled
    ):
        logging.warning(
            "완전체결 미확인 — 포지션 상태 저장 보류 "
            "| action=%s | path=%s | outcome=%s",
            decision.action, state_path, signal_result.outcome.value,
        )
        return

    save_state(state_path, next_state)
    logging.info("상태 저장 완료: %s", state_path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="live_strategy 상시 데몬")
    parser.add_argument("--market", default="KRW-BTC")
    parser.add_argument("--unit", default="minutes/10", help="캔들 단위 (days / minutes/60 등)")
    parser.add_argument("--count", type=int, default=400)
    parser.add_argument("--interval", type=int, default=60, help="사이클 간격(초). 0=1회 실행")
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--send-hold", action="store_true")
    parser.add_argument("--allow-trend-entry", action="store_true")
    parser.add_argument("--reset-state", action="store_true")
    parser.add_argument("--log-dir", type=Path, default=Path(__file__).parent.parent / "logs")
    parser.add_argument("--trade-core-url", default=TRADE_CORE_URL)
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).parent.parent / "data")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    setup_logging(args.log_dir, args.market)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    config = StrategyConfig(market=args.market, allow_trend_entry=args.allow_trend_entry)
    state_path = state_path_for(config.market, args.data_dir)

    if args.reset_state and state_path.exists():
        state_path.unlink()
        logging.info("상태 파일 초기화: %s", state_path)

    mode = "SEND" if args.send else "DryRun"
    status_writer = StrategyStatusWriter(
        strategy="live_strategy",
        market=args.market,
        data_dir=args.data_dir,
        interval_seconds=args.interval,
        send_enabled=args.send,
    )
    status_writer.mark_started()
    logging.info("상태 모니터링 파일: %s", status_writer.path)
    logging.info(
        "데몬 시작 | 마켓=%s | 캔들=%s | 간격=%ds | 모드=%s",
        args.market, args.unit, args.interval, mode,
    )

    try:
        while True:
            status_writer.mark_cycle_started()
            try:
                run_cycle(
                    config=config,
                    state_path=state_path,
                    unit=args.unit,
                    count=args.count,
                    send=args.send,
                    send_hold=args.send_hold,
                    trade_core_url=args.trade_core_url,
                )
                status_writer.mark_cycle_success()
            except Exception as e:
                status_writer.mark_cycle_error(e)
                logging.error("사이클 오류 (계속 실행): %s", e, exc_info=True)

            if args.interval == 0 or _STOP:
                break

            status_writer.mark_sleeping()
            logging.info("다음 사이클까지 %d초 대기...", args.interval)
            time.sleep(args.interval)

            if _STOP:
                break
    finally:
        status_writer.mark_stopped()
        logging.info("데몬 종료.")


if __name__ == "__main__":
    main()

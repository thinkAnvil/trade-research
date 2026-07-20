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
  3. 포지션 상태 파일 로드
  4. 포지션 보유 중: timeout / ATR 손절 체크 → 조건 충족 시 SELL 전송
     포지션 없음:    BUY 신호 시 trade-core로 BUY 전송 + 포지션 저장
  5. 신호 전송 시 signal_logs DB에 기록
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from common.candle_client import fetch_candles
from common.execution_guard import ExecutionGuardStore, MarketBlockedError
from common.signal_client import TRADE_CORE_URL, send_signal
from common.strategy_status import StrategyStatusWriter

_STOP = False

_DEFAULT_POSITION_DIR = Path(__file__).parent.parent.parent / "data"
_POSITION_FILE_TMPL   = "scalping_position_{market}.json"


def _handle_signal(signum, frame):
    global _STOP
    logging.info("종료 신호 수신 (%s) — 다음 슬립 후 종료합니다.", signum)
    _STOP = True


def setup_logging(log_dir: Path, market: str) -> None:
    # 파일 기록은 systemd(StandardOutput=append:.../scalping_*.log)가 담당한다.
    # 여기서 FileHandler를 따로 두면 동일 파일에 systemd 리다이렉트와 이중 기록되어
    # 로그가 2배로 찍힌다. 따라서 파이썬은 stdout으로만 출력한다(12-factor 로그 원칙).
    # StreamHandler는 레코드마다 flush하므로 stdout 버퍼링 지연 없이 실시간 기록된다.
    log_dir.mkdir(parents=True, exist_ok=True)
    # systemd가 쓸 로그 디렉토리 보장

    fmt = "%(asctime)s [%(levelname)s] %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    logging.info("로깅 시작 (stdout→systemd 파일 캡처) | 마켓=%s", market)


# ── 포지션 상태 파일 I/O ────────────────────────────────────────────────────

def _position_path(market: str, data_dir: Path) -> Path:
    return data_dir / _POSITION_FILE_TMPL.format(market=market.replace("-", "_"))


def _load_position(path: Path) -> dict | None:
    """보유 포지션 로드. 없으면 None."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _save_position(path: Path, pos: dict) -> None:
    path.write_text(json.dumps(pos, ensure_ascii=False, indent=2), encoding="utf-8")


def _clear_position(path: Path) -> None:
    if path.exists():
        path.unlink()


# ── 메인 사이클 ─────────────────────────────────────────────────────────────

def run_cycle(
    strategy,
    cfg,
    send: bool,
    trade_core_url: str,
    position_path: Path,
) -> None:
    market = cfg.market.symbol
    unit   = cfg.market.unit
    count  = cfg.market.candle_count

    logging.info("--- 사이클 시작: %s %s ---", market, unit)

    if send:
        guard = ExecutionGuardStore(position_path.parent)
        with guard.market_lock(market):
            try:
                guard.assert_clear(market)
            except MarketBlockedError as exc:
                logging.warning("미확정 주문으로 전략 판단 차단: %s", exc)
                return


    df = fetch_candles(market, unit, count)
    df["date"] = pd.to_datetime(df["date"])
    df = strategy.generate_signals(df)

    last       = df.iloc[-1]
    sig        = last.get("signal")
    state      = last.get("state", "unknown")
    conviction = float(last.get("conviction") or 1.0)
    close      = float(last["close"])
    atr_val    = last.get("atr")
    now_utc    = datetime.now(timezone.utc)

    logging.info(
        "상태=%-10s | conviction=%.2f | 종가=%s | 신호=%s",
        state, conviction, f"{close:,.0f}", sig or "HOLD",
    )

    pos = _load_position(position_path)

    # ── 포지션 보유 중: 강제청산 체크 ──────────────────────────────────────
    if pos is not None:
        entry_price = pos["entry_price"]
        sell_reason = None

        # ATR 손절
        stop_price = pos.get("stop_price")
        if stop_price is not None and close <= stop_price:
            sell_reason = f"ATR손절 | 손절가={stop_price:,.0f} | 현재가={close:,.0f}"

        # 시간 초과
        if sell_reason is None:
            max_hold = pos.get("max_hold_minutes")
            if max_hold is not None:
                entry_dt = datetime.fromisoformat(pos["entry_time"])
                held_min = (now_utc - entry_dt).total_seconds() / 60
                if held_min >= max_hold:
                    sell_reason = f"시간초과 | 보유={held_min:.0f}분 | 한도={max_hold}분"

        # 전략 SELL 신호
        if sell_reason is None and sig == "SELL":
            sell_reason = f"전략신호 | state={state}"

        if sell_reason:
            logging.info("SELL 발동 | %s", sell_reason)
            if send:
                result = send_signal(
                    market, "SELL", trade_core_url,
                    price=close,
                    state=state,
                    conviction=conviction,
                    reason=sell_reason,
                    strategy="scalping",
                    signal_time=str(last["date"]),
                    execution_state_dir=position_path.parent,
                )
                if result.confirmed_filled:
                    _clear_position(position_path)
                else:
                    logging.warning(
                        "SELL 완전체결 미확인 — 포지션 유지 | outcome=%s",
                        result.outcome.value,
                    )
            else:
                logging.info("DryRun — SELL 전송 생략 (포지션 파일 유지)")
        else:
            pnl = (close - entry_price) / entry_price * 100
            logging.info(
                "포지션 유지 | 진입가=%s | 현재가=%s | 손익=%.2f%%",
                f"{entry_price:,.0f}", f"{close:,.0f}", pnl,
            )
        return

    # ── 포지션 없음: BUY 신호 체크 ─────────────────────────────────────────
    if sig == "BUY":
        state_cfg    = cfg.state(state) if state in cfg.all_states() else None
        max_hold     = state_cfg.max_hold_minutes if state_cfg else None
        atr_cfg      = cfg.atr_stop
        stop_price   = None
        if atr_cfg and atr_val is not None and pd.notna(atr_val):
            stop_price = close - atr_cfg.multiplier * float(atr_val)

        buy_reason = f"state={state} conviction={conviction:.2f}"
        logging.info("BUY 발동 | %s", buy_reason)

        if send:
            result = send_signal(
                market, "BUY", trade_core_url,
                price=close,
                state=state,
                conviction=conviction,
                reason=buy_reason,
                strategy="scalping",
                signal_time=str(last["date"]),
                execution_state_dir=position_path.parent,
            )
            if result.confirmed_filled:
                _save_position(position_path, {
                    "entry_time":       now_utc.isoformat(),
                    "entry_price":      close,
                    "stop_price":       round(stop_price, 0) if stop_price else None,
                    "max_hold_minutes": max_hold,
                    "state":            state,
                    "conviction":       conviction,
                })
                logging.info(
                    "포지션 저장 | 진입가=%s | 손절가=%s | 최대보유=%s분",
                    f"{close:,.0f}",
                    f"{stop_price:,.0f}" if stop_price else "없음",
                    max_hold or "무제한",
                )
            else:
                logging.warning(
                    "BUY 완전체결 미확인 — 포지션 저장 생략 | outcome=%s",
                    result.outcome.value,
                )
        else:
            logging.info("DryRun — BUY 전송 생략")
    else:
        logging.info("신호 없음 — 대기")


# ── CLI ─────────────────────────────────────────────────────────────────────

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
    parser.add_argument("--data-dir",       type=Path,
                        default=_DEFAULT_POSITION_DIR)
    parser.add_argument("--trade-core-url", default=TRADE_CORE_URL)
    return parser.parse_args()


def main() -> None:
    args = parse_args()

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

    strategy      = ScalpingStrategy()
    position_path = _position_path(cfg.market.symbol, args.data_dir)
    mode          = "SEND" if args.send else "DryRun"
    status_writer = StrategyStatusWriter(
        strategy="scalping",
        market=cfg.market.symbol,
        data_dir=args.data_dir,
        interval_seconds=args.interval,
        send_enabled=args.send,
    )
    status_writer.mark_started()
    logging.info("상태 모니터링 파일: %s", status_writer.path)

    logging.info(
        "데몬 시작 | 마켓=%s | 단위=%s | 봉수=%d | 간격=%ds | 모드=%s | 설정=%s",
        cfg.market.symbol, cfg.market.unit, cfg.market.candle_count,
        args.interval, mode, cfg_path.name,
    )

    try:
        while True:
            status_writer.mark_cycle_started()
            try:
                run_cycle(strategy, cfg, args.send, args.trade_core_url, position_path)
                status_writer.mark_cycle_success()
            except Exception as e:
                status_writer.mark_cycle_error(e)
                logging.error("사이클 오류 (계속 실행): %s", e, exc_info=True)

            if args.interval == 0 or _STOP:
                break

            status_writer.mark_sleeping()
            logging.info("다음 사이클까지 %ds 대기...", args.interval)
            time.sleep(args.interval)

            if _STOP:
                break
    finally:
        status_writer.mark_stopped()
        logging.info("데몬 종료.")


if __name__ == "__main__":
    main()

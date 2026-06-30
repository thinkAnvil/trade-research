"""
공통 백테스트 엔진.

모든 전략이 공통으로 사용하는 뼈대(BaseStrategy)를 정의한다.
새 전략을 만들 때 이 클래스를 상속하고 generate_signals() 하나만 구현하면
데이터 로드 → 시뮬레이션 → DB 저장 → 성과 계산이 자동으로 처리된다.

실행:
    .venv/bin/python -m backtest.strategies.rsi
    .venv/bin/python -m backtest.strategies.bb
    .venv/bin/python -m backtest.strategies.trend_matrix
"""

# ABC: Abstract Base Class. 추상 클래스를 만들기 위한 파이썬 내장 모듈
from abc import ABC, abstractmethod
from pathlib import Path
# 파일 경로를 다루는 모듈 (문자열보다 안전)

import pandas as pd
# 표(DataFrame) 형태로 캔들 데이터를 다루는 라이브러리

from common import store
# SQLite 저장소 모듈 (common/store.py)


# 거래당 수수료율. 업비트 원화마켓 기준 0.05%
# 매수·매도 각 1번씩 발생하므로 실제 계산 시 2배(2 * FEE)를 차감한다
FEE = 0.0005


class BaseStrategy(ABC):
    """
    모든 전략의 부모 클래스.

    ABC를 상속했으므로 generate_signals()를 구현하지 않으면
    인스턴스를 만들 수 없다 → 실수로 빈 전략을 실행하는 것을 방지.
    """

    # 전략 이름. 자식 클래스에서 덮어쓴다 (예: name = "rsi")
    # DB의 strategy_runs 테이블에 이 이름으로 저장된다
    name: str = "base"

    def __init__(self, market: str = "KRW-BTC", unit: str = "minutes/5",
                 stop_loss: float = None, **params):
        """
        market    : 거래 종목 코드 (업비트 기준, 예: "KRW-BTC")
        unit      : 캔들 단위 ("minutes/5" = 5분봉, "days" = 일봉)
        stop_loss : 손절 기준 %. None이면 손절 없음
                    예) 1.0 → 진입가 대비 -1% 이하로 내려가면 강제 청산
        **params  : 전략별 추가 파라미터 (RSI period, BB std_dev 등)
                    DB에 JSON으로 저장되어 나중에 어떤 설정으로 돌렸는지 확인 가능
        """
        self.market    = market
        self.unit      = unit
        self.stop_loss = stop_loss
        # stop_loss가 있으면 params 딕셔너리에 포함시켜 DB에 함께 저장
        self.params = {"stop_loss": stop_loss, **params} if stop_loss else params

    @abstractmethod
    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        [필수 구현] 캔들 데이터를 받아 매매 신호를 추가해 반환한다.

        입력 df 컬럼: date, open, high, low, close, volume
        출력: df에 'signal' 컬럼 추가
              - "BUY"  : 매수 신호
              - "SELL" : 매도(청산) 신호
              - None   : 아무것도 안 함
        """

    def run(self, db_path: Path = store.DB_PATH,
            start: str = None, end: str = None):
        """
        백테스트 전체 실행. 자식 클래스에서 그대로 사용한다.
        start/end: "YYYY-MM-DD" 형식으로 분석 기간 제한 (없으면 전체)
        """
        period = f" [{start} ~ {end}]" if start or end else ""
        print(f"\n[{self.name}] {self.market} {self.unit} 백테스트 시작{period}")

        # SQLite에서 캔들 데이터를 DataFrame으로 불러온다
        df = store.load_candles(self.market, self.unit, db_path, start=start, end=end)
        if df.empty:
            # 데이터가 없으면 collect.py를 먼저 실행해야 한다
            print("[!] 캔들 데이터가 없습니다. 먼저 수집하세요.")
            return

        # 자식 클래스가 구현한 신호 생성 로직 실행
        # df에 'signal' 컬럼이 추가되어 반환된다
        df = self.generate_signals(df)

        # 신호를 따라 가상으로 거래했을 때의 결과를 계산
        signals_log, trades_log = self._simulate(df)

        # 거래 목록에서 승률·수익률·MDD 등 성과 지표 계산
        summary = self._calc_summary(trades_log)
        self._print_summary(summary, df)

        # 이번 실행 기록을 DB에 저장 (파라미터 포함)
        run_id = store.create_run(
            self.name, self.market, self.unit, self.params, db_path
        )
        # 신호 발생 기록 저장 (BUY/SELL/STOP 시점, 가격)
        if signals_log:
            store.save_signals(run_id, signals_log, db_path)
        # 개별 거래 결과 저장 (진입/청산 시각, 가격, 손익)
        if trades_log:
            store.save_trades(run_id, trades_log, db_path)
        # 요약 성과 업데이트 (list_runs()로 한눈에 비교할 때 사용)
        store.update_run_result(
            run_id,
            total_trades=summary["total_trades"],
            win_rate=summary["win_rate"],
            total_return=summary["total_return"],
            mdd=summary["mdd"],
            db_path=db_path,
        )
        print(f"[DB] run_id={run_id} 저장 완료")
        return run_id

    def _simulate(self, df: pd.DataFrame):
        """
        신호(signal 컬럼)를 따라 가상 거래를 수행하고 결과를 반환한다.

        현재 구조: 한 번에 하나의 포지션만 보유 가능 (단순 롱 전용)
        position이 None이면 미보유, dict이면 보유 중.
        """
        signals_log = []
        # 신호 발생 기록 (BUY/SELL/STOP 이벤트)

        trades_log  = []
        # 완결된 거래 기록 (진입~청산 1쌍)

        position    = None
        # 현재 보유 포지션. None = 미보유

        for _, row in df.iterrows():
            sig = row.get("signal")
            # 이 봉의 신호: "BUY" | "SELL" | None

            # ── 손절 체크 (SELL 신호보다 먼저 확인) ──────────────
            # 포지션 보유 중이고 stop_loss 설정이 있을 때만 실행
            if position is not None and self.stop_loss is not None:
                # 손절 기준가 = 진입가 × (1 - 손절%)
                # 예) 진입가 100, stop_loss=1.0 → 손절가 = 99
                stop_price = position["entry_price"] * (1 - self.stop_loss / 100)

                # 이 봉의 저가(low)가 손절가 이하면 손절 체결로 간주
                # 실전에서는 저가를 찍는 순간 손절가에 체결된다고 가정
                if row["low"] <= stop_price:
                    ep  = position["entry_price"]
                    xp  = stop_price
                    # 실제 체결은 손절가로

                    # 수익률 = (청산가 - 진입가) / 진입가 - 수수료×2
                    pnl = (xp - ep) / ep - 2 * FEE
                    trades_log.append({
                        "entry_time":  position["entry_time"],
                        "exit_time":   str(row["date"]),
                        "entry_price": ep,
                        "exit_price":  round(xp, 0),
                        "pnl_pct":     round(pnl * 100, 4),
                        "result":      "STOP",
                        # 손절 구분용

                    })
                    signals_log.append({
                        "time":   str(row["date"]),
                        "signal": "STOP",
                        "price":  xp,
                        "remark": f"stop={self.stop_loss}%",
                    })
                    position = None
                    # 포지션 청산

                    # 같은 봉에서 바로 재진입하지 않도록 다음 봉으로 넘김
                    continue

            # ── 매수 진입 ─────────────────────────────────────────
            # BUY 신호이고 현재 포지션이 없을 때만 진입
            if sig == "BUY" and position is None:
                # 이 봉의 종가(close)로 매수했다고 가정
                position = {
                    "entry_time":  str(row["date"]),
                    "entry_price": row["close"],
                }
                signals_log.append({
                    "time":   str(row["date"]),
                    "signal": "BUY",
                    "price":  row["close"],
                    "remark": None,
                })

            # ── 매도 청산 ─────────────────────────────────────────
            # SELL 신호이고 포지션이 있을 때만 청산
            elif sig == "SELL" and position is not None:
                ep  = position["entry_price"]
                xp  = row["close"]
                # 이 봉의 종가로 청산

                # 수익률 = (청산가 - 진입가) / 진입가 - 수수료×2 (매수+매도 각 1회)
                pnl = (xp - ep) / ep - 2 * FEE
                trades_log.append({
                    "entry_time":  position["entry_time"],
                    "exit_time":   str(row["date"]),
                    "entry_price": ep,
                    "exit_price":  xp,
                    "pnl_pct":     round(pnl * 100, 4),
                    "result":      "WIN" if pnl > 0 else "LOSS",
                })
                signals_log.append({
                    "time":   str(row["date"]),
                    "signal": "SELL",
                    "price":  xp,
                    "remark": f"pnl={pnl*100:.2f}%",
                })
                position = None
                # 포지션 청산

        return signals_log, trades_log

    def _calc_summary(self, trades: list[dict]) -> dict:
        """거래 목록에서 성과 지표를 계산한다."""
        if not trades:
            # 거래가 한 번도 없으면 모두 0 반환
            return {"total_trades": 0, "win_rate": 0.0, "total_return": 0.0, "mdd": 0.0}

        pnls = [t["pnl_pct"] for t in trades]
        # 거래별 수익률 목록

        wins = sum(1 for p in pnls if p > 0)
        # 수익이 난 거래 수

        # 자산 곡선(equity curve) 계산
        # 1.0에서 시작해서 거래마다 수익률을 곱해나감
        # 예) 1.0 × 1.003 × 0.997 × ... = 최종 자산 배율
        equity = 1.0
        peak   = 1.0
        # 지금까지의 최고 자산

        mdd    = 0.0
        # MDD (최대낙폭): 고점 대비 최대 손실 %

        for p in pnls:
            equity *= (1 + p / 100)
            # 수익률 반영

            peak    = max(peak, equity)
            # 신고점 갱신

            # 현재 자산이 고점 대비 얼마나 빠졌는지
            mdd = min(mdd, (equity - peak) / peak * 100)

        return {
            "total_trades": len(trades),
            "win_rate":     round(wins / len(trades) * 100, 1),
            "total_return": round((equity - 1) * 100, 2),
            # 최종 수익률 %

            "mdd":          round(mdd, 2),
        }

    def _print_summary(self, s: dict, df: pd.DataFrame):
        """성과 요약을 콘솔에 출력한다."""
        print("=" * 50)
        print(f"전략: {self.name}  |  {self.market} {self.unit}")
        print(f"기간: {df['date'].iloc[0].date()} ~ {df['date'].iloc[-1].date()}")
        print(f"매매 횟수: {s['total_trades']}  승률: {s['win_rate']}%")
        print(f"총수익률: {s['total_return']:+.2f}%   MDD: {s['mdd']:.2f}%")
        print("=" * 50)

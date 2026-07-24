"""
backtest/config.yaml 을 읽어 설정값을 파이썬 객체로 제공한다.

수치를 바꾸고 싶을 때는 이 파일이 아니라 config.yaml을 수정한다.
코드는 그대로 두고 yaml만 바꿔서 다른 파라미터로 백테스트 가능.

사용:
    from backtest.config_loader import cfg

    cfg.market.symbol              # "KRW-BTC"
    cfg.trend.volume_high_ratio    # 2.0
    cfg.state("flat_mid").stop_loss_pct   # 0.7
    cfg.strategy_params("rsi_reversal")   # {"period": 14, ...}
"""

from __future__ import annotations
# 타입 힌트에서 클래스 자기 자신을 참조할 때 필요

from copy import deepcopy
from dataclasses import dataclass
# 데이터만 담는 클래스를 간편하게 만드는 데코레이터

from pathlib import Path
from typing import Optional
# 값이 있을 수도, None일 수도 있는 타입 표현

import yaml
# pip install pyyaml. yaml 파일을 파이썬 dict로 파싱

# config.yaml의 절대 경로
# __file__ = 현재 파일(config_loader.py)의 경로
# .parent   = 그 파일이 있는 폴더 (backtest/)
# / "config.yaml" = 그 폴더 안의 config.yaml
CONFIG_PATH = Path(__file__).parent / "config.yaml"


# ──────────────────────────────────────────────────────
# 섹션별 데이터 클래스
# @dataclass: __init__, __repr__ 등을 자동 생성해주는 데코레이터
# config.yaml의 각 섹션과 1:1 대응
# ──────────────────────────────────────────────────────

@dataclass
class MarketConfig:
    """config.yaml의 market: 섹션"""
    symbol:       str
    # 종목 코드 (예: "KRW-BTC")

    unit:         str
    # 캔들 단위 (예: "minutes/5")

    candle_count: int
    # 수집할 캔들 수


@dataclass
class BacktestConfig:
    """config.yaml의 backtest: 섹션"""
    fee_pct: float
    # 수수료 % (0.05 = 0.05%)

    @property
    def fee_rate(self) -> float:
        """수수료를 소수 비율로 반환. 0.05% → 0.0005"""
        return self.fee_pct / 100


@dataclass
class TrendConfig:
    """config.yaml의 trend: 섹션. 추세 감지 기준값"""
    price_lookback:    int
    # 가격 방향 판단에 쓸 봉 수 (예: 5 → 최근 5봉 누적)

    price_up_pct:      float
    # 이 % 이상 상승이면 UP으로 분류

    price_down_pct:    float
    # 이 % 이상 하락이면 DOWN으로 분류 (절댓값)

    volume_ma_period:  int
    # 거래량 이동평균 기간 (예: 20봉 평균)

    volume_high_ratio: float
    # 평균 대비 이 배수 이상 → 거래량 "많음"

    volume_low_ratio:  float
    # 평균 대비 이 배수 이하 → 거래량 "적음"

    min_state_hold:    int
    # 상태 전환 최소 연속 봉 수 (휩소 방지)

    trend_filter_ma:   Optional[int] = None
    # 단기 추세 필터 MA 기간 (예: 60봉 = 1시간)

    bear_filter_ma:    Optional[int] = None
    # 하락장 차단 MA 기간 (예: 480봉 = 8시간)


@dataclass
class NewsFilterConfig:
    """config.yaml의 news_filter: 섹션"""
    enabled:         bool
    # False면 필터 전체 비활성화

    score_threshold: int
    # finalScore가 이 값 이하면 BUY 차단 (recommendation 무관)


@dataclass
class AtrStopConfig:
    """config.yaml의 atr_stop: 섹션. ATR 기반 동적 손절"""
    period:     int   = 14
    # ATR 계산 기간 (봉 수)

    multiplier: float = 2.0
    # 손절 거리 = ATR × multiplier


@dataclass
class ConvictionConfig:
    """config.yaml의 conviction: 섹션. 전략별 포지션 크기 배율"""
    # 공통 — 거래량 배율 (모든 전략 적용)
    volume_min: float = 0.5
    volume_max: float = 1.5
    total_min:  float = 0.3
    total_max:  float = 1.5
    # trend_follow 전용 — BB 확장 배율 (bb_breakout·rsi_reversal은 volume만 사용)
    trend_follow_bb_period: int   = 20
    trend_follow_bb_min:    float = 0.7
    trend_follow_bb_max:    float = 1.3


@dataclass
class StateConfig:
    """
    config.yaml의 states: 섹션 안의 각 상태 설정.
    예: flat_mid, up_high, down_low 등 9가지
    """
    name:              str
    # 상태 이름 (예: "flat_mid")

    strategy:          str
    # 사용할 전략 이름 (예: "rsi_reversal")

    position_pct:      int
    # 포지션 크기 %. 0이면 거래 안 함

    stop_loss_pct:     Optional[float] = None
    # 손절 %. None이면 손절 없음

    max_hold_minutes:  Optional[int]   = None
    # 최대 보유 시간. None이면 무제한

    rsi_oversold:      Optional[int]   = None
    # 상태별 RSI 과매도 기준 (없으면 전략 기본값 사용)

    rsi_overbought:    Optional[int]   = None
    # 상태별 RSI 과매수 기준

    @property
    def active(self) -> bool:
        """실제로 거래를 할 상태인지 여부. hold 전략이거나 position_pct=0이면 False"""
        return self.strategy != "hold" and self.position_pct > 0


# ──────────────────────────────────────────────────────
# 메인 설정 객체
# ──────────────────────────────────────────────────────

class Config:
    """
    config.yaml 전체를 읽어 섹션별로 파싱한다.
    파일을 바꾸면 프로그램을 재시작해야 반영된다.
    """

    def __init__(self, path: Path = CONFIG_PATH):
        # yaml.safe_load: yaml 파일을 파이썬 dict로 변환
        # safe_load는 파이썬 코드 실행을 허용하지 않아 load()보다 안전
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)
        self._identity_source_values = deepcopy(raw)

        # 각 섹션을 해당 데이터 클래스로 변환
        # **raw["market"] = dict를 키워드 인수로 풀어서 전달
        # 예: {"symbol": "KRW-BTC", "unit": "minutes/5", ...} → MarketConfig(symbol=..., unit=...)
        self.market      = MarketConfig(**raw["market"])
        self.backtest    = BacktestConfig(**raw["backtest"])
        self.trend       = TrendConfig(**raw["trend"])
        self.news_filter = NewsFilterConfig(**raw["news_filter"]) if "news_filter" in raw else None
        self.conviction  = ConvictionConfig(**raw["conviction"]) if "conviction" in raw else None
        self.atr_stop            = AtrStopConfig(**raw["atr_stop"]) if "atr_stop" in raw else None
        self.mock_news_block_pct = int(raw.get("mock_news_block_pct", 0))

        # states 섹션: {상태명: {설정값 dict}} 형태
        # 각 항목을 StateConfig 객체로 변환해 dict에 저장
        # name=name 으로 상태 이름도 객체 안에 같이 보관
        self._states: dict[str, StateConfig] = {
            name: StateConfig(name=name, **vals)
            for name, vals in raw["states"].items()
        }

        # strategies 섹션: {전략명: {파라미터 dict}}
        # 데이터 클래스 변환 없이 dict 그대로 보관 (전략마다 파라미터가 다름)
        self._strategies: dict[str, dict] = raw["strategies"]

    def identity_source_values(self) -> dict:
        """Return the exact parsed YAML values used by this Config load."""

        return deepcopy(self._identity_source_values)

    def state(self, name: str) -> StateConfig:
        """상태 이름으로 StateConfig를 꺼낸다. 없으면 에러."""
        if name not in self._states:
            raise KeyError(f"알 수 없는 상태: {name}. 가능한 값: {list(self._states)}")
        return self._states[name]

    def strategy_params(self, strategy_name: str) -> dict:
        """
        전략 기본 파라미터를 반환한다.
        없는 전략명을 요청하면 빈 dict 반환 (에러 없음).
        dict()로 복사본을 반환해서 원본이 수정되지 않도록 한다.
        """
        return dict(self._strategies.get(strategy_name, {}))

    def all_states(self) -> dict[str, StateConfig]:
        """9가지 상태 전체를 dict로 반환한다."""
        return dict(self._states)

    def summary(self):
        """현재 설정을 콘솔에 요약 출력한다."""
        print(f"마켓: {self.market.symbol} / {self.market.unit}")
        print(f"수수료: {self.backtest.fee_pct}%")
        print(f"\n[추세 기준]")
        print(f"  가격 상승: +{self.trend.price_up_pct}% 이상")
        print(f"  가격 하락: -{self.trend.price_down_pct}% 이상")
        print(f"  거래량 많음: 평균 {self.trend.volume_high_ratio}배 이상")
        print(f"  거래량 적음: 평균 {self.trend.volume_low_ratio}배 이하")
        print(f"\n[9가지 상태 요약]")
        for name, s in self._states.items():
            if s.active:
                sl = f"  손절={s.stop_loss_pct}%" if s.stop_loss_pct else ""
                print(f"  {name:<12} → {s.strategy:<15} 포지션={s.position_pct}%{sl}")
            else:
                print(f"  {name:<12} → 거래 안 함")


# ── 싱글톤 패턴 ────────────────────────────────────────
# 모듈을 처음 import할 때 Config()를 한 번만 생성한다.
# 이후 어디서든 `from backtest.config_loader import cfg`로 같은 객체를 공유.
# 매번 yaml 파일을 다시 읽지 않아도 된다.
cfg = Config()


if __name__ == "__main__":
    cfg.summary()

"""
Upbit 과거 캔들(시세) 데이터 받아오기.

실행:  .venv/bin/python -m common.candle_client
결과:  data/KRW-BTC_days.csv 파일 생성

읽기 전용 공개 데이터라 API 키가 필요 없습니다 (실제 돈/주문과 무관).
"""

import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

from common.closed_candle_source import (
    CandleQualityError,
    CandleQualityErrorCode,
    ClosedCandleSnapshot,
    UpbitCandleResponse,
    latest_completed_boundary,
    normalize_upbit_closed_candles,
    timeframe_duration,
)


BASE_URL = "https://api.upbit.com/v1/candles"

# data/ 폴더는 프로젝트 루트(trade-research/) 아래에 고정
DATA_DIR = Path(__file__).parent.parent / "data"

# 기본값 (단독 실행 시 사용)
_DEFAULT_MARKET = "KRW-BTC"
_DEFAULT_UNIT = "days"
_DEFAULT_COUNT = 400


def fetch_candles(market: str, unit: str, count: int,
                  end: str = None) -> pd.DataFrame:
    """
    Upbit에서 캔들을 count개 받아 DataFrame으로 돌려준다.

    end: 수집 종료 기준 시각 (이 시각 이전 캔들을 가져옴)
         ISO 8601 형식. 예) "2024-12-31T23:59:00"
         None이면 현재 시각 기준으로 가장 최근 캔들부터 수집
    """
    rows = []
    to_param = end
    # 첫 요청의 기준 시각. None이면 최신부터

    while len(rows) < count:
        need = min(200, count - len(rows))
        params = {"market": market, "count": need}
        if to_param:
            params["to"] = to_param

        resp = requests.get(f"{BASE_URL}/{unit}", params=params, timeout=10)
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break

        rows.extend(batch)
        to_param = batch[-1]["candle_date_time_utc"]
        # 다음 페이지는 이 시각 이전부터

        time.sleep(0.2)

    df = pd.DataFrame(rows)
    df = df[[
        "candle_date_time_kst",
        "opening_price",
        "high_price",
        "low_price",
        "trade_price",
        "candle_acc_trade_volume",
    ]].rename(columns={
        "candle_date_time_kst": "date",
        "opening_price": "open",
        "high_price": "high",
        "low_price": "low",
        "trade_price": "close",
        "candle_acc_trade_volume": "volume",
    })
    df = df.sort_values("date").reset_index(drop=True)
    return df


def fetch_closed_candle_snapshot(
    market: str,
    timeframe: str,
    count: int,
    *,
    request_get: Callable[..., object] = requests.get,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleeper: Callable[[float], None] = time.sleep,
) -> ClosedCandleSnapshot:
    """Fetch and fail-closed validate one live Upbit candle snapshot.

    Unlike :func:`fetch_candles`, this path never sorts or repairs source rows.
    It preserves Upbit's page order, binds the raw payload to its request scope,
    and returns only immutable, UTC, fully completed candles.
    """
    timeframe_duration(timeframe)
    if type(count) is not int or count <= 0:
        raise ValueError("count must be a positive integer")

    # Bind every page to one point in time. Reading the clock after pagination
    # could otherwise reclassify the first page's still-forming candle as
    # completed when a timeframe boundary is crossed between requests.
    snapshot_cutoff = clock()
    latest_completed_boundary(snapshot_cutoff, timeframe)  # validate UTC first

    rows: list[Mapping[str, object]] = []
    # Upbit documents `to` as an exclusive ISO-8601 cursor with whole-second
    # examples. Truncating sub-seconds is conservative and keeps the initial
    # server-side query cutoff at or before the locally captured instant.
    to_param = snapshot_cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

    while len(rows) < count:
        need = min(200, count - len(rows))
        params: dict[str, object] = {"market": market, "count": need}
        params["to"] = to_param

        response = request_get(
            f"{BASE_URL}/{timeframe}",
            params=params,
            timeout=10,
        )
        response.raise_for_status()
        batch = response.json()
        if not isinstance(batch, list):
            raise CandleQualityError(
                CandleQualityErrorCode.INVALID_RESPONSE,
                "Upbit candle response must be a JSON array",
            )
        if not batch:
            break

        for row in batch:
            if not isinstance(row, Mapping):
                raise CandleQualityError(
                    CandleQualityErrorCode.INVALID_RESPONSE,
                    "Upbit candle response contains a non-object row",
                )
            rows.append(row)

        cursor = batch[-1].get("candle_date_time_utc")
        if not isinstance(cursor, str) or not cursor.strip():
            raise CandleQualityError(
                CandleQualityErrorCode.MISSING_FIELD,
                "Upbit pagination row has no UTC candle timestamp",
            )
        to_param = cursor
        if len(rows) < count:
            sleeper(0.2)

    return normalize_upbit_closed_candles(
        UpbitCandleResponse(
            market=market,
            timeframe=timeframe,
            rows=tuple(rows),
            fetched_at=snapshot_cutoff,
        ),
        expected_market=market,
        expected_timeframe=timeframe,
    )


def closed_candle_snapshot_to_frame(
    snapshot: ClosedCandleSnapshot,
) -> pd.DataFrame:
    """Convert a validated snapshot without losing its UTC close identity."""
    return pd.DataFrame.from_records(
        (
            {
                "date": candle.closed_at,
                "opened_at": candle.opened_at,
                "closed_at": candle.closed_at,
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
            }
            for candle in snapshot.candles
        ),
        columns=(
            "date",
            "opened_at",
            "closed_at",
            "open",
            "high",
            "low",
            "close",
            "volume",
        ),
    )


def fetch_and_save(
    market: str = _DEFAULT_MARKET,
    unit: str = _DEFAULT_UNIT,
    count: int = _DEFAULT_COUNT,
    data_dir: Path = DATA_DIR,
) -> Path:
    """캔들을 받아 CSV로 저장하고 저장 경로를 돌려준다."""
    print(f"[*] {market} {unit} 캔들 {count}개 받는 중...")
    df = fetch_candles(market, unit, count)

    data_dir.mkdir(exist_ok=True)
    out_path = data_dir / f"{market}_{unit.replace('/', '_')}.csv"
    df.to_csv(out_path, index=False)

    print(f"[OK] {len(df)}개 저장 완료 -> {out_path}")
    print("\n--- 미리보기 (최근 5줄) ---")
    print(df.tail())
    return out_path


if __name__ == "__main__":
    fetch_and_save()

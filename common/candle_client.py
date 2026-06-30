"""
Upbit 과거 캔들(시세) 데이터 받아오기.

실행:  .venv/bin/python -m common.candle_client
결과:  data/KRW-BTC_days.csv 파일 생성

읽기 전용 공개 데이터라 API 키가 필요 없습니다 (실제 돈/주문과 무관).
"""

import time
from pathlib import Path

import pandas as pd
import requests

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

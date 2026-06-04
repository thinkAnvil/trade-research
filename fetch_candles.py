"""
Upbit 과거 캔들(시세) 데이터 받아오기.

실행:  .venv/bin/python fetch_candles.py
결과:  data/KRW-BTC_day.csv 파일 생성

읽기 전용 공개 데이터라 API 키가 필요 없습니다 (실제 돈/주문과 무관).
"""

import time
from pathlib import Path

import pandas as pd
import requests

# ── 설정값 (여기만 바꾸면 됨) ──────────────────────────────
MARKET = "KRW-BTC"   # 받을 종목.  예: "KRW-ETH", "KRW-SOL"
UNIT = "days"        # 캔들 간격.  "days"(일봉), "minutes/60"(60분봉) 등
COUNT = 400          # 총 몇 개 캔들을 받을지 (일봉 400개 ≈ 약 13개월)

# Upbit 시세 API 주소
BASE_URL = "https://api.upbit.com/v1/candles"


def fetch_candles(market: str, unit: str, count: int) -> pd.DataFrame:
    """Upbit에서 캔들을 count개 받아 DataFrame(표)으로 돌려준다."""
    # Upbit은 한 번에 최대 200개만 주므로, 나눠서 여러 번 요청한다.
    rows = []
    to_param = None  # 처음엔 '가장 최근'부터 받고, 그다음부터 과거로 거슬러 올라감

    while len(rows) < count:
        need = min(200, count - len(rows))
        params = {"market": market, "count": need}
        if to_param:
            params["to"] = to_param  # 이 시각 이전 데이터를 달라

        resp = requests.get(f"{BASE_URL}/{unit}", params=params, timeout=10)
        resp.raise_for_status()  # 요청 실패하면 여기서 에러를 띄움
        batch = resp.json()
        if not batch:
            break  # 더 받을 과거 데이터가 없으면 종료

        rows.extend(batch)
        # 이번에 받은 것 중 가장 오래된 시각을, 다음 요청의 기준점으로 사용
        to_param = batch[-1]["candle_date_time_utc"]
        time.sleep(0.2)  # Upbit 호출 제한을 지키려 잠깐 쉼

    # 받은 데이터를 표로 변환
    df = pd.DataFrame(rows)

    # 필요한 칼럼만 골라서 알아보기 쉬운 이름으로 바꿈
    df = df[[
        "candle_date_time_kst",   # 날짜(한국시간)
        "opening_price",          # 시가
        "high_price",             # 고가
        "low_price",              # 저가
        "trade_price",            # 종가
        "candle_acc_trade_volume",  # 거래량
    ]].rename(columns={
        "candle_date_time_kst": "date",
        "opening_price": "open",
        "high_price": "high",
        "low_price": "low",
        "trade_price": "close",
        "candle_acc_trade_volume": "volume",
    })

    # 과거 → 최근 순서로 정렬 (분석할 때 자연스러움)
    df = df.sort_values("date").reset_index(drop=True)
    return df


def main():
    print(f"[*] {MARKET} {UNIT} 캔들 {COUNT}개 받는 중...")
    df = fetch_candles(MARKET, UNIT, COUNT)

    # data/ 폴더에 csv로 저장
    out_dir = Path(__file__).parent / "data"
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"{MARKET}_{UNIT.replace('/', '_')}.csv"
    df.to_csv(out_path, index=False)

    print(f"[OK] {len(df)}개 저장 완료 -> {out_path}")
    print("\n--- 미리보기 (최근 5줄) ---")
    print(df.tail())


if __name__ == "__main__":
    main()

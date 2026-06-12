"""
전략 코어(파이썬) → 매매 코어(자바 trade-core) 매매 신호 전송.

준비:  trade-core가 떠 있어야 함 (./start.sh)
실행:  .venv/bin/python -m common.signal_client
       .venv/bin/python -m common.signal_client KRW-BTC SELL
결과:  자바가 드라이런 주문을 만들고 응답(JSON)을 출력
"""

import sys

import requests

TRADE_CORE_URL = "http://localhost:8080/api/signals"


def send_signal(market: str, action: str, url: str = TRADE_CORE_URL) -> None:
    """trade-core REST 엔드포인트로 매매 신호를 푸시한다."""
    payload = {"market": market, "action": action}
    print(f"[→] 신호 전송: {payload}  →  {url}")

    try:
        resp = requests.post(url, json=payload, timeout=10)
    except requests.exceptions.ConnectionError:
        print("[X] 연결 실패 — trade-core가 떠 있는지 확인하세요 (./start.sh)")
        sys.exit(1)

    print(f"[←] HTTP {resp.status_code}")
    try:
        print(f"    {resp.json()}")
    except ValueError:
        print(f"    {resp.text}")


if __name__ == "__main__":
    market = sys.argv[1] if len(sys.argv) > 1 else "KRW-BTC"
    action = sys.argv[2] if len(sys.argv) > 2 else "BUY"
    send_signal(market, action.upper())

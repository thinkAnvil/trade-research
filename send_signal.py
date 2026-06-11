"""
전략 코어(파이썬) → 매매 코어(자바 trade-core) 매매 신호 전송.

역할:
  - trade-core의 REST 엔드포인트(POST /api/signals)로 매매 신호를 푸시한다.
  - 이번 1단계는 "흐름 확인용"이라 BUY 신호 1발만 보낸다.
    (주기적 시장 모니터링 루프 + 실제 전략 판단은 다음 단계.)

준비:  trade-core가 떠 있어야 함 (./start.sh), requests 설치(requirements.txt 포함)
실행:  python send_signal.py                # 기본: KRW-BTC BUY
       python send_signal.py KRW-BTC SELL   # 마켓/방향 지정
결과:  자바가 드라이런 주문을 만들고, 응답(JSON)을 출력
"""

import sys

import requests

# 자바 매매 코어 주소 (로컬 기동 기준)
TRADE_CORE_URL = "http://localhost:8080/api/signals"


def send_signal(market: str, action: str) -> None:
    payload = {"market": market, "action": action}
    print(f"[→] 신호 전송: {payload}  →  {TRADE_CORE_URL}")

    try:
        resp = requests.post(TRADE_CORE_URL, json=payload, timeout=10)
    except requests.exceptions.ConnectionError:
        print("[X] 연결 실패 — trade-core가 떠 있는지 확인하세요 (./start.sh)")
        sys.exit(1)

    print(f"[←] HTTP {resp.status_code}")
    try:
        print(f"    {resp.json()}")
    except ValueError:
        print(f"    {resp.text}")


def main() -> None:
    # 명령행 인자로 마켓/방향을 받되, 없으면 기본값 사용
    market = sys.argv[1] if len(sys.argv) > 1 else "KRW-BTC"
    action = sys.argv[2] if len(sys.argv) > 2 else "BUY"
    send_signal(market, action.upper())


if __name__ == "__main__":
    main()

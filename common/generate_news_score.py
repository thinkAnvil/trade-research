#!/usr/bin/env python3
"""
generate_news_score.py
----------------------
정량 시세 데이터(업비트, CoinGecko, 환율)를 API로 자동 조회하고,
뉴스 긍/부정 카운트 및 핵심 요약을 수신하여 경량화된 btc-news-score-*.md 파일 생성.
"""

import argparse
import datetime
import json
import logging
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s")

_NEWS_DIR = Path(__file__).parent.parent / "news"


def fetch_market_data() -> Tuple[float, float, float, float]:
    """
    Upbit KRW-BTC, CoinGecko USD-BTC, USD/KRW 환율을 실시간 조회하여
    (upbit_krw, coingecko_usd, usd_krw, kimchi_premium_pct) 튜플 반환.
    API 조회 실패 시 안전 기본값(0) 처리.
    """
    upbit_krw = 0.0
    coingecko_usd = 0.0
    usd_krw = 1400.0  # 기본 대처 환율

    # 1. Upbit KRW-BTC
    try:
        req = urllib.request.Request(
            "https://api.upbit.com/v1/ticker?markets=KRW-BTC",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data and isinstance(data, list):
                upbit_krw = float(data[0].get("trade_price", 0.0))
    except Exception as e:
        logging.warning("[fetch_market_data] Upbit 조회 실패: %s", e)

    # 2. CoinGecko USD-BTC
    try:
        req = urllib.request.Request(
            "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if "bitcoin" in data and "usd" in data["bitcoin"]:
                coingecko_usd = float(data["bitcoin"]["usd"])
    except Exception as e:
        logging.warning("[fetch_market_data] CoinGecko 조회 실패: %s", e)

    # 3. USD/KRW 환율
    try:
        req = urllib.request.Request(
            "https://open.er-api.com/v6/latest/USD",
            headers={"User-Agent": "Mozilla/5.0"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if "rates" in data and "KRW" in data["rates"]:
                usd_krw = float(data["rates"]["KRW"])
    except Exception as e:
        logging.warning("[fetch_market_data] 환율 조회 실패: %s", e)

    # 김치 프리미엄 계산
    kimchi_premium_pct = 0.0
    if upbit_krw > 0 and coingecko_usd > 0 and usd_krw > 0:
        implied_krw = coingecko_usd * usd_krw
        kimchi_premium_pct = round(((upbit_krw / implied_krw) - 1.0) * 100.0, 2)

    return upbit_krw, coingecko_usd, usd_krw, kimchi_premium_pct


def calculate_scores(
    global_pos: int, global_neg: int, global_neu: int,
    korea_pos: int, korea_neg: int, korea_neu: int
) -> Tuple[int, int, int, str]:
    """
    글로벌 점수, 한국 점수, 가중 최종 점수 및 추천(BUY/HOLD/SELL) 산출.
    """
    global_total = global_pos + global_neg + global_neu
    korea_total = korea_pos + korea_neg + korea_neu

    global_score = round(100 * (global_pos - global_neg) / global_total) if global_total > 0 else 0
    korea_score = round(100 * (korea_pos - korea_neg) / korea_total) if korea_total > 0 else 0

    # finalScore = globalScore * 0.75 + koreaScore * 0.25
    final_score = round(global_score * 0.75 + korea_score * 0.25)

    if final_score <= -20:
        recommendation = "SELL"
    elif final_score >= 20:
        recommendation = "BUY"
    else:
        recommendation = "HOLD"

    return global_score, korea_score, final_score, recommendation


def generate_news_report(
    global_pos: int, global_neg: int, global_neu: int,
    korea_pos: int, korea_neg: int, korea_neu: int,
    pos_highlights: List[str],
    neg_highlights: List[str],
    reason_summary: str,
    local_risk_override: bool = False,
    now_dt: Optional[datetime.datetime] = None,
    save_dir: Optional[Path] = None,
    dry_run: bool = False
) -> Path:
    """
    경량화된 btc-news-score-*.md 파일 생성 및 저장.
    """
    if now_dt is None:
        now_dt = datetime.datetime.now()

    if save_dir is None:
        save_dir = _NEWS_DIR

    upbit_krw, coingecko_usd, usd_krw, kimchi_prem = fetch_market_data()
    global_score, korea_score, final_score, rec = calculate_scores(
        global_pos, global_neg, global_neu,
        korea_pos, korea_neg, korea_neu
    )

    as_of_kst = now_dt.strftime("%Y-%m-%d %H:%M:%S KST")
    file_timestamp = now_dt.strftime("%Y-%m-%d-%H%M-KST")
    filename = f"btc-news-score-{file_timestamp}.md"
    file_path = save_dir / filename

    global_total = global_pos + global_neg + global_neu
    korea_total = korea_pos + korea_neg + korea_neu

    json_signal = {
        "asOfKst": as_of_kst,
        "globalArticlesReviewed": global_total,
        "koreaArticlesReviewed": korea_total,
        "globalPositive": global_pos,
        "globalNegative": global_neg,
        "globalNeutral": global_neu,
        "globalScore": global_score,
        "koreaPositive": korea_pos,
        "koreaNegative": korea_neg,
        "koreaNeutral": korea_neu,
        "koreaScore": korea_score,
        "finalScore": final_score,
        "localRiskOverride": local_risk_override,
        "recommendation": rec,
        "currentKimchiPremiumPct": kimchi_prem,
        "gitignoreWarning": False
    }

    pos_lines = "\n".join([f"{i+1}. {item}" for i, item in enumerate(pos_highlights)]) if pos_highlights else "특별한 주요 호재 없음"
    neg_lines = "\n".join([f"{i+1}. {item}" for i, item in enumerate(neg_highlights)]) if neg_highlights else "특별한 주요 악재 없음"

    md_content = f"""# BTC/KRW News Defense Score Report

- Generated at: {as_of_kst}
- Upbit KRW: {upbit_krw:,.0f} KRW | CoinGecko USD: ${coingecko_usd:,.2f} | USD/KRW: {usd_krw:,.2f}
- Kimchi Premium: {kimchi_prem:+.2f}%

## JSON signal

```json
{json.dumps(json_signal, indent=2, ensure_ascii=False)}
```

## Key Catalysts

### Positive Highlights
{pos_lines}

### Negative Highlights
{neg_lines}

## Rationale
{reason_summary}
"""

    if not dry_run:
        save_dir.mkdir(parents=True, exist_ok=True)
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(md_content)
        logging.info("[generate_news_report] 경량 뉴스 리포트 저장 완료: %s", file_path)
    else:
        logging.info("[generate_news_report] Dry run 모드 — 파일 생성 취소됨 (%s)", file_path)

    return file_path


def main():
    parser = argparse.ArgumentParser(description="BTC 뉴스 점수 경량 리포트 생성기")
    parser.add_argument("--global-pos", type=int, default=0, help="글로벌 긍정 기사 수")
    parser.add_argument("--global-neg", type=int, default=0, help="글로벌 부정 기사 수")
    parser.add_argument("--global-neu", type=int, default=0, help="글로벌 중립 기사 수")
    parser.add_argument("--korea-pos", type=int, default=0, help="한국 긍정 기사 수")
    parser.add_argument("--korea-neg", type=int, default=0, help="한국 부정 기사 수")
    parser.add_argument("--korea-neu", type=int, default=0, help="한국 중립 기사 수")
    parser.add_argument("--pos-highlight", action="append", default=[], help="호재 요약 (여러 개 가능)")
    parser.add_argument("--neg-highlight", action="append", default=[], help="악재 요약 (여러 개 가능)")
    parser.add_argument("--reason", type=str, default="정기 뉴스 동향 평가 완료.", help="판단 사유 요약")
    parser.add_argument("--override", action="store_true", help="한국 긴급 리스크 발생 시 true 설정")
    parser.add_argument("--dry-run", action="store_true", help="파일을 실제 쓰지 않고 결과 확인")

    args = parser.parse_args()

    generate_news_report(
        global_pos=args.global_pos,
        global_neg=args.global_neg,
        global_neu=args.global_neu,
        korea_pos=args.korea_pos,
        korea_neg=args.korea_neg,
        korea_neu=args.korea_neu,
        pos_highlights=args.pos_highlight,
        neg_highlights=args.neg_highlight,
        reason_summary=args.reason,
        local_risk_override=args.override,
        dry_run=args.dry_run
    )


if __name__ == "__main__":
    main()

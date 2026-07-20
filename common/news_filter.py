"""
뉴스 점수 필터: news/ 폴더의 최신 MD 파일을 읽어 BUY 신호를 차단.

규칙 (너프 — BUY만 차단, SELL은 항상 통과):
  1. localRiskOverride == true       → BUY → HOLD
  2. finalScore <= score_threshold   → BUY → HOLD (recommendation 문자열 무관)

파일 없음 / 파싱 실패 → 신호 그대로 통과.

임계값 및 활성화 여부는 backtest/config.yaml의 news_filter: 섹션에서 조정.
"""

from __future__ import annotations

import datetime
import json
import logging
import re
from pathlib import Path
from typing import Optional

from backtest.config_loader import cfg

_NEWS_DIR = Path(__file__).parent.parent / "news"
_BLOCK_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def _latest_md() -> Optional[Path]:
    files = sorted(_NEWS_DIR.glob("btc-news-score-*.md"))
    return files[-1] if files else None


def _parse_json(path: Path) -> Optional[dict]:
    try:
        text = path.read_text(encoding="utf-8")
        m = _BLOCK_RE.search(text)
        if not m:
            logging.warning("[news_filter] JSON 블록 없음: %s", path.name)
            return None
        return json.loads(m.group(1))
    except Exception as e:
        logging.warning("[news_filter] 파싱 실패 (%s): %s", path.name, e)
        return None


def _check_freshness(path: Path, max_hours: float = 24.0) -> bool:
    """파일명 btc-news-score-YYYY-MM-DD-HHMM-KST.md 에서 시각을 추출하여 신선도(TTL) 검사."""
    try:
        m = re.search(r"(\d{4}-\d{2}-\d{2}-\d{4})", path.name)
        if not m:
            return True
        dt_str = m.group(1)
        file_dt = datetime.datetime.strptime(dt_str, "%Y-%m-%d-%H%M")
        age_hours = (datetime.datetime.now() - file_dt).total_seconds() / 3600.0
        if age_hours > max_hours:
            logging.warning("[news_filter] 오래된 뉴스 리포트 감지 (%s, 경과 시간: %.1fh)", path.name, age_hours)
            return False
    except Exception as e:
        logging.debug("[news_filter] 신선도 검사 에러 무시: %s", e)
    return True


def apply(action: str) -> tuple[str, str]:
    """
    action: "BUY" | "SELL" | "HOLD"
    반환: (최종 action, 사유 문자열)
    """
    if not cfg.news_filter.enabled:
        return action, ""

    if action != "BUY":
        return action, ""

    path = _latest_md()
    if path is None:
        logging.info("[news_filter] 뉴스 파일 없음 — 신호 통과")
        return action, ""

    _check_freshness(path)

    data = _parse_json(path)
    if data is None:
        return action, ""

    override = data.get("localRiskOverride", False)
    score = data.get("finalScore", 0)
    threshold = cfg.news_filter.score_threshold

    logging.info(
        "[news_filter] 파일=%s | score=%s | override=%s | threshold=%s",
        path.name, score, override, threshold,
    )

    if override:
        reason = f"뉴스 필터 차단: localRiskOverride=true (score={score})"
        logging.info("[news_filter] BUY → HOLD | %s", reason)
        return "HOLD", reason

    if score <= threshold:
        reason = f"뉴스 필터 차단: finalScore={score} ≤ {threshold}"
        logging.info("[news_filter] BUY → HOLD | %s", reason)
        return "HOLD", reason

    return action, ""

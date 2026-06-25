"""Strategy process status file writer for local observability.

The trading core reads these JSON files and exposes them as Prometheus metrics.
This module deliberately has no dependency on trade-core; it only writes a small
atomic status snapshot beside the strategy state files.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slug(value: str) -> str:
    return value.replace("-", "_").replace("/", "_").replace(" ", "_")


def status_path_for(strategy: str, market: str, data_dir: Path) -> Path:
    return data_dir / f"strategy_status_{_slug(strategy)}_{_slug(market)}.json"


class StrategyStatusWriter:
    """Writes one atomic JSON snapshot for a long-running strategy process."""

    def __init__(
        self,
        *,
        strategy: str,
        market: str,
        data_dir: Path,
        interval_seconds: int,
        send_enabled: bool,
    ) -> None:
        self.path = status_path_for(strategy, market, data_dir)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._state: dict[str, Any] = {
            "schema_version": 1,
            "strategy": strategy,
            "market": market,
            "pid": os.getpid(),
            "status": "starting",
            "mode": "SEND" if send_enabled else "DryRun",
            "send_enabled": send_enabled,
            "interval_seconds": interval_seconds,
            "stale_after_seconds": max((interval_seconds or 60) * 3, 180),
            "started_at": _utc_now_iso(),
            "updated_at": None,
            "last_cycle_started_at": None,
            "last_cycle_finished_at": None,
            "last_success_at": None,
            "last_error_at": None,
            "consecutive_errors": 0,
            "last_error": None,
        }

    def mark_started(self) -> None:
        self._write(status="running")

    def mark_cycle_started(self) -> None:
        now = _utc_now_iso()
        self._write(status="running", last_cycle_started_at=now)

    def mark_cycle_success(self) -> None:
        now = _utc_now_iso()
        self._write(
            status="success",
            last_cycle_finished_at=now,
            last_success_at=now,
            consecutive_errors=0,
            last_error=None,
        )

    def mark_cycle_error(self, exc: BaseException) -> None:
        now = _utc_now_iso()
        self._write(
            status="error",
            last_cycle_finished_at=now,
            last_error_at=now,
            consecutive_errors=int(self._state.get("consecutive_errors") or 0) + 1,
            last_error=str(exc)[:500],
        )

    def mark_sleeping(self) -> None:
        self._write(status="sleeping")

    def mark_stopped(self) -> None:
        self._write(status="stopped")

    def _write(self, **updates: Any) -> None:
        self._state.update(updates)
        self._state["updated_at"] = _utc_now_iso()
        tmp_path = self.path.with_name(f".{self.path.name}.tmp")
        payload = json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True)
        tmp_path.write_text(payload + "\n", encoding="utf-8")
        tmp_path.replace(self.path)

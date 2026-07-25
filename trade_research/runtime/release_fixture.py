"""Exact, no-network market data used only by the G5 DryRun release gate."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common.closed_candle_source import latest_completed_boundary, timeframe_duration
from strategy_api.v1 import ClosedCandle, MarketContext


_MAX_FIXTURE_BYTES = 16 * 1024 * 1024
_TOP_FIELDS = frozenset({"schemaVersion", "market", "source", "snapshots"})
_SNAPSHOT_FIELDS = frozenset({"availableAt", "timeframe", "candles"})
_CANDLE_FIELDS = frozenset({
    "openedAt", "closedAt", "open", "high", "low", "close", "volume",
})


class ReleaseFixtureError(RuntimeError):
    """The pinned G5 fixture cannot be trusted or is not ready yet."""


@dataclass(frozen=True, slots=True)
class _FixtureSnapshot:
    available_at: datetime
    timeframe: str
    candles: tuple[ClosedCandle, ...]


class ReleaseFixtureMarketDataPort:
    """Reads one pinned fixture once and never performs an HTTP request."""

    def __init__(self, *, count: int, path: Path, expected_sha256: str) -> None:
        if type(count) is not int or count < 1:
            raise ReleaseFixtureError("fixture candle count must be positive")
        if not isinstance(expected_sha256, str) or not expected_sha256.startswith("sha256:"):
            raise ReleaseFixtureError("fixture digest must be canonical sha256 text")
        exact_bytes = _read_exact_regular_file(Path(path))
        actual = "sha256:" + hashlib.sha256(exact_bytes).hexdigest()
        if actual != expected_sha256:
            raise ReleaseFixtureError("fixture bytes do not match the pinned digest")
        raw = _load_exact_json(exact_bytes)
        self.market, self.source, self.snapshots = _parse_fixture(raw)
        self.count = count
        self.path = Path(path).resolve()
        self.sha256 = actual

    def load_closed_market(
        self,
        *,
        market: str,
        timeframe: str,
        evaluated_at: datetime,
    ) -> MarketContext:
        now = _utc(evaluated_at, "evaluated_at")
        if market != self.market:
            raise ReleaseFixtureError("fixture market does not match runtime scope")
        eligible = tuple(
            snapshot
            for snapshot in self.snapshots
            if snapshot.timeframe == timeframe and snapshot.available_at <= now
        )
        if not eligible:
            raise ReleaseFixtureError("no fixture snapshot is available for this boundary")
        snapshot = max(eligible, key=lambda item: item.available_at)
        if len(snapshot.candles) < self.count:
            raise ReleaseFixtureError("fixture snapshot has fewer candles than requested")
        boundary = latest_completed_boundary(now, timeframe)
        if snapshot.candles[-1].closed_at != boundary:
            raise ReleaseFixtureError("fixture latest candle is not the current completed boundary")
        return MarketContext(
            market=market,
            timeframe=timeframe,
            candles=snapshot.candles[-self.count:],
            source=self.source,
            fetched_at=now,
            evaluated_at=now,
        )


def _read_exact_regular_file(path: Path) -> bytes:
    resolved = Path(path)
    try:
        before = os.lstat(resolved)
    except OSError as exc:
        raise ReleaseFixtureError("fixture file is unavailable") from exc
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode):
        raise ReleaseFixtureError("fixture must be a regular non-symlink file")
    if before.st_nlink != 1:
        raise ReleaseFixtureError("fixture hardlinks are forbidden")
    if before.st_size < 1 or before.st_size > _MAX_FIXTURE_BYTES:
        raise ReleaseFixtureError("fixture size is outside the allowed bound")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(resolved, flags)
        try:
            opened = os.fstat(descriptor)
            if (
                opened.st_dev != before.st_dev
                or opened.st_ino != before.st_ino
                or opened.st_size != before.st_size
                or opened.st_mtime_ns != before.st_mtime_ns
            ):
                raise ReleaseFixtureError("fixture changed while it was captured")
            chunks = []
            remaining = before.st_size
            while remaining:
                chunk = os.read(descriptor, min(remaining, 1024 * 1024))
                if not chunk:
                    raise ReleaseFixtureError("fixture ended before its declared size")
                chunks.append(chunk)
                remaining -= len(chunk)
            if os.read(descriptor, 1):
                raise ReleaseFixtureError("fixture grew while it was captured")
            return b"".join(chunks)
        finally:
            os.close(descriptor)
    except ReleaseFixtureError:
        raise
    except OSError as exc:
        raise ReleaseFixtureError("fixture could not be captured safely") from exc


def _load_exact_json(exact_bytes: bytes) -> dict[str, Any]:
    def reject_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if not isinstance(key, str) or key in result:
                raise ReleaseFixtureError("fixture contains a duplicate or non-text key")
            result[key] = value
        return result

    try:
        value = json.loads(
            exact_bytes.decode("utf-8"),
            object_pairs_hook=reject_duplicates,
            parse_constant=lambda value: (_ for _ in ()).throw(
                ReleaseFixtureError(f"fixture contains non-finite JSON: {value}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseFixtureError("fixture is not canonical UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ReleaseFixtureError("fixture root must be an object")
    return value


def _parse_fixture(raw: dict[str, Any]) -> tuple[str, str, tuple[_FixtureSnapshot, ...]]:
    _require_fields(raw, _TOP_FIELDS, "fixture")
    if raw["schemaVersion"] != 1:
        raise ReleaseFixtureError("fixture schemaVersion must be 1")
    market = _text(raw["market"], "market")
    source = _text(raw["source"], "source")
    values = raw["snapshots"]
    if not isinstance(values, list) or not values:
        raise ReleaseFixtureError("fixture snapshots must be a non-empty array")
    snapshots = tuple(_parse_snapshot(value) for value in values)
    identities = [(item.timeframe, item.available_at) for item in snapshots]
    if len(set(identities)) != len(identities):
        raise ReleaseFixtureError("fixture snapshot identities must be unique")
    return market, source, snapshots


def _parse_snapshot(value: object) -> _FixtureSnapshot:
    if not isinstance(value, dict):
        raise ReleaseFixtureError("fixture snapshot must be an object")
    _require_fields(value, _SNAPSHOT_FIELDS, "fixture snapshot")
    available_at = _timestamp(value["availableAt"], "availableAt")
    timeframe = _text(value["timeframe"], "timeframe")
    duration = timeframe_duration(timeframe)
    values = value["candles"]
    if not isinstance(values, list) or not values:
        raise ReleaseFixtureError("fixture candles must be a non-empty array")
    candles = tuple(_parse_candle(item, duration) for item in values)
    for previous, current in zip(candles, candles[1:]):
        if current.opened_at != previous.closed_at:
            raise ReleaseFixtureError("fixture candles must be contiguous and ordered")
    if available_at < candles[-1].closed_at:
        raise ReleaseFixtureError("fixture snapshot is available before its candle closes")
    return _FixtureSnapshot(available_at, timeframe, candles)


def _parse_candle(value: object, duration) -> ClosedCandle:
    if not isinstance(value, dict):
        raise ReleaseFixtureError("fixture candle must be an object")
    _require_fields(value, _CANDLE_FIELDS, "fixture candle")
    opened_at = _timestamp(value["openedAt"], "openedAt")
    closed_at = _timestamp(value["closedAt"], "closedAt")
    if closed_at - opened_at != duration:
        raise ReleaseFixtureError("fixture candle duration does not match timeframe")
    opening = _number(value["open"], "open")
    high = _number(value["high"], "high")
    low = _number(value["low"], "low")
    close = _number(value["close"], "close")
    volume = _number(value["volume"], "volume")
    if min(opening, high, low, close) <= 0 or volume < 0:
        raise ReleaseFixtureError("fixture prices must be positive and volume non-negative")
    if high < max(opening, low, close) or low > min(opening, high, close):
        raise ReleaseFixtureError("fixture OHLC values are inconsistent")
    return ClosedCandle(opened_at, closed_at, opening, high, low, close, volume)


def _require_fields(value: dict[str, Any], expected: frozenset[str], label: str) -> None:
    if set(value) != expected:
        raise ReleaseFixtureError(f"{label} fields do not match the exact contract")


def _timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ReleaseFixtureError(f"fixture {field} must be canonical UTC text")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ReleaseFixtureError(f"fixture {field} is invalid") from exc
    result = _utc(parsed, field)
    if result.microsecond:
        raise ReleaseFixtureError(f"fixture {field} must use whole seconds")
    return result


def _utc(value: object, field: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() != timezone.utc.utcoffset(value)
    ):
        raise ReleaseFixtureError(f"fixture {field} must be timezone-aware UTC")
    return value.astimezone(timezone.utc)


def _number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReleaseFixtureError(f"fixture {field} must be numeric")
    result = float(value)
    if not math.isfinite(result):
        raise ReleaseFixtureError(f"fixture {field} must be finite")
    return result


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ReleaseFixtureError(f"fixture {field} must be canonical text")
    return value

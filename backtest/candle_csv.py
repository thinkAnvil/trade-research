"""Fail-closed CSV adapter for versioned historical candle data."""

from __future__ import annotations

import csv
import hashlib
import io
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from common.closed_candle_source import CandleQualityError, timeframe_duration
from strategy_api.v1 import ClosedCandle

from .official_config import CandleDataConfig, DATA_FORMAT, GAP_POLICY


_HEADERS = ("date", "open", "high", "low", "close", "volume")
_KST = ZoneInfo("Asia/Seoul")
_UTC = timezone.utc
_EPOCH = datetime(1970, 1, 1, tzinfo=_UTC)


class CandleDataError(ValueError):
    """Stable historical data rejection raised before strategy evaluation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class LoadedCandleData:
    candles: tuple[ClosedCandle, ...]
    source_revision: str
    byte_count: int
    row_count: int


def load_candle_csv(
    config: CandleDataConfig,
    *,
    timeframe: str,
) -> LoadedCandleData:
    if not isinstance(config, CandleDataConfig):
        raise CandleDataError("DATA_CONFIG_INVALID", "data config is invalid")
    if config.format != DATA_FORMAT:
        raise CandleDataError("DATA_FORMAT_UNSUPPORTED", "data format is unsupported")
    if config.gap_policy != GAP_POLICY:
        raise CandleDataError("GAP_POLICY_UNSUPPORTED", "gap policy is unsupported")
    if not config.path.is_file():
        raise CandleDataError("DATA_NOT_FOUND", "configured candle CSV is missing")

    try:
        source_bytes = config.path.read_bytes()
        text = source_bytes.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise CandleDataError("DATA_UNREADABLE", "candle CSV cannot be read as UTF-8") from exc
    actual_revision = "sha256:" + hashlib.sha256(source_bytes).hexdigest()
    if actual_revision != config.revision:
        raise CandleDataError(
            "DATA_REVISION_MISMATCH",
            "candle CSV bytes do not match data.revision",
        )
    if not text or any(not line for line in text.splitlines()):
        raise CandleDataError(
            "CSV_INVALID",
            "candle CSV must not be empty or contain blank rows",
        )

    try:
        duration = timeframe_duration(timeframe)
    except CandleQualityError as exc:
        raise CandleDataError(exc.code.value, exc.message) from exc

    reader = csv.DictReader(io.StringIO(text, newline=""))
    if tuple(reader.fieldnames or ()) != _HEADERS:
        raise CandleDataError(
            "CSV_SCHEMA_MISMATCH",
            f"candle CSV headers must be exactly {list(_HEADERS)}",
        )

    candles: list[ClosedCandle] = []
    for row_index, row in enumerate(reader, start=2):
        if set(row) != set(_HEADERS) or any(row[field] is None for field in _HEADERS):
            raise CandleDataError(
                "CSV_SCHEMA_MISMATCH",
                f"candle CSV row {row_index} has missing or extra fields",
            )
        opened_at = _kst_opened_at(row["date"], row_index)
        _aligned(opened_at, duration.total_seconds(), row_index)
        opening = _number(row["open"], "open", row_index, positive=True)
        high = _number(row["high"], "high", row_index, positive=True)
        low = _number(row["low"], "low", row_index, positive=True)
        close = _number(row["close"], "close", row_index, positive=True)
        volume = _number(row["volume"], "volume", row_index, positive=False)
        if high < max(opening, close) or low > min(opening, close) or low > high:
            raise CandleDataError(
                "INVALID_OHLC",
                f"candle CSV row {row_index} violates OHLC bounds",
            )
        candle = ClosedCandle(
            opened_at=opened_at,
            closed_at=opened_at + duration,
            open=opening,
            high=high,
            low=low,
            close=close,
            volume=volume,
        )
        if candles and candles[-1].closed_at != candle.opened_at:
            raise CandleDataError(
                "GAP",
                f"candle CSV row {row_index} is not contiguous with the previous row",
            )
        candles.append(candle)

    if not candles:
        raise CandleDataError("EMPTY_DATA", "candle CSV contains no data rows")
    return LoadedCandleData(
        candles=tuple(candles),
        source_revision=actual_revision,
        byte_count=len(source_bytes),
        row_count=len(candles),
    )


def _kst_opened_at(value: object, row_index: int) -> datetime:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CandleDataError(
            "INVALID_TIMESTAMP",
            f"candle CSV row {row_index} date must be canonical text",
        )
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError as exc:
        raise CandleDataError(
            "INVALID_TIMESTAMP",
            f"candle CSV row {row_index} date must be YYYY-MM-DDTHH:MM:SS",
        ) from exc
    if parsed.tzinfo is not None:
        raise CandleDataError(
            "INVALID_TIMESTAMP",
            f"candle CSV row {row_index} date must be a naive KST opening time",
        )
    return parsed.replace(tzinfo=_KST).astimezone(_UTC)


def _number(
    value: object,
    field: str,
    row_index: int,
    *,
    positive: bool,
) -> float:
    if not isinstance(value, str) or not value or value != value.strip():
        raise CandleDataError(
            "INVALID_NUMBER",
            f"candle CSV row {row_index} {field} must be canonical text",
        )
    try:
        parsed = float(value)
    except ValueError as exc:
        raise CandleDataError(
            "INVALID_NUMBER",
            f"candle CSV row {row_index} {field} is not numeric",
        ) from exc
    invalid = parsed <= 0 if positive else parsed < 0
    if not math.isfinite(parsed) or invalid:
        condition = "positive" if positive else "non-negative"
        raise CandleDataError(
            "INVALID_NUMBER",
            f"candle CSV row {row_index} {field} must be finite and {condition}",
        )
    return parsed


def _aligned(opened_at: datetime, duration_seconds: float, row_index: int) -> None:
    seconds = int(duration_seconds)
    elapsed = int((opened_at - _EPOCH).total_seconds())
    if elapsed % seconds:
        raise CandleDataError(
            "MISALIGNED_CANDLE",
            f"candle CSV row {row_index} opening time is not timeframe-aligned",
        )

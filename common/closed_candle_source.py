"""Fail-closed normalization of raw Upbit candles for strategy evaluation.

This module is deliberately separate from the legacy DataFrame client.  It
accepts one scoped Upbit response, validates every raw row, removes only the
currently-forming final candle, and returns immutable UTC ``ClosedCandle``
objects.  A caller cannot receive a partial snapshot after a quality failure.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from strategy_api.v1.model import ClosedCandle, MarketContext


_UTC = timezone.utc
_EPOCH = datetime(1970, 1, 1, tzinfo=_UTC)
_SUPPORTED_TIMEFRAMES = {
    "days": timedelta(days=1),
    "minutes/1": timedelta(minutes=1),
    "minutes/3": timedelta(minutes=3),
    "minutes/5": timedelta(minutes=5),
    "minutes/10": timedelta(minutes=10),
    "minutes/15": timedelta(minutes=15),
    "minutes/30": timedelta(minutes=30),
    "minutes/60": timedelta(minutes=60),
    "minutes/240": timedelta(minutes=240),
}
_REQUIRED_ROW_FIELDS = frozenset({
    "market",
    "candle_date_time_utc",
    "opening_price",
    "high_price",
    "low_price",
    "trade_price",
    "candle_acc_trade_volume",
})


class CandleQualityErrorCode(str, Enum):
    INVALID_RESPONSE = "INVALID_RESPONSE"
    INVALID_MARKET = "INVALID_MARKET"
    UNSUPPORTED_TIMEFRAME = "UNSUPPORTED_TIMEFRAME"
    SOURCE_MARKET_MISMATCH = "SOURCE_MARKET_MISMATCH"
    SOURCE_TIMEFRAME_MISMATCH = "SOURCE_TIMEFRAME_MISMATCH"
    ROW_MARKET_MISMATCH = "ROW_MARKET_MISMATCH"
    ROW_TIMEFRAME_MISMATCH = "ROW_TIMEFRAME_MISMATCH"
    EMPTY_RESPONSE = "EMPTY_RESPONSE"
    MISSING_FIELD = "MISSING_FIELD"
    INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
    NON_UTC_TIMESTAMP = "NON_UTC_TIMESTAMP"
    NON_UTC_CLOCK = "NON_UTC_CLOCK"
    MISALIGNED_CANDLE = "MISALIGNED_CANDLE"
    INVALID_NUMBER = "INVALID_NUMBER"
    INVALID_OHLC = "INVALID_OHLC"
    NEGATIVE_VOLUME = "NEGATIVE_VOLUME"
    DUPLICATE_CANDLE = "DUPLICATE_CANDLE"
    OUT_OF_ORDER = "OUT_OF_ORDER"
    GAP = "GAP"
    FUTURE_CANDLE = "FUTURE_CANDLE"
    NO_COMPLETED_CANDLE = "NO_COMPLETED_CANDLE"
    STALE_LATEST_CANDLE = "STALE_LATEST_CANDLE"
    INVALID_EVALUATION_TIME = "INVALID_EVALUATION_TIME"


class CandleQualityError(ValueError):
    """A stable, machine-readable market-data rejection."""

    def __init__(self, code: CandleQualityErrorCode, message: str) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class UpbitCandleResponse:
    """Raw rows together with the request scope that produced them."""

    market: str
    timeframe: str
    rows: Sequence[Mapping[str, object]]
    fetched_at: datetime
    source: str = "upbit-rest"


@dataclass(frozen=True, slots=True)
class ClosedCandleSnapshot:
    """A fully validated snapshot safe to expose to a strategy plug-in."""

    market: str
    timeframe: str
    candles: tuple[ClosedCandle, ...]
    source: str
    fetched_at: datetime
    latest_completed_boundary: datetime

    def to_market_context(self, *, evaluated_at: datetime) -> MarketContext:
        evaluated_at = _require_utc_clock(evaluated_at, "evaluated_at")
        if evaluated_at < self.fetched_at:
            _fail(
                CandleQualityErrorCode.INVALID_EVALUATION_TIME,
                "evaluated_at cannot precede fetched_at",
            )
        return MarketContext(
            market=self.market,
            timeframe=self.timeframe,
            candles=self.candles,
            source=self.source,
            fetched_at=self.fetched_at,
            evaluated_at=evaluated_at,
        )


def supported_timeframes() -> tuple[str, ...]:
    return tuple(_SUPPORTED_TIMEFRAMES)


def timeframe_duration(timeframe: object) -> timedelta:
    if not isinstance(timeframe, str) or timeframe not in _SUPPORTED_TIMEFRAMES:
        _fail(
            CandleQualityErrorCode.UNSUPPORTED_TIMEFRAME,
            "timeframe is not supported by the Upbit closed-candle source",
        )
    return _SUPPORTED_TIMEFRAMES[timeframe]


def latest_completed_boundary(at: datetime, timeframe: str) -> datetime:
    """Return the latest UTC boundary at or before ``at``."""

    at = _require_utc_clock(at, "boundary clock")
    duration = timeframe_duration(timeframe)
    duration_seconds = int(duration.total_seconds())
    elapsed_seconds = int((at - _EPOCH).total_seconds())
    return _EPOCH + timedelta(
        seconds=(elapsed_seconds // duration_seconds) * duration_seconds,
    )


def normalize_upbit_closed_candles(
    response: UpbitCandleResponse,
    *,
    expected_market: str,
    expected_timeframe: str,
) -> ClosedCandleSnapshot:
    """Validate a complete raw response or raise before returning any data.

    Upbit's documented newest-first row order is reversed explicitly.  Already
    oldest-first input is accepted for deterministic fixtures and internal
    adapters.  Mixed order is rejected rather than silently sorted.
    """

    if not isinstance(response, UpbitCandleResponse):
        _fail(CandleQualityErrorCode.INVALID_RESPONSE, "response type is invalid")

    market = _canonical_market(expected_market)
    response_market = _canonical_market(response.market)
    duration = timeframe_duration(expected_timeframe)
    if response_market != market:
        _fail(
            CandleQualityErrorCode.SOURCE_MARKET_MISMATCH,
            "response market does not match the requested market",
        )
    if response.timeframe != expected_timeframe:
        _fail(
            CandleQualityErrorCode.SOURCE_TIMEFRAME_MISMATCH,
            "response timeframe does not match the requested timeframe",
        )
    if not isinstance(response.source, str) or not response.source.strip():
        _fail(CandleQualityErrorCode.INVALID_RESPONSE, "response source is required")

    fetched_at = _require_utc_clock(response.fetched_at, "fetched_at")
    try:
        raw_rows = tuple(response.rows)
    except TypeError as exc:
        raise CandleQualityError(
            CandleQualityErrorCode.INVALID_RESPONSE,
            "response rows must be a finite sequence",
        ) from exc
    if not raw_rows:
        _fail(CandleQualityErrorCode.EMPTY_RESPONSE, "response contains no candles")

    parsed = tuple(
        _parse_row(
            row,
            index=index,
            market=market,
            timeframe=expected_timeframe,
            duration=duration,
        )
        for index, row in enumerate(raw_rows)
    )
    ordered = _normalize_order(parsed)
    _validate_contiguous(ordered, duration)

    incomplete_indexes = []
    completed = []
    for index, candle in enumerate(ordered):
        if candle.opened_at > fetched_at:
            _fail(
                CandleQualityErrorCode.FUTURE_CANDLE,
                "candle opens after the response fetch time",
            )
        if candle.closed_at <= fetched_at:
            completed.append(candle)
        else:
            incomplete_indexes.append(index)

    if incomplete_indexes and incomplete_indexes != [len(ordered) - 1]:
        _fail(
            CandleQualityErrorCode.FUTURE_CANDLE,
            "only the newest current interval may be incomplete",
        )
    if not completed:
        _fail(
            CandleQualityErrorCode.NO_COMPLETED_CANDLE,
            "response contains no completed candle",
        )

    boundary = latest_completed_boundary(fetched_at, expected_timeframe)
    if completed[-1].closed_at != boundary:
        _fail(
            CandleQualityErrorCode.STALE_LATEST_CANDLE,
            "latest completed candle does not match the current UTC boundary",
        )

    return ClosedCandleSnapshot(
        market=market,
        timeframe=expected_timeframe,
        candles=tuple(completed),
        source=response.source.strip(),
        fetched_at=fetched_at,
        latest_completed_boundary=boundary,
    )


def _parse_row(
    row: object,
    *,
    index: int,
    market: str,
    timeframe: str,
    duration: timedelta,
) -> ClosedCandle:
    if not isinstance(row, Mapping):
        _fail(
            CandleQualityErrorCode.INVALID_RESPONSE,
            f"candle row {index} is not an object",
        )
    missing = _REQUIRED_ROW_FIELDS - set(row)
    if missing:
        _fail(
            CandleQualityErrorCode.MISSING_FIELD,
            f"candle row {index} is missing required fields: {sorted(missing)}",
        )

    row_market = _canonical_market(row["market"])
    if row_market != market:
        _fail(
            CandleQualityErrorCode.ROW_MARKET_MISMATCH,
            f"candle row {index} market does not match the response scope",
        )
    if "timeframe" in row and row["timeframe"] != timeframe:
        _fail(
            CandleQualityErrorCode.ROW_TIMEFRAME_MISMATCH,
            f"candle row {index} timeframe does not match the response scope",
        )
    if "unit" in row and not _upbit_unit_matches(row["unit"], timeframe):
        _fail(
            CandleQualityErrorCode.ROW_TIMEFRAME_MISMATCH,
            f"candle row {index} unit does not match the response scope",
        )

    opened_at = _parse_upbit_utc_timestamp(row["candle_date_time_utc"], index=index)
    _validate_alignment(opened_at, duration, index=index)
    closed_at = opened_at + duration

    open_price = _finite_number(row["opening_price"], "opening_price", index)
    high_price = _finite_number(row["high_price"], "high_price", index)
    low_price = _finite_number(row["low_price"], "low_price", index)
    close_price = _finite_number(row["trade_price"], "trade_price", index)
    volume = _finite_number(
        row["candle_acc_trade_volume"],
        "candle_acc_trade_volume",
        index,
    )

    if volume < 0:
        _fail(
            CandleQualityErrorCode.NEGATIVE_VOLUME,
            f"candle row {index} volume cannot be negative",
        )
    if min(open_price, high_price, low_price, close_price) <= 0:
        _fail(
            CandleQualityErrorCode.INVALID_OHLC,
            f"candle row {index} prices must be positive",
        )
    if low_price > high_price \
            or high_price < max(open_price, close_price) \
            or low_price > min(open_price, close_price):
        _fail(
            CandleQualityErrorCode.INVALID_OHLC,
            f"candle row {index} OHLC relationship is invalid",
        )

    return ClosedCandle(
        opened_at=opened_at,
        closed_at=closed_at,
        open=open_price,
        high=high_price,
        low=low_price,
        close=close_price,
        volume=volume,
    )


def _normalize_order(candles: tuple[ClosedCandle, ...]) -> tuple[ClosedCandle, ...]:
    opened = tuple(candle.opened_at for candle in candles)
    if len(set(opened)) != len(opened):
        _fail(
            CandleQualityErrorCode.DUPLICATE_CANDLE,
            "response contains duplicate candle open times",
        )
    if len(candles) == 1:
        return candles

    ascending = all(left < right for left, right in zip(opened, opened[1:]))
    descending = all(left > right for left, right in zip(opened, opened[1:]))
    if ascending:
        return candles
    if descending:
        return tuple(reversed(candles))
    _fail(
        CandleQualityErrorCode.OUT_OF_ORDER,
        "response candle order is neither strictly oldest-first nor newest-first",
    )


def _validate_contiguous(
    candles: tuple[ClosedCandle, ...],
    duration: timedelta,
) -> None:
    for previous, current in zip(candles, candles[1:]):
        if current.opened_at - previous.opened_at != duration:
            _fail(
                CandleQualityErrorCode.GAP,
                "response contains a missing candle interval",
            )


def _parse_upbit_utc_timestamp(value: object, *, index: int) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise CandleQualityError(
                CandleQualityErrorCode.INVALID_TIMESTAMP,
                f"candle row {index} UTC open time is invalid",
            ) from exc
    else:
        _fail(
            CandleQualityErrorCode.INVALID_TIMESTAMP,
            f"candle row {index} UTC open time is invalid",
        )

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=_UTC)
    if parsed.utcoffset() != timedelta(0):
        _fail(
            CandleQualityErrorCode.NON_UTC_TIMESTAMP,
            f"candle row {index} UTC open time has a non-UTC offset",
        )
    return parsed.astimezone(_UTC)


def _validate_alignment(opened_at: datetime, duration: timedelta, *, index: int) -> None:
    duration_seconds = int(duration.total_seconds())
    if opened_at.second != 0 or opened_at.microsecond != 0:
        _fail(
            CandleQualityErrorCode.MISALIGNED_CANDLE,
            f"candle row {index} open time is not aligned to its timeframe",
        )
    elapsed_seconds = int((opened_at - _EPOCH).total_seconds())
    if elapsed_seconds % duration_seconds != 0:
        _fail(
            CandleQualityErrorCode.MISALIGNED_CANDLE,
            f"candle row {index} open time is not aligned to its timeframe",
        )


def _finite_number(value: object, field: str, index: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(
            CandleQualityErrorCode.INVALID_NUMBER,
            f"candle row {index} {field} is not numeric",
        )
    parsed = float(value)
    if not math.isfinite(parsed):
        _fail(
            CandleQualityErrorCode.INVALID_NUMBER,
            f"candle row {index} {field} is not finite",
        )
    return parsed


def _upbit_unit_matches(value: object, timeframe: str) -> bool:
    if value == timeframe:
        return True
    if not timeframe.startswith("minutes/") or type(value) is not int:
        return False
    try:
        return value == int(timeframe.removeprefix("minutes/"))
    except ValueError:
        return False


def _canonical_market(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(CandleQualityErrorCode.INVALID_MARKET, "market must be non-blank text")
    return value.strip().upper()


def _require_utc_clock(value: object, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None \
            or value.utcoffset() != timedelta(0):
        _fail(
            CandleQualityErrorCode.NON_UTC_CLOCK,
            f"{field} must be a UTC timezone-aware datetime",
        )
    return value.astimezone(_UTC)


def _fail(code: CandleQualityErrorCode, message: str):
    raise CandleQualityError(code, message)

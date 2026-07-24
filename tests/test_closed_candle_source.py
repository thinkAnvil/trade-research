from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from common.closed_candle_source import (
    CandleQualityError,
    CandleQualityErrorCode,
    UpbitCandleResponse,
    latest_completed_boundary,
    normalize_upbit_closed_candles,
    supported_timeframes,
    timeframe_duration,
)


UTC = timezone.utc
MARKET = "KRW-BTC"


class ClosedCandleSourceTest(unittest.TestCase):

    def test_all_supported_timeframes_create_utc_aware_open_and_close(self):
        expected = {
            "days",
            "minutes/1",
            "minutes/3",
            "minutes/5",
            "minutes/10",
            "minutes/15",
            "minutes/30",
            "minutes/60",
            "minutes/240",
        }
        self.assertEqual(set(supported_timeframes()), expected)

        for timeframe in supported_timeframes():
            with self.subTest(timeframe=timeframe):
                duration = timeframe_duration(timeframe)
                opened_at = _utc(2026, 7, 20)
                fetched_at = opened_at + duration
                snapshot = _normalize(
                    [_row(opened_at)],
                    timeframe=timeframe,
                    fetched_at=fetched_at,
                )

                candle = snapshot.candles[0]
                self.assertEqual(candle.opened_at, opened_at)
                self.assertEqual(candle.closed_at, fetched_at)
                self.assertEqual(candle.opened_at.tzinfo, UTC)
                self.assertEqual(candle.closed_at.tzinfo, UTC)
                self.assertEqual(snapshot.latest_completed_boundary, fetched_at)

    def test_official_newest_first_order_is_reversed_without_sorting(self):
        fetched_at = _utc(2026, 7, 20, 0, 7)
        rows = [
            _row(_utc(2026, 7, 20, 0, 5)),  # current incomplete candle
            _row(_utc(2026, 7, 20, 0, 0)),
            _row(_utc(2026, 7, 19, 23, 55)),
        ]

        snapshot = _normalize(rows, fetched_at=fetched_at)

        self.assertEqual(
            [candle.opened_at for candle in snapshot.candles],
            [_utc(2026, 7, 19, 23, 55), _utc(2026, 7, 20, 0, 0)],
        )
        self.assertEqual(
            snapshot.candles[-1].closed_at,
            _utc(2026, 7, 20, 0, 5),
        )

    def test_oldest_first_input_is_preserved_for_internal_adapters(self):
        rows = [
            _row(_utc(2026, 7, 19, 23, 55)),
            _row(_utc(2026, 7, 20, 0, 0)),
        ]

        snapshot = _normalize(rows, fetched_at=_utc(2026, 7, 20, 0, 5))

        self.assertEqual(snapshot.candles[0].opened_at, rows[0]["opened_at"])

    def test_now_equal_to_close_is_completed_not_dropped(self):
        snapshot = _normalize(
            [_row(_utc(2026, 7, 20, 0, 0))],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

        self.assertEqual(len(snapshot.candles), 1)
        self.assertEqual(snapshot.candles[0].closed_at, snapshot.fetched_at)

    def test_incomplete_row_becomes_complete_without_mutating_prior_candles(self):
        rows = [
            _row(_utc(2026, 7, 20, 0, 5)),
            _row(_utc(2026, 7, 20, 0, 0)),
            _row(_utc(2026, 7, 19, 23, 55)),
        ]

        before_close = _normalize(
            rows,
            fetched_at=_utc(2026, 7, 20, 0, 7),
        )
        at_close = _normalize(
            rows,
            fetched_at=_utc(2026, 7, 20, 0, 10),
        )

        self.assertEqual(at_close.candles[:-1], before_close.candles)
        self.assertEqual(
            at_close.candles[-1].closed_at,
            _utc(2026, 7, 20, 0, 10),
        )

    def test_completed_source_identity_is_stable_within_same_boundary(self):
        rows = [
            _row(_utc(2026, 7, 20, 0, 5)),
            _row(_utc(2026, 7, 20, 0, 0)),
        ]

        first = _normalize(rows, fetched_at=_utc(2026, 7, 20, 0, 6))
        second = _normalize(rows, fetched_at=_utc(2026, 7, 20, 0, 9, 59))

        self.assertEqual(first.candles, second.candles)
        self.assertEqual(
            first.candles[-1].closed_at,
            second.latest_completed_boundary,
        )

    def test_current_incomplete_candle_is_validated_before_it_is_excluded(self):
        incomplete = _row(_utc(2026, 7, 20, 0, 5))
        incomplete["trade_price"] = float("nan")
        rows = [incomplete, _row(_utc(2026, 7, 20, 0, 0))]

        self._assert_error(
            CandleQualityErrorCode.INVALID_NUMBER,
            rows,
            fetched_at=_utc(2026, 7, 20, 0, 7),
        )

    def test_latest_completed_candle_must_match_current_boundary(self):
        self._assert_error(
            CandleQualityErrorCode.STALE_LATEST_CANDLE,
            [_row(_utc(2026, 7, 20, 0, 0))],
            fetched_at=_utc(2026, 7, 20, 0, 10, 1),
        )
        self.assertEqual(
            latest_completed_boundary(_utc(2026, 7, 20, 0, 10, 1), "minutes/5"),
            _utc(2026, 7, 20, 0, 10),
        )

    def test_gap_is_rejected(self):
        self._assert_error(
            CandleQualityErrorCode.GAP,
            [
                _row(_utc(2026, 7, 20, 0, 10)),
                _row(_utc(2026, 7, 20, 0, 0)),
            ],
            fetched_at=_utc(2026, 7, 20, 0, 15),
        )

    def test_duplicate_is_rejected(self):
        row = _row(_utc(2026, 7, 20, 0, 0))
        self._assert_error(
            CandleQualityErrorCode.DUPLICATE_CANDLE,
            [row, dict(row)],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

    def test_mixed_order_is_rejected_instead_of_silently_sorted(self):
        self._assert_error(
            CandleQualityErrorCode.OUT_OF_ORDER,
            [
                _row(_utc(2026, 7, 20, 0, 10)),
                _row(_utc(2026, 7, 20, 0, 0)),
                _row(_utc(2026, 7, 20, 0, 5)),
            ],
            fetched_at=_utc(2026, 7, 20, 0, 15),
        )

    def test_non_finite_numeric_fields_are_rejected(self):
        cases = (
            ("opening_price", float("nan")),
            ("high_price", float("inf")),
            ("low_price", float("-inf")),
            ("trade_price", float("nan")),
            ("candle_acc_trade_volume", float("inf")),
        )
        for field, value in cases:
            with self.subTest(field=field):
                row = _row(_utc(2026, 7, 20, 0, 0))
                row[field] = value
                self._assert_error(
                    CandleQualityErrorCode.INVALID_NUMBER,
                    [row],
                    fetched_at=_utc(2026, 7, 20, 0, 5),
                )

    def test_invalid_ohlc_and_negative_volume_are_rejected(self):
        invalid_ohlc = _row(_utc(2026, 7, 20, 0, 0))
        invalid_ohlc["high_price"] = 99.0
        self._assert_error(
            CandleQualityErrorCode.INVALID_OHLC,
            [invalid_ohlc],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

        negative_volume = _row(_utc(2026, 7, 20, 0, 0))
        negative_volume["candle_acc_trade_volume"] = -0.1
        self._assert_error(
            CandleQualityErrorCode.NEGATIVE_VOLUME,
            [negative_volume],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

    def test_scope_mismatches_are_typed(self):
        row = _row(_utc(2026, 7, 20, 0, 0))
        response = _response(
            [row],
            fetched_at=_utc(2026, 7, 20, 0, 5),
            market="KRW-ETH",
        )
        self._assert_response_error(
            CandleQualityErrorCode.SOURCE_MARKET_MISMATCH,
            response,
        )

        response = _response(
            [row],
            fetched_at=_utc(2026, 7, 20, 0, 5),
            timeframe="minutes/1",
        )
        self._assert_response_error(
            CandleQualityErrorCode.SOURCE_TIMEFRAME_MISMATCH,
            response,
        )

        wrong_market = dict(row, market="KRW-ETH")
        self._assert_error(
            CandleQualityErrorCode.ROW_MARKET_MISMATCH,
            [wrong_market],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

        actual_upbit_minute = dict(row, unit=5)
        snapshot = _normalize(
            [actual_upbit_minute],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )
        self.assertEqual(snapshot.timeframe, "minutes/5")


        wrong_timeframe = dict(row, unit="minutes/1")
        self._assert_error(
            CandleQualityErrorCode.ROW_TIMEFRAME_MISMATCH,
            [wrong_timeframe],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

    def test_naive_or_non_utc_clock_and_non_utc_row_offset_are_rejected(self):
        row = _row(_utc(2026, 7, 20, 0, 0))
        self._assert_error(
            CandleQualityErrorCode.NON_UTC_CLOCK,
            [row],
            fetched_at=datetime(2026, 7, 20, 0, 5),
        )

        plus_nine = timezone(timedelta(hours=9))
        self._assert_error(
            CandleQualityErrorCode.NON_UTC_CLOCK,
            [row],
            fetched_at=datetime(2026, 7, 20, 9, 5, tzinfo=plus_nine),
        )

        non_utc_row = _row(_utc(2026, 7, 20, 0, 0))
        non_utc_row["candle_date_time_utc"] = "2026-07-20T09:00:00+09:00"
        self._assert_error(
            CandleQualityErrorCode.NON_UTC_TIMESTAMP,
            [non_utc_row],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

    def test_official_naive_utc_string_is_attached_to_utc(self):
        row = _row(_utc(2026, 7, 20, 0, 0))
        row["candle_date_time_utc"] = "2026-07-20T00:00:00"

        snapshot = _normalize([row], fetched_at=_utc(2026, 7, 20, 0, 5))

        self.assertEqual(snapshot.candles[0].opened_at, _utc(2026, 7, 20, 0, 0))
        self.assertEqual(snapshot.candles[0].opened_at.utcoffset(), timedelta(0))

    def test_misaligned_future_and_no_completed_candle_are_rejected(self):
        misaligned = _row(_utc(2026, 7, 20, 0, 1))
        self._assert_error(
            CandleQualityErrorCode.MISALIGNED_CANDLE,
            [misaligned],
            fetched_at=_utc(2026, 7, 20, 0, 6),
        )

        future = _row(_utc(2026, 7, 20, 0, 10))
        self._assert_error(
            CandleQualityErrorCode.FUTURE_CANDLE,
            [future],
            fetched_at=_utc(2026, 7, 20, 0, 7),
        )

        current_only = _row(_utc(2026, 7, 20, 0, 5))
        self._assert_error(
            CandleQualityErrorCode.NO_COMPLETED_CANDLE,
            [current_only],
            fetched_at=_utc(2026, 7, 20, 0, 7),
        )

    def test_missing_empty_and_unsupported_inputs_are_typed(self):
        missing = _row(_utc(2026, 7, 20, 0, 0))
        del missing["trade_price"]
        self._assert_error(
            CandleQualityErrorCode.MISSING_FIELD,
            [missing],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )
        self._assert_error(
            CandleQualityErrorCode.EMPTY_RESPONSE,
            [],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )

        response = _response(
            [_row(_utc(2026, 7, 20, 0, 0))],
            timeframe="minutes/2",
            fetched_at=_utc(2026, 7, 20, 0, 2),
        )
        self._assert_response_error(
            CandleQualityErrorCode.UNSUPPORTED_TIMEFRAME,
            response,
            expected_timeframe="minutes/2",
        )

    def test_invalid_snapshot_never_reaches_downstream_consumer(self):
        downstream = Mock()
        row = _row(_utc(2026, 7, 20, 0, 0))
        row["trade_price"] = float("nan")

        try:
            snapshot = _normalize([row], fetched_at=_utc(2026, 7, 20, 0, 5))
        except CandleQualityError:
            pass
        else:  # pragma: no cover - documents the fail-closed call boundary
            downstream(snapshot)

        downstream.assert_not_called()

    def test_valid_snapshot_converts_to_market_context_only_after_fetch_time(self):
        snapshot = _normalize(
            [_row(_utc(2026, 7, 20, 0, 0))],
            fetched_at=_utc(2026, 7, 20, 0, 5),
        )
        context = snapshot.to_market_context(
            evaluated_at=_utc(2026, 7, 20, 0, 5, 1),
        )
        self.assertEqual(context.market, MARKET)
        self.assertEqual(context.candles, snapshot.candles)

        with self.assertRaises(CandleQualityError) as raised:
            snapshot.to_market_context(
                evaluated_at=_utc(2026, 7, 20, 0, 4, 59),
            )
        self.assertEqual(
            raised.exception.code,
            CandleQualityErrorCode.INVALID_EVALUATION_TIME,
        )

    def _assert_error(
        self,
        code: CandleQualityErrorCode,
        rows,
        *,
        fetched_at: datetime,
        timeframe: str = "minutes/5",
    ) -> None:
        self._assert_response_error(
            code,
            _response(rows, fetched_at=fetched_at, timeframe=timeframe),
            expected_timeframe=timeframe,
        )

    def _assert_response_error(
        self,
        code: CandleQualityErrorCode,
        response: UpbitCandleResponse,
        *,
        expected_timeframe: str = "minutes/5",
    ) -> None:
        with self.assertRaises(CandleQualityError) as raised:
            normalize_upbit_closed_candles(
                response,
                expected_market=MARKET,
                expected_timeframe=expected_timeframe,
            )
        self.assertEqual(raised.exception.code, code)


def _normalize(
    rows,
    *,
    fetched_at: datetime,
    timeframe: str = "minutes/5",
):
    return normalize_upbit_closed_candles(
        _response(rows, fetched_at=fetched_at, timeframe=timeframe),
        expected_market=MARKET,
        expected_timeframe=timeframe,
    )


def _response(
    rows,
    *,
    fetched_at: datetime,
    market: str = MARKET,
    timeframe: str = "minutes/5",
) -> UpbitCandleResponse:
    return UpbitCandleResponse(
        market=market,
        timeframe=timeframe,
        rows=rows,
        fetched_at=fetched_at,
    )


def _row(opened_at: datetime, *, market: str = MARKET) -> dict[str, object]:
    return {
        "market": market,
        "candle_date_time_utc": opened_at.isoformat().replace("+00:00", ""),
        "opened_at": opened_at,
        "opening_price": 100.0,
        "high_price": 110.0,
        "low_price": 90.0,
        "trade_price": 105.0,
        "candle_acc_trade_volume": 10.0,
    }


def _utc(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import Mock

from common.candle_client import fetch_closed_candle_snapshot


UTC = timezone.utc


class CandleFetchCutoffTest(unittest.TestCase):

    def test_boundary_crossed_during_pagination_does_not_complete_first_page(self):
        events: list[str] = []
        batches = iter((
            [_row(_utc(0, 5)), _row(_utc(0, 0))],
            [_row(_utc(23, 55, day=19))],
        ))
        request_count = 0

        def clock() -> datetime:
            events.append("clock")
            # The old post-pagination clock read observes 00:10 and incorrectly
            # treats the 00:05 row from page one as completed.
            if "boundary-crossed" in events:
                return _utc(0, 10, 0)
            return _utc(0, 9, 59)

        def request_get(*args, **kwargs):
            nonlocal request_count
            request_count += 1
            events.append(f"request-{request_count}")
            return _response(next(batches))

        def sleeper(delay: float) -> None:
            self.assertEqual(delay, 0.2)
            events.append("boundary-crossed")

        snapshot = fetch_closed_candle_snapshot(
            "KRW-BTC",
            "minutes/5",
            3,
            request_get=request_get,
            clock=clock,
            sleeper=sleeper,
        )

        self.assertEqual(
            [candle.opened_at for candle in snapshot.candles],
            [_utc(23, 55, day=19), _utc(0, 0)],
        )
        self.assertEqual(snapshot.fetched_at, _utc(0, 9, 59))
        self.assertEqual(snapshot.latest_completed_boundary, _utc(0, 5))
        self.assertEqual(
            events,
            ["clock", "request-1", "boundary-crossed", "request-2"],
        )

    def test_clock_precedes_http_and_initial_to_then_uses_page_cursor(self):
        events: list[str] = []
        cutoff = _utc(0, 9, 59)
        clock = Mock(side_effect=lambda: events.append("clock") or cutoff)
        batches = iter((
            [_row(_utc(0, 5)), _row(_utc(0, 0))],
            [_row(_utc(23, 55, day=19))],
        ))
        seen_params: list[dict[str, object]] = []

        def request_get(*args, **kwargs):
            self.assertGreaterEqual(len(events), 1)
            self.assertEqual(events[0], "clock")
            events.append("request")
            seen_params.append(dict(kwargs["params"]))
            return _response(next(batches))

        fetch_closed_candle_snapshot(
            "KRW-BTC",
            "minutes/5",
            3,
            request_get=request_get,
            clock=clock,
            sleeper=lambda _: None,
        )

        clock.assert_called_once_with()
        self.assertEqual(events, ["clock", "request", "request"])
        self.assertEqual(seen_params[0]["to"], "2026-07-20T00:09:59Z")
        self.assertEqual(seen_params[1]["to"], "2026-07-20T00:00:00")


def _response(rows):
    response = Mock()
    response.json.return_value = rows
    return response


def _row(opened_at: datetime) -> dict[str, object]:
    return {
        "market": "KRW-BTC",
        "candle_date_time_utc": opened_at.isoformat().replace("+00:00", ""),
        "unit": 5,
        "opening_price": 100.0,
        "high_price": 110.0,
        "low_price": 90.0,
        "trade_price": 105.0,
        "candle_acc_trade_volume": 10.0,
    }


def _utc(
    hour: int,
    minute: int,
    second: int = 0,
    *,
    day: int = 20,
) -> datetime:
    return datetime(2026, 7, day, hour, minute, second, tzinfo=UTC)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from strategy_api.v1 import (
    ClosedCandle,
    ExecutionPosition,
    MarketContext,
)
from trade_research.runtime import (
    ExecutionMode,
    RunnerAlreadyActiveError,
    RunnerInstanceLock,
    RunnerInstanceLockError,
    StaticExecutionSnapshotPort,
    UpbitClosedCandleMarketDataPort,
)


NOW = datetime(2026, 7, 23, 2, 0, tzinfo=timezone.utc)


class RuntimeAdaptersTest(unittest.TestCase):

    def test_upbit_adapter_delegates_exact_scope_count_transport_and_clock(self):
        request_get = Mock()
        snapshot = _Snapshot()
        adapter = UpbitClosedCandleMarketDataPort(
            count=1,
            request_get=request_get,
        )

        with patch(
            "trade_research.runtime.adapters.fetch_closed_candle_snapshot",
            return_value=snapshot,
        ) as fetch:
            result = adapter.load_closed_market(
                market="KRW-BTC",
                timeframe="minutes/10",
                evaluated_at=NOW,
            )

        fetch.assert_called_once()
        args, kwargs = fetch.call_args
        self.assertEqual(args, ("KRW-BTC", "minutes/10", 2))
        self.assertIs(kwargs["request_get"], request_get)
        self.assertEqual(kwargs["clock"](), NOW)
        self.assertEqual(snapshot.evaluated_at, NOW)
        self.assertEqual(result, snapshot.context)

    def test_upbit_adapter_rejects_invalid_count_and_non_utc_clock_before_fetch(self):
        for count in (True, 0, -1, 1.5):
            with self.subTest(count=count), self.assertRaises(ValueError):
                UpbitClosedCandleMarketDataPort(count=count)  # type: ignore[arg-type]

        adapter = UpbitClosedCandleMarketDataPort(count=1)
        with patch(
            "trade_research.runtime.adapters.fetch_closed_candle_snapshot",
        ) as fetch:
            with self.assertRaises(ValueError):
                adapter.load_closed_market(
                    market="KRW-BTC",
                    timeframe="minutes/10",
                    evaluated_at=NOW.replace(tzinfo=None),
                )
        fetch.assert_not_called()

    def test_static_execution_adapter_is_read_only_and_never_infers_position(self):
        for position in ExecutionPosition:
            with self.subTest(position=position):
                adapter = StaticExecutionSnapshotPort(position)
                snapshot = adapter.load_execution_snapshot(
                    profile="preview-local",
                    market="KRW-BTC",
                    execution_mode=ExecutionMode.DRY_RUN,
                    evaluated_at=NOW,
                )
                self.assertIs(snapshot.position, position)
                self.assertEqual(snapshot.as_of, NOW)
                self.assertIsNone(snapshot.average_entry_price)
                self.assertIsNone(snapshot.opened_at)

    def test_static_execution_adapter_rejects_bad_position_mode_and_clock(self):
        with self.assertRaises(ValueError):
            StaticExecutionSnapshotPort("FLAT")  # type: ignore[arg-type]

        adapter = StaticExecutionSnapshotPort()
        with self.assertRaises(ValueError):
            adapter.load_execution_snapshot(
                profile="preview-local",
                market="KRW-BTC",
                execution_mode="DRY_RUN",  # type: ignore[arg-type]
                evaluated_at=NOW,
            )
        with self.assertRaises(ValueError):
            adapter.load_execution_snapshot(
                profile="preview-local",
                market="KRW-BTC",
                execution_mode=ExecutionMode.DRY_RUN,
                evaluated_at=NOW.replace(tzinfo=None),
            )

    def test_adapters_and_instance_lock_are_exported_from_runtime_package(self):
        self.assertTrue(callable(UpbitClosedCandleMarketDataPort))
        self.assertTrue(callable(StaticExecutionSnapshotPort))
        self.assertTrue(callable(RunnerInstanceLock))
        self.assertTrue(issubclass(RunnerAlreadyActiveError, RunnerInstanceLockError))


class _Snapshot:

    def __init__(self) -> None:
        closed_at = NOW - timedelta(minutes=10)
        self.context = MarketContext(
            market="KRW-BTC",
            timeframe="minutes/10",
            candles=(ClosedCandle(
                opened_at=closed_at - timedelta(minutes=10),
                closed_at=closed_at,
                open=100.0,
                high=100.0,
                low=100.0,
                close=100.0,
                volume=1.0,
            ),),
            source="fixture",
            fetched_at=closed_at,
            evaluated_at=NOW,
        )
        self.evaluated_at = None

    def to_market_context(self, *, evaluated_at):
        self.evaluated_at = evaluated_at
        return self.context


if __name__ == "__main__":
    unittest.main()

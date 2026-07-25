from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from trade_research.runtime import (
    ReleaseFixtureError,
    ReleaseFixtureMarketDataPort,
)


UTC = timezone.utc


class ReleaseFixtureMarketDataPortTest(unittest.TestCase):

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.path = self.root / "g5-fixture.json"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_pinned_fixture_selects_only_the_current_completed_boundary(self):
        first_boundary = datetime(2026, 7, 24, 1, 1, tzinfo=UTC)
        second_boundary = first_boundary + timedelta(minutes=1)
        payload = _fixture(
            _snapshot(first_boundary, closes=(100.0, 101.0)),
            _snapshot(second_boundary, closes=(101.0, 90.0)),
        )
        digest = self._write(payload)
        port = ReleaseFixtureMarketDataPort(
            count=2,
            path=self.path,
            expected_sha256=digest,
        )

        first = port.load_closed_market(
            market="KRW-BTC",
            timeframe="minutes/1",
            evaluated_at=first_boundary + timedelta(seconds=5),
        )
        second = port.load_closed_market(
            market="KRW-BTC",
            timeframe="minutes/1",
            evaluated_at=second_boundary + timedelta(seconds=5),
        )

        self.assertEqual(first.source, "g5-release-fixture")
        self.assertEqual(first.candles[-1].close, 101.0)
        self.assertEqual(first.candles[-1].closed_at, first_boundary)
        self.assertEqual(second.candles[-1].close, 90.0)
        self.assertEqual(second.candles[-1].closed_at, second_boundary)
        self.assertEqual(port.sha256, digest)

    def test_unavailable_stale_short_and_cross_market_snapshots_fail_closed(self):
        boundary = datetime(2026, 7, 24, 1, 1, tzinfo=UTC)
        digest = self._write(_fixture(_snapshot(boundary, closes=(100.0,))))
        port = ReleaseFixtureMarketDataPort(
            count=2,
            path=self.path,
            expected_sha256=digest,
        )

        cases = (
            {
                "market": "KRW-BTC",
                "timeframe": "minutes/1",
                "evaluated_at": boundary - timedelta(seconds=1),
            },
            {
                "market": "KRW-BTC",
                "timeframe": "minutes/1",
                "evaluated_at": boundary + timedelta(minutes=1),
            },
            {
                "market": "KRW-ETH",
                "timeframe": "minutes/1",
                "evaluated_at": boundary + timedelta(seconds=1),
            },
            {
                "market": "KRW-BTC",
                "timeframe": "minutes/1",
                "evaluated_at": boundary + timedelta(seconds=1),
            },
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ReleaseFixtureError):
                port.load_closed_market(**case)

    def test_digest_duplicate_key_symlink_hardlink_and_bad_ohlc_are_rejected(self):
        boundary = datetime(2026, 7, 24, 1, 1, tzinfo=UTC)
        digest = self._write(_fixture(_snapshot(boundary, closes=(100.0, 101.0))))
        with self.assertRaises(ReleaseFixtureError):
            ReleaseFixtureMarketDataPort(
                count=1,
                path=self.path,
                expected_sha256="sha256:" + "0" * 64,
            )

        duplicate = b'{"schemaVersion":1,"schemaVersion":1}'
        self.path.write_bytes(duplicate)
        with self.assertRaises(ReleaseFixtureError):
            ReleaseFixtureMarketDataPort(
                count=1,
                path=self.path,
                expected_sha256="sha256:" + hashlib.sha256(duplicate).hexdigest(),
            )

        digest = self._write(_fixture(_snapshot(boundary, closes=(100.0, 101.0))))
        symlink = self.root / "fixture-link.json"
        symlink.symlink_to(self.path)
        with self.assertRaises(ReleaseFixtureError):
            ReleaseFixtureMarketDataPort(count=1, path=symlink, expected_sha256=digest)
        hardlink = self.root / "fixture-hardlink.json"
        os.link(self.path, hardlink)
        with self.assertRaises(ReleaseFixtureError):
            ReleaseFixtureMarketDataPort(count=1, path=self.path, expected_sha256=digest)

        hardlink.unlink()
        bad = _fixture(_snapshot(boundary, closes=(100.0, 101.0)))
        bad["snapshots"][0]["candles"][-1]["high"] = 1.0
        bad_digest = self._write(bad)
        with self.assertRaises(ReleaseFixtureError):
            ReleaseFixtureMarketDataPort(
                count=1,
                path=self.path,
                expected_sha256=bad_digest,
            )

    def _write(self, payload: dict[str, object]) -> str:
        exact = json.dumps(
            payload,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        self.path.write_bytes(exact)
        return "sha256:" + hashlib.sha256(exact).hexdigest()


def _fixture(*snapshots: dict[str, object]) -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "market": "KRW-BTC",
        "source": "g5-release-fixture",
        "snapshots": list(snapshots),
    }


def _snapshot(boundary: datetime, *, closes: tuple[float, ...]) -> dict[str, object]:
    start = boundary - timedelta(minutes=len(closes))
    candles = []
    for index, close in enumerate(closes):
        opened = start + timedelta(minutes=index)
        candles.append({
            "openedAt": _iso(opened),
            "closedAt": _iso(opened + timedelta(minutes=1)),
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 100.0,
        })
    return {
        "availableAt": _iso(boundary + timedelta(seconds=1)),
        "timeframe": "minutes/1",
        "candles": candles,
    }


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


if __name__ == "__main__":
    unittest.main()

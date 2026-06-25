import json
import tempfile
import unittest
from pathlib import Path

from common.strategy_status import StrategyStatusWriter, status_path_for


class StrategyStatusWriterTest(unittest.TestCase):
    def test_status_path_uses_stable_strategy_and_market_slug(self):
        path = status_path_for("live_strategy", "KRW-BTC", Path("data"))

        self.assertEqual(path, Path("data/strategy_status_live_strategy_KRW_BTC.json"))

    def test_writes_success_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = StrategyStatusWriter(
                strategy="live_strategy",
                market="KRW-BTC",
                data_dir=Path(tmp),
                interval_seconds=60,
                send_enabled=True,
            )

            writer.mark_started()
            writer.mark_cycle_started()
            writer.mark_cycle_success()

            payload = json.loads(writer.path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], 1)
            self.assertEqual(payload["strategy"], "live_strategy")
            self.assertEqual(payload["market"], "KRW-BTC")
            self.assertEqual(payload["status"], "success")
            self.assertEqual(payload["mode"], "SEND")
            self.assertTrue(payload["send_enabled"])
            self.assertEqual(payload["consecutive_errors"], 0)
            self.assertEqual(payload["stale_after_seconds"], 180)
            self.assertIsNotNone(payload["last_cycle_started_at"])
            self.assertIsNotNone(payload["last_cycle_finished_at"])
            self.assertIsNotNone(payload["last_success_at"])
            self.assertIsNone(payload["last_error"])

    def test_error_snapshot_increments_consecutive_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = StrategyStatusWriter(
                strategy="scalping",
                market="KRW-BTC",
                data_dir=Path(tmp),
                interval_seconds=600,
                send_enabled=False,
            )

            writer.mark_cycle_error(RuntimeError("upbit timeout"))
            writer.mark_cycle_error(RuntimeError("second failure"))

            payload = json.loads(writer.path.read_text(encoding="utf-8"))
            self.assertEqual(payload["strategy"], "scalping")
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["mode"], "DryRun")
            self.assertFalse(payload["send_enabled"])
            self.assertEqual(payload["consecutive_errors"], 2)
            self.assertEqual(payload["stale_after_seconds"], 1800)
            self.assertEqual(payload["last_error"], "second failure")
            self.assertIsNotNone(payload["last_error_at"])


if __name__ == "__main__":
    unittest.main()

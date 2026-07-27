from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from strategy_api.v1 import ExecutionPosition
from strategy_catalog import LaunchIntent
from trade_research.runtime.config import RuntimeConfig
from trade_research.runtime.namespace import ExecutionMode


ROOT = Path(__file__).resolve().parent.parent


class LocalCoreDryRunConfigTest(unittest.TestCase):

    def test_btc_and_eth_active_and_candidate_sources_are_strict_core_dryrun(self):
        cases = (
            ("btc", "KRW-BTC", 8080, "avg-rsi", "avg_rsi"),
            ("btc", "KRW-BTC", 8080, "scalping", "scalping"),
            ("eth", "KRW-ETH", 8081, "avg-rsi", "avg_rsi"),
            ("eth", "KRW-ETH", 8081, "scalping", "scalping"),
        )
        for profile, market, port, filename_strategy, strategy in cases:
            with self.subTest(profile=profile, strategy=strategy):
                path = (
                    ROOT
                    / "config"
                    / f"runtime.{profile}.{filename_strategy}.core-dryrun.yaml"
                )
                config = RuntimeConfig.load(path)
                self.assertEqual(config.profile, profile)
                self.assertEqual(config.market, market)
                self.assertIs(config.execution_mode, ExecutionMode.DRY_RUN)
                self.assertIs(config.launch_intent, LaunchIntent.CORE_DRYRUN)
                self.assertEqual(config.active_strategy, strategy)
                self.assertIs(config.evaluation_position, ExecutionPosition.UNKNOWN)
                self.assertIsNone(config.release_fixture)
                self.assertGreater(config.interval_seconds, 0)
                if strategy == "scalping":
                    self.assertEqual(config.candle_count, 480)
                core = config.core_dry_run
                self.assertIsNotNone(core)
                assert core is not None
                self.assertEqual(
                    core.signal_url,
                    f"http://127.0.0.1:{port}/api/signals",
                )
                self.assertEqual(
                    core.position_url,
                    f"http://127.0.0.1:{port}/api/position-snapshots/query",
                )
                self.assertEqual(core.signal_secret_env, "TRADECORE_SIGNAL_SECRET")

    def test_managed_shell_artifacts_are_syntax_valid_and_explicitly_unignored(self):
        names = (
            "runtime-process-lib.sh",
            "start-managed.sh",
            "stop-managed.sh",
            "install-managed-config.sh",
        )
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
        for name in names:
            with self.subTest(name=name):
                path = ROOT / "scripts" / name
                result = subprocess.run(
                    ["bash", "-n", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"!scripts/{name}", ignored)

    def test_wrappers_have_profile_specific_default_active_paths(self):
        for profile in ("btc", "eth"):
            with self.subTest(profile=profile):
                text = (ROOT / f"start-{profile}.sh").read_text(encoding="utf-8")
                self.assertIn(
                    f"config/runtime.{profile}.active.yaml",
                    text,
                )


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from trade_research.cli import main


PROJECT_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_HOLD_CONFIG_REVISION = (
    "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
)
EXPECTED_FILES = {
    "summary.json",
    "fills.csv",
    "trades.csv",
    "execution_events.csv",
    "equity.csv",
    "equity.png",
    "run_manifest.json",
}


class OfficialBacktestCliTest(unittest.TestCase):

    def test_publishes_complete_exact_reproducible_artifact_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = _write_data(root)
            config = _write_config(root, _config(data))
            run_a = root / "run-a"
            run_b = root / "run-b"

            with (
                patch("requests.get") as http_get,
                patch("requests.post") as http_post,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                first_code = main([
                    "backtest",
                    "--config", str(config),
                    "--artifact-dir", str(run_a),
                ])
                second_code = main([
                    "backtest",
                    "--config", str(config),
                    "--artifact-dir", str(run_b),
                ])

            self.assertEqual(first_code, 0)
            self.assertEqual(second_code, 0)
            http_get.assert_not_called()
            http_post.assert_not_called()
            self.assertEqual(
                {path.name for path in run_a.iterdir()},
                EXPECTED_FILES,
            )
            self.assertEqual(
                {path.name: path.read_bytes() for path in run_a.iterdir()},
                {path.name: path.read_bytes() for path in run_b.iterdir()},
            )

            summary = json.loads((run_a / "summary.json").read_text())
            manifest = json.loads((run_a / "run_manifest.json").read_text())
            self.assertEqual(summary["run_status"], "COMPLETED")
            self.assertEqual(summary["market"], "KRW-BTC")
            self.assertEqual(summary["timeframe"], "days")
            self.assertEqual(summary["data_revision"], _revision(data))
            self.assertEqual(summary["strategy_id"], "fixture_hold")
            self.assertEqual(summary["metrics"]["fill_count"], 0)
            self.assertEqual(summary["metrics"]["completed_candle_count"], 3)

            runner = manifest["runner_manifest"]
            execution = manifest["execution_contract"]
            performance = manifest["performance_model"]
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(
                manifest["backtest_config"]["snapshot"]["schema_version"],
                1,
            )
            self.assertEqual(
                manifest["data_source"]["configured_revision"],
                _revision(data),
            )
            self.assertEqual(
                manifest["strategy"]["behavior_config_revision"],
                FIXTURE_HOLD_CONFIG_REVISION,
            )
            self.assertEqual(runner["market"], "KRW-BTC")
            self.assertEqual(runner["timeframe"], "days")
            self.assertEqual(runner["data"]["count"], 3)
            self.assertEqual(runner["strategy_id"], "fixture_hold")
            self.assertEqual(execution["initial_cash_krw"], "10000")
            self.assertEqual(execution["sizing_policy"], "FIXED_QUOTE_NOTIONAL")
            self.assertEqual(execution["bid_fee_rate"], "0.0005")
            self.assertEqual(execution["ask_fee_rate"], "0.0005")
            self.assertEqual(execution["slippage_bps"], "0.0")
            self.assertEqual(
                execution["fill_policy"],
                "NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1",
            )
            self.assertEqual(
                performance["gross_mark_policy"],
                "COMPLETED_CANDLE_CLOSE_V1",
            )
            self.assertEqual(
                performance["liquidation_mark_policy"],
                "ESTIMATED_SELL_FILL_NET_ASK_FEE_V1",
            )
            self.assertEqual(
                performance["metric_formula_version"],
                "paper-trading-performance-v1",
            )
            self.assertEqual(
                manifest["run_result"]["result_digest"],
                summary["result_digest"],
            )
            for name, inventory in manifest["payload_files"].items():
                self.assertEqual(
                    inventory["revision"],
                    _revision(run_a / name),
                )

    def test_unknown_missing_duplicate_and_numeric_rate_fields_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = _write_data(root)
            valid = _config(data)
            cases = {}

            unknown = copy.deepcopy(valid)
            unknown["accounting"]["fee_pct"] = 0.05
            cases["unknown"] = unknown

            missing = copy.deepcopy(valid)
            del missing["performance_model"]["metric_formula_version"]
            cases["missing"] = missing

            numeric_rate = copy.deepcopy(valid)
            numeric_rate["accounting"]["bid_fee_rate"] = 0.0005
            cases["numeric-rate"] = numeric_rate

            for name, value in cases.items():
                with self.subTest(case=name):
                    config = _write_config(root, value, name=f"{name}.yaml")
                    artifact = root / f"artifact-{name}"
                    with (
                        contextlib.redirect_stdout(io.StringIO()),
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        code = main([
                            "backtest",
                            "--config", str(config),
                            "--artifact-dir", str(artifact),
                        ])
                    self.assertEqual(code, 2)
                    self.assertFalse(artifact.exists())

            duplicate = root / "duplicate.yaml"
            duplicate.write_text(
                (root / "unknown.yaml").read_text() + "\nmarket: KRW-BTC\n"
            )
            duplicate_artifact = root / "artifact-duplicate"
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                code = main([
                    "backtest",
                    "--config", str(duplicate),
                    "--artifact-dir", str(duplicate_artifact),
                ])
            self.assertEqual(code, 2)
            self.assertFalse(duplicate_artifact.exists())

    def test_revision_and_formula_mismatches_fail_before_artifact_publication(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = _write_data(root)
            cases = {}

            data_mismatch = _config(data)
            data_mismatch["data"]["revision"] = "sha256:" + "0" * 64
            cases["data"] = data_mismatch

            strategy_mismatch = _config(data)
            strategy_mismatch["strategy"]["config_revision"] = (
                "sha256:" + "1" * 64
            )
            cases["strategy-config"] = strategy_mismatch

            formula_mismatch = _config(data)
            formula_mismatch["performance_model"]["metric_formula_version"] = (
                "paper-trading-performance-v999"
            )
            cases["formula"] = formula_mismatch

            unknown_policy = _config(data)
            unknown_policy["execution_model"]["fill_policy"] = "UNKNOWN"
            cases["fill-policy"] = unknown_policy

            for name, value in cases.items():
                with self.subTest(case=name):
                    config = _write_config(root, value, name=f"{name}.yaml")
                    artifact = root / f"artifact-{name}"
                    with (
                        contextlib.redirect_stdout(io.StringIO()),
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        code = main([
                            "backtest",
                            "--config", str(config),
                            "--artifact-dir", str(artifact),
                        ])
                    self.assertEqual(code, 2)
                    self.assertFalse(artifact.exists())

    def test_csv_schema_and_gap_are_rejected_as_a_whole(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            valid_data = _write_data(root)
            invalid_rows = {
                "schema": (
                    "date,open,high,low,close,volume,unknown\n"
                    "2026-01-01T09:00:00,100,101,99,100,10,x\n"
                ),
                "gap": (
                    "date,open,high,low,close,volume\n"
                    "2026-01-01T09:00:00,100,101,99,100,10\n"
                    "2026-01-03T09:00:00,100,101,99,100,10\n"
                ),
            }
            for name, csv_text in invalid_rows.items():
                with self.subTest(case=name):
                    data = root / f"{name}.csv"
                    data.write_text(csv_text)
                    value = _config(valid_data)
                    value["data"]["path"] = str(data)
                    value["data"]["revision"] = _revision(data)
                    config = _write_config(root, value, name=f"{name}.yaml")
                    artifact = root / f"artifact-{name}"
                    with (
                        contextlib.redirect_stdout(io.StringIO()),
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        code = main([
                            "backtest",
                            "--config", str(config),
                            "--artifact-dir", str(artifact),
                        ])
                    self.assertEqual(code, 2)
                    self.assertFalse(artifact.exists())

    def test_existing_artifact_directory_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = _write_data(root)
            config = _write_config(root, _config(data))
            artifact = root / "existing"
            artifact.mkdir()
            marker = artifact / "owned-by-user.txt"
            marker.write_text("preserve")

            stderr = io.StringIO()
            with (
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(stderr),
            ):
                code = main([
                    "backtest",
                    "--config", str(config),
                    "--artifact-dir", str(artifact),
                ])

            self.assertEqual(code, 2)
            self.assertEqual(marker.read_text(), "preserve")
            self.assertEqual({path.name for path in artifact.iterdir()}, {marker.name})
            self.assertIn("ARTIFACT_EXISTS", stderr.getvalue())


def _write_data(root: Path) -> Path:
    path = root / "candles.csv"
    path.write_text(
        "date,open,high,low,close,volume\n"
        "2026-01-01T09:00:00,100,105,95,101,10\n"
        "2026-01-02T09:00:00,101,111,100,110,12\n"
        "2026-01-03T09:00:00,110,112,89,90,15\n"
    )
    return path


def _config(data: Path) -> dict[str, object]:
    return {
        "schema_version": 1,
        "artifact_schema_version": 1,
        "market": "KRW-BTC",
        "timeframe": "days",
        "candle_window": 1,
        "data": {
            "format": "UPBIT_KST_OPEN_CSV_V1",
            "path": str(data),
            "revision": _revision(data),
            "gap_policy": "REJECT_GAPS_V1",
        },
        "strategy": {
            "strategy_id": "fixture_hold",
            "strategy_version": "0.0.0-test",
            "config_path": str(
                PROJECT_ROOT / "strategy_plugins" / "fixture_hold" / "config.yaml"
            ),
            "config_revision": FIXTURE_HOLD_CONFIG_REVISION,
            "initial_state": {
                "schema_version": 1,
                "values": {},
            },
        },
        "accounting": {
            "initial_cash_krw": "10000",
            "buy_order_notional_krw": "5500",
            "min_order_notional_krw": "5500",
            "bid_fee_rate": "0.0005",
            "ask_fee_rate": "0.0005",
            "fee_rate_source": "FIXTURE_TEST_RATE",
            "volume_quantum": "0.00000001",
            "sizing_policy": "FIXED_QUOTE_NOTIONAL",
        },
        "execution_model": {
            "slippage_bps": "0",
            "slippage_policy": "DIRECTIONAL_BPS_BUY_PLUS_SELL_MINUS_V1",
            "fill_policy": (
                "NEXT_COMPLETED_CANDLE_OPEN_WITH_DIRECTIONAL_SLIPPAGE_FULL_V1"
            ),
            "unclosed_position_policy": "MARK_TO_MARKET_NO_FORCED_CLOSE_V1",
        },
        "performance_model": {
            "runner_model_version": "plugin-performance-v1",
            "accounting_contract_version": "paper-trading-accounting-v1",
            "metric_formula_version": "paper-trading-performance-v1",
            "total_return_equity_basis": "FINAL_LIQUIDATION_EQUITY_V1",
            "gross_mark_policy": "COMPLETED_CANDLE_CLOSE_V1",
            "liquidation_mark_policy": (
                "ESTIMATED_SELL_FILL_NET_ASK_FEE_V1"
            ),
            "mdd_equity_basis": "LIQUIDATION_EQUITY_V1",
            "exposure_policy_version": (
                "COMPLETED_CANDLE_CLOSE_OPEN_RATIO_V1"
            ),
            "trade_pnl_policy_version": (
                "NET_SELL_PROCEEDS_MINUS_FEE_INCLUSIVE_ACQUISITION_COST_V1"
            ),
            "benchmark_policy_version": (
                "FIXED_QUOTE_NOTIONAL_FIRST_PERFORMANCE_CANDLE_OPEN_BUY_AND_HOLD_V1"
            ),
        },
    }


def _write_config(
    root: Path,
    value: dict[str, object],
    *,
    name: str = "backtest.yaml",
) -> Path:
    path = root / name
    path.write_text(yaml.safe_dump(value, sort_keys=False))
    return path


def _revision(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


if __name__ == "__main__":
    unittest.main()

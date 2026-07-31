from __future__ import annotations

import hashlib
import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

from common.execution_guard import ExecutionGuardStatus, ExecutionGuardStore
from common.signal_outbox import OutboxStatus, SignalOutbox
from strategy_api.v1 import ClosedCandle, MarketContext
from trade_research.cli import build_parser, main


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class RuntimeCliTest(unittest.TestCase):

    def test_official_commands_exist_and_switch_does_not(self):
        parser = build_parser()
        for command in (
            "validate",
            "inspect-runtime-config",
            "evaluate",
            "backtest",
            "run",
            "activate-and-run",
        ):
            with self.subTest(command=command):
                with self.assertRaises(SystemExit) as raised:
                    parser.parse_args([command, "--help"])
                self.assertEqual(raised.exception.code, 0)
        with self.assertRaises(SystemExit):
            parser.parse_args(["switch"])
    def test_reduced_g3_cli_rejects_core_live_validation_intent(self):
        stderr = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            build_parser().parse_args([
                "validate",
                "--strategy", "fixture_hold",
                "--intent", "core-live",
            ])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("invalid choice", stderr.getvalue())

    def test_activate_and_run_dispatches_all_paths_and_ready_file(self):
        active_digest = "sha256:" + "a" * 64
        candidate_digest = "sha256:" + "b" * 64
        effective_digest = "sha256:" + "c" * 64
        with patch(
            "trade_research.cli.activate_runtime_config_and_run",
            return_value=0,
        ) as activate:
            code = main([
                "activate-and-run",
                "--active-runtime-config", "active.yaml",
                "--candidate-runtime-config", "candidate.yaml",
                "--ready-file", "runtime.ready",
                "--expected-active-config-digest", active_digest,
                "--expected-candidate-config-digest", candidate_digest,
                "--expected-candidate-effective-config-digest", effective_digest,
                "--once",
            ])

        self.assertEqual(code, 0)
        activate.assert_called_once_with(
            Path("active.yaml"),
            Path("candidate.yaml"),
            once=True,
            ready_file=Path("runtime.ready"),
            expected_active_config_digest=active_digest,
            expected_candidate_config_digest=candidate_digest,
            expected_candidate_effective_config_digest=effective_digest,
        )

    def test_inspect_runtime_config_reports_exact_identity_and_digests(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_core_integration_config(root)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main([
                    "inspect-runtime-config",
                    "--runtime-config", str(config),
                    "--expected-profile", "dryrun-test",
                    "--expected-market", "KRW-BTC",
                    "--expected-mode", "DRY_RUN",
                    "--expected-intent", "core-dryrun",
                ])

            self.assertEqual(code, 0)
            output = stdout.getvalue()
            self.assertIn("strategyConfigDigest: sha256:", output)
            self.assertIn("effectiveConfigDigest: sha256:", output)
            self.assertIn(f"statusPath: {root / 'status' / 'strategy_status_dryrun-test_KRW-BTC_DRY_RUN.json'}", output)

    def test_inspect_runtime_config_rejects_wrong_slot_before_registry_load(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_core_integration_config(root)
            stderr = io.StringIO()
            with (
                patch(
                    "trade_research.cli.StrategyRegistry.from_trusted_root",
                ) as registry,
                contextlib.redirect_stderr(stderr),
            ):
                code = main([
                    "inspect-runtime-config",
                    "--runtime-config", str(config),
                    "--expected-profile", "dryrun-test",
                    "--expected-market", "KRW-ETH",
                    "--expected-mode", "DRY_RUN",
                    "--expected-intent", "core-dryrun",
                ])

            self.assertEqual(code, 2)
            registry.assert_not_called()
            self.assertIn("does not match the expected process slot", stderr.getvalue())


    def test_evaluate_is_one_shot_no_state_and_no_core_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_config(root, launch_intent="evaluate-only")

            with patch(
                "trade_research.runtime.commands."
                "UpbitClosedCandleMarketDataPort.load_closed_market",
                new=_market,
            ), patch(
                "common.position_snapshot_client.requests.post",
            ) as core_post:
                exit_code = main([
                    "evaluate",
                    "--runtime-config",
                    str(config),
                ])

            self.assertEqual(exit_code, 0)
            core_post.assert_not_called()
            self.assertEqual(list((root / "runtime").rglob("state.json")), [])
            preview = root / "status" / ".preview"
            status_files = list(preview.glob("strategy_status_*.json"))
            self.assertEqual(len(status_files), 1)

    def test_run_once_uses_managed_lock_persists_eval_state_and_stops(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_config(root, launch_intent="evaluate-only")

            with patch(
                "trade_research.runtime.commands."
                "UpbitClosedCandleMarketDataPort.load_closed_market",
                new=_market,
            ), patch(
                "common.position_snapshot_client.requests.post",
            ) as core_post:
                exit_code = main([
                    "run",
                    "--runtime-config",
                    str(config),
                    "--once",
                ])

            self.assertEqual(exit_code, 0)
            core_post.assert_not_called()
            self.assertEqual(len(list((root / "runtime").rglob("state.json"))), 1)
            status = _status(root)
            self.assertEqual(status["status"], "stopped")
            self.assertEqual(status["strategy"], "fixture_threshold")
            self.assertEqual(status["last_decision_action"], "HOLD")
            self.assertEqual(
                status["last_delivery_outcome"],
                "NOT_SENT_EVALUATE_ONLY",
            )

    def test_continuous_run_rejects_zero_interval_before_market_or_core(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_config(root, launch_intent="evaluate-only")
            with patch(
                "trade_research.runtime.commands."
                "UpbitClosedCandleMarketDataPort.load_closed_market",
            ) as market, patch(
                "common.position_snapshot_client.requests.post",
            ) as core_post:
                exit_code = main([
                    "run",
                    "--runtime-config",
                    str(config),
                ])

            self.assertEqual(exit_code, 2)
            market.assert_not_called()
            core_post.assert_not_called()

    def test_test_plugin_core_dryrun_is_rejected_before_any_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_config(root, launch_intent="core-dryrun")
            with patch.dict(
                "os.environ",
                {"TRADECORE_SIGNAL_SECRET": "test-secret"},
                clear=False,
            ), patch(
                "common.position_snapshot_client.requests.post",
            ) as position_post, patch(
                "trade_research.runtime.core_dryrun.deliver_signal_v2",
            ) as deliver:
                exit_code = main([
                    "run",
                    "--runtime-config",
                    str(config),
                    "--once",
                ])

            self.assertEqual(exit_code, 2)
            position_post.assert_not_called()
            deliver.assert_not_called()
            self.assertEqual(list((root / "runtime").rglob("state.json")), [])

    def test_non_test_plugin_core_dryrun_runs_only_after_flat_and_clears_guard(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_core_integration_config(root)
            coordination_root = root / "coordination"
            slot = (
                coordination_root
                / "slots"
                / "dryrun-test"
                / "KRW-BTC"
                / "DRY_RUN"
            )
            calls = []

            def post(url, *, data, headers, timeout):
                calls.append(url)
                if url.endswith("/api/position-snapshots/query"):
                    now = datetime.now(timezone.utc)
                    return _HttpResponse(200, {
                        "schemaVersion": 1,
                        "profile": "dryrun-test",
                        "market": "KRW-BTC",
                        "mode": "DRY_RUN",
                        "positionState": "FLAT",
                        "baseCurrency": "BTC",
                        "availableVolume": 0,
                        "lockedVolume": 0,
                        "totalVolume": 0,
                        "hasOpenOrders": False,
                        "source": "DRY_RUN_VIRTUAL_LEDGER",
                        "asOf": now.isoformat().replace("+00:00", "Z"),
                        "code": "position_snapshot_available",
                    })
                payload = json.loads(data)
                return _HttpResponse(200, {
                    "schemaVersion": 2,
                    "executed": True,
                    "submittedNow": True,
                    "replayed": False,
                    "reconciliationRequired": False,
                    "decisionId": payload["decisionId"],
                    "deliveryId": payload["deliveryId"],
                    "correlationId": payload["deliveryId"],
                    "requestBodySha256": hashlib.sha256(data).hexdigest(),
                    "orderId": "order-1",
                    "side": "BUY",
                    "status": "FILLED",
                    "dryRun": True,
                    "reason": "order executed",
                    "code": "order_executed",
                })

            with patch.dict(
                "os.environ",
                {"TRADECORE_SIGNAL_SECRET": "test-secret"},
                clear=False,
            ), patch(
                "trade_research.runtime.commands."
                "UpbitClosedCandleMarketDataPort.load_closed_market",
                new=_market,
            ), patch(
                "trade_research.runtime.coordination.MANAGED_COORDINATION_ROOT",
                coordination_root,
            ), patch(
                "trade_research.runtime.core_dryrun.DEFAULT_EXECUTION_STATE_DIR",
                root / "legacy-execution",
            ), patch(
                "trade_research.runtime.core_dryrun.DEFAULT_SIGNAL_OUTBOX_PATH",
                root / "legacy-outbox.sqlite3",
            ), patch(
                "requests.post", side_effect=post
            ):
                exit_code = main([
                    "run",
                    "--runtime-config",
                    str(config),
                    "--once",
                ])

            outbox = SignalOutbox(slot / "signal_outbox.sqlite3")
            outbox_statuses = {
                status.value: len(outbox.list_by_status(status))
                for status in OutboxStatus
            }
            guard_state = ExecutionGuardStore(slot / "execution").read(
                "KRW-BTC"
            )
            self.assertEqual(
                exit_code, 0, (calls, outbox_statuses, guard_state)
            )
            self.assertEqual(calls, [
                "http://core:8080/api/position-snapshots/query",
                "http://core:8080/api/position-snapshots/query",
                "http://core:8080/api/position-snapshots/query",
                "http://core:8080/api/signals",
            ])
            self.assertIs(
                ExecutionGuardStore(slot / "execution")
                .read("KRW-BTC")
                .status,
                ExecutionGuardStatus.CLEAR,
            )
            outbox = SignalOutbox(slot / "signal_outbox.sqlite3")
            self.assertEqual(
                len(outbox.list_by_status(OutboxStatus.ACKNOWLEDGED)),
                1,
            )
            self.assertEqual(len(list((root / "runtime").rglob("state.json"))), 1)
            status = _status(root)
            self.assertEqual(status["last_delivery_outcome"], "CONFIRMED_FILLED")
            self.assertEqual(status["status"], "stopped")

    def test_preflight_rejects_evaluate_config_without_http(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _write_config(root, launch_intent="evaluate-only")
            with patch(
                "common.position_snapshot_client.requests.post",
            ) as position_post:
                exit_code = main([
                    "preflight-core-dryrun",
                    "--runtime-config",
                    str(config),
                ])
            self.assertEqual(exit_code, 2)
            position_post.assert_not_called()

    def test_legacy_validate_alias_remains_compatible(self):
        for command in ("validate", "validate-strategy"):
            with self.subTest(command=command):
                self.assertEqual(
                    main([
                        command,
                        "--strategy",
                        "fixture_hold",
                        "--intent",
                        "evaluate-only",
                    ]),
                    0,
                )


def _write_config(root: Path, *, launch_intent: str) -> Path:
    core = ""
    if launch_intent == "core-dryrun":
        core = f"""
coreDryRun:
  signalUrl: http://core:8080/api/signals
  serviceId: trade-research
  signalSecretEnv: TRADECORE_SIGNAL_SECRET
  positionMaxAgeSeconds: 10
  signalExpiresAfterSeconds: 30
"""
    path = root / "runtime.yaml"
    path.write_text(
        f"""schemaVersion: 1
profile: preview-local
market: KRW-BTC
executionMode: DRY_RUN
launchIntent: {launch_intent}
activeStrategy: fixture_threshold
timeframe: minutes/5
candleCount: 1
intervalSeconds: 0
evaluationPosition: UNKNOWN
catalogRoot: {PROJECT_ROOT / 'strategy_plugins'}
strategyConfig: {PROJECT_ROOT / 'strategy_plugins' / 'fixture_threshold' / 'config.yaml'}
runtimeStateRoot: {root / 'runtime'}
statusDir: {root / 'status'}
{core}""",
        encoding="utf-8",
    )
    return path


def _write_core_integration_config(root: Path) -> Path:
    catalog_name = f"g3plugins_{root.name.replace('-', '_')}"
    catalog = root / catalog_name
    package = catalog / "buy_strategy"
    package.mkdir(parents=True)
    (catalog / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "plugin.py").write_text(
        """from strategy_api.v1 import (
    STRATEGY_PLUGIN_API_VERSION,
    Decision,
    DecisionAction,
    EvaluationResult,
)


class BuyStrategy:
    api_version = STRATEGY_PLUGIN_API_VERSION

    def evaluate(self, request):
        latest = request.market.candles[-1]
        return EvaluationResult(
            decision=Decision(
                action=DecisionAction.BUY,
                reason_code="G3_INTEGRATION_BUY",
                reason="exercise the guarded Core DryRun path",
                observed_candle_closed_at=latest.closed_at,
            ),
            next_strategy_state=request.strategy_state,
        )
""",
        encoding="utf-8",
    )
    (package / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "manifest_version": 1,
                "api_version": 1,
                "strategy_id": "buy_strategy",
                "strategy_version": "1.0.0",
                "entrypoint": f"{catalog_name}.buy_strategy.plugin:BuyStrategy",
                "state_schema_version": 1,
                "supported_actions": ["BUY"],
                "required_columns": ["closed_at"],
                "live_allowed": False,
                "test_only": False,
                "config_schema": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    strategy_config = package / "config.yaml"
    strategy_config.write_text("{}\n", encoding="utf-8")

    runtime_config = root / "runtime-core-dryrun.yaml"
    runtime_config.write_text(
        f"""schemaVersion: 1
profile: dryrun-test
market: KRW-BTC
executionMode: DRY_RUN
launchIntent: core-dryrun
activeStrategy: buy_strategy
timeframe: minutes/5
candleCount: 1
intervalSeconds: 0
evaluationPosition: UNKNOWN
catalogRoot: {catalog}
strategyConfig: {strategy_config}
runtimeStateRoot: {root / 'runtime'}
statusDir: {root / 'status'}
coreDryRun:
  signalUrl: http://core:8080/api/signals
  serviceId: trade-research
  signalSecretEnv: TRADECORE_SIGNAL_SECRET
  positionMaxAgeSeconds: 10
  signalExpiresAfterSeconds: 30
""",
        encoding="utf-8",
    )
    return runtime_config


def _market(self, *, market, timeframe, evaluated_at):
    closed_at = evaluated_at.replace(microsecond=0)
    return MarketContext(
        market=market,
        timeframe=timeframe,
        candles=(ClosedCandle(
            opened_at=closed_at - timedelta(minutes=5),
            closed_at=closed_at,
            open=50.0,
            high=50.0,
            low=50.0,
            close=50.0,
            volume=1.0,
        ),),
        source="fixture",
        fetched_at=evaluated_at,
        evaluated_at=evaluated_at,
    )


def _status(root: Path):
    files = list((root / "status").glob("strategy_status_*.json"))
    if len(files) != 1:
        raise AssertionError(f"expected one process status, got {files}")
    return json.loads(files[0].read_text(encoding="utf-8"))


class _HttpResponse:

    def __init__(self, status_code: int, payload: dict[str, object]) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, separators=(",", ":"), sort_keys=True)

    def json(self) -> dict[str, object]:
        return self._payload


if __name__ == "__main__":
    unittest.main()

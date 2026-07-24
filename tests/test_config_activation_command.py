from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import yaml

from trade_research.runtime import commands
from trade_research.runtime.config_activation import capture_regular_config
from trade_research.runtime.instance_lock import (
    RunnerAlreadyActiveError,
    RunnerInstanceLock,
)
from trade_research.runtime.namespace import ExecutionMode, RuntimeScope
from tests.test_runtime_cli import (
    _HttpResponse,
    _market,
    _write_core_integration_config,
)


class AtomicActivationCommandTest(unittest.TestCase):

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.active = _write_core_integration_config(self.root)
        self.candidate = self.root / "candidate.yaml"
        self.candidate.write_bytes(self.active.read_bytes())
        self.before = self.active.read_bytes()
        self.coordination_root = self.root / "coordination"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_old_runner_lock_blocks_before_plugin_preflight_or_install(self):
        with self._patch_runtime() as stack:
            post = stack.enter_context(patch("requests.post"))
            with RunnerInstanceLock(_scope()):
                code = commands.activate_runtime_config_and_run(
                    self.active,
                    self.candidate,
                    once=True,
                )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        post.assert_not_called()

    def test_continuous_zero_interval_candidate_is_rejected_before_install(self):
        with self._patch_runtime() as stack:
            post = stack.enter_context(patch("requests.post"))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
            )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        post.assert_not_called()

    def test_corrupt_actual_status_slot_blocks_before_install(self):
        with self._patch_runtime() as stack:
            assembly = _assembly_for_checkpoint(self.candidate)
            status_path = assembly.scope.process_status_path(
                assembly.config.status_dir
            )
            status_path.parent.mkdir(parents=True, exist_ok=True)
            status_path.write_text("{broken", encoding="utf-8")
            post = stack.enter_context(patch("requests.post"))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
                once=True,
            )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        post.assert_not_called()

    def test_foreign_valid_status_slot_blocks_before_install(self):
        cases = {
            "profile": {"profile": "other-profile"},
            "market": {"market": "KRW-ETH"},
            "execution_mode": {
                "execution_mode": "LIVE",
                "launch_intent": "core-live",
            },
        }
        for field, changes in cases.items():
            with self.subTest(field=field), self._patch_runtime() as stack:
                assembly = _assembly_for_checkpoint(self.candidate)
                assembly.status.mark_started()
                payload = json.loads(
                    assembly.status.path.read_text(encoding="utf-8")
                )
                payload.update(changes)
                status_path = assembly.scope.process_status_path(
                    assembly.config.status_dir
                )
                status_path.parent.mkdir(parents=True, exist_ok=True)
                status_path.write_text(
                    json.dumps(payload),
                    encoding="utf-8",
                )
                post = stack.enter_context(patch("requests.post"))
                code = commands.activate_runtime_config_and_run(
                    self.active,
                    self.candidate,
                    once=True,
                )

            self.assertEqual(code, 2)
            self.assertEqual(self.active.read_bytes(), self.before)
            post.assert_not_called()

    def test_corrupt_candidate_strategy_state_blocks_install_and_readiness(self):
        candidate_bytes = self.before.replace(b"candleCount: 1", b"candleCount: 2")
        self.candidate.write_bytes(candidate_bytes)
        ready = self.root / "runner.ready.json"
        with self._patch_runtime() as stack:
            assembly = _assembly_for_checkpoint(self.candidate)
            state_path = assembly.runner.state_store.path_for(assembly.scope)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text("{broken", encoding="utf-8")
            post = stack.enter_context(patch("requests.post"))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
                once=True,
                ready_file=ready,
            )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        self.assertFalse(ready.exists())
        post.assert_not_called()

    def test_candidate_checkpoint_without_state_blocks_install_and_readiness(self):
        candidate_bytes = self.before.replace(b"candleCount: 1", b"candleCount: 2")
        self.candidate.write_bytes(candidate_bytes)
        ready = self.root / "runner.ready.json"
        with self._patch_runtime() as stack:
            assembly = _assembly_for_checkpoint(self.candidate)
            assembly.runner.cycle_checkpoints.mark_processed_without_state_commit(
                assembly.scope,
                datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc),
            )
            post = stack.enter_context(patch("requests.post"))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
                once=True,
                ready_file=ready,
            )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        self.assertFalse(ready.exists())
        post.assert_not_called()

    def test_run_and_preflight_acquire_slot_lock_before_plugin_assembly(self):
        with self._patch_runtime() as stack:
            assemble = stack.enter_context(patch.object(commands, "_assemble"))
            with RunnerInstanceLock(_scope()):
                run_code = commands.run_runtime(
                    self.active,
                    once=True,
                )
                preflight_code = commands.preflight_core_dryrun(self.active)

        self.assertEqual(run_code, 2)
        self.assertEqual(preflight_code, 2)
        assemble.assert_not_called()

    def test_ambiguous_current_checkpoint_blocks_install_and_readiness(self):
        ready = self.root / "runner.ready.json"
        with self._patch_runtime() as stack:
            assembly = _assembly_for_checkpoint(self.active)
            assembly.runner.cycle_checkpoints.prepare_state_commit(
                assembly.scope,
                datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc),
            )
            post = stack.enter_context(patch("requests.post"))
            activation_code = commands.activate_runtime_config_and_run(
                self.active, self.candidate, once=True, ready_file=ready,
            )
            run_code = commands.run_runtime(self.active, once=True, ready_file=ready)

        self.assertEqual(activation_code, 2)
        self.assertEqual(run_code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        self.assertFalse(ready.exists())
        post.assert_not_called()

    def test_ambiguous_candidate_checkpoint_blocks_install(self):
        candidate_bytes = self.before.replace(b"candleCount: 1", b"candleCount: 2")
        self.candidate.write_bytes(candidate_bytes)
        with self._patch_runtime() as stack:
            assembly = _assembly_for_checkpoint(self.candidate)
            assembly.runner.cycle_checkpoints.prepare_state_commit(
                assembly.scope,
                datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc),
            )
            post = stack.enter_context(patch("requests.post"))
            code = commands.activate_runtime_config_and_run(
                self.active, self.candidate, once=True,
            )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        post.assert_not_called()

    def test_candidate_parse_plugin_and_scope_failures_preserve_active(self):
        cases = {
            "parse": b"schemaVersion: [\n",
            "scope": self.before.replace(b"market: KRW-BTC", b"market: KRW-ETH"),
            "plugin": self.before.replace(
                b"activeStrategy: buy_strategy",
                b"activeStrategy: missing_strategy",
            ),
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                self.active.write_bytes(self.before)
                self.candidate.write_bytes(payload)
                with self._patch_runtime() as stack:
                    post = stack.enter_context(patch("requests.post"))
                    code = commands.activate_runtime_config_and_run(
                        self.active,
                        self.candidate,
                        once=True,
                    )
                self.assertEqual(code, 2)
                self.assertEqual(self.active.read_bytes(), self.before)
                post.assert_not_called()

    def test_candidate_cannot_change_platform_bindings(self):
        cases = {
            "catalog_root": _replace_yaml_line(
                self.before, b"catalogRoot:", self.root / "other-catalog",
            ),
            "runtime_state_root": _replace_yaml_line(
                self.before, b"runtimeStateRoot:", self.root / "other-runtime",
            ),
            "status_dir": _replace_yaml_line(
                self.before, b"statusDir:", self.root / "other-status",
            ),
            "signal_url": _replace_yaml_line(
                self.before,
                b"  signalUrl:",
                "http://other-core:8080/api/signals",
            ),
            "service_id": _replace_yaml_line(
                self.before, b"  serviceId:", "other-service",
            ),
            "secret_env": _replace_yaml_line(
                self.before, b"  signalSecretEnv:", "OTHER_SECRET",
            ),
            "position_age": _replace_yaml_line(
                self.before, b"  positionMaxAgeSeconds:", 11,
            ),
            "signal_expiry": _replace_yaml_line(
                self.before, b"  signalExpiresAfterSeconds:", 31,
            ),
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                self.active.write_bytes(self.before)
                self.candidate.write_bytes(payload)
                with self._patch_runtime() as stack:
                    post = stack.enter_context(patch("requests.post"))
                    code = commands.activate_runtime_config_and_run(
                        self.active,
                        self.candidate,
                        once=True,
                    )
                self.assertEqual(code, 2)
                self.assertEqual(self.active.read_bytes(), self.before)
                post.assert_not_called()

    def test_open_position_preflight_preserves_active_and_never_signals(self):
        calls: list[str] = []

        def post(url, *, data, headers, timeout):
            calls.append(url)
            return _position_response("OPEN", total_volume=1)

        with self._patch_runtime():
            with patch("requests.post", side_effect=post):
                code = commands.activate_runtime_config_and_run(
                    self.active,
                    self.candidate,
                    once=True,
                )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), self.before)
        self.assertTrue(calls)
        self.assertTrue(all(url.endswith("/api/position-snapshots/query") for url in calls))

    def test_active_hash_change_after_lock_selection_blocks_install(self):
        real_capture = commands.capture_regular_config
        active_captures = 0
        changed = self.before + b"# external change\n"

        def capture(path):
            nonlocal active_captures
            if Path(path) == self.active:
                active_captures += 1
                if active_captures == 2:
                    self.active.write_bytes(changed)
            return real_capture(path)

        with self._patch_runtime() as stack:
            post = stack.enter_context(patch("requests.post"))
            stack.enter_context(patch.object(commands, "capture_regular_config", capture))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
                once=True,
            )

        self.assertEqual(code, 2)
        self.assertEqual(self.active.read_bytes(), changed)
        post.assert_not_called()

    def test_strategy_config_change_after_preflight_is_blocked_without_caller_pin(self):
        runtime = commands.RuntimeConfig.load(self.active)
        manifest_path = runtime.strategy_config.parent / "manifest.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest["config_schema"]["properties"] = {
            "threshold": {"type": "integer"},
        }
        manifest["config_schema"]["required"] = ["threshold"]
        manifest_path.write_text(
            yaml.safe_dump(manifest, sort_keys=False),
            encoding="utf-8",
        )
        runtime.strategy_config.write_text("threshold: 1\n", encoding="utf-8")
        real_install = commands.install_captured_config
        calls: list[str] = []

        def install_then_change_strategy_config(*args, **kwargs):
            installed = real_install(*args, **kwargs)
            runtime.strategy_config.write_text("threshold: 2\n", encoding="utf-8")
            return installed

        def post(url, *, data, headers, timeout):
            calls.append(url)
            return _position_response("FLAT", total_volume=0)

        ready = self.root / "runner.ready.json"
        with self._patch_runtime() as stack:
            stack.enter_context(patch("requests.post", side_effect=post))
            stack.enter_context(patch.object(
                commands,
                "install_captured_config",
                install_then_change_strategy_config,
            ))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
                once=True,
                ready_file=ready,
            )

        self.assertEqual(code, 2)
        self.assertFalse(ready.exists())
        self.assertEqual(
            calls,
            ["http://core:8080/api/position-snapshots/query"],
        )

    def test_manifest_identity_change_after_preflight_is_blocked(self):
        runtime = commands.RuntimeConfig.load(self.active)
        manifest_path = runtime.strategy_config.parent / "manifest.yaml"
        real_install = commands.install_captured_config
        calls: list[str] = []

        def install_then_change_manifest(*args, **kwargs):
            installed = real_install(*args, **kwargs)
            manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            manifest["strategy_version"] = "1.0.1"
            manifest_path.write_text(
                yaml.safe_dump(manifest, sort_keys=False),
                encoding="utf-8",
            )
            return installed

        def post(url, *, data, headers, timeout):
            calls.append(url)
            return _position_response("FLAT", total_volume=0)

        with self._patch_runtime() as stack:
            stack.enter_context(patch("requests.post", side_effect=post))
            stack.enter_context(patch.object(
                commands,
                "install_captured_config",
                install_then_change_manifest,
            ))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
                once=True,
            )

        self.assertEqual(code, 2)
        self.assertEqual(
            calls,
            ["http://core:8080/api/position-snapshots/query"],
        )

    def test_success_installs_exact_candidate_under_same_lock_then_rechecks_and_runs(self):
        candidate_bytes = self.before.replace(b"candleCount: 1", b"candleCount: 2")
        self.candidate.write_bytes(candidate_bytes)
        calls: list[str] = []
        ready = self.root / "runner.ready.json"
        real_install = commands.install_captured_config

        def install_while_locked(*args, **kwargs):
            probe = RunnerInstanceLock(_scope())
            with self.assertRaises(RunnerAlreadyActiveError):
                probe.acquire()
            return real_install(*args, **kwargs)

        def post(url, *, data, headers, timeout):
            calls.append(url)
            if url.endswith("/api/position-snapshots/query"):
                return _position_response("FLAT", total_volume=0)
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
                "orderId": "order-activation-1",
                "side": "BUY",
                "status": "FILLED",
                "dryRun": True,
                "reason": "order executed",
                "code": "order_executed",
            })

        active_digest = "sha256:" + hashlib.sha256(self.before).hexdigest()
        candidate_digest = "sha256:" + hashlib.sha256(candidate_bytes).hexdigest()
        with self._patch_runtime() as stack:
            stack.enter_context(patch("requests.post", side_effect=post))
            stack.enter_context(
                patch.object(commands, "install_captured_config", install_while_locked)
            )
            stack.enter_context(patch.object(commands, "_remove_owned_ready"))
            code = commands.activate_runtime_config_and_run(
                self.active,
                self.candidate,
                once=True,
                ready_file=ready,
                expected_active_config_digest=active_digest,
                expected_candidate_config_digest=candidate_digest,
            )

        self.assertEqual(code, 0, calls)
        self.assertEqual(self.active.read_bytes(), candidate_bytes)
        self.assertEqual(
            calls,
            [
                "http://core:8080/api/position-snapshots/query",
                "http://core:8080/api/position-snapshots/query",
                "http://core:8080/api/position-snapshots/query",
                "http://core:8080/api/position-snapshots/query",
                "http://core:8080/api/signals",
            ],
        )
        ready_payload = json.loads(ready.read_text(encoding="utf-8"))
        self.assertEqual(ready_payload["runtime_config_digest"], candidate_digest)
        self.assertEqual(ready_payload["strategy"], "buy_strategy")
        self.assertRegex(ready_payload["config_digest"], r"^sha256:[0-9a-f]{64}$")

    def _patch_runtime(self) -> ExitStack:
        stack = ExitStack()
        stack.enter_context(
            patch.dict(
                "os.environ",
                {"TRADECORE_SIGNAL_SECRET": "test-secret"},
                clear=False,
            )
        )
        stack.enter_context(
            patch(
                "trade_research.runtime.coordination.MANAGED_COORDINATION_ROOT",
                self.coordination_root,
            )
        )
        stack.enter_context(
            patch(
                "trade_research.runtime.core_dryrun.DEFAULT_EXECUTION_STATE_DIR",
                self.root / "legacy-execution",
            )
        )
        stack.enter_context(
            patch(
                "trade_research.runtime.core_dryrun.DEFAULT_SIGNAL_OUTBOX_PATH",
                self.root / "legacy-outbox.sqlite3",
            )
        )
        stack.enter_context(
            patch(
                "trade_research.runtime.commands."
                "UpbitClosedCandleMarketDataPort.load_closed_market",
                new=_market,
            )
        )
        return stack


def _scope() -> RuntimeScope:
    return RuntimeScope(
        profile="dryrun-test",
        market="KRW-BTC",
        execution_mode=ExecutionMode.DRY_RUN,
        strategy_id="activation_probe",
        strategy_version="0.0.0",
        config_digest="sha256:" + "0" * 64,
        timeframe="minutes/5",
    )


def _position_response(state: str, *, total_volume: int) -> _HttpResponse:
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return _HttpResponse(200, {
        "schemaVersion": 1,
        "profile": "dryrun-test",
        "market": "KRW-BTC",
        "mode": "DRY_RUN",
        "positionState": state,
        "baseCurrency": "BTC",
        "availableVolume": total_volume,
        "lockedVolume": 0,
        "totalVolume": total_volume,
        "hasOpenOrders": False,
        "source": "DRY_RUN_VIRTUAL_LEDGER",
        "asOf": now,
        "code": "position_snapshot_available",
    })


class _NeverStop:

    def is_stop_requested(self) -> bool:
        return False


def _assembly_for_checkpoint(path: Path):
    config = commands.RuntimeConfig.load(path)
    return commands._assemble(
        config,
        stop_token=_NeverStop(),
        persist_evaluate_state=False,
        status_dir=config.status_dir / ".checkpoint-fixture",
    )


def _replace_yaml_line(
    payload: bytes,
    prefix: bytes,
    replacement: object,
) -> bytes:
    matches = 0
    output = []
    for line in payload.splitlines(keepends=True):
        if line.startswith(prefix):
            matches += 1
            output.append(
                prefix + b" " + str(replacement).encode("utf-8") + b"\n"
            )
        else:
            output.append(line)
    if matches != 1:
        raise AssertionError(f"fixture prefix match count was {matches}: {prefix!r}")
    return b"".join(output)


if __name__ == "__main__":
    unittest.main()

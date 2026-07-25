from __future__ import annotations

import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path

import yaml

from strategy_api.v1 import ExecutionPosition
from strategy_catalog import LaunchIntent
from trade_research.runtime.coordination import (
    managed_execution_state_dir,
    managed_outbox_path,
)
from trade_research.runtime import (
    ExecutionMode,
    RuntimeConfig,
    RuntimeConfigError,
    RuntimeConfigErrorCode,
    load_runtime_config,
)


class RuntimeConfigTest(unittest.TestCase):

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        self.path = self.config_dir / "runtime.yaml"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_loads_exact_contract_and_resolves_every_relative_path_from_config(self):
        self._write(_valid_config())

        config = RuntimeConfig.load(self.path)

        self.assertEqual(config.schema_version, 1)
        self.assertEqual(config.profile, "preview-local")
        self.assertEqual(config.market, "KRW-BTC")
        self.assertIs(config.execution_mode, ExecutionMode.DRY_RUN)
        self.assertIs(config.launch_intent, LaunchIntent.EVALUATE_ONLY)
        self.assertIs(config.evaluation_position, ExecutionPosition.UNKNOWN)
        self.assertEqual(config.candle_count, 1)
        self.assertEqual(config.interval_seconds, 0)
        self.assertEqual(config.catalog_root, (self.root / "plugins").resolve())
        self.assertEqual(
            config.strategy_config,
            (self.root / "plugins" / "selected.yaml").resolve(),
        )
        self.assertEqual(config.runtime_state_root, (self.root / "state").resolve())
        self.assertEqual(config.status_dir, (self.root / "status").resolve())
        self.assertIsNone(config.core_dry_run)
        self.assertIsNone(config.release_fixture)
        self.assertEqual(config.source_path, self.path.resolve())
        with self.assertRaises(FrozenInstanceError):
            config.profile = "changed"  # type: ignore[misc]

    def test_absolute_paths_are_preserved_as_resolved_paths(self):
        raw = _valid_config()
        raw["catalogRoot"] = str(self.root / "absolute-catalog")
        raw["strategyConfig"] = str(self.root / "absolute-config.yaml")
        raw["runtimeStateRoot"] = str(self.root / "absolute-state")
        raw["statusDir"] = str(self.root / "absolute-status")
        self._write(raw)

        config = load_runtime_config(self.path)

        self.assertEqual(config.catalog_root, (self.root / "absolute-catalog").resolve())
        self.assertEqual(
            config.strategy_config,
            (self.root / "absolute-config.yaml").resolve(),
        )

    def test_all_fields_are_required_and_unknown_fields_are_rejected(self):
        for field in _valid_config():
            with self.subTest(missing=field):
                raw = _valid_config()
                del raw[field]
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

        raw = _valid_config()
        raw["unexpected"] = True
        self._write(raw)
        self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_duplicate_key_non_mapping_and_missing_file_have_stable_errors(self):
        self.path.write_text(
            "schemaVersion: 1\nschemaVersion: 1\n",
            encoding="utf-8",
        )
        self._assert_error(RuntimeConfigErrorCode.YAML_DUPLICATE_KEY)

        self.path.write_text("- not\n- a mapping\n", encoding="utf-8")
        self._assert_error(RuntimeConfigErrorCode.YAML_INVALID)

        self.path.unlink()
        self._assert_error(RuntimeConfigErrorCode.NOT_FOUND)

    def test_schema_enums_identifiers_and_timeframe_are_strict(self):
        mutations = (
            ("schemaVersion", True),
            ("schemaVersion", 2),
            ("profile", " preview-local"),
            ("profile", ".."),
            ("profile", "../escape"),
            ("profile", "Preview-Local"),
            ("market", "krw-btc"),
            ("executionMode", "dry_run"),
            ("launchIntent", "EVALUATE_ONLY"),
            ("activeStrategy", "Avg-Rsi"),
            ("timeframe", "minutes/2"),
            ("evaluationPosition", "flat"),
        )
        for field, value in mutations:
            with self.subTest(field=field, value=value):
                raw = _valid_config()
                raw[field] = value
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_numeric_values_are_explicit_typed_and_never_defaulted(self):
        for field, value in (
            ("candleCount", True),
            ("candleCount", 0),
            ("candleCount", 1.5),
            ("intervalSeconds", True),
            ("intervalSeconds", -1),
            ("intervalSeconds", 1.5),
        ):
            with self.subTest(field=field, value=value):
                raw = _valid_config()
                raw[field] = value
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_core_live_is_rejected_but_core_dryrun_parses_for_later_adapter_gate(self):
        live = _valid_config()
        live["launchIntent"] = "core-live"
        live["executionMode"] = "LIVE"
        self._write(live)
        self._assert_error(RuntimeConfigErrorCode.CORE_LIVE_FORBIDDEN)

        dryrun = _valid_config()
        dryrun["launchIntent"] = "core-dryrun"
        dryrun["coreDryRun"] = _core_dryrun_config()
        self._write(dryrun)
        parsed = load_runtime_config(self.path)
        self.assertIs(parsed.launch_intent, LaunchIntent.CORE_DRYRUN)
        self.assertIs(parsed.execution_mode, ExecutionMode.DRY_RUN)
        self.assertIsNotNone(parsed.core_dry_run)
        core = parsed.core_dry_run
        assert core is not None
        self.assertEqual(core.signal_url, "http://localhost:8080/api/signals")
        self.assertEqual(
            core.position_url,
            "http://localhost:8080/api/position-snapshots/query",
        )
        self.assertEqual(core.signal_secret_env, "TRADECORE_SIGNAL_SECRET")
        self.assertEqual(core.position_max_age_seconds, 30)
        self.assertEqual(core.signal_expires_after_seconds, 60)
        self.assertEqual(
            core.execution_state_dir,
            managed_execution_state_dir(
                "preview-local", "KRW-BTC", "DRY_RUN"
            ),
        )
        self.assertEqual(
            core.outbox_path,
            managed_outbox_path("preview-local", "KRW-BTC", "DRY_RUN"),
        )

        dryrun["executionMode"] = "LIVE"
        self._write(dryrun)
        self._assert_error(RuntimeConfigErrorCode.CORE_LIVE_FORBIDDEN)

    def test_live_execution_scope_is_forbidden_even_without_send_intent(self):
        raw = _valid_config()
        raw["executionMode"] = "LIVE"
        self._write(raw)

        self._assert_error(RuntimeConfigErrorCode.CORE_LIVE_FORBIDDEN)

    def test_core_position_is_never_supplied_by_strategy_config(self):
        raw = _valid_config()
        raw["launchIntent"] = "core-dryrun"
        raw["evaluationPosition"] = "FLAT"
        raw["coreDryRun"] = _core_dryrun_config()
        self._write(raw)

        self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_core_signal_expiry_must_fit_strictly_inside_one_timeframe(self):
        raw = _valid_config()
        raw["launchIntent"] = "core-dryrun"
        raw["timeframe"] = "minutes/1"
        core = _core_dryrun_config()
        core["signalExpiresAfterSeconds"] = 60
        raw["coreDryRun"] = core
        self._write(raw)

        self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_core_dryrun_object_is_required_only_for_core_dryrun(self):
        dryrun = _valid_config()
        dryrun["launchIntent"] = "core-dryrun"
        self._write(dryrun)
        self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

        evaluate = _valid_config()
        evaluate["coreDryRun"] = _core_dryrun_config()
        self._write(evaluate)
        self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_core_dryrun_object_rejects_missing_unknown_bad_secret_name_and_numbers(self):
        for field in _core_dryrun_config():
            with self.subTest(missing=field):
                raw = _valid_config()
                raw["launchIntent"] = "core-dryrun"
                core = _core_dryrun_config()
                del core[field]
                raw["coreDryRun"] = core
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

        raw = _valid_config()
        raw["launchIntent"] = "core-dryrun"
        core = _core_dryrun_config()
        core["signalSecret"] = "raw-secret-is-forbidden"
        raw["coreDryRun"] = core
        self._write(raw)
        self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

        for field, value in (
            ("signalSecretEnv", "raw-secret"),
            ("positionMaxAgeSeconds", 0),
            ("positionMaxAgeSeconds", True),
            ("signalExpiresAfterSeconds", -1),
            ("signalExpiresAfterSeconds", 1.5),
        ):
            with self.subTest(field=field, value=value):
                raw = _valid_config()
                raw["launchIntent"] = "core-dryrun"
                core = _core_dryrun_config()
                core[field] = value
                raw["coreDryRun"] = core
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_core_coordination_paths_cannot_be_overridden(self):
        for field in ("executionStateDir", "outboxPath"):
            with self.subTest(field=field):
                raw = _valid_config()
                raw["launchIntent"] = "core-dryrun"
                core = _core_dryrun_config()
                core[field] = "../split-brain-path"
                raw["coreDryRun"] = core
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)


    def test_release_fixture_is_pinned_and_restricted_to_core_dryrun(self):
        raw = _valid_config()
        raw["launchIntent"] = "core-dryrun"
        raw["coreDryRun"] = _core_dryrun_config()
        raw["releaseFixture"] = {
            "path": "../fixtures/g5.json",
            "sha256": "sha256:" + "a" * 64,
        }
        self._write(raw)

        parsed = load_runtime_config(self.path)

        self.assertIsNotNone(parsed.release_fixture)
        fixture = parsed.release_fixture
        assert fixture is not None
        self.assertEqual(fixture.path, (self.root / "fixtures" / "g5.json").resolve())
        self.assertEqual(fixture.sha256, "sha256:" + "a" * 64)

        raw = _valid_config()
        raw["releaseFixture"] = {
            "path": "../fixtures/g5.json",
            "sha256": "sha256:" + "a" * 64,
        }
        self._write(raw)
        self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_release_fixture_contract_rejects_missing_unknown_and_bad_digest(self):
        mutations = (
            {"path": "../fixtures/g5.json"},
            {"sha256": "sha256:" + "a" * 64},
            {
                "path": "../fixtures/g5.json",
                "sha256": "sha256:" + "a" * 64,
                "secret": "forbidden",
            },
            {
                "path": "../fixtures/g5.json",
                "sha256": "SHA256:" + "a" * 64,
            },
            {
                "path": "../fixtures/g5.json",
                "sha256": "sha256:" + "A" * 64,
            },
        )
        for fixture in mutations:
            with self.subTest(fixture=fixture):
                raw = _valid_config()
                raw["launchIntent"] = "core-dryrun"
                raw["coreDryRun"] = _core_dryrun_config()
                raw["releaseFixture"] = fixture
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_core_dryrun_url_is_strict_and_position_url_derivation_is_stable(self):
        invalid_urls = (
            "localhost:8080/api/signals",
            "ftp://localhost/api/signals",
            "http://user:password@localhost/api/signals",
            "http://localhost/api/signals?secret=value",
            "http://localhost/api/signals#fragment",
            "http://local host/api/signals",
            "http://localhost:bad/api/signals",
            "http://localhost/trading",
            "http://[invalid/api/signals",
        )
        for url in invalid_urls:
            with self.subTest(url=url):
                raw = _valid_config()
                raw["launchIntent"] = "core-dryrun"
                core = _core_dryrun_config()
                core["signalUrl"] = url
                raw["coreDryRun"] = core
                self._write(raw)
                self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

        raw = _valid_config()
        raw["launchIntent"] = "core-dryrun"
        core = _core_dryrun_config()
        core["signalUrl"] = "https://core.example.test/trading/api/signals"
        raw["coreDryRun"] = core
        self._write(raw)
        parsed = load_runtime_config(self.path)
        assert parsed.core_dry_run is not None
        self.assertEqual(
            parsed.core_dry_run.position_url,
            "https://core.example.test/trading/api/position-snapshots/query",
        )

    def test_each_path_must_be_non_blank_text(self):
        for field in (
            "catalogRoot",
            "strategyConfig",
            "runtimeStateRoot",
            "statusDir",
        ):
            for value in (None, "", " padded ", 1):
                with self.subTest(field=field, value=value):
                    raw = _valid_config()
                    raw[field] = value
                    self._write(raw)
                    self._assert_error(RuntimeConfigErrorCode.CONTRACT_INVALID)

    def test_repository_example_is_valid_and_explicitly_evaluate_only(self):
        example = Path(__file__).resolve().parent.parent / "config" / "runtime.example.yaml"

        config = load_runtime_config(example)

        self.assertIs(config.launch_intent, LaunchIntent.EVALUATE_ONLY)
        self.assertIs(config.execution_mode, ExecutionMode.DRY_RUN)
        self.assertEqual(config.active_strategy, "fixture_threshold")
        self.assertEqual(config.candle_count, 1)
        self.assertEqual(config.interval_seconds, 0)

    def _write(self, raw: dict[str, object]) -> None:
        self.path.write_text(
            yaml.safe_dump(raw, sort_keys=False),
            encoding="utf-8",
        )

    def _assert_error(self, code: RuntimeConfigErrorCode) -> None:
        with self.assertRaises(RuntimeConfigError) as raised:
            load_runtime_config(self.path)
        self.assertIs(raised.exception.code, code)


def _valid_config() -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "profile": "preview-local",
        "market": "KRW-BTC",
        "executionMode": "DRY_RUN",
        "launchIntent": "evaluate-only",
        "activeStrategy": "fixture_threshold",
        "timeframe": "minutes/10",
        "candleCount": 1,
        "intervalSeconds": 0,
        "evaluationPosition": "UNKNOWN",
        "catalogRoot": "../plugins",
        "strategyConfig": "../plugins/selected.yaml",
        "runtimeStateRoot": "../state",
        "statusDir": "../status",
    }


def _core_dryrun_config() -> dict[str, object]:
    return {
        "signalUrl": "http://localhost:8080/api/signals",
        "serviceId": "trade-research",
        "signalSecretEnv": "TRADECORE_SIGNAL_SECRET",
        "positionMaxAgeSeconds": 30,
        "signalExpiresAfterSeconds": 60,
    }


if __name__ == "__main__":
    unittest.main()

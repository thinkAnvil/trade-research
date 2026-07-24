from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

from strategy_api.v1 import (
    ClosedCandle,
    DecisionAction,
    EvaluationRequest,
    ExecutionPosition,
    ExecutionSnapshot,
    MarketContext,
    StrategyConfig,
    StrategyState,
)
from strategy_catalog import (
    CatalogErrorCode,
    LaunchIntent,
    StrategyCatalogError,
    StrategyRegistry,
)
from trade_research.cli import DEFAULT_CATALOG_ROOT, main as cli_main


class StrategyCatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        unique = uuid.uuid4().hex
        self.root = Path(self.temp_dir.name) / f"trusted_plugins_{unique}"
        self.root.mkdir()
        (self.root / "__init__.py").write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self._clear_imports()
        self.temp_dir.cleanup()

    def test_two_local_packages_register_without_catalog_code_changes(self):
        self._add_strategy("hold_one", action="HOLD")
        self._add_strategy("hold_two", action="HOLD")

        registry = StrategyRegistry.from_trusted_root(self.root)

        with self.assertRaises(TypeError):
            StrategyRegistry()
        self.assertEqual(registry.strategy_ids(), ("hold_one", "hold_two"))
        registered = registry.get("hold_one")
        result = registered.evaluate(self._request(registered.config.values))
        self.assertEqual(result.decision.action, DecisionAction.HOLD)
        with self.assertRaises(TypeError):
            registered.config.values["threshold"] = 0  # type: ignore[index]

    def test_unknown_strategy_never_falls_back(self):
        self._add_strategy("known")
        registry = StrategyRegistry.from_trusted_root(self.root)

        with self.assertRaises(StrategyCatalogError) as raised:
            registry.get("missing")

        self.assertEqual(raised.exception.code, CatalogErrorCode.UNKNOWN_STRATEGY)

    def test_duplicate_id_fails_before_any_strategy_import(self):
        marker = Path(self.temp_dir.name) / "imported"
        source = self._plugin_source(import_marker=marker)
        self._add_strategy("first", strategy_id="same_id", plugin_source=source)
        self._add_strategy("second", strategy_id="same_id", plugin_source=source)

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)

        self.assertEqual(raised.exception.code, CatalogErrorCode.DUPLICATE_STRATEGY_ID)
        self.assertFalse(marker.exists())

    def test_unknown_api_fails_before_import(self):
        marker = Path(self.temp_dir.name) / "imported"
        manifest_path = self._add_strategy(
            "unknown_api",
            plugin_source=self._plugin_source(import_marker=marker),
        )
        manifest = self._read_manifest(manifest_path)
        manifest["api_version"] = 2
        self._write_yaml(manifest_path, manifest)

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)

        self.assertEqual(raised.exception.code, CatalogErrorCode.UNSUPPORTED_API_VERSION)
        self.assertFalse(marker.exists())

    def test_manifest_rejects_unknown_fields_and_unsupported_columns(self):
        manifest_path = self._add_strategy("bad_manifest")
        manifest = self._read_manifest(manifest_path)
        manifest["surprise"] = True
        self._write_yaml(manifest_path, manifest)

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)
        self.assertEqual(raised.exception.code, CatalogErrorCode.MANIFEST_INVALID)

        del manifest["surprise"]
        manifest["required_columns"] = ["date"]
        self._write_yaml(manifest_path, manifest)
        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)
        self.assertEqual(raised.exception.code, CatalogErrorCode.MANIFEST_INVALID)

        manifest["required_columns"] = ["closed_at"]
        manifest["strategy_version"] = "1.0.0-01"
        self._write_yaml(manifest_path, manifest)
        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)
        self.assertEqual(raised.exception.code, CatalogErrorCode.MANIFEST_INVALID)

    def test_manifest_rejects_external_schema_references(self):
        manifest_path = self._add_strategy("schema_ref")
        manifest = self._read_manifest(manifest_path)
        manifest["config_schema"]["properties"] = {
            "threshold": {"$ref": "https://example.invalid/schema.json"},
        }
        self._write_yaml(manifest_path, manifest)

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)

        self.assertEqual(raised.exception.code, CatalogErrorCode.CONFIG_SCHEMA_INVALID)

    def test_duplicate_yaml_key_is_not_silently_overwritten(self):
        manifest_path = self._add_strategy("duplicate_yaml")
        with manifest_path.open("a", encoding="utf-8") as stream:
            stream.write("strategy_id: overwritten\n")

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)

        self.assertEqual(raised.exception.code, CatalogErrorCode.YAML_DUPLICATE_KEY)

    def test_missing_unknown_and_wrong_type_config_fail_before_import(self):
        marker = Path(self.temp_dir.name) / "imported"
        self._add_strategy(
            "bad_config",
            config={"threshold": 1.0},
            schema_properties={"threshold": {"type": "number"}},
            required=["threshold"],
            plugin_source=self._plugin_source(import_marker=marker),
        )
        config_path = self.root / "bad_config" / "config.yaml"

        config_path.unlink()
        self._assert_catalog_error(CatalogErrorCode.CONFIG_NOT_FOUND)
        self.assertFalse(marker.exists())

        self._write_yaml(config_path, {})
        self._assert_catalog_error(CatalogErrorCode.CONFIG_INVALID)
        self.assertFalse(marker.exists())

        self._write_yaml(config_path, {"threshold": "wrong"})
        self._assert_catalog_error(CatalogErrorCode.CONFIG_INVALID)
        self.assertFalse(marker.exists())

        self._write_yaml(config_path, {"threshold": 1.0, "unknown": True})
        self._assert_catalog_error(CatalogErrorCode.CONFIG_INVALID)
        self.assertFalse(marker.exists())

    def test_platform_owned_config_is_rejected_in_schema_itself(self):
        self._add_strategy(
            "platform_config",
            config={"core_url": "http://trade-core/api/signals"},
            schema_properties={"core_url": {"type": "string"}},
            required=["core_url"],
        )

        self._assert_catalog_error(CatalogErrorCode.CONFIG_SCHEMA_INVALID)

    def test_config_digest_is_canonical_and_changes_with_behavior(self):
        self._add_strategy(
            "digest",
            config={"threshold": 1.0, "filters": {"enabled": True}},
            schema_properties={
                "threshold": {"type": "number"},
                "filters": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["enabled"],
                    "properties": {"enabled": {"type": "boolean"}},
                },
            },
            required=["threshold", "filters"],
        )
        config_path = self.root / "digest" / "config.yaml"
        first = StrategyRegistry.from_trusted_root(self.root).get("digest").config

        config_path.write_text(
            "# order, comments and 1 vs 1.0 do not affect identity\nfilters:\n  enabled: true\nthreshold: 1\n",
            encoding="utf-8",
        )
        second = StrategyRegistry.from_trusted_root(self.root).get("digest").config
        self.assertEqual(first.config_digest, second.config_digest)
        self.assertEqual(first.canonical_json, second.canonical_json)

        self._write_yaml(config_path, {"filters": {"enabled": True}, "threshold": 2.0})
        third = StrategyRegistry.from_trusted_root(self.root).get("digest").config
        self.assertNotEqual(first.config_digest, third.config_digest)

    def test_bad_entrypoint_syntax_and_untrusted_module_are_rejected(self):
        manifest_path = self._add_strategy("bad_entrypoint")
        manifest = self._read_manifest(manifest_path)
        manifest["entrypoint"] = "not-an-entrypoint"
        self._write_yaml(manifest_path, manifest)
        self._assert_catalog_error(CatalogErrorCode.ENTRYPOINT_INVALID)

        manifest["entrypoint"] = "strategy_api.v1:StrategyPlugin"
        self._write_yaml(manifest_path, manifest)
        self._assert_catalog_error(CatalogErrorCode.UNTRUSTED_ENTRYPOINT)

    def test_missing_entrypoint_class_is_rejected(self):
        manifest_path = self._add_strategy("missing_class")
        manifest = self._read_manifest(manifest_path)
        manifest["entrypoint"] = f"{self.root.name}.missing_class.plugin:Missing"
        self._write_yaml(manifest_path, manifest)

        self._assert_catalog_error(CatalogErrorCode.ENTRYPOINT_LOAD_FAILED)

    def test_constructor_and_plugin_contract_failures_are_rejected(self):
        self._add_strategy(
            "needs_argument",
            plugin_source="class Plugin:\n    def __init__(self, required):\n        self.required = required\n",
        )
        self._assert_catalog_error(CatalogErrorCode.ENTRYPOINT_LOAD_FAILED)

    def test_plugin_api_must_match_manifest(self):
        self._add_strategy("api_mismatch", plugin_source=self._plugin_source(api_version=2))

        self._assert_catalog_error(CatalogErrorCode.UNSUPPORTED_API_VERSION)

    def test_symlinked_package_cannot_escape_trusted_root(self):
        outside = Path(self.temp_dir.name) / "outside"
        outside.mkdir()
        (outside / "__init__.py").write_text("", encoding="utf-8")
        package = self._add_strategy("inside")
        inside_dir = package.parent
        for child in inside_dir.iterdir():
            child.unlink()
        inside_dir.rmdir()
        inside_dir.symlink_to(outside, target_is_directory=True)
        self._write_strategy_files(outside, "inside")

        self._assert_catalog_error(CatalogErrorCode.UNTRUSTED_PACKAGE)

    def test_test_only_send_and_non_live_live_intent_fail_before_import(self):
        marker = Path(self.temp_dir.name) / "imported"
        self._add_strategy(
            "test_only",
            test_only=True,
            plugin_source=self._plugin_source(import_marker=marker),
        )
        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(
                self.root,
                active_strategy_id="test_only",
                intent=LaunchIntent.CORE_DRYRUN,
            )
        self.assertEqual(raised.exception.code, CatalogErrorCode.SEND_FORBIDDEN)
        self.assertFalse(marker.exists())

        manifest_path = self.root / "test_only" / "manifest.yaml"
        manifest = self._read_manifest(manifest_path)
        manifest["test_only"] = False
        manifest["live_allowed"] = False
        self._write_yaml(manifest_path, manifest)
        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(
                self.root,
                active_strategy_id="test_only",
                intent=LaunchIntent.CORE_LIVE,
            )
        self.assertEqual(raised.exception.code, CatalogErrorCode.SEND_FORBIDDEN)
        self.assertFalse(marker.exists())

    def test_non_test_strategy_can_validate_core_dryrun(self):
        self._add_strategy("dryrun", test_only=False, live_allowed=False)

        registry = StrategyRegistry.from_trusted_root(
            self.root,
            active_strategy_id="dryrun",
            intent=LaunchIntent.CORE_DRYRUN,
        )

        self.assertEqual(registry.get("dryrun").manifest.strategy_id, "dryrun")

    def test_manifest_supported_actions_are_enforced_during_evaluation(self):
        self._add_strategy("undeclared", action="BUY", supported_actions=["HOLD"])
        registered = StrategyRegistry.from_trusted_root(self.root).get("undeclared")

        with self.assertRaises(StrategyCatalogError) as raised:
            registered.evaluate(self._request(registered.config.values))

        self.assertEqual(raised.exception.code, CatalogErrorCode.UNDECLARED_ACTION)

    def test_cli_returns_stable_success_and_failure_results(self):
        self._add_strategy("cli_strategy")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            success = cli_main([
                "validate-strategy",
                "--catalog-root", str(self.root),
                "--strategy", "cli_strategy",
            ])
        self.assertEqual(success, 0)
        self.assertIn("VALID", stdout.getvalue())
        self.assertIn("configDigest: sha256:", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            failure = cli_main([
                "validate-strategy",
                "--catalog-root", str(self.root),
                "--strategy", "cli_strategy",
                "--intent", "core-dryrun",
            ])
        self.assertEqual(failure, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("INVALID SEND_FORBIDDEN", stderr.getvalue())

    def test_repository_default_catalog_is_valid_but_evaluate_only(self):
        registry = StrategyRegistry.from_trusted_root(DEFAULT_CATALOG_ROOT)

        self.assertEqual(
            registry.strategy_ids(),
            ("avg_rsi", "fixture_hold", "fixture_threshold", "scalping"),
        )
        self.assertFalse(registry.get("avg_rsi").manifest.test_only)
        self.assertFalse(registry.get("scalping").manifest.test_only)
        self.assertTrue(
            all(
                registry.get(item).manifest.test_only
                for item in ("fixture_hold", "fixture_threshold")
            )
        )

    def test_nested_object_schema_is_closed_and_rejects_keyword_typos(self):
        manifest_path = self._add_strategy("nested_schema")
        manifest = self._read_manifest(manifest_path)
        manifest["config_schema"]["properties"] = {
            "nested": {
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
            },
        }
        self._write_yaml(manifest_path, manifest)

        self._assert_catalog_error(CatalogErrorCode.CONFIG_SCHEMA_INVALID)

        nested = manifest["config_schema"]["properties"]["nested"]
        nested["additionalProperties"] = False
        nested["properties"]["enabled"]["minimun"] = 0
        self._write_yaml(manifest_path, manifest)
        self._assert_catalog_error(CatalogErrorCode.CONFIG_SCHEMA_INVALID)

    def test_nested_unknown_config_field_is_rejected(self):
        self._add_strategy(
            "nested_config",
            config={"nested": {"enabled": True, "unknown": 1}},
            schema_properties={
                "nested": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"enabled": {"type": "boolean"}},
                    "required": ["enabled"],
                },
            },
            required=["nested"],
        )

        self._assert_catalog_error(CatalogErrorCode.CONFIG_INVALID)

    def test_inactive_test_fixture_does_not_block_selected_dryrun(self):
        self._add_strategy("test_fixture", test_only=True)
        self._add_strategy("active_dryrun", test_only=False, live_allowed=False)

        registry = StrategyRegistry.from_trusted_root(
            self.root,
            active_strategy_id="active_dryrun",
            intent=LaunchIntent.CORE_DRYRUN,
        )

        self.assertEqual(registry.get("active_dryrun").manifest.strategy_id, "active_dryrun")

    def test_active_runtime_imports_only_the_selected_strategy(self):
        inactive_marker = Path(self.temp_dir.name) / "inactive-imported"
        self._add_strategy(
            "inactive",
            plugin_source=self._plugin_source(import_marker=inactive_marker),
        )
        self._add_strategy("active")

        registry = StrategyRegistry.from_trusted_root(
            self.root,
            active_strategy_id="active",
        )

        self.assertEqual(registry.strategy_ids(), ("active",))
        self.assertFalse(inactive_marker.exists())

    def test_runtime_config_override_cannot_target_an_inactive_strategy(self):
        self._add_strategy("inactive")
        self._add_strategy("active")

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(
                self.root,
                active_strategy_id="active",
                config_overrides={"inactive": self.root / "inactive" / "config.yaml"},
            )

        self.assertEqual(raised.exception.code, CatalogErrorCode.CONFIG_INVALID)

    def test_programmatic_intent_cannot_bypass_enum_or_active_selection(self):
        self._add_strategy("intent_guard", test_only=False)

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(
                self.root,
                active_strategy_id="intent_guard",
                intent="core-live",  # type: ignore[arg-type]
            )
        self.assertEqual(raised.exception.code, CatalogErrorCode.INVALID_LAUNCH_INTENT)

        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(
                self.root,
                intent=LaunchIntent.CORE_DRYRUN,
            )
        self.assertEqual(raised.exception.code, CatalogErrorCode.INVALID_LAUNCH_INTENT)

    def _add_strategy(
        self,
        directory: str,
        *,
        strategy_id: str | None = None,
        action: str = "HOLD",
        api_version: int = 1,
        test_only: bool = True,
        live_allowed: bool = False,
        supported_actions: list[str] | None = None,
        config: dict[str, object] | None = None,
        schema_properties: dict[str, object] | None = None,
        required: list[str] | None = None,
        plugin_source: str | None = None,
    ) -> Path:
        package_dir = self.root / directory
        package_dir.mkdir()
        self._write_strategy_files(
            package_dir,
            directory,
            strategy_id=strategy_id,
            action=action,
            api_version=api_version,
            test_only=test_only,
            live_allowed=live_allowed,
            supported_actions=supported_actions,
            config=config,
            schema_properties=schema_properties,
            required=required,
            plugin_source=plugin_source,
        )
        return package_dir / "manifest.yaml"

    def _write_strategy_files(
        self,
        package_dir: Path,
        directory: str,
        *,
        strategy_id: str | None = None,
        action: str = "HOLD",
        api_version: int = 1,
        test_only: bool = True,
        live_allowed: bool = False,
        supported_actions: list[str] | None = None,
        config: dict[str, object] | None = None,
        schema_properties: dict[str, object] | None = None,
        required: list[str] | None = None,
        plugin_source: str | None = None,
    ) -> None:
        (package_dir / "__init__.py").write_text("", encoding="utf-8")
        (package_dir / "plugin.py").write_text(
            plugin_source or self._plugin_source(action=action, api_version=api_version),
            encoding="utf-8",
        )
        properties = schema_properties or {}
        manifest = {
            "manifest_version": 1,
            "api_version": 1,
            "strategy_id": strategy_id or directory,
            "strategy_version": "1.0.0",
            "entrypoint": f"{self.root.name}.{directory}.plugin:Plugin",
            "state_schema_version": 1,
            "supported_actions": supported_actions or [action],
            "required_columns": ["closed_at"],
            "live_allowed": live_allowed,
            "test_only": test_only,
            "config_schema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "additionalProperties": False,
                "properties": properties,
                "required": required or [],
            },
        }
        self._write_yaml(package_dir / "manifest.yaml", manifest)
        self._write_yaml(package_dir / "config.yaml", config or {})

    @staticmethod
    def _plugin_source(
        *,
        action: str = "HOLD",
        api_version: int = 1,
        import_marker: Path | None = None,
    ) -> str:
        marker = ""
        if import_marker is not None:
            marker = f"from pathlib import Path\nPath({str(import_marker)!r}).write_text('yes')\n"
        return marker + f'''from strategy_api.v1 import Decision, DecisionAction, EvaluationResult\n\nclass Plugin:\n    api_version = {api_version}\n\n    def evaluate(self, request):\n        return EvaluationResult(\n            decision=Decision(\n                action=DecisionAction.{action},\n                reason_code="FIXTURE_{action}",\n                reason="catalog fixture",\n                observed_candle_closed_at=request.market.candles[-1].closed_at,\n            ),\n            next_strategy_state=request.strategy_state,\n        )\n'''

    def _assert_catalog_error(self, code: CatalogErrorCode) -> None:
        self._clear_imports()
        with self.assertRaises(StrategyCatalogError) as raised:
            StrategyRegistry.from_trusted_root(self.root)
        self.assertEqual(raised.exception.code, code)

    def _clear_imports(self) -> None:
        prefix = self.root.name
        for name in tuple(sys.modules):
            if name == prefix or name.startswith(f"{prefix}."):
                del sys.modules[name]

    @staticmethod
    def _read_manifest(path: Path) -> dict[str, object]:
        with path.open(encoding="utf-8") as stream:
            return yaml.safe_load(stream)

    @staticmethod
    def _write_yaml(path: Path, value: object) -> None:
        path.write_text(
            yaml.safe_dump(value, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )

    @staticmethod
    def _request(config: object) -> EvaluationRequest:
        opened = datetime(2026, 7, 20, 0, 0, tzinfo=timezone.utc)
        closed = datetime(2026, 7, 20, 0, 5, tzinfo=timezone.utc)
        return EvaluationRequest(
            market=MarketContext(
                market="KRW-BTC",
                timeframe="minutes/5",
                candles=(ClosedCandle(
                    opened_at=opened,
                    closed_at=closed,
                    open=100.0,
                    high=101.0,
                    low=99.0,
                    close=100.0,
                    volume=1.0,
                ),),
                source="fixture",
                fetched_at=datetime(2026, 7, 20, 0, 5, 1, tzinfo=timezone.utc),
                evaluated_at=datetime(2026, 7, 20, 0, 5, 2, tzinfo=timezone.utc),
            ),
            execution=ExecutionSnapshot(position=ExecutionPosition.FLAT, as_of=closed),
            strategy_state=StrategyState(schema_version=1, values={}),
            config=StrategyConfig(config),  # type: ignore[arg-type]
        )


if __name__ == "__main__":
    unittest.main()

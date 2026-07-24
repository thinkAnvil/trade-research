from __future__ import annotations

import ast
import importlib
import unittest
from pathlib import Path

from strategy_catalog import StrategyRegistry


ROOT = Path(__file__).resolve().parents[1]
OFFICIAL_PLUGINS = (
    ROOT / "strategy_plugins" / "avg_rsi" / "plugin.py",
    ROOT / "strategy_plugins" / "scalping" / "plugin.py",
)
REMOVED_LEGACY_PATHS = (
    ROOT / "strategy" / "avg_rsi.py",
    ROOT / "strategy" / "avg_rsi" / "core.py",
    ROOT / "strategy" / "live_strategy.py",
    ROOT / "strategy" / "scalping" / "live.py",
    ROOT / "backtest" / "strategies" / "scalping.py",
    ROOT / "backtest" / "config_scalping.yaml",
    ROOT / "backtest" / "config_scalping_v1.yaml",
)


class OfficialStrategyBoundaryTest(unittest.TestCase):

    def test_legacy_decision_send_state_entrypoints_are_removed(self):
        self.assertEqual(
            [path.relative_to(ROOT) for path in REMOVED_LEGACY_PATHS if path.exists()],
            [],
        )

    def test_signal_client_has_no_callable_python_send_facade(self):
        module = importlib.import_module("common.signal_client")
        self.assertFalse(hasattr(module, "send_signal"))
        self.assertFalse(
            any(
                name.startswith("_send_signal")
                for name in vars(module)
            )
        )

    def test_only_common_core_dryrun_adapter_calls_the_durable_sender(self):
        callers = []
        for path in _production_python_files():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and _call_name(node.func) == "deliver_signal_v2":
                    callers.append(path.relative_to(ROOT).as_posix())
                if isinstance(node, ast.Name) and node.id == "send_signal":
                    self.fail(f"legacy send_signal name remains in {path.relative_to(ROOT)}")

        self.assertEqual(callers, ["trade_research/runtime/core_dryrun.py"])

    def test_official_plugins_are_pure_and_have_unique_stable_entrypoints(self):
        forbidden_import_roots = {
            "backtest",
            "common",
            "news",
            "os",
            "pathlib",
            "random",
            "requests",
            "strategy",
        }
        for path in OFFICIAL_PLUGINS:
            with self.subTest(plugin=path.parent.name):
                source = path.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=str(path))
                imported_roots = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imported_roots.update(
                            alias.name.split(".", 1)[0] for alias in node.names
                        )
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        imported_roots.add(node.module.split(".", 1)[0])
                    elif isinstance(node, ast.Call) and _call_name(node.func) in {
                        "open", "exec", "eval", "__import__",
                    }:
                        self.fail(f"external-effect call remains in {path.relative_to(ROOT)}")

                self.assertEqual(imported_roots & forbidden_import_roots, set())
                self.assertNotIn("scfg", source)
                self.assertNotIn("position_pct", source)
                self.assertNotIn("mock_news", source)

        registry = StrategyRegistry.from_trusted_root(ROOT / "strategy_plugins")
        self.assertEqual(
            registry.get("avg_rsi").manifest.entrypoint,
            "strategy_plugins.avg_rsi.plugin:AvgRsiStrategy",
        )
        self.assertEqual(
            registry.get("scalping").manifest.entrypoint,
            "strategy_plugins.scalping.plugin:ScalpingStrategy",
        )

    def test_runner_and_backtest_share_registered_evaluate_boundary(self):
        runtime = (
            ROOT / "trade_research" / "runtime" / "runner.py"
        ).read_text(encoding="utf-8")
        backtest = (ROOT / "backtest" / "plugin_runner.py").read_text(
            encoding="utf-8"
        )

        self.assertEqual(runtime.count("self.registered.evaluate(request)"), 1)
        self.assertEqual(backtest.count("self.registered.evaluate(request)"), 1)
        self.assertNotIn("strategy_plugins.avg_rsi", runtime)
        self.assertNotIn("strategy_plugins.scalping", runtime)
        self.assertNotIn("strategy_plugins.avg_rsi", backtest)
        self.assertNotIn("strategy_plugins.scalping", backtest)


def _production_python_files() -> tuple[Path, ...]:
    files = []
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT)
        if relative.parts[0] in {"tests", ".venv"}:
            continue
        files.append(path)
    return tuple(sorted(files))


def _call_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


if __name__ == "__main__":
    unittest.main()

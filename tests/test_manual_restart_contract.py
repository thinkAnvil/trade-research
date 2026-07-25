from __future__ import annotations

import importlib
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


class ManualRestartContractTest(unittest.TestCase):

    def test_start_scripts_are_shell_valid_and_never_legacy_send(self):
        for filename in ("start-btc.sh", "start-eth.sh"):
            with self.subTest(filename=filename):
                path = ROOT / filename
                result = subprocess.run(
                    ["bash", "-n", str(path)],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("--send", text)
                self.assertIn("scripts/start-managed.sh", text)

        managed_path = ROOT / "scripts" / "start-managed.sh"
        result = subprocess.run(
            ["bash", "-n", str(managed_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        managed = managed_path.read_text(encoding="utf-8")
        self.assertNotIn("--send", managed)
        self.assertNotIn("recover-execution", managed)
        self.assertIn("TRADE_RESEARCH_RUNTIME_CONFIG", managed)
        self.assertIn("TRADE_RESEARCH_SKIP_DOTENV", managed)
        self.assertIn("trade_research.cli inspect-runtime-config", managed)
        self.assertIn("trade_research.cli run", managed)
        self.assertIn("trade_research.cli activate-and-run", managed)
        self.assertIn("--ready-file", managed)
        self.assertIn("Core Live", managed)
        self.assertIn(".pid-btc-scalping", managed)
        process_library = (
            ROOT / "scripts" / "runtime-process-lib.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("strategy.avg_rsi.core", process_library)
        self.assertIn("*/strategy/avg_rsi/core.py", process_library)

    def test_stop_scripts_wait_for_exact_pid_exit_and_keep_pid_on_timeout(self):
        for filename in ("stop-btc.sh", "stop-eth.sh"):
            with self.subTest(filename=filename):
                path = ROOT / filename
                result = subprocess.run(
                    ["bash", "-n", str(path)],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    "scripts/stop-managed.sh",
                    path.read_text(encoding="utf-8"),
                )

        managed_path = ROOT / "scripts" / "stop-managed.sh"
        library_path = ROOT / "scripts" / "runtime-process-lib.sh"
        for path in (managed_path, library_path):
            result = subprocess.run(
                ["bash", "-n", str(path)],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

        managed = managed_path.read_text(encoding="utf-8")
        library = library_path.read_text(encoding="utf-8")
        self.assertIn("runtime_send_term_exact", managed)
        self.assertIn("TRADE_RESEARCH_STOP_TIMEOUT_SECONDS", managed)
        self.assertIn("PID 파일을 보존", managed)
        self.assertIn("pidfd_send_signal", library)
        self.assertIn("start_ticks", library)
        self.assertIn("/proc/$pid/cmdline", library)

    def test_legacy_daemon_modules_are_no_longer_importable(self):
        for module_name in (
            "strategy.live_strategy",
            "strategy.scalping.live",
        ):
            with self.subTest(module_name=module_name):
                with self.assertRaises(ModuleNotFoundError):
                    importlib.import_module(module_name)


if __name__ == "__main__":
    unittest.main()

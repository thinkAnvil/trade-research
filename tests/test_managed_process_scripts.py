from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPT_NAMES = (
    "runtime-process-lib.sh",
    "start-managed.sh",
    "stop-managed.sh",
)
RUNTIME_DIGEST = "sha256:" + ("1" * 64)
EFFECTIVE_DIGEST = "sha256:" + ("2" * 64)


FAKE_CLI = f"""\
from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

RUNTIME_DIGEST = {RUNTIME_DIGEST!r}
EFFECTIVE_DIGEST = {EFFECTIVE_DIGEST!r}


def option(args, name):
    return args[args.index(name) + 1]


def append_marker(name):
    marker = os.environ.get(name)
    if marker:
        with Path(marker).open("a", encoding="utf-8") as stream:
            stream.write(f"{{os.getpid()}}\\n")


def main():
    args = sys.argv[1:]
    command = args[0]
    if command == "inspect-runtime-config":
        append_marker("FAKE_INSPECT_MARKER")
        expected_profile = option(args, "--expected-profile")
        actual_profile = os.environ.get("FAKE_ACTUAL_PROFILE", expected_profile)
        if actual_profile != expected_profile:
            print("wrong profile", file=sys.stderr)
            return 8
        if os.environ.get("FAKE_INSPECT_FAIL") == "1":
            print("inspect failed", file=sys.stderr)
            return 7
        print(f"runtimeConfigDigest: {{RUNTIME_DIGEST}}")
        print(f"effectiveConfigDigest: {{EFFECTIVE_DIGEST}}")
        return 0

    if command not in ("run", "activate-and-run"):
        print(f"unsupported command: {{command}}", file=sys.stderr)
        return 2

    append_marker("FAKE_CHILD_MARKER")
    child_mode = os.environ.get("FAKE_CHILD_MODE", "ready")
    if child_mode == "exit":
        time.sleep(0.25)
        return 9

    if os.environ.get("FAKE_IGNORE_TERM") == "1":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    delay = float(os.environ.get("FAKE_READY_DELAY", "0"))
    if delay:
        time.sleep(delay)

    ready_file = Path(option(args, "--ready-file"))
    if command == "run":
        runtime_digest = option(args, "--expected-runtime-config-digest")
        effective_digest = option(args, "--expected-effective-config-digest")
    else:
        runtime_digest = option(args, "--expected-candidate-config-digest")
        effective_digest = option(
            args, "--expected-candidate-effective-config-digest"
        )
    value = {{
        "schema_version": 1,
        "pid": os.getpid(),
        "profile": os.environ.get("FAKE_PROFILE", "btc"),
        "market": os.environ.get("FAKE_MARKET", "KRW-BTC"),
        "execution_mode": "DRY_RUN",
        "strategy": "fake_hold",
        "config_digest": effective_digest,
        "runtime_config_digest": runtime_digest,
    }}
    temporary = ready_file.with_name(ready_file.name + ".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, ready_file)
    while True:
        time.sleep(0.1)


raise SystemExit(main())
"""


@unittest.skipUnless(
    sys.platform.startswith("linux") and Path("/proc").is_dir(),
    "managed process scripts require Linux /proc",
)
class ManagedProcessScriptsTest(unittest.TestCase):

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.project = Path(self._temporary.name)
        self.scripts = self.project / "scripts"
        self.scripts.mkdir()
        for name in SCRIPT_NAMES:
            shutil.copy2(ROOT / "scripts" / name, self.scripts / name)

        python_bin = self.project / ".venv" / "bin" / "python"
        python_bin.parent.mkdir(parents=True)
        python_bin.symlink_to(Path(sys.executable).resolve())

        package = self.project / "trade_research"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "cli.py").write_text(FAKE_CLI, encoding="utf-8")
        self.active_config = self.project / "runtime.yaml"
        self.active_config.write_text("schemaVersion: 1\n", encoding="utf-8")
        self._children: list[subprocess.Popen[str] | int] = []

    def tearDown(self) -> None:
        if self.pid_file.is_file():
            try:
                recorded_pid = int(self._pid_record()["pid"])
                recorded_cwd = Path(f"/proc/{recorded_pid}/cwd").resolve()
                recorded_command = Path(
                    f"/proc/{recorded_pid}/cmdline"
                ).read_bytes()
                if (
                    recorded_cwd == self.project.resolve()
                    and b"trade_research.cli" in recorded_command
                ):
                    self._children.append(recorded_pid)
            except (KeyError, OSError, ValueError):
                pass
        for child in reversed(self._children):
            pid = child.pid if isinstance(child, subprocess.Popen) else child
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if isinstance(child, subprocess.Popen):
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        self._temporary.cleanup()

    def _environment(self, **overrides: str) -> dict[str, str]:
        environment = os.environ.copy()
        for name in (
            "TRADE_RESEARCH_CANDIDATE_CONFIG",
            "FAKE_ACTUAL_PROFILE",
            "FAKE_CHILD_MODE",
            "FAKE_IGNORE_TERM",
            "FAKE_READY_DELAY",
        ):
            environment.pop(name, None)
        environment.update(
            {
                "TRADE_RESEARCH_RUNTIME_CONFIG": str(self.active_config),
                "TRADE_RESEARCH_START_TIMEOUT_SECONDS": "4",
                "TRADE_RESEARCH_STOP_TIMEOUT_SECONDS": "4",
                "TRADECORE_EXECUTION_MODE": "DRY_RUN",
                "FAKE_PROFILE": "btc",
                "FAKE_MARKET": "KRW-BTC",
            }
        )
        environment.update(overrides)
        return environment

    def _command(self, script: str) -> list[str]:
        return [
            "bash",
            str(self.scripts / script),
            "btc",
            "KRW-BTC",
            "btc",
            "BTC runner",
        ]

    def _run(
        self,
        script: str,
        *,
        environment: dict[str, str] | None = None,
        timeout: float = 15,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._command(script),
            cwd=self.project,
            env=environment or self._environment(),
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    @property
    def pid_file(self) -> Path:
        return self.project / ".pid-btc"

    @property
    def ready_file(self) -> Path:
        return self.project / ".ready-btc.json"

    def _pid_record(self) -> dict[str, str]:
        return dict(
            line.split("=", 1)
            for line in self.pid_file.read_text(encoding="utf-8").splitlines()
        )

    @staticmethod
    def _start_ticks(pid: int) -> str:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        return stat.rsplit(") ", 1)[1].split()[19]

    def _track_managed_pid(self) -> int:
        pid = int(self._pid_record()["pid"])
        self._children.append(pid)
        return pid

    def test_start_writes_verified_ready_and_pid_then_stop_removes_them(self):
        started = self._run("start-managed.sh")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertTrue(self.pid_file.is_file())
        self.assertTrue(self.ready_file.is_file())
        pid = self._track_managed_pid()
        record = self._pid_record()
        self.assertEqual(record["schema_version"], "1")
        self.assertEqual(record["start_ticks"], self._start_ticks(pid))
        self.assertEqual(record["market"], "KRW-BTC")
        self.assertEqual(record["ready_file"], str(self.ready_file))
        self.assertEqual(
            json.loads(self.ready_file.read_text(encoding="utf-8")),
            {
                "schema_version": 1,
                "pid": pid,
                "profile": "btc",
                "market": "KRW-BTC",
                "execution_mode": "DRY_RUN",
                "strategy": "fake_hold",
                "config_digest": EFFECTIVE_DIGEST,
                "runtime_config_digest": RUNTIME_DIGEST,
            },
        )
        self.assertTrue(Path(f"/proc/{pid}").exists())

        stopped = self._run("stop-managed.sh")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertFalse(self.pid_file.exists())
        self.assertFalse(self.ready_file.exists())

    def test_two_concurrent_starts_allow_exactly_one_runner(self):
        environment = self._environment(FAKE_READY_DELAY="0.5")
        first = subprocess.Popen(
            self._command("start-managed.sh"),
            cwd=self.project,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        second = subprocess.Popen(
            self._command("start-managed.sh"),
            cwd=self.project,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._children.extend((first, second))
        first_output = first.communicate(timeout=15)
        second_output = second.communicate(timeout=15)
        results = (
            (first.returncode, "".join(first_output)),
            (second.returncode, "".join(second_output)),
        )
        self.assertEqual(
            sum(returncode == 0 for returncode, _ in results),
            1,
            results,
        )
        self.assertTrue(self.pid_file.is_file())
        self._track_managed_pid()
        stopped = self._run("stop-managed.sh")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)

    def test_wrong_scope_inspect_failure_never_starts_or_marks_ready(self):
        child_marker = self.project / "child-started"
        environment = self._environment(
            FAKE_ACTUAL_PROFILE="wrong-profile",
            FAKE_CHILD_MARKER=str(child_marker),
        )
        result = self._run("start-managed.sh", environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(child_marker.exists())
        self.assertFalse(self.pid_file.exists())
        self.assertFalse(self.ready_file.exists())

    def test_orphan_ready_is_preserved_before_inspect_or_child_start(self):
        original = "orphan-ready-evidence\n"
        self.ready_file.write_text(original, encoding="utf-8")
        inspect_marker = self.project / "inspect-started"
        child_marker = self.project / "child-started"
        environment = self._environment(
            FAKE_INSPECT_MARKER=str(inspect_marker),
            FAKE_CHILD_MARKER=str(child_marker),
        )

        result = self._run("start-managed.sh", environment=environment)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ready 파일만 남았습니다", result.stdout + result.stderr)
        self.assertEqual(self.ready_file.read_text(encoding="utf-8"), original)
        self.assertFalse(self.pid_file.exists())
        self.assertFalse(inspect_marker.exists())
        self.assertFalse(child_marker.exists())

    def test_startup_child_failure_cleans_pid_and_ready_files(self):
        child_marker = self.project / "child-started"
        environment = self._environment(
            FAKE_CHILD_MODE="exit",
            FAKE_CHILD_MARKER=str(child_marker),
        )
        result = self._run("start-managed.sh", environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(child_marker.is_file())
        self.assertFalse(self.pid_file.exists())
        self.assertFalse(self.ready_file.exists())

    def test_stop_preserves_corrupt_pid_record(self):
        original = "not-a-managed-pid-record\n"
        self.pid_file.write_text(original, encoding="utf-8")
        result = self._run("stop-managed.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.pid_file.read_text(encoding="utf-8"), original)
        self.assertFalse(self.ready_file.exists())

    def test_stop_does_not_signal_reused_pid_and_preserves_record(self):
        signal_marker = self.project / "innocent-was-signalled"
        innocent_code = """\
import pathlib, signal, sys, time
marker = pathlib.Path(sys.argv[1])
signal.signal(signal.SIGTERM, lambda *_: marker.write_text("signal"))
while True:
    time.sleep(0.1)
"""
        innocent = subprocess.Popen(
            [sys.executable, "-c", innocent_code, str(signal_marker)],
            cwd=self.project,
            text=True,
        )
        self._children.append(innocent)
        ticks = self._start_ticks(innocent.pid)
        original = (
            "schema_version=1\n"
            f"pid={innocent.pid}\n"
            f"start_ticks={ticks}\n"
            "market=KRW-BTC\n"
            f"ready_file={self.ready_file}\n"
        )
        self.pid_file.write_text(original, encoding="utf-8")

        result = self._run("stop-managed.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(innocent.poll())
        self.assertFalse(signal_marker.exists())
        self.assertEqual(self.pid_file.read_text(encoding="utf-8"), original)

    def test_stop_timeout_preserves_pid_and_ready_for_ignored_sigterm(self):
        environment = self._environment(FAKE_IGNORE_TERM="1")
        started = self._run("start-managed.sh", environment=environment)
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        pid = self._track_managed_pid()

        stop_environment = self._environment(
            TRADE_RESEARCH_STOP_TIMEOUT_SECONDS="1"
        )
        stopped = self._run(
            "stop-managed.sh",
            environment=stop_environment,
        )
        self.assertNotEqual(stopped.returncode, 0)
        self.assertIn("종료 timeout", stopped.stdout + stopped.stderr)
        self.assertTrue(Path(f"/proc/{pid}").exists())
        self.assertTrue(self.pid_file.is_file())
        self.assertTrue(self.ready_file.is_file())


if __name__ == "__main__":
    unittest.main()

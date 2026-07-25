"""Command orchestration for the reduced-G3 managed runtime."""

from __future__ import annotations

import signal
import os
import sys
import threading
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from common.position_snapshot_client import PositionSnapshotClient
from common.signal_receipt import ReceiptOutcome
from strategy_catalog import LaunchIntent, StrategyRegistry
from trade_research.runtime.adapters import (
    StaticExecutionSnapshotPort,
    UpbitClosedCandleMarketDataPort,
)
from trade_research.runtime.atomic_json import (
    read_json_object,
    write_json_atomic,
)
from trade_research.runtime.config import RuntimeConfig
from trade_research.runtime.config_activation import (
    capture_regular_config,
    install_captured_config,
    staged_at_active_location,
)
from trade_research.runtime.core_dryrun import (
    CoreDryRunExecutionSnapshotPort,
    CoreDryRunStartupGuard,
    DurableCoreDryRunSignalPort,
    secret_from_environment,
)
from trade_research.runtime.instance_lock import RunnerInstanceLock
from trade_research.runtime.namespace import (
    RuntimeScope,
    derive_effective_config_digest,
)
from trade_research.runtime.release_fixture import ReleaseFixtureMarketDataPort
from trade_research.runtime.runner import (
    CommonStrategyRunner,
    RunnerCycleResult,
    RunnerStopRequested,
)
from trade_research.runtime.state_store import StrategyStateStore
from trade_research.runtime.status import ProcessStatusPublisher


@dataclass(frozen=True, slots=True)
class _RuntimeAssembly:
    config: RuntimeConfig
    scope: RuntimeScope
    runner: CommonStrategyRunner
    status: ProcessStatusPublisher
    startup_guard: CoreDryRunStartupGuard | None


class _EventStopToken:

    def __init__(self, event: threading.Event) -> None:
        self.event = event

    def is_stop_requested(self) -> bool:
        return self.event.is_set()


def evaluate_runtime(config_path: Path) -> int:
    """Evaluate exactly once; never acquire a sender or call Trade Core."""

    try:
        config = RuntimeConfig.load(config_path)
        if config.launch_intent is not LaunchIntent.EVALUATE_ONLY:
            raise ValueError("evaluate requires launchIntent=evaluate-only")
        assembly = _assemble(
            config,
            stop_token=_EventStopToken(threading.Event()),
            persist_evaluate_state=False,
            status_dir=config.status_dir / ".preview",
        )
        result = assembly.runner.run_once()
    except Exception as exc:
        return _print_blocked(exc)

    _print_cycle(assembly.scope, result)
    return 0


def run_runtime(
    config_path: Path,
    *,
    once: bool = False,
    ready_file: Path | None = None,
    expected_runtime_config_digest: str | None = None,
    expected_effective_config_digest: str | None = None,
) -> int:
    """Run one managed foreground process under a strategy-neutral lock."""

    try:
        captured = capture_regular_config(config_path)
        runtime_config_digest = "sha256:" + captured.sha256
        _assert_expected_runtime_digest(
            runtime_config_digest,
            expected_runtime_config_digest,
            "runtime config",
        )
        with staged_at_active_location(
            captured,
            active_path=config_path,
        ) as staged_config:
            config = RuntimeConfig.load(staged_config)
    except Exception as exc:
        return _print_blocked(exc)
    return _run_loaded_runtime(
        config,
        once=once,
        lock_held=False,
        ready_file=ready_file,
        runtime_config_digest=runtime_config_digest,
        expected_effective_config_digest=expected_effective_config_digest,
    )


def activate_runtime_config_and_run(
    active_path: Path,
    candidate_path: Path,
    *,
    once: bool = False,
    ready_file: Path | None = None,
    expected_active_config_digest: str | None = None,
    expected_candidate_config_digest: str | None = None,
    expected_candidate_effective_config_digest: str | None = None,
) -> int:
    """Validate, gate, atomically install and run one stopped-process switch."""

    try:
        active_capture = capture_regular_config(active_path)
        candidate_capture = capture_regular_config(candidate_path)
        _assert_expected_runtime_digest(
            "sha256:" + active_capture.sha256,
            expected_active_config_digest,
            "active runtime config",
        )
        _assert_expected_runtime_digest(
            "sha256:" + candidate_capture.sha256,
            expected_candidate_config_digest,
            "candidate runtime config",
        )
        if active_capture.source_path == candidate_capture.source_path:
            raise ValueError("candidate config must differ from the active config path")

        with staged_at_active_location(
            active_capture,
            active_path=active_path,
        ) as staged_active, staged_at_active_location(
            candidate_capture,
            active_path=active_path,
        ) as staged_candidate:
            current = RuntimeConfig.load(staged_active)
            candidate = RuntimeConfig.load(staged_candidate)
            _assert_activation_target(current, candidate)
            if not once and candidate.interval_seconds == 0:
                raise ValueError(
                    "continuous activation requires candidate intervalSeconds > 0"
                )
            lock_scope = _activation_lock_scope(current)

            with RunnerInstanceLock(lock_scope):
                locked_active = capture_regular_config(active_path)
                if locked_active.sha256 != active_capture.sha256:
                    raise ValueError(
                        "active config changed before the sender lease was acquired"
                    )

                current_assembly = _assemble(
                    current,
                    stop_token=_EventStopToken(threading.Event()),
                    persist_evaluate_state=False,
                    status_dir=current.status_dir / ".activation-current",
                )
                current_assembly.runner.assert_startable_state()

                preflight = _assemble(
                    candidate,
                    stop_token=_EventStopToken(threading.Event()),
                    persist_evaluate_state=False,
                    status_dir=candidate.status_dir,
                )
                candidate_effective_config_digest = preflight.scope.config_digest
                _assert_expected_runtime_digest(
                    candidate_effective_config_digest,
                    expected_candidate_effective_config_digest,
                    "candidate effective config",
                )
                preflight.runner.assert_startable_state()
                if preflight.startup_guard is None:
                    raise ValueError("activation requires the Core DryRun startup guard")
                preflight.startup_guard.check()

                installed_digest = install_captured_config(
                    active_path,
                    candidate_capture,
                    expected_active_sha256=active_capture.sha256,
                )
                installed_capture = capture_regular_config(active_path)
                if "sha256:" + installed_capture.sha256 != installed_digest:
                    raise ValueError("active config changed immediately after install")
                with staged_at_active_location(
                    installed_capture,
                    active_path=active_path,
                ) as staged_installed:
                    installed = RuntimeConfig.load(staged_installed)
                _assert_activation_target(candidate, installed)
                print(
                    "ACTIVATED "
                    f"profile={installed.profile} "
                    f"market={installed.market} "
                    f"mode={installed.execution_mode.value} "
                    f"strategy={installed.active_strategy} "
                    f"runtimeConfigDigest={installed_digest}"
                )
                return _run_loaded_runtime(
                    installed,
                    once=once,
                    lock_held=True,
                    ready_file=ready_file,
                    runtime_config_digest=installed_digest,
                    expected_effective_config_digest=candidate_effective_config_digest,
                    expected_scope=preflight.scope,
                )
    except Exception as exc:
        return _print_blocked(exc)


def _run_loaded_runtime(
    config: RuntimeConfig,
    *,
    once: bool,
    lock_held: bool,
    ready_file: Path | None,
    runtime_config_digest: str,
    expected_effective_config_digest: str | None,
    expected_scope: RuntimeScope | None = None,
) -> int:
    stop_event = threading.Event()
    previous_handlers: dict[signal.Signals, object] = {}
    ready_published = False
    try:
        if not once and config.interval_seconds == 0:
            raise ValueError("continuous run requires intervalSeconds > 0")
        previous_handlers = _install_stop_handlers(stop_event)
        lock_context = (
            nullcontext()
            if lock_held
            else RunnerInstanceLock(_activation_lock_scope(config))
        )
        with lock_context:
            assembly = _assemble(
                config,
                stop_token=_EventStopToken(stop_event),
                persist_evaluate_state=(
                    config.launch_intent is LaunchIntent.EVALUATE_ONLY
                ),
                status_dir=config.status_dir,
            )
            _assert_expected_runtime_digest(
                assembly.scope.config_digest,
                expected_effective_config_digest,
                "effective config",
            )
            if expected_scope is not None and assembly.scope != expected_scope:
                raise ValueError(
                    "runtime scope changed after candidate preflight"
                )
            assembly.runner.assert_startable_state()
            if assembly.startup_guard is not None:
                try:
                    assembly.startup_guard.check()
                except Exception:
                    assembly.status.mark_cycle_error(
                        delivery_outcome="NOT_SENT_STARTUP_GUARD",
                    )
                    raise

            assembly.status.mark_started()
            if ready_file is not None:
                _publish_ready(
                    Path(ready_file),
                    assembly,
                    runtime_config_digest=runtime_config_digest,
                )
                ready_published = True
            while True:
                try:
                    result = assembly.runner.run_once()
                except RunnerStopRequested:
                    print("STOPPED stop requested before Core delivery")
                    return 0
                _print_cycle(assembly.scope, result)

                if result.delivery is not None and result.delivery.outcome in {
                    ReceiptOutcome.UNRESOLVED,
                    ReceiptOutcome.BLOCKED,
                }:
                    print(
                        "BLOCKED delivery requires operator review",
                        file=sys.stderr,
                    )
                    return 2
                if once:
                    assembly.status.mark_stopped()
                    return 0
                if stop_event.wait(config.interval_seconds):
                    assembly.status.mark_stopped()
                    print("STOPPED graceful shutdown complete")
                    return 0
    except Exception as exc:
        return _print_blocked(exc)
    finally:
        _restore_stop_handlers(previous_handlers)
        if ready_published and ready_file is not None:
            _remove_owned_ready(Path(ready_file))


def _assert_activation_target(
    current: RuntimeConfig,
    candidate: RuntimeConfig,
) -> None:
    if (
        current.launch_intent is not LaunchIntent.CORE_DRYRUN
        or candidate.launch_intent is not LaunchIntent.CORE_DRYRUN
    ):
        raise ValueError("atomic activation is restricted to Core DryRun")
    current_target = (
        current.profile,
        current.market,
        current.execution_mode,
        current.launch_intent,
    )
    candidate_target = (
        candidate.profile,
        candidate.market,
        candidate.execution_mode,
        candidate.launch_intent,
    )
    if current_target != candidate_target:
        raise ValueError(
            "candidate must preserve profile, market, executionMode and launchIntent"
        )
    current_platform = (
        current.catalog_root,
        current.runtime_state_root,
        current.status_dir,
        current.evaluation_position,
        current.core_dry_run,
        current.release_fixture,
    )
    candidate_platform = (
        candidate.catalog_root,
        candidate.runtime_state_root,
        candidate.status_dir,
        candidate.evaluation_position,
        candidate.core_dry_run,
        candidate.release_fixture,
    )
    if current_platform != candidate_platform:
        raise ValueError(
            "candidate may change strategy runtime inputs only; catalogRoot, "
            "runtimeStateRoot, statusDir, evaluationPosition, coreDryRun and releaseFixture "
            "platform bindings must remain unchanged"
        )


def _assert_expected_runtime_digest(
    actual: str,
    expected: str | None,
    label: str,
) -> None:
    if expected is None:
        return
    if expected != actual:
        raise ValueError(
            f"{label} changed after wrapper validation or has a non-canonical digest"
        )


def _activation_lock_scope(config: RuntimeConfig) -> RuntimeScope:
    return RuntimeScope(
        profile=config.profile,
        market=config.market,
        execution_mode=config.execution_mode,
        strategy_id="activation_guard",
        strategy_version="0.0.0",
        config_digest="sha256:" + "0" * 64,
        timeframe=config.timeframe,
    )


def preflight_core_dryrun(config_path: Path) -> int:
    """Check the exact send startup gate without starting a new runner."""

    try:
        captured = capture_regular_config(config_path)
        with staged_at_active_location(
            captured,
            active_path=config_path,
        ) as staged_config:
            config = RuntimeConfig.load(staged_config)
        if config.launch_intent is not LaunchIntent.CORE_DRYRUN:
            raise ValueError("preflight requires launchIntent=core-dryrun")
        with RunnerInstanceLock(_activation_lock_scope(config)):
            assembly = _assemble(
                config,
                stop_token=_EventStopToken(threading.Event()),
                persist_evaluate_state=False,
                status_dir=config.status_dir / ".preflight",
            )
            assembly.runner.assert_startable_state()
            if assembly.startup_guard is None:
                raise ValueError("Core DryRun startup guard was not assembled")
            result = assembly.startup_guard.check()
    except Exception as exc:
        return _print_blocked(exc)

    print(
        "READY "
        f"profile={assembly.scope.profile} "
        f"market={assembly.scope.market} "
        f"mode={assembly.scope.execution_mode.value} "
        f"execution={result.execution_state.status.value} "
        f"position={result.position.position_state.value} "
        "pending=0"
    )
    return 0


def _assemble(
    config: RuntimeConfig,
    *,
    stop_token: _EventStopToken,
    persist_evaluate_state: bool,
    status_dir: Path,
) -> _RuntimeAssembly:
    overrides = {config.active_strategy: config.strategy_config}
    registry = StrategyRegistry.from_trusted_root(
        config.catalog_root,
        config_overrides=overrides,
        active_strategy_id=config.active_strategy,
        intent=config.launch_intent,
    )
    registered = registry.get(config.active_strategy)
    signal_expiry = (
        config.core_dry_run.signal_expires_after_seconds
        if config.core_dry_run is not None
        else None
    )
    effective_config_digest = derive_effective_config_digest(
        registered.config.config_digest,
        candle_count=config.candle_count,
        interval_seconds=config.interval_seconds,
        signal_expires_after_seconds=signal_expiry,
        evaluation_position=config.evaluation_position.value,
    )
    scope = RuntimeScope.from_registered(
        registered,
        profile=config.profile,
        market=config.market,
        execution_mode=config.execution_mode,
        timeframe=config.timeframe,
        effective_config_digest=effective_config_digest,
    )
    if config.release_fixture is None:
        market_data = UpbitClosedCandleMarketDataPort(count=config.candle_count)
    else:
        market_data = ReleaseFixtureMarketDataPort(
            count=config.candle_count,
            path=config.release_fixture.path,
            expected_sha256=config.release_fixture.sha256,
        )
    startup_guard = None
    signal_port = None

    if config.launch_intent is LaunchIntent.EVALUATE_ONLY:
        execution_snapshots = StaticExecutionSnapshotPort(
            config.evaluation_position,
        )
    else:
        core = config.core_dry_run
        if core is None:
            raise ValueError("coreDryRun config is required for Core delivery")
        secret = secret_from_environment(core.signal_secret_env)
        position_client = PositionSnapshotClient(
            url=core.position_url,
            profile=scope.profile,
            mode=scope.execution_mode.value,
            service_id=core.service_id,
            secret=secret,
        )
        maximum_age = timedelta(seconds=core.position_max_age_seconds)
        startup_guard = CoreDryRunStartupGuard(
            scope=scope,
            signal_url=core.signal_url,
            service_id=core.service_id,
            secret=secret,
            position_client=position_client,
            position_max_age=maximum_age,
            execution_state_dir=core.execution_state_dir,
            outbox_path=core.outbox_path,
        )
        execution_snapshots = CoreDryRunExecutionSnapshotPort(
            scope=scope,
            position_client=position_client,
            position_max_age=maximum_age,
            execution_state_dir=core.execution_state_dir,
        )
        signal_port = DurableCoreDryRunSignalPort(
            scope=scope,
            signal_url=core.signal_url,
            secret=secret,
            position_client=position_client,
            position_max_age=maximum_age,
            signal_expires_after=timedelta(
                seconds=core.signal_expires_after_seconds,
            ),
            execution_state_dir=core.execution_state_dir,
            outbox_path=core.outbox_path,
        )

    status = ProcessStatusPublisher(
        status_dir,
        scope,
        config.launch_intent,
        stale_after_seconds=max(180, config.interval_seconds * 2 + 1),
    )
    runner = CommonStrategyRunner(
        registry=registry,
        scope=scope,
        effective_config_digest=effective_config_digest,
        market_data=market_data,
        execution_snapshots=execution_snapshots,
        state_store=StrategyStateStore(
            config.runtime_state_root / config.launch_intent.value,
        ),
        status_publisher=status,
        launch_intent=config.launch_intent,
        signal_port=signal_port,
        persist_evaluate_state=persist_evaluate_state,
        stop_token=stop_token,
    )
    return _RuntimeAssembly(
        config=config,
        scope=scope,
        runner=runner,
        status=status,
        startup_guard=startup_guard,
    )


def _print_cycle(scope: RuntimeScope, result: RunnerCycleResult) -> None:
    decision = result.evaluation.decision
    delivery = (
        result.delivery.outcome.value
        if result.delivery is not None
        else "NOT_SENT"
    )
    print(
        "EVALUATED "
        f"strategy={scope.strategy_id} "
        f"version={scope.strategy_version} "
        f"configDigest={scope.config_digest} "
        f"profile={scope.profile} "
        f"market={scope.market} "
        f"mode={scope.execution_mode.value} "
        f"action={decision.action.value} "
        f"reasonCode={decision.reason_code} "
        f"delivery={delivery}"
    )


def _publish_ready(
    path: Path,
    assembly: _RuntimeAssembly,
    *,
    runtime_config_digest: str,
) -> None:
    write_json_atomic(
        path,
        {
            "schema_version": 1,
            "pid": os.getpid(),
            "profile": assembly.scope.profile,
            "market": assembly.scope.market,
            "execution_mode": assembly.scope.execution_mode.value,
            "strategy": assembly.scope.strategy_id,
            "config_digest": assembly.scope.config_digest,
            "runtime_config_digest": runtime_config_digest,
        },
        description="runner readiness",
    )


def _remove_owned_ready(path: Path) -> None:
    try:
        payload = read_json_object(path, description="runner readiness")
        if payload.get("pid") != os.getpid():
            return
        path.unlink()
    except Exception:
        # A corrupt or replaced readiness file is preserved for fail-closed review.
        return


def _install_stop_handlers(
    stop_event: threading.Event,
) -> dict[signal.Signals, object]:
    previous = {}

    def request_stop(signum, frame) -> None:
        stop_event.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        previous[signum] = signal.getsignal(signum)
        signal.signal(signum, request_stop)
    return previous


def _restore_stop_handlers(previous: dict[signal.Signals, object]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _print_blocked(exc: Exception) -> int:
    print(
        f"BLOCKED {type(exc).__name__}: {exc}",
        file=sys.stderr,
    )
    return 2

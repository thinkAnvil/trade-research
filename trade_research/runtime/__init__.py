"""Reduced-G3 common runtime building blocks."""

from trade_research.runtime.adapters import (
    StaticExecutionSnapshotPort,
    UpbitClosedCandleMarketDataPort,
)
from trade_research.runtime.config import (
    CoreDryRunConfig,
    ReleaseFixtureConfig,
    RUNTIME_CONFIG_SCHEMA_VERSION,
    RuntimeConfig,
    RuntimeConfigError,
    RuntimeConfigErrorCode,
    load_runtime_config,
)
from trade_research.runtime.cycle_checkpoint import (
    CandleProcessingStatus,
    CycleCheckpointError,
    CycleCheckpointStore,
)
from trade_research.runtime.core_dryrun import (
    CoreDryRunExecutionSnapshotPort,
    CoreDryRunGuardError,
    CoreDryRunStartupGuard,
    CoreDryRunStartupResult,
    DurableCoreDryRunSignalPort,
    secret_from_environment,
)
from trade_research.runtime.instance_lock import (
    RunnerAlreadyActiveError,
    RunnerInstanceLock,
    RunnerInstanceLockError,
)
from trade_research.runtime.namespace import (
    ExecutionMode,
    NamespaceError,
    RuntimeScope,
)
from trade_research.runtime.release_fixture import (
    ReleaseFixtureError,
    ReleaseFixtureMarketDataPort,
)
from trade_research.runtime.ports import (
    CoreSignalCommand,
    CoreSignalPort,
    ExecutionSnapshotPort,
    MarketDataPort,
    StopToken,
)
from trade_research.runtime.runner import (
    CommonRunnerError,
    CommonStrategyRunner,
    RunnerStopRequested,
    RunnerCycleResult,
)
from trade_research.runtime.state_store import (
    StrategyStateStore,
    StrategyStateStoreError,
)
from trade_research.runtime.status import (
    ProcessStatus,
    ProcessStatusError,
    ProcessStatusPublisher,
)

__all__ = [
    "CommonRunnerError",
    "CommonStrategyRunner",
    "CandleProcessingStatus",
    "CoreDryRunConfig",
    "CoreDryRunExecutionSnapshotPort",
    "CoreDryRunGuardError",
    "CoreDryRunStartupGuard",
    "CoreDryRunStartupResult",
    "CoreSignalCommand",
    "CoreSignalPort",
    "CycleCheckpointError",
    "CycleCheckpointStore",
    "DurableCoreDryRunSignalPort",
    "ExecutionMode",
    "ExecutionSnapshotPort",
    "MarketDataPort",
    "NamespaceError",
    "ProcessStatus",
    "ProcessStatusError",
    "ProcessStatusPublisher",
    "RUNTIME_CONFIG_SCHEMA_VERSION",
    "ReleaseFixtureConfig",
    "ReleaseFixtureError",
    "ReleaseFixtureMarketDataPort",
    "RunnerAlreadyActiveError",
    "RunnerCycleResult",
    "RunnerInstanceLock",
    "RunnerInstanceLockError",
    "RunnerStopRequested",
    "RuntimeConfig",
    "RuntimeConfigError",
    "RuntimeConfigErrorCode",
    "RuntimeScope",
    "StaticExecutionSnapshotPort",
    "StrategyStateStore",
    "StrategyStateStoreError",
    "StopToken",
    "UpbitClosedCandleMarketDataPort",
    "load_runtime_config",
    "secret_from_environment",
]

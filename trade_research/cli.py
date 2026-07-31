"""Official CLI for strategy validation, managed runs, and backtests."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

from common.execution_guard import (
    DEFAULT_EXECUTION_STATE_DIR,
    ExecutionGuardError,
    ExecutionGuardStatus,
)
from common.execution_result_client import reconcile_unresolved_execution
from strategy_catalog import LaunchIntent, StrategyCatalogError, StrategyRegistry
from trade_research.runtime.commands import (
    activate_runtime_config_and_run,
    evaluate_runtime,
    preflight_core_dryrun,
    run_runtime,
)
from trade_research.runtime.config import RuntimeConfig
from trade_research.runtime.config_activation import (
    capture_regular_config,
    staged_at_active_location,
)
from trade_research.runtime.namespace import (
    RuntimeScope,
    derive_effective_config_digest,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG_ROOT = PROJECT_ROOT / "strategy_plugins"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trade-research",
        description="Validate trusted local strategy manifests, configs and entrypoints.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser(
        "validate",
        aliases=("validate-strategy",),
        help="fail before startup when a strategy catalog contract is invalid",
    )
    validate.add_argument("--strategy", required=True, help="manifest strategy_id")
    validate.add_argument(
        "--catalog-root",
        type=Path,
        default=DEFAULT_CATALOG_ROOT,
        help="reviewed local Python package containing strategy package manifests",
    )
    validate.add_argument(
        "--config",
        type=Path,
        help="explicit behavior config for the selected strategy",
    )
    validate.add_argument(
        "--intent",
        choices=[
            LaunchIntent.EVALUATE_ONLY.value,
            LaunchIntent.CORE_DRYRUN.value,
        ],
        default=LaunchIntent.EVALUATE_ONLY.value,
        help="startup intent to validate; runtime hot reload is not supported",
    )
    inspect = commands.add_parser(
        "inspect-runtime-config",
        help="validate exact reduced-G3 runtime identity without starting it",
    )
    inspect.add_argument("--runtime-config", required=True, type=Path)
    inspect.add_argument("--expected-profile", required=True)
    inspect.add_argument("--expected-market", required=True)
    inspect.add_argument(
        "--expected-mode", required=True, choices=("DRY_RUN",),
    )
    inspect.add_argument(
        "--expected-intent",
        required=True,
        choices=(LaunchIntent.CORE_DRYRUN.value,),
    )
    evaluate = commands.add_parser(
        "evaluate",
        help="evaluate one completed-candle snapshot without Core delivery",
    )
    evaluate.add_argument("--runtime-config", required=True, type=Path)
    backtest = commands.add_parser(
        "backtest",
        help="run the official StrategyPlugin historical backtest and publish artifacts",
    )
    backtest.add_argument(
        "--config",
        required=True,
        type=Path,
        help="strict versioned backtest YAML config",
    )
    backtest.add_argument(
        "--artifact-dir",
        required=True,
        type=Path,
        help="new directory to publish; existing paths are never overwritten",
    )
    run = commands.add_parser(
        "run",
        help="run one managed strategy process; defaults come from strict config",
    )
    run.add_argument("--runtime-config", required=True, type=Path)
    run.add_argument(
        "--once",
        action="store_true",
        help="run one cycle, publish final stopped status, and exit",
    )
    run.add_argument(
        "--ready-file",
        type=Path,
        help="write a readiness marker only after startup guards pass",
    )
    run.add_argument(
        "--expected-runtime-config-digest",
        help="sha256 digest captured by the start wrapper",
    )
    run.add_argument(
        "--expected-effective-config-digest",
        help="effective strategy digest captured by inspect-runtime-config",
    )
    activate = commands.add_parser(
        "activate-and-run",
        help="atomically install a validated stopped-process strategy config and run",
    )
    activate.add_argument(
        "--active-runtime-config", required=True, type=Path,
    )
    activate.add_argument(
        "--candidate-runtime-config", required=True, type=Path,
    )
    activate.add_argument(
        "--once", action="store_true",
        help="run one cycle after atomic activation, then exit",
    )
    activate.add_argument(
        "--ready-file",
        type=Path,
        help="write a readiness marker only after activation guards pass",
    )
    activate.add_argument(
        "--expected-active-config-digest",
        help="active YAML sha256 captured by the start wrapper",
    )
    activate.add_argument(
        "--expected-candidate-config-digest",
        help="candidate YAML sha256 captured by the start wrapper",
    )
    activate.add_argument(
        "--expected-candidate-effective-config-digest",
        help="candidate effective strategy digest captured by inspect",
    )
    preflight = commands.add_parser(
        "preflight-core-dryrun",
        help="verify old-process exit, execution clear, pending zero, and FLAT",
    )
    preflight.add_argument("--runtime-config", required=True, type=Path)
    reconcile = commands.add_parser(
        "reconcile-execution",
        help="query one blocked market without submitting a new order",
    )
    reconcile.add_argument("--market", required=True)
    reconcile.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_EXECUTION_STATE_DIR,
        help="directory containing the durable execution guard",
    )
    reconcile.add_argument(
        "--signal-url",
        default="http://localhost:8080/api/signals",
    )
    reconcile.add_argument("--query-url")
    reconcile.add_argument("--profile")
    reconcile.add_argument("--mode", choices=("DRY_RUN", "LIVE"))
    reconcile.add_argument("--service-id")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "reconcile-execution":
        return _reconcile_execution(args)
    if args.command in {"validate", "validate-strategy"}:
        return _validate_strategy(args)
    if args.command == "inspect-runtime-config":
        return _inspect_runtime_config(args)
    if args.command == "evaluate":
        return _evaluate_runtime(args)
    if args.command == "backtest":
        return _backtest(args)
    if args.command == "run":
        return _run_runtime(args)
    if args.command == "activate-and-run":
        return _activate_and_run(args)
    if args.command == "preflight-core-dryrun":
        return _preflight_core_dryrun(args)
    raise AssertionError("argparse accepted an unknown command")


def _validate_strategy(args: argparse.Namespace) -> int:
    overrides = {args.strategy: args.config} if args.config is not None else None
    try:
        registry = StrategyRegistry.from_trusted_root(
            args.catalog_root,
            config_overrides=overrides,
            active_strategy_id=args.strategy,
            intent=LaunchIntent(args.intent),
        )
        registered = registry.get(args.strategy)
    except StrategyCatalogError as exc:
        print(f"INVALID {exc.code.value}", file=sys.stderr)
        print(exc.message, file=sys.stderr)
        return 2

    manifest = registered.manifest
    print("VALID")
    print(f"strategyId: {manifest.strategy_id}")
    print(f"strategyVersion: {manifest.strategy_version}")
    print(f"apiVersion: {manifest.api_version}")
    print(f"stateSchemaVersion: {manifest.state_schema_version}")
    print(f"configDigest: {registered.config.config_digest}")
    print(f"testOnly: {str(manifest.test_only).lower()}")
    print(f"liveAllowed: {str(manifest.live_allowed).lower()}")
    print(f"intent: {args.intent}")
    print("reloadPolicy: config-selection-and-process-restart")
    return 0


def _inspect_runtime_config(args: argparse.Namespace) -> int:
    try:
        captured = capture_regular_config(args.runtime_config)
        runtime_config_digest = "sha256:" + captured.sha256
        with staged_at_active_location(
            captured,
            active_path=args.runtime_config,
        ) as staged_config:
            config = RuntimeConfig.load(staged_config)
        expected = (
            args.expected_profile,
            args.expected_market,
            args.expected_mode,
            args.expected_intent,
        )
        actual = (
            config.profile,
            config.market,
            config.execution_mode.value,
            config.launch_intent.value,
        )
        if actual != expected:
            raise ValueError("runtime config does not match the expected process slot")

        registry = StrategyRegistry.from_trusted_root(
            config.catalog_root,
            config_overrides={config.active_strategy: config.strategy_config},
            active_strategy_id=config.active_strategy,
            intent=config.launch_intent,
        )
        registered = registry.get(config.active_strategy)
        strategy_digest = registered.config.config_digest
        signal_expiry = (
            config.core_dry_run.signal_expires_after_seconds
            if config.core_dry_run is not None
            else None
        )
        effective_digest = derive_effective_config_digest(
            strategy_digest,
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
            effective_config_digest=effective_digest,
        )
        status_path = scope.process_status_path(config.status_dir)
    except Exception as exc:
        print(f"INVALID runtime config: {exc}", file=sys.stderr)
        return 2

    print("VALID")
    print(f"profile: {config.profile}")
    print(f"market: {config.market}")
    print(f"executionMode: {config.execution_mode.value}")
    print(f"launchIntent: {config.launch_intent.value}")
    print(f"activeStrategy: {config.active_strategy}")
    print(f"runtimeConfigDigest: {runtime_config_digest}")
    print(f"strategyConfigDigest: {strategy_digest}")
    print(f"effectiveConfigDigest: {effective_digest}")
    print(f"statusPath: {status_path}")
    return 0


def _evaluate_runtime(args: argparse.Namespace) -> int:
    return evaluate_runtime(args.runtime_config)


def _backtest(args: argparse.Namespace) -> int:
    from backtest.command import OfficialBacktestError, run_official_backtest

    try:
        bundle = run_official_backtest(
            config_path=args.config,
            artifact_directory=args.artifact_dir,
        )
    except OfficialBacktestError as exc:
        print(f"INVALID backtest {exc.code}", file=sys.stderr)
        print(exc.message, file=sys.stderr)
        return 2

    print(bundle.run_status)
    print(f"artifactDirectory: {bundle.directory}")
    print(f"inputDigest: {bundle.input_digest}")
    print(f"resultDigest: {bundle.result_digest}")
    return 3 if bundle.run_status == "HALTED_CONTRACT_VIOLATION" else 0


def _run_runtime(args: argparse.Namespace) -> int:
    return run_runtime(
        args.runtime_config,
        once=args.once,
        ready_file=args.ready_file,
        expected_runtime_config_digest=args.expected_runtime_config_digest,
        expected_effective_config_digest=(
            args.expected_effective_config_digest
        ),
    )


def _activate_and_run(args: argparse.Namespace) -> int:
    return activate_runtime_config_and_run(
        args.active_runtime_config,
        args.candidate_runtime_config,
        once=args.once,
        ready_file=args.ready_file,
        expected_active_config_digest=args.expected_active_config_digest,
        expected_candidate_config_digest=(
            args.expected_candidate_config_digest
        ),
        expected_candidate_effective_config_digest=(
            args.expected_candidate_effective_config_digest
        ),
    )



def _preflight_core_dryrun(args: argparse.Namespace) -> int:
    return preflight_core_dryrun(args.runtime_config)




def _reconcile_execution(args: argparse.Namespace) -> int:
    try:
        state = reconcile_unresolved_execution(
            args.market,
            signal_url=args.signal_url,
            query_url=args.query_url,
            profile=args.profile,
            mode=args.mode,
            service_id=args.service_id,
            execution_state_dir=args.data_dir,
        )
    except ExecutionGuardError:
        print("BLOCKED execution guard is unreadable", file=sys.stderr)
        return 2

    print(
        f"{state.status.value} market={state.market} phase={state.phase.value}"
    )
    return 0 if state.status is ExecutionGuardStatus.CLEAR else 2


if __name__ == "__main__":
    raise SystemExit(main())

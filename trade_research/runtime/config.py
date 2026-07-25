"""Strict versioned configuration for the reduced G3 common runtime."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NoReturn, TypeVar
from urllib.parse import urlsplit, urlunsplit

from common.closed_candle_source import CandleQualityError, timeframe_duration
from strategy_api.v1 import ExecutionPosition
from strategy_catalog import (
    CatalogErrorCode,
    LaunchIntent,
    StrategyCatalogError,
)
from strategy_catalog.yaml_loader import load_yaml_mapping
from trade_research.runtime.coordination import (
    managed_execution_state_dir,
    managed_outbox_path,
)
from trade_research.runtime.namespace import ExecutionMode


RUNTIME_CONFIG_SCHEMA_VERSION = 1
_REQUIRED_FIELDS = frozenset({
    "schemaVersion",
    "profile",
    "market",
    "executionMode",
    "launchIntent",
    "activeStrategy",
    "timeframe",
    "candleCount",
    "intervalSeconds",
    "evaluationPosition",
    "catalogRoot",
    "strategyConfig",
    "runtimeStateRoot",
    "statusDir",
})
_OPTIONAL_FIELDS = frozenset({"coreDryRun", "releaseFixture"})
_CORE_DRYRUN_FIELDS = frozenset({
    "signalUrl",
    "serviceId",
    "signalSecretEnv",
    "positionMaxAgeSeconds",
    "signalExpiresAfterSeconds",
})
_RELEASE_FIXTURE_FIELDS = frozenset({"path", "sha256"})
_MARKET = re.compile(r"^[A-Z0-9]+-[A-Z0-9]+$")
_PROFILE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_STRATEGY_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_ENVIRONMENT_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_EnumValue = TypeVar("_EnumValue", bound=Enum)


class RuntimeConfigErrorCode(str, Enum):
    NOT_FOUND = "NOT_FOUND"
    YAML_INVALID = "YAML_INVALID"
    YAML_DUPLICATE_KEY = "YAML_DUPLICATE_KEY"
    CONTRACT_INVALID = "CONTRACT_INVALID"
    CORE_LIVE_FORBIDDEN = "CORE_LIVE_FORBIDDEN"


class RuntimeConfigError(ValueError):
    """Fail-closed runtime config error with a stable, non-secret code."""

    def __init__(self, code: RuntimeConfigErrorCode, message: str) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class CoreDryRunConfig:
    signal_url: str
    service_id: str
    signal_secret_env: str
    position_max_age_seconds: int
    signal_expires_after_seconds: int
    execution_state_dir: Path
    outbox_path: Path

    @property
    def position_url(self) -> str:
        return _position_url(self.signal_url)


@dataclass(frozen=True, slots=True)
class ReleaseFixtureConfig:
    path: Path
    sha256: str


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    schema_version: int
    profile: str
    market: str
    execution_mode: ExecutionMode
    launch_intent: LaunchIntent
    active_strategy: str
    timeframe: str
    candle_count: int
    interval_seconds: int
    evaluation_position: ExecutionPosition
    catalog_root: Path
    strategy_config: Path
    runtime_state_root: Path
    status_dir: Path
    core_dry_run: CoreDryRunConfig | None
    release_fixture: ReleaseFixtureConfig | None
    source_path: Path

    @classmethod
    def load(cls, path: Path) -> "RuntimeConfig":
        return load_runtime_config(path)


def load_runtime_config(path: Path) -> RuntimeConfig:
    if not isinstance(path, Path):
        _fail("runtime config path must be pathlib.Path")
    source_path = path.resolve()
    try:
        raw = load_yaml_mapping(
            source_path,
            missing_code=CatalogErrorCode.CONFIG_NOT_FOUND,
            description="runtime config",
        )
    except StrategyCatalogError as exc:
        if exc.code is CatalogErrorCode.CONFIG_NOT_FOUND:
            code = RuntimeConfigErrorCode.NOT_FOUND
        elif exc.code is CatalogErrorCode.YAML_DUPLICATE_KEY:
            code = RuntimeConfigErrorCode.YAML_DUPLICATE_KEY
        else:
            code = RuntimeConfigErrorCode.YAML_INVALID
        raise RuntimeConfigError(code, "runtime config cannot be loaded") from exc

    missing = _REQUIRED_FIELDS - set(raw)
    unknown = set(raw) - (_REQUIRED_FIELDS | _OPTIONAL_FIELDS)
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing fields: {sorted(missing)}")
        if unknown:
            details.append(f"unknown fields: {sorted(unknown)}")
        _fail("; ".join(details))

    schema_version = _integer(raw["schemaVersion"], "schemaVersion", minimum=1)
    if schema_version != RUNTIME_CONFIG_SCHEMA_VERSION:
        _fail(f"schemaVersion must be {RUNTIME_CONFIG_SCHEMA_VERSION}")

    profile = _text(raw["profile"], "profile")
    if not _PROFILE.fullmatch(profile) or profile in {".", ".."}:
        _fail("profile must be a safe lowercase execution-scope identifier")
    market = _text(raw["market"], "market")
    if not _MARKET.fullmatch(market):
        _fail("market must be canonical uppercase BASE-QUOTE text")

    execution_mode = _enum(
        ExecutionMode,
        raw["executionMode"],
        "executionMode",
    )
    if execution_mode is ExecutionMode.LIVE:
        raise RuntimeConfigError(
            RuntimeConfigErrorCode.CORE_LIVE_FORBIDDEN,
            "LIVE execution scope is outside the reduced G3 runtime",
        )
    launch_intent = _enum(
        LaunchIntent,
        raw["launchIntent"],
        "launchIntent",
    )
    if launch_intent is LaunchIntent.CORE_LIVE:
        raise RuntimeConfigError(
            RuntimeConfigErrorCode.CORE_LIVE_FORBIDDEN,
            "Core Live is outside the reduced G3 runtime",
        )
    if (
        launch_intent is LaunchIntent.CORE_DRYRUN
        and execution_mode is not ExecutionMode.DRY_RUN
    ):
        _fail("core-dryrun requires executionMode=DRY_RUN")

    active_strategy = _text(raw["activeStrategy"], "activeStrategy")
    if not _STRATEGY_ID.fullmatch(active_strategy):
        _fail("activeStrategy must be lower snake_case with at most 64 characters")

    timeframe = _text(raw["timeframe"], "timeframe")
    try:
        duration = timeframe_duration(timeframe)
    except CandleQualityError as exc:
        raise RuntimeConfigError(
            RuntimeConfigErrorCode.CONTRACT_INVALID,
            "timeframe is not supported by the closed-candle source",
        ) from exc

    candle_count = _integer(raw["candleCount"], "candleCount", minimum=1)
    interval_seconds = _integer(
        raw["intervalSeconds"],
        "intervalSeconds",
        minimum=0,
    )
    evaluation_position = _enum(
        ExecutionPosition,
        raw["evaluationPosition"],
        "evaluationPosition",
    )

    base = source_path.parent
    release_fixture_raw = raw.get("releaseFixture")
    core_dry_run_raw = raw.get("coreDryRun")
    if launch_intent is LaunchIntent.CORE_DRYRUN:
        if "coreDryRun" not in raw:
            _fail("coreDryRun is required for launchIntent=core-dryrun")
        core_dry_run = _core_dry_run(
            core_dry_run_raw,
            profile=profile,
            market=market,
            execution_mode=execution_mode,
        )
        if evaluation_position is not ExecutionPosition.UNKNOWN:
            _fail(
                "evaluationPosition must be UNKNOWN for Core-owned position input"
            )
        if core_dry_run.signal_expires_after_seconds >= duration.total_seconds():
            _fail(
                "coreDryRun.signalExpiresAfterSeconds must be shorter than timeframe"
            )
    else:
        if "coreDryRun" in raw:
            _fail("coreDryRun is forbidden unless launchIntent=core-dryrun")
        core_dry_run = None

    if "releaseFixture" in raw:
        if launch_intent is not LaunchIntent.CORE_DRYRUN:
            _fail("releaseFixture is restricted to launchIntent=core-dryrun")
        release_fixture = _release_fixture(release_fixture_raw, base=base)
    else:
        release_fixture = None

    return RuntimeConfig(
        schema_version=schema_version,
        profile=profile,
        market=market,
        execution_mode=execution_mode,
        launch_intent=launch_intent,
        active_strategy=active_strategy,
        timeframe=timeframe,
        candle_count=candle_count,
        interval_seconds=interval_seconds,
        evaluation_position=evaluation_position,
        catalog_root=_path(raw["catalogRoot"], "catalogRoot", base),
        strategy_config=_path(raw["strategyConfig"], "strategyConfig", base),
        runtime_state_root=_path(
            raw["runtimeStateRoot"],
            "runtimeStateRoot",
            base,
        ),
        status_dir=_path(raw["statusDir"], "statusDir", base),
        core_dry_run=core_dry_run,
        release_fixture=release_fixture,
        source_path=source_path,
    )


def _core_dry_run(
    value: object,
    *,
    profile: str,
    market: str,
    execution_mode: ExecutionMode,
) -> CoreDryRunConfig:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        _fail("coreDryRun must be a string-keyed object")
    missing = _CORE_DRYRUN_FIELDS - set(value)
    unknown = set(value) - _CORE_DRYRUN_FIELDS
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing fields: {sorted(missing)}")
        if unknown:
            details.append(f"unknown fields: {sorted(unknown)}")
        _fail("coreDryRun " + "; ".join(details))

    signal_secret_env = _text(value["signalSecretEnv"], "coreDryRun.signalSecretEnv")
    if not _ENVIRONMENT_NAME.fullmatch(signal_secret_env):
        _fail("coreDryRun.signalSecretEnv must be an uppercase environment variable name")

    return CoreDryRunConfig(
        signal_url=_url(value["signalUrl"], "coreDryRun.signalUrl"),
        service_id=_text(value["serviceId"], "coreDryRun.serviceId"),
        signal_secret_env=signal_secret_env,
        position_max_age_seconds=_integer(
            value["positionMaxAgeSeconds"],
            "coreDryRun.positionMaxAgeSeconds",
            minimum=1,
        ),
        signal_expires_after_seconds=_integer(
            value["signalExpiresAfterSeconds"],
            "coreDryRun.signalExpiresAfterSeconds",
            minimum=1,
        ),
        execution_state_dir=managed_execution_state_dir(
            profile,
            market,
            execution_mode.value,
        ),
        outbox_path=managed_outbox_path(
            profile,
            market,
            execution_mode.value,
        ),
    )


def _release_fixture(
    value: object,
    *,
    base: Path,
) -> ReleaseFixtureConfig:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        _fail("releaseFixture must be a string-keyed object")
    missing = _RELEASE_FIXTURE_FIELDS - set(value)
    unknown = set(value) - _RELEASE_FIXTURE_FIELDS
    if missing or unknown:
        details = []
        if missing:
            details.append(f"missing fields: {sorted(missing)}")
        if unknown:
            details.append(f"unknown fields: {sorted(unknown)}")
        _fail("releaseFixture " + "; ".join(details))
    digest = _text(value["sha256"], "releaseFixture.sha256")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        _fail("releaseFixture.sha256 must be sha256:<64 lowercase hex>")
    return ReleaseFixtureConfig(
        path=_path(value["path"], "releaseFixture.path", base),
        sha256=digest,
    )


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        _fail(f"{field} must be non-blank canonical text")
    if "\x00" in value:
        _fail(f"{field} cannot contain NUL")
    return value


def _integer(value: object, field: str, *, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        qualifier = "positive" if minimum == 1 else "non-negative"
        _fail(f"{field} must be a {qualifier} integer")
    return value


def _enum(enum_type: type[_EnumValue], value: object, field: str) -> _EnumValue:
    if not isinstance(value, str) or value != value.strip():
        _fail(f"{field} must be canonical text")
    try:
        return enum_type(value)
    except ValueError as exc:
        _fail(f"{field} has an unsupported value", cause=exc)


def _path(value: object, field: str, base: Path) -> Path:
    text = _text(value, field)
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve()


def _url(value: object, field: str) -> str:
    text = _text(value, field)
    try:
        parsed = urlsplit(text)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        _fail(f"{field} is malformed", cause=exc)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or hostname is None
        or any(character.isspace() for character in text)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.rstrip("/").endswith("/api/signals")
    ):
        _fail(
            f"{field} must be an http(s) /api/signals URL "
            "without credentials, whitespace, query, or fragment"
        )
    return urlunsplit(parsed)


def _position_url(signal_url: str) -> str:
    parsed = urlsplit(signal_url)
    suffix = "/api/signals"
    path = parsed.path.rstrip("/")
    path = path[:-len(suffix)] + "/api/position-snapshots/query"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _fail(message: str, *, cause: Exception | None = None) -> NoReturn:
    error = RuntimeConfigError(RuntimeConfigErrorCode.CONTRACT_INVALID, message)
    if cause is not None:
        raise error from cause
    raise error

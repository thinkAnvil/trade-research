"""Canonical runtime scope and non-overlapping state namespaces."""

from __future__ import annotations

import re
import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from urllib.parse import quote

from strategy_catalog import RegisteredStrategy


_MARKET = re.compile(r"^[A-Z0-9]+-[A-Z0-9]+$")
_PROFILE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CONFIG_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class ExecutionMode(str, Enum):
    DRY_RUN = "DRY_RUN"
    LIVE = "LIVE"


class NamespaceError(ValueError):
    """A runtime scope is ambiguous or inconsistent with a catalog entry."""


@dataclass(frozen=True, slots=True)
class RuntimeScope:
    profile: str
    market: str
    execution_mode: ExecutionMode
    strategy_id: str
    strategy_version: str
    config_digest: str
    timeframe: str

    def __post_init__(self) -> None:
        for field in ("strategy_id", "strategy_version", "timeframe"):
            _require_text(getattr(self, field), field)
        if not isinstance(self.profile, str) or not _PROFILE.fullmatch(self.profile):
            raise NamespaceError("profile must be a safe lowercase identifier")
        if self.profile in {".", ".."}:
            raise NamespaceError("profile cannot be a path dot segment")
        if not isinstance(self.execution_mode, ExecutionMode):
            raise NamespaceError("execution_mode must be an ExecutionMode")
        if not isinstance(self.market, str) or not _MARKET.fullmatch(self.market):
            raise NamespaceError("market must be canonical uppercase BASE-QUOTE text")
        if (
            not isinstance(self.config_digest, str)
            or not _CONFIG_DIGEST.fullmatch(self.config_digest)
        ):
            raise NamespaceError("config_digest must be sha256:<64 lowercase hex>")

    @classmethod
    def from_registered(
        cls,
        registered: RegisteredStrategy,
        *,
        profile: str,
        market: str,
        execution_mode: ExecutionMode,
        effective_config_digest: str | None = None,
        timeframe: str,
    ) -> "RuntimeScope":
        manifest = registered.manifest
        return cls(
            profile=profile,
            market=market,
            execution_mode=execution_mode,
            strategy_id=manifest.strategy_id,
            strategy_version=manifest.strategy_version,
            config_digest=effective_config_digest or registered.config.config_digest,
            timeframe=timeframe,
        )

    def assert_registered(
        self,
        registered: RegisteredStrategy,
        *,
        effective_config_digest: str | None = None,
    ) -> None:
        expected = (
            registered.manifest.strategy_id,
            registered.manifest.strategy_version,
            effective_config_digest or registered.config.config_digest,
        )
        actual = (self.strategy_id, self.strategy_version, self.config_digest)
        if actual != expected:
            raise NamespaceError("runtime scope does not match the selected catalog entry")

    def state_namespace(self) -> dict[str, str]:
        return {
            "kind": "strategy",
            "profile": self.profile,
            "market": self.market,
            "execution_mode": self.execution_mode.value,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "config_digest": self.config_digest,
            "timeframe": self.timeframe,
        }

    def execution_namespace(self) -> dict[str, str]:
        """Execution history deliberately excludes replaceable strategy identity."""

        return {
            "kind": "execution",
            "profile": self.profile,
            "market": self.market,
            "execution_mode": self.execution_mode.value,
        }

    def process_namespace(self) -> dict[str, str]:
        """The current process slot is stable across stop/config/start replacement."""

        return {
            "kind": "process",
            "profile": self.profile,
            "market": self.market,
            "execution_mode": self.execution_mode.value,
        }

    def strategy_state_path(self, root: Path) -> Path:
        return (
            root
            / "strategy"
            / _component(self.profile)
            / _component(self.market)
            / _component(self.execution_mode.value)
            / _component(self.strategy_id)
            / _component(self.strategy_version)
            / _component(self.config_digest)
            / _component(self.timeframe)
            / "state.json"
        )

    def execution_state_dir(self, root: Path) -> Path:
        return (
            root
            / "execution"
            / _component(self.profile)
            / _component(self.market)
            / _component(self.execution_mode.value)
        )

    def process_status_path(self, status_dir: Path) -> Path:
        filename = "strategy_status_{}_{}_{}.json".format(
            _component(self.profile),
            _component(self.market),
            _component(self.execution_mode.value),
        )
        return status_dir / filename


def _require_text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise NamespaceError(f"{field} must be non-blank canonical text")
    if "\x00" in value:
        raise NamespaceError(f"{field} cannot contain NUL")


def derive_effective_config_digest(
    strategy_config_digest: str,
    *,
    candle_count: int,
    interval_seconds: int,
    evaluation_position: str,
    signal_expires_after_seconds: int | None = None,
) -> str:
    """Bind runtime-owned decision inputs into state and signal identity."""

    if (
        not isinstance(strategy_config_digest, str)
        or not _CONFIG_DIGEST.fullmatch(strategy_config_digest)
    ):
        raise NamespaceError(
            "strategy_config_digest must be sha256:<64 lowercase hex>"
        )
    if type(candle_count) is not int or candle_count < 1:
        raise NamespaceError("candle_count must be a positive integer")
    if type(interval_seconds) is not int or interval_seconds < 0:
        raise NamespaceError("interval_seconds must be a non-negative integer")
    if evaluation_position not in {"UNKNOWN", "FLAT", "OPEN"}:
        raise NamespaceError("evaluation_position must be UNKNOWN, FLAT or OPEN")
    if (
        signal_expires_after_seconds is not None
        and (
            type(signal_expires_after_seconds) is not int
            or signal_expires_after_seconds < 1
        )
    ):
        raise NamespaceError("signal_expires_after_seconds must be positive or None")

    payload = json.dumps(
        {
            "identity_version": 1,
            "strategy_config_digest": strategy_config_digest,
            "runtime_identity_inputs": {
                "candle_count": candle_count,
                "evaluation_position": evaluation_position,
                "interval_seconds": interval_seconds,
                "signal_expires_after_seconds": signal_expires_after_seconds,
            },
        },
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _component(value: str) -> str:
    return quote(value, safe="-_.")

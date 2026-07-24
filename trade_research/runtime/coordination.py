"""Canonical host-local coordination paths for the reduced G3 runtime.

These paths are deliberately not configurable by runtime YAML.  Otherwise two
configs for the same execution scope could acquire different locks or forget
an unresolved delivery by pointing at different durable stores.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote


MANAGED_COORDINATION_ROOT = (
    Path("/var/tmp") / f"trade-research-managed-runtime-v1-{os.getuid()}"
)


def managed_execution_state_dir(
    profile: str,
    market: str,
    execution_mode: str,
    *,
    root: Path | None = None,
) -> Path:
    return _slot_root(profile, market, execution_mode, root=root) / "execution"


def managed_outbox_path(
    profile: str,
    market: str,
    execution_mode: str,
    *,
    root: Path | None = None,
) -> Path:
    return _slot_root(profile, market, execution_mode, root=root) / "signal_outbox.sqlite3"


def managed_runner_lock_path(
    profile: str,
    market: str,
    execution_mode: str,
    *,
    root: Path | None = None,
) -> Path:
    return _slot_root(profile, market, execution_mode, root=root) / ".runner.lock"


def _slot_root(
    profile: str,
    market: str,
    execution_mode: str,
    *,
    root: Path | None,
) -> Path:
    base = MANAGED_COORDINATION_ROOT if root is None else Path(root)
    return (
        base
        / "slots"
        / _component(profile)
        / _component(market)
        / _component(execution_mode)
    )


def _component(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("coordination namespace components must be canonical text")
    if value in {".", ".."}:
        raise ValueError("coordination namespace cannot contain a path dot segment")
    return quote(value, safe="-_.")

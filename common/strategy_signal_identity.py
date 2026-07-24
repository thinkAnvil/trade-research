"""Deterministic strategy identity fields for Trade Signal schemaVersion 2.

The strategy runners pass only validated, fully closed candle snapshots to this
module. A signal derived from the same strategy/config/candle therefore gets
the same decision timestamps and exact identity on every retry.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone

from common.closed_candle_source import ClosedCandleSnapshot, timeframe_duration


@dataclass(frozen=True, slots=True)
class StrategySignalIdentity:
    strategy_id: str
    strategy_version: str
    config_digest: str
    timeframe: str
    closed_candle_at: datetime
    decision_at: datetime
    expires_at: datetime
    reason_code: str

    def as_send_kwargs(self) -> dict[str, object]:
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "config_digest": self.config_digest,
            "timeframe": self.timeframe,
            "closed_candle_at": self.closed_candle_at,
            "decision_at": self.decision_at,
            "expires_at": self.expires_at,
            "reason_code": self.reason_code,
        }


def canonical_config_digest(values: object) -> str:
    """Hash complete effective behavior config, independent of key ordering."""

    canonical = _canonicalize(values)
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def build_strategy_signal_identity(
    *,
    strategy_id: str,
    strategy_version: str,
    effective_config: object,
    market: str,
    snapshot: ClosedCandleSnapshot,
    observed_candle_closed_at: str | datetime,
    reason_code: str,
) -> StrategySignalIdentity:
    """Build mode-neutral decision inputs from one closed-candle snapshot.

    ``decisionAt`` is the observed candle close boundary, not wall-clock time.
    ``expiresAt`` is exactly the next boundary. These values make a pre-expiry
    retry byte-identical. Mode/profile remain inputs only to ``deliveryId`` in
    the transport contract.
    """

    if not isinstance(snapshot, ClosedCandleSnapshot):
        raise TypeError("snapshot must be a validated ClosedCandleSnapshot")
    if not snapshot.candles:
        raise ValueError("snapshot must contain at least one closed candle")
    if snapshot.market != market:
        raise ValueError("strategy market does not match the validated snapshot")

    closed_at = snapshot.candles[-1].closed_at
    if closed_at != snapshot.latest_completed_boundary:
        raise ValueError("latest candle close must equal the validated boundary")
    if closed_at.tzinfo is None or closed_at.utcoffset() is None:
        raise ValueError("latest closed candle boundary must be timezone-aware")
    closed_at = closed_at.astimezone(timezone.utc)
    if closed_at.microsecond != 0:
        raise ValueError("latest closed candle boundary must use whole seconds")

    observed_at = _utc_datetime(observed_candle_closed_at)
    if observed_at != closed_at:
        raise ValueError("strategy decision is not bound to the latest closed candle")

    return StrategySignalIdentity(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        config_digest=canonical_config_digest(effective_config),
        timeframe=snapshot.timeframe,
        closed_candle_at=closed_at,
        decision_at=closed_at,
        expires_at=closed_at + timeframe_duration(snapshot.timeframe),
        reason_code=reason_code,
    )


def _utc_datetime(value: str | datetime) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("observed candle close is not a valid timestamp") from exc
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("observed candle close must be text or datetime")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("observed candle close must be timezone-aware")
    parsed = parsed.astimezone(timezone.utc)
    if parsed.microsecond != 0:
        raise ValueError("observed candle close must use whole seconds")
    return parsed


def _canonicalize(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return _canonicalize(asdict(value))
    if isinstance(value, Mapping):
        normalized: dict[str, object] = {}
        for key, child in value.items():
            if not isinstance(key, str) or not key:
                raise TypeError("config keys must be non-empty strings")
            normalized[key] = _canonicalize(child)
        return normalized
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_canonicalize(child) for child in value]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("config contains a non-finite number")
        if value == 0 or value.is_integer():
            return int(value)
        return value
    raise TypeError(f"config contains unsupported type: {type(value).__name__}")

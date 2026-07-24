"""Authenticated, fail-closed Trade Core position snapshot consumer.

The endpoint is read-only, but its answer gates whether a strategy may resume
Core DryRun delivery.  Consequently this module treats every transport,
authentication, schema, scope, freshness, and state ambiguity as blocking.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any

import requests

from common.execution_result_client import (
    DEFAULT_QUERY_TIMEOUT_SECONDS,
    NONCE_HEADER,
    SERVICE_ID_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    _signature,
)
from common.execution_guard import ExecutionGuardError, canonical_market


POSITION_SNAPSHOT_SCHEMA_VERSION = 1
DEFAULT_POSITION_QUERY_TIMEOUT_SECONDS = DEFAULT_QUERY_TIMEOUT_SECONDS
KNOWN_RESPONSE_FIELDS = frozenset({
    "schemaVersion",
    "profile",
    "market",
    "mode",
    "positionState",
    "baseCurrency",
    "availableVolume",
    "lockedVolume",
    "totalVolume",
    "hasOpenOrders",
    "source",
    "asOf",
    "code",
})
EXPECTED_SOURCE_BY_MODE = {
    "DRY_RUN": "DRY_RUN_VIRTUAL_LEDGER",
    "LIVE": "UPBIT_ACCOUNT",
}
UTC_TIMESTAMP_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z"
)


class PositionState(str, Enum):
    FLAT = "FLAT"
    OPEN = "OPEN"
    UNKNOWN = "UNKNOWN"


class PositionSnapshotContractError(ValueError):
    """Trade Core returned a response that cannot be trusted."""


class PositionSnapshotQueryError(RuntimeError):
    """The authenticated HTTP query did not produce a 200 response."""


class PositionSnapshotBlockedError(RuntimeError):
    """A valid snapshot does not prove that delivery may safely resume."""


@dataclass(frozen=True, slots=True)
class PositionSnapshot:
    schema_version: int
    profile: str
    market: str
    mode: str
    position_state: PositionState
    base_currency: str | None
    available_volume: Decimal | None
    locked_volume: Decimal | None
    total_volume: Decimal | None
    has_open_orders: bool | None
    source: str
    as_of: datetime
    code: str


def parse_position_snapshot(payload: Any) -> PositionSnapshot:
    """Parse the exact TCG-13B response and reject contradictory shapes."""

    if not isinstance(payload, dict) or set(payload) != KNOWN_RESPONSE_FIELDS:
        raise PositionSnapshotContractError(
            "position snapshot fields must match the exact schema"
        )
    if (
        type(payload["schemaVersion"]) is not int
        or payload["schemaVersion"] != POSITION_SNAPSHOT_SCHEMA_VERSION
    ):
        raise PositionSnapshotContractError(
            "position snapshot schemaVersion is unsupported"
        )

    profile = _required_string(payload["profile"], "profile")
    market = _required_string(payload["market"], "market")
    if market != market.upper():
        raise PositionSnapshotContractError(
            "position snapshot market must be canonical uppercase"
        )
    mode = _required_string(payload["mode"], "mode")
    if mode not in EXPECTED_SOURCE_BY_MODE:
        raise PositionSnapshotContractError("position snapshot mode is invalid")

    try:
        position_state = PositionState(payload["positionState"])
    except (TypeError, ValueError) as exc:
        raise PositionSnapshotContractError(
            "position snapshot positionState is invalid"
        ) from exc

    source = _required_string(payload["source"], "source")
    if source != EXPECTED_SOURCE_BY_MODE[mode]:
        raise PositionSnapshotContractError(
            "position snapshot source does not match mode"
        )
    code = _required_string(payload["code"], "code")
    base_currency = _optional_string(payload["baseCurrency"], "baseCurrency")
    _validate_base_currency(market, base_currency, position_state)

    if position_state is PositionState.UNKNOWN:
        if any(
            payload[field] is not None
            for field in (
                "availableVolume",
                "lockedVolume",
                "totalVolume",
                "hasOpenOrders",
            )
        ):
            raise PositionSnapshotContractError(
                "UNKNOWN position snapshot must keep exposure fields null"
            )
        if code == "position_snapshot_available":
            raise PositionSnapshotContractError(
                "UNKNOWN position snapshot code contradicts state"
            )
        available_volume = None
        locked_volume = None
        total_volume = None
        has_open_orders = None
    else:
        available_volume = _decimal(
            payload["availableVolume"],
            "availableVolume",
        )
        locked_volume = _decimal(payload["lockedVolume"], "lockedVolume")
        total_volume = _decimal(payload["totalVolume"], "totalVolume")
        if type(payload["hasOpenOrders"]) is not bool:
            raise PositionSnapshotContractError(
                "hasOpenOrders must be boolean for a known position"
            )
        has_open_orders = payload["hasOpenOrders"]
        if available_volume + locked_volume != total_volume:
            raise PositionSnapshotContractError(
                "totalVolume must equal availableVolume + lockedVolume"
            )
        if code != "position_snapshot_available":
            raise PositionSnapshotContractError(
                "known position snapshot code contradicts state"
            )
        if position_state is PositionState.FLAT:
            if total_volume != 0 or has_open_orders:
                raise PositionSnapshotContractError(
                    "FLAT position snapshot contains exposure"
                )
        elif total_volume == 0 and not has_open_orders:
            raise PositionSnapshotContractError(
                "OPEN position snapshot requires exposure or an open order"
            )

    return PositionSnapshot(
        schema_version=payload["schemaVersion"],
        profile=profile,
        market=market,
        mode=mode,
        position_state=position_state,
        base_currency=base_currency,
        available_volume=available_volume,
        locked_volume=locked_volume,
        total_volume=total_volume,
        has_open_orders=has_open_orders,
        source=source,
        as_of=_utc_timestamp(payload["asOf"], "asOf"),
        code=code,
    )


class PositionSnapshotClient:
    """Exact-body HMAC client for ``POST /api/position-snapshots/query``."""

    def __init__(
        self,
        *,
        url: str,
        profile: str,
        mode: str,
        service_id: str,
        secret: str,
        timeout: int | float = DEFAULT_POSITION_QUERY_TIMEOUT_SECONDS,
    ) -> None:
        self.url = _required_string(url, "url")
        self.profile = _required_string(profile, "profile")
        self.mode = _required_string(mode, "mode").upper()
        if self.mode not in EXPECTED_SOURCE_BY_MODE:
            raise ValueError("mode must be DRY_RUN or LIVE")
        self.service_id = _required_string(service_id, "service_id")
        self.secret = _required_secret(secret, "secret")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be a positive number")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive number")
        self.timeout = timeout

    def query(self, *, market: str) -> PositionSnapshot:
        requested_market = _canonical_market(market)
        request_payload = {
            "schemaVersion": POSITION_SNAPSHOT_SCHEMA_VERSION,
            "profile": self.profile,
            "market": requested_market,
            "mode": self.mode,
        }
        body = json.dumps(
            request_payload,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        headers = {
            "Content-Type": "application/json",
            SERVICE_ID_HEADER: self.service_id,
            TIMESTAMP_HEADER: timestamp,
            NONCE_HEADER: nonce,
            SIGNATURE_HEADER: _signature(
                self.secret,
                self.service_id,
                timestamp,
                nonce,
                body,
            ),
        }

        try:
            response = requests.post(
                self.url,
                data=body,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.exceptions.RequestException as exc:
            raise PositionSnapshotQueryError(
                "trade-core position snapshot query transport failed"
            ) from exc
        if response.status_code != 200:
            raise PositionSnapshotQueryError(
                "trade-core position snapshot query returned "
                f"HTTP {response.status_code}"
            )

        payload = _load_response_json(response.text)
        snapshot = parse_position_snapshot(payload)
        if (
            snapshot.profile != self.profile
            or snapshot.market != requested_market
            or snapshot.mode != self.mode
        ):
            raise PositionSnapshotContractError(
                "position snapshot scope mismatch"
            )
        return snapshot

    def require_flat(
        self,
        *,
        market: str,
        max_age: timedelta,
        now: datetime | None = None,
    ) -> PositionSnapshot:
        """Return only a fresh, authoritative FLAT snapshot.

        ``max_age`` deliberately has no default.  The startup policy that uses
        this gate must state how old a Core observation it is willing to trust.
        Query and contract exceptions are intentionally not swallowed.
        """

        maximum_age = _positive_timedelta(max_age)
        configured_now = (
            None if now is None else _aware_datetime(now, "now")
        )
        snapshot = self.query(market=market)
        checked_at = (
            datetime.now(timezone.utc)
            if configured_now is None
            else configured_now
        )
        age = checked_at - snapshot.as_of
        if age < timedelta(0):
            raise PositionSnapshotBlockedError(
                "position snapshot asOf is in the future"
            )
        if age > maximum_age:
            raise PositionSnapshotBlockedError("position snapshot is stale")
        if snapshot.position_state is not PositionState.FLAT:
            raise PositionSnapshotBlockedError(
                f"position snapshot is {snapshot.position_state.value}"
            )
        return snapshot


def _load_response_json(text: object) -> Any:
    if not isinstance(text, str):
        raise PositionSnapshotContractError(
            "position snapshot JSON is invalid"
        )
    try:
        return json.loads(
            text,
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_exact_json_object,
        )
    except (json.JSONDecodeError, TypeError) as exc:
        raise PositionSnapshotContractError(
            "position snapshot JSON is invalid"
        ) from exc


def _exact_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PositionSnapshotContractError(
                f"position snapshot JSON contains duplicate field: {key}"
            )
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise PositionSnapshotContractError(
        f"position snapshot JSON contains invalid constant: {value}"
    )


def _required_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PositionSnapshotContractError(
            f"{field} must be a non-empty string"
        )
    if value != value.strip():
        raise PositionSnapshotContractError(
            f"{field} must not contain leading or trailing whitespace"
        )
    return value


def _required_secret(value: object, field: str) -> str:
    return _required_string(value, field)


def _optional_string(value: object, field: str) -> str | None:
    if value is None:
        return None
    return _required_string(value, field)


def _decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise PositionSnapshotContractError(
            f"{field} must be a JSON number"
        )
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise PositionSnapshotContractError(
            f"{field} must be a JSON number"
        ) from exc
    if not parsed.is_finite() or parsed < 0:
        raise PositionSnapshotContractError(
            f"{field} must be finite and non-negative"
        )
    return parsed


def _utc_timestamp(value: object, field: str) -> datetime:
    text = _required_string(value, field)
    if UTC_TIMESTAMP_PATTERN.fullmatch(text) is None:
        raise PositionSnapshotContractError(
            f"{field} must be a UTC ISO timestamp ending in Z"
        )
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise PositionSnapshotContractError(
            f"{field} must be a UTC ISO timestamp ending in Z"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise PositionSnapshotContractError(
            f"{field} must be a UTC ISO timestamp ending in Z"
        )
    return parsed.astimezone(timezone.utc)


def _validate_base_currency(
    market: str,
    base_currency: str | None,
    state: PositionState,
) -> None:
    parts = market.split("-")
    expected = (
        parts[1]
        if len(parts) == 2 and all(part and part.isalnum() for part in parts)
        else None
    )
    if state is not PositionState.UNKNOWN and base_currency is None:
        raise PositionSnapshotContractError(
            "known position snapshot requires baseCurrency"
        )
    if base_currency is not None and (
        base_currency != base_currency.upper()
        or expected is None
        or base_currency != expected
    ):
        raise PositionSnapshotContractError(
            "baseCurrency does not match market"
        )


def _canonical_market(value: object) -> str:
    try:
        return canonical_market(value)
    except ExecutionGuardError as exc:
        raise ValueError("market must be a non-empty string") from exc


def _positive_timedelta(value: object) -> timedelta:
    if not isinstance(value, timedelta) or value <= timedelta(0):
        raise ValueError("max_age must be a positive timedelta")
    return value


def _aware_datetime(value: object, field: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)

"""Strict, language-neutral Trade Research -> Trade Core signal v2 contract.

The wire body is deliberately small and deterministic.  It is suitable for
durable storage before transport: retries may refresh authentication headers,
but must reuse the exact body bytes returned by :func:`build_signal_v2`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Mapping


SIGNAL_SCHEMA_VERSION = 2
SIGNAL_IDENTITY_VERSION = 2

CONTRACT_INVALID = "signal_contract_invalid"
SCHEMA_UPGRADE_REQUIRED = "signal_schema_upgrade_required"
BODY_NOT_CANONICAL = "signal_body_not_canonical"
DECISION_ID_MISMATCH = "signal_decision_id_mismatch"
DELIVERY_ID_MISMATCH = "signal_delivery_id_mismatch"
TIME_INVALID = "signal_time_invalid"
SIGNAL_EXPIRED = "signal_expired"

REQUEST_FIELDS = frozenset(
    {
        "schemaVersion",
        "identityVersion",
        "profile",
        "executionMode",
        "market",
        "action",
        "strategyId",
        "strategyVersion",
        "configDigest",
        "timeframe",
        "closedCandleAt",
        "decisionAt",
        "expiresAt",
        "decisionId",
        "deliveryId",
        "reasonCode",
    }
)

_TIMESTAMP = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$")
_PROFILE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MARKET = re.compile(r"^[A-Z0-9]+-[A-Z0-9]+$")
_STRATEGY_ID = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_REASON_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CONFIG_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_DECISION_ID = re.compile(r"^dec-v2-[0-9a-f]{64}$")
_DELIVERY_ID = re.compile(r"^del-v2-[0-9a-f]{64}$")
_TIMEFRAME_DURATIONS = {
    "days": timedelta(days=1),
    "minutes/1": timedelta(minutes=1),
    "minutes/3": timedelta(minutes=3),
    "minutes/5": timedelta(minutes=5),
    "minutes/10": timedelta(minutes=10),
    "minutes/15": timedelta(minutes=15),
    "minutes/30": timedelta(minutes=30),
    "minutes/60": timedelta(minutes=60),
    "minutes/240": timedelta(minutes=240),
}
_SEMVER_PRERELEASE_ID = r"(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    rf"(?:-{_SEMVER_PRERELEASE_ID}(?:\.{_SEMVER_PRERELEASE_ID})*)?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


class SignalContractError(ValueError):
    """A stable, fail-closed v2 contract violation."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SignalV2Envelope:
    """Validated payload plus the exact bytes that must enter the outbox."""

    payload: Mapping[str, object]
    body: bytes
    request_body_sha256: str
    decision_id: str
    delivery_id: str
    client_identifier: str
    closed_candle_at: datetime
    decision_at: datetime
    expires_at: datetime

    def payload_copy(self) -> dict[str, object]:
        return dict(self.payload)


def canonical_json_bytes(value: Mapping[str, object]) -> bytes:
    """Return the sole JSON representation accepted by the v2 contract."""

    try:
        text = json.dumps(
            dict(value),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise SignalContractError(CONTRACT_INVALID, "payload is not canonical JSON data") from exc
    return text.encode("utf-8")


def format_timestamp(value: datetime) -> str:
    """Format a timezone-aware, whole-second datetime as canonical UTC text."""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise SignalContractError(TIME_INVALID, "timestamp must be timezone-aware")
    utc = value.astimezone(timezone.utc)
    if utc.microsecond != 0:
        raise SignalContractError(TIME_INVALID, "timestamp must have whole-second precision")
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(value: object, field: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise SignalContractError(TIME_INVALID, f"{field} must be canonical UTC seconds")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise SignalContractError(TIME_INVALID, f"{field} is not a valid timestamp") from exc


def timeframe_duration(value: object) -> timedelta:
    if not isinstance(value, str):
        raise SignalContractError(TIME_INVALID, "timeframe must be canonical text")
    duration = _TIMEFRAME_DURATIONS.get(value)
    if duration is None:
        raise SignalContractError(TIME_INVALID, "timeframe is unsupported or non-canonical")
    return duration


def decision_basis_bytes(
    *,
    strategy_id: str,
    strategy_version: str,
    config_digest: str,
    market: str,
    timeframe: str,
    closed_candle_at: str,
) -> bytes:
    _validate_identity_components(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        config_digest=config_digest,
        market=market,
        timeframe=timeframe,
        closed_candle_at=closed_candle_at,
    )
    return canonical_json_bytes(
        {
            "closedCandleAt": closed_candle_at,
            "configDigest": config_digest,
            "identityVersion": SIGNAL_IDENTITY_VERSION,
            "market": market,
            "strategyId": strategy_id,
            "strategyVersion": strategy_version,
            "timeframe": timeframe,
        }
    )


def build_decision_id(
    *,
    strategy_id: str,
    strategy_version: str,
    config_digest: str,
    market: str,
    timeframe: str,
    closed_candle_at: str,
) -> str:
    basis = decision_basis_bytes(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        config_digest=config_digest,
        market=market,
        timeframe=timeframe,
        closed_candle_at=closed_candle_at,
    )
    return "dec-v2-" + hashlib.sha256(basis).hexdigest()


def delivery_basis_bytes(*, profile: str, execution_mode: str, decision_id: str) -> bytes:
    _require_pattern(profile, _PROFILE, "profile")
    if execution_mode not in {"DRY_RUN", "LIVE"}:
        _invalid("executionMode must be DRY_RUN or LIVE")
    _require_pattern(decision_id, _DECISION_ID, "decisionId")
    return canonical_json_bytes(
        {
            "decisionId": decision_id,
            "executionMode": execution_mode,
            "identityVersion": SIGNAL_IDENTITY_VERSION,
            "profile": profile,
        }
    )


def build_delivery_id(*, profile: str, execution_mode: str, decision_id: str) -> str:
    basis = delivery_basis_bytes(
        profile=profile,
        execution_mode=execution_mode,
        decision_id=decision_id,
    )
    return "del-v2-" + hashlib.sha256(basis).hexdigest()


def build_client_identifier(delivery_id: str) -> str:
    _require_pattern(delivery_id, _DELIVERY_ID, "deliveryId")
    return "tc-" + hashlib.sha256(delivery_id.encode("utf-8")).hexdigest()[:40]


def build_signal_v2(
    *,
    profile: str,
    execution_mode: str,
    market: str,
    action: str,
    strategy_id: str,
    strategy_version: str,
    config_digest: str,
    timeframe: str,
    closed_candle_at: str | datetime,
    decision_at: str | datetime,
    expires_at: str | datetime,
    reason_code: str,
) -> SignalV2Envelope:
    closed_text = _timestamp_text(closed_candle_at, "closedCandleAt")
    decision_text = _timestamp_text(decision_at, "decisionAt")
    expires_text = _timestamp_text(expires_at, "expiresAt")
    decision_id = build_decision_id(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        config_digest=config_digest,
        market=market,
        timeframe=timeframe,
        closed_candle_at=closed_text,
    )
    delivery_id = build_delivery_id(
        profile=profile,
        execution_mode=execution_mode,
        decision_id=decision_id,
    )
    payload: dict[str, object] = {
        "action": action,
        "closedCandleAt": closed_text,
        "configDigest": config_digest,
        "decisionAt": decision_text,
        "decisionId": decision_id,
        "deliveryId": delivery_id,
        "executionMode": execution_mode,
        "expiresAt": expires_text,
        "identityVersion": SIGNAL_IDENTITY_VERSION,
        "market": market,
        "profile": profile,
        "reasonCode": reason_code,
        "schemaVersion": SIGNAL_SCHEMA_VERSION,
        "strategyId": strategy_id,
        "strategyVersion": strategy_version,
        "timeframe": timeframe,
    }
    body = canonical_json_bytes(payload)
    return parse_signal_v2(body)


def parse_signal_v2(
    body: bytes | bytearray | memoryview | str,
    *,
    now: datetime | None = None,
) -> SignalV2Envelope:
    """Parse and validate exact canonical v2 bytes.

    Supplying ``now`` additionally applies the half-open expiry rule
    ``now < expiresAt``.  Omitting it is useful when recovering an attempted
    outbox item whose expiry must not erase an unresolved delivery.
    """

    raw = _body_bytes(body)
    payload = _decode_object(raw)
    if raw != canonical_json_bytes(payload):
        raise SignalContractError(BODY_NOT_CANONICAL, "request body is not canonical JSON")
    _validate_field_set(payload)
    _validate_scalar_fields(payload)

    closed = parse_timestamp(payload["closedCandleAt"], "closedCandleAt")
    decision = parse_timestamp(payload["decisionAt"], "decisionAt")
    expires = parse_timestamp(payload["expiresAt"], "expiresAt")
    duration = timeframe_duration(payload["timeframe"])
    if not closed <= decision < expires:
        raise SignalContractError(
            TIME_INVALID,
            "timestamps must satisfy closedCandleAt <= decisionAt < expiresAt",
        )
    if expires > closed + duration:
        raise SignalContractError(
            TIME_INVALID,
            "expiresAt must not exceed closedCandleAt plus one timeframe",
        )

    expected_decision_id = build_decision_id(
        strategy_id=payload["strategyId"],  # type: ignore[arg-type]
        strategy_version=payload["strategyVersion"],  # type: ignore[arg-type]
        config_digest=payload["configDigest"],  # type: ignore[arg-type]
        market=payload["market"],  # type: ignore[arg-type]
        timeframe=payload["timeframe"],  # type: ignore[arg-type]
        closed_candle_at=payload["closedCandleAt"],  # type: ignore[arg-type]
    )
    if payload["decisionId"] != expected_decision_id:
        raise SignalContractError(DECISION_ID_MISMATCH, "decisionId does not match its basis")

    expected_delivery_id = build_delivery_id(
        profile=payload["profile"],  # type: ignore[arg-type]
        execution_mode=payload["executionMode"],  # type: ignore[arg-type]
        decision_id=expected_decision_id,
    )
    if payload["deliveryId"] != expected_delivery_id:
        raise SignalContractError(DELIVERY_ID_MISMATCH, "deliveryId does not match its basis")

    if now is not None and is_expired_at(expires, now):
        raise SignalContractError(SIGNAL_EXPIRED, "signal has expired")

    digest = hashlib.sha256(raw).hexdigest()
    immutable_payload = MappingProxyType(dict(payload))
    return SignalV2Envelope(
        payload=immutable_payload,
        body=raw,
        request_body_sha256=digest,
        decision_id=expected_decision_id,
        delivery_id=expected_delivery_id,
        client_identifier=build_client_identifier(expected_delivery_id),
        closed_candle_at=closed,
        decision_at=decision,
        expires_at=expires,
    )


def is_expired(envelope: SignalV2Envelope, now: datetime) -> bool:
    return is_expired_at(envelope.expires_at, now)


def is_expired_at(expires_at: datetime, now: datetime) -> bool:
    checked_now = _aware_utc(now, "now")
    checked_expiry = _aware_utc(expires_at, "expiresAt")
    return checked_now >= checked_expiry


def hmac_signature(secret: str, timestamp: str | int, body: bytes) -> str:
    if not isinstance(secret, str) or not secret.strip():
        raise SignalContractError(CONTRACT_INVALID, "HMAC secret is required")
    if secret != secret.strip():
        raise SignalContractError(
            CONTRACT_INVALID,
            "HMAC secret must not contain leading or trailing whitespace",
        )
    timestamp_text = str(timestamp)
    if not timestamp_text.isascii() or not timestamp_text.isdigit():
        raise SignalContractError(CONTRACT_INVALID, "HMAC timestamp must be epoch seconds")
    if not isinstance(body, bytes):
        raise SignalContractError(CONTRACT_INVALID, "HMAC body must be exact bytes")
    message = timestamp_text.encode("ascii") + b"." + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _validate_identity_components(
    *,
    strategy_id: object,
    strategy_version: object,
    config_digest: object,
    market: object,
    timeframe: object,
    closed_candle_at: object,
) -> None:
    _require_pattern(strategy_id, _STRATEGY_ID, "strategyId")
    _require_pattern(strategy_version, _SEMVER, "strategyVersion")
    _require_pattern(config_digest, _CONFIG_DIGEST, "configDigest")
    _require_pattern(market, _MARKET, "market")
    timeframe_duration(timeframe)
    parse_timestamp(closed_candle_at, "closedCandleAt")


def _validate_field_set(payload: Mapping[str, object]) -> None:
    fields = set(payload)
    schema_version = payload.get("schemaVersion")
    if schema_version is None or (
        type(schema_version) is int and schema_version == 1
    ):
        raise SignalContractError(SCHEMA_UPGRADE_REQUIRED, "signal schemaVersion 2 is required")
    missing = REQUEST_FIELDS - fields
    unknown = fields - REQUEST_FIELDS
    if missing or unknown:
        _invalid("signal request fields do not match the v2 contract")
    if any(value is None for value in payload.values()):
        _invalid("null signal request fields are not allowed")


def _validate_scalar_fields(payload: Mapping[str, object]) -> None:
    if type(payload["schemaVersion"]) is not int or payload["schemaVersion"] != SIGNAL_SCHEMA_VERSION:
        _invalid("schemaVersion must be integer 2")
    if type(payload["identityVersion"]) is not int or payload["identityVersion"] != SIGNAL_IDENTITY_VERSION:
        _invalid("identityVersion must be integer 2")
    _require_pattern(payload["profile"], _PROFILE, "profile")
    if payload["executionMode"] not in {"DRY_RUN", "LIVE"}:
        _invalid("executionMode must be DRY_RUN or LIVE")
    _require_pattern(payload["market"], _MARKET, "market")
    if payload["action"] not in {"BUY", "SELL", "HOLD"}:
        _invalid("action must be BUY, SELL, or HOLD")
    _require_pattern(payload["strategyId"], _STRATEGY_ID, "strategyId")
    _require_pattern(payload["strategyVersion"], _SEMVER, "strategyVersion")
    _require_pattern(payload["configDigest"], _CONFIG_DIGEST, "configDigest")
    timeframe_duration(payload["timeframe"])
    _require_pattern(payload["decisionId"], _DECISION_ID, "decisionId")
    _require_pattern(payload["deliveryId"], _DELIVERY_ID, "deliveryId")
    _require_pattern(payload["reasonCode"], _REASON_CODE, "reasonCode")


def _body_bytes(body: bytes | bytearray | memoryview | str) -> bytes:
    if isinstance(body, str):
        try:
            return body.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise SignalContractError(CONTRACT_INVALID, "request body is not UTF-8") from exc
    if isinstance(body, (bytes, bytearray, memoryview)):
        return bytes(body)
    raise SignalContractError(CONTRACT_INVALID, "request body must be bytes or text")


def _decode_object(raw: bytes) -> dict[str, object]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SignalContractError(CONTRACT_INVALID, "request body is not UTF-8") from exc

    def reject_constant(_: str) -> object:
        raise ValueError("non-finite JSON number")

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        decoded = json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        raise SignalContractError(CONTRACT_INVALID, "request body is not strict JSON") from exc
    if not isinstance(decoded, dict):
        raise SignalContractError(CONTRACT_INVALID, "request body must be a JSON object")
    return decoded


def _timestamp_text(value: str | datetime, field: str) -> str:
    if isinstance(value, datetime):
        return format_timestamp(value)
    parse_timestamp(value, field)
    return value


def _aware_utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise SignalContractError(TIME_INVALID, f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _require_pattern(value: object, pattern: re.Pattern[str], field: str) -> None:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        _invalid(f"{field} is invalid or non-canonical")


def _invalid(reason: str) -> None:
    raise SignalContractError(CONTRACT_INVALID, reason)

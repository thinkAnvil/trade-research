"""Small fail-closed helpers for durable JSON snapshots.

The runtime stores control state, so a partially written or ambiguously parsed
document must never be treated as an empty/default state.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


class AtomicJsonError(RuntimeError):
    """A durable JSON document could not be read or replaced safely."""


def read_json_object(path: Path, *, description: str) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as stream:
            value = json.load(stream, object_pairs_hook=_unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise AtomicJsonError(f"{description} is unreadable: {path}") from exc
    if not isinstance(value, dict):
        raise AtomicJsonError(f"{description} must be a JSON object: {path}")
    return value


def write_json_atomic(path: Path, value: Mapping[str, object], *, description: str) -> None:
    """Replace ``path`` atomically and fsync both the file and its directory."""

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        payload = json.dumps(
            _json_value(value),
            ensure_ascii=False,
            allow_nan=False,
            indent=2,
            sort_keys=True,
        )
    except (TypeError, ValueError) as exc:
        raise AtomicJsonError(f"{description} is not JSON-compatible") from exc

    descriptor = -1
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            stream.write(payload)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
        _fsync_directory(path.parent)
    except OSError as exc:
        raise AtomicJsonError(f"{description} cannot be replaced atomically: {path}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def require_exact_fields(
    value: Mapping[str, object],
    expected: frozenset[str],
    *,
    description: str,
) -> None:
    actual = frozenset(value)
    if actual != expected:
        missing = sorted(expected - actual)
        unknown = sorted(actual - expected)
        raise AtomicJsonError(
            f"{description} fields do not match the contract "
            f"(missing={missing}, unknown={unknown})"
        )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, child in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = child
    return value


def _json_value(value: object) -> object:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        converted: dict[str, object] = {}
        for key, child in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object keys must be strings")
            converted[key] = _json_value(child)
        return converted
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_value(child) for child in value]
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

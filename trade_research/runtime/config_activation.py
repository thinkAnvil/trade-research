"""Durable, fail-closed installation of one reviewed runtime config."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


MAX_RUNTIME_CONFIG_BYTES = 1024 * 1024


class RuntimeConfigActivationError(RuntimeError):
    """A candidate config cannot be proven safe to validate or install."""


@dataclass(frozen=True, slots=True)
class CapturedRuntimeConfig:
    source_path: Path
    payload: bytes
    sha256: str
    mode: int


def capture_regular_config(path: Path) -> CapturedRuntimeConfig:
    """Read one bounded regular file without following its final symlink."""

    source = _absolute(path)
    _require_safe_directory(source.parent)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(source, flags)
    except OSError as exc:
        raise RuntimeConfigActivationError(
            f"runtime config is unavailable or unsafe: {source}"
        ) from exc

    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeConfigActivationError("runtime config must be a regular file")
        if metadata.st_nlink != 1:
            raise RuntimeConfigActivationError("runtime config hard links are forbidden")
        if metadata.st_size < 1 or metadata.st_size > MAX_RUNTIME_CONFIG_BYTES:
            raise RuntimeConfigActivationError("runtime config size is outside the safe bound")
        chunks: list[bytes] = []
        remaining = MAX_RUNTIME_CONFIG_BYTES + 1
        while remaining > 0:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        payload = b"".join(chunks)
        if len(payload) != metadata.st_size or len(payload) > MAX_RUNTIME_CONFIG_BYTES:
            raise RuntimeConfigActivationError("runtime config changed while it was read")
        after = os.fstat(descriptor)
        if _fingerprint(metadata) != _fingerprint(after):
            raise RuntimeConfigActivationError("runtime config changed while it was read")
    except OSError as exc:
        raise RuntimeConfigActivationError("runtime config cannot be read safely") from exc
    finally:
        os.close(descriptor)

    return CapturedRuntimeConfig(
        source_path=source,
        payload=payload,
        sha256=hashlib.sha256(payload).hexdigest(),
        mode=stat.S_IMODE(metadata.st_mode),
    )


@contextmanager
def staged_at_active_location(
    captured: CapturedRuntimeConfig,
    *,
    active_path: Path,
) -> Iterator[Path]:
    """Expose captured bytes beside the active file for relative-path validation."""

    active = _absolute(active_path)
    _require_safe_directory(active.parent)
    descriptor = -1
    staged: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(
            prefix=f".{active.name}.validate-",
            suffix=".yaml",
            dir=active.parent,
        )
        staged = Path(name)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(captured.payload)
            stream.flush()
            os.fsync(stream.fileno())
        yield staged
    except OSError as exc:
        raise RuntimeConfigActivationError(
            "runtime config validation snapshot cannot be created"
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if staged is not None:
            try:
                staged.unlink(missing_ok=True)
            except OSError:
                pass


def install_captured_config(
    active_path: Path,
    candidate: CapturedRuntimeConfig,
    *,
    expected_active_sha256: str,
) -> str:
    """Atomically replace active YAML, fsync it and its directory, then reread."""

    active = _absolute(active_path)
    _require_safe_directory(active.parent)
    current = capture_regular_config(active)
    if current.sha256 != expected_active_sha256:
        raise RuntimeConfigActivationError(
            "active runtime config changed after the sender lease was selected"
        )

    descriptor = -1
    temporary: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(
            prefix=f".{active.name}.install-",
            suffix=".tmp",
            dir=active.parent,
        )
        temporary = Path(name)
        os.fchmod(descriptor, current.mode)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(candidate.payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, active)
        temporary = None
        _fsync_directory(active.parent)
    except OSError as exc:
        raise RuntimeConfigActivationError(
            "active runtime config durability cannot be proven"
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    installed = capture_regular_config(active)
    if installed.sha256 != candidate.sha256 or installed.payload != candidate.payload:
        raise RuntimeConfigActivationError("installed runtime config hash mismatch")
    return "sha256:" + installed.sha256


def _absolute(path: Path) -> Path:
    if not isinstance(path, Path):
        raise RuntimeConfigActivationError("runtime config path must be pathlib.Path")
    return Path(os.path.abspath(os.fspath(path)))


def _require_safe_directory(path: Path) -> None:
    try:
        resolved = path.resolve(strict=True)
        metadata = path.lstat()
    except OSError as exc:
        raise RuntimeConfigActivationError("active config directory is unavailable") from exc
    if resolved != path:
        raise RuntimeConfigActivationError(
            "runtime config directory symlinks are forbidden"
        )
    if not stat.S_ISDIR(metadata.st_mode):
        raise RuntimeConfigActivationError("active config parent must be a directory")


def _fingerprint(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

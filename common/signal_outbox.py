"""Durable SQLite outbox for exact Trade Signal v2 request bodies.

The module intentionally performs no HTTP.  ``claim_for_attempt`` is the
transport seam: it commits ``IN_FLIGHT`` and the attempt row before returning
the immutable body bytes to a caller that may then perform I/O.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, Iterator, Mapping

from common.signal_contract import (
    SignalContractError,
    SignalV2Envelope,
    format_timestamp,
    is_expired,
    parse_signal_v2,
    parse_timestamp,
)


OUTBOX_SCHEMA_VERSION = 1
PAYLOAD_CONFLICT = "idempotency_payload_conflict"
OUTBOX_STATE_INVALID = "signal_outbox_state_invalid"
OUTBOX_CORRUPT = "signal_outbox_corrupt"
OUTBOX_EXPIRED_UNSENT = "signal_expired"
OUTBOX_UNAVAILABLE = "signal_outbox_unavailable"


class OutboxStatus(str, Enum):
    PREPARED = "PREPARED"
    IN_FLIGHT = "IN_FLIGHT"
    UNRESOLVED = "UNRESOLVED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    EXPIRED_UNSENT = "EXPIRED_UNSENT"


class SignalOutboxError(RuntimeError):

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class PayloadBindingConflict(SignalOutboxError):

    def __init__(self, delivery_id: str) -> None:
        super().__init__(
            PAYLOAD_CONFLICT,
            f"deliveryId is already bound to a different exact body: {delivery_id}",
        )


class OutboxStateError(SignalOutboxError):

    def __init__(self, reason: str) -> None:
        super().__init__(OUTBOX_STATE_INVALID, reason)


class OutboxCorruptionError(SignalOutboxError):

    def __init__(self, reason: str) -> None:
        super().__init__(OUTBOX_CORRUPT, reason)


class OutboxExpiredUnsent(SignalOutboxError):

    def __init__(self, delivery_id: str) -> None:
        super().__init__(
            OUTBOX_EXPIRED_UNSENT,
            f"unsent delivery expired before transport: {delivery_id}",
        )


@dataclass(frozen=True, slots=True)
class OutboxEntry:
    delivery_id: str
    decision_id: str
    profile: str
    execution_mode: str
    market: str
    action: str
    body: bytes
    body_sha256: str
    decision_at: datetime
    expires_at: datetime
    status: OutboxStatus
    attempt_count: int
    created_at: datetime
    updated_at: datetime
    first_attempt_at: datetime | None
    last_attempt_at: datetime | None
    acknowledged_at: datetime | None
    receipt_code: str | None
    receipt_body: bytes | None
    receipt_sha256: str | None
    last_error_code: str | None
    last_error_reason: str | None


@dataclass(frozen=True, slots=True)
class OutboxDispatch:
    delivery_id: str
    attempt_number: int
    body: bytes
    body_sha256: str


@dataclass(frozen=True, slots=True)
class OutboxAttempt:
    delivery_id: str
    attempt_number: int
    started_at: datetime
    completed_at: datetime | None
    outcome: str
    error_code: str | None
    error_reason: str | None
    receipt_code: str | None
    receipt_body: bytes | None
    receipt_sha256: str | None


Clock = Callable[[], datetime]


class SignalOutbox:
    """One durable outbox database, safe to reopen from another process."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        clock: Clock | None = None,
        busy_timeout_seconds: float = 5.0,
    ) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._busy_timeout_ms = max(1, int(busy_timeout_seconds * 1000))
        self._initialize()

    def prepare(
        self,
        envelope: SignalV2Envelope,
        *,
        now: datetime | None = None,
    ) -> OutboxEntry:
        """Persist and bind an exact body before any transport is allowed."""

        parsed = self._validated_envelope(envelope)
        checked_now = self._now(now)
        now_text = format_timestamp(checked_now)
        initial_status = (
            OutboxStatus.EXPIRED_UNSENT
            if is_expired(parsed, checked_now)
            else OutboxStatus.PREPARED
        )
        payload = parsed.payload

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM signal_outbox WHERE delivery_id = ?",
                (parsed.delivery_id,),
            ).fetchone()
            if existing is not None:
                self._assert_same_binding(existing, parsed)
                if (
                    existing["status"] == OutboxStatus.PREPARED.value
                    and is_expired(parsed, checked_now)
                ):
                    connection.execute(
                        """
                        UPDATE signal_outbox
                           SET status = ?, updated_at = ?
                         WHERE delivery_id = ? AND status = ?
                        """,
                        (
                            OutboxStatus.EXPIRED_UNSENT.value,
                            now_text,
                            parsed.delivery_id,
                            OutboxStatus.PREPARED.value,
                        ),
                    )
                connection.commit()
                return self.get(parsed.delivery_id)

            connection.execute(
                """
                INSERT INTO signal_outbox (
                    schema_version, delivery_id, decision_id, profile,
                    execution_mode, market, action, body, body_sha256,
                    decision_at, expires_at, status, attempt_count,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    OUTBOX_SCHEMA_VERSION,
                    parsed.delivery_id,
                    parsed.decision_id,
                    payload["profile"],
                    payload["executionMode"],
                    payload["market"],
                    payload["action"],
                    sqlite3.Binary(parsed.body),
                    parsed.request_body_sha256,
                    payload["decisionAt"],
                    payload["expiresAt"],
                    initial_status.value,
                    now_text,
                    now_text,
                ),
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        return self.get(parsed.delivery_id)

    @contextmanager
    def delivery_lock(self, delivery_id: str) -> Iterator[None]:
        """Serialize one delivery across processes for recovery through receipt persistence.

        Callers that also need a market execution lock must acquire this delivery
        lock first, then the market lock.  The stable ordering prevents cycles.
        """

        _require_non_blank(delivery_id, "delivery_id")
        lock_directory = self.database_path.parent / f".{self.database_path.name}.locks"
        lock_name = hashlib.sha256(delivery_id.encode("utf-8")).hexdigest() + ".lock"
        lock_path = lock_directory / lock_name
        try:
            lock_directory.mkdir(parents=True, exist_ok=True)
            lock_file = lock_path.open("a+b")
        except OSError as exc:
            raise SignalOutboxError(
                OUTBOX_UNAVAILABLE,
                "delivery lock is unavailable",
            ) from exc
        try:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                raise SignalOutboxError(
                    OUTBOX_UNAVAILABLE,
                    "delivery lock is unavailable",
                ) from exc
            try:
                yield
            finally:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                except OSError:
                    # Closing the descriptor releases the process lock; do not
                    # mask a typed transport/outbox result during unwinding.
                    pass
        finally:
            lock_file.close()

    def recover_delivery(
        self,
        delivery_id: str,
        *,
        now: datetime | None = None,
    ) -> OutboxEntry:
        """Recover only the caller-locked delivery; never scan unrelated rows."""

        checked_now = self._now(now)
        now_text = format_timestamp(checked_now)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            entry = self._entry_from_row(self._required_row(connection, delivery_id))
            if entry.status is OutboxStatus.IN_FLIGHT:
                connection.execute(
                    """
                    UPDATE signal_outbox
                       SET status = ?, updated_at = ?, last_error_code = ?,
                           last_error_reason = ?
                     WHERE delivery_id = ?
                    """,
                    (
                        OutboxStatus.UNRESOLVED.value,
                        now_text,
                        "process_restarted",
                        "process restarted while delivery was in flight",
                        entry.delivery_id,
                    ),
                )
                self._finish_attempt(
                    connection,
                    entry.delivery_id,
                    entry.attempt_count,
                    completed_at=now_text,
                    outcome=OutboxStatus.UNRESOLVED.value,
                    error_code="process_restarted",
                    error_reason="process restarted while delivery was in flight",
                )
            elif entry.status is OutboxStatus.PREPARED and is_expired(
                parse_signal_v2(entry.body),
                checked_now,
            ):
                connection.execute(
                    """
                    UPDATE signal_outbox
                       SET status = ?, updated_at = ?
                     WHERE delivery_id = ?
                    """,
                    (
                        OutboxStatus.EXPIRED_UNSENT.value,
                        now_text,
                        entry.delivery_id,
                    ),
                )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        return self.get(delivery_id)

    def claim_for_attempt(
        self,
        delivery_id: str,
        *,
        now: datetime | None = None,
    ) -> OutboxDispatch:
        """Commit an attempt before returning bytes to the HTTP caller."""

        checked_now = self._now(now)
        now_text = format_timestamp(checked_now)
        expired_unsent = False
        dispatch: OutboxDispatch | None = None

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = self._required_row(connection, delivery_id)
            entry = self._entry_from_row(row)
            if entry.status is OutboxStatus.EXPIRED_UNSENT:
                connection.commit()
                expired_unsent = True
            elif entry.status is OutboxStatus.PREPARED and is_expired(
                parse_signal_v2(entry.body), checked_now
            ):
                connection.execute(
                    """
                    UPDATE signal_outbox
                       SET status = ?, updated_at = ?
                     WHERE delivery_id = ?
                    """,
                    (OutboxStatus.EXPIRED_UNSENT.value, now_text, delivery_id),
                )
                connection.commit()
                expired_unsent = True
            elif entry.status not in {OutboxStatus.PREPARED, OutboxStatus.UNRESOLVED}:
                raise OutboxStateError(
                    f"delivery cannot start an attempt from {entry.status.value}"
                )
            else:
                attempt_number = entry.attempt_count + 1
                first_attempt = (
                    now_text if entry.first_attempt_at is None else format_timestamp(entry.first_attempt_at)
                )
                connection.execute(
                    """
                    UPDATE signal_outbox
                       SET status = ?, attempt_count = ?, first_attempt_at = ?,
                           last_attempt_at = ?, updated_at = ?,
                           last_error_code = NULL, last_error_reason = NULL
                     WHERE delivery_id = ?
                    """,
                    (
                        OutboxStatus.IN_FLIGHT.value,
                        attempt_number,
                        first_attempt,
                        now_text,
                        now_text,
                        delivery_id,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO signal_outbox_attempts (
                        delivery_id, attempt_number, started_at, outcome
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (delivery_id, attempt_number, now_text, OutboxStatus.IN_FLIGHT.value),
                )
                connection.commit()
                dispatch = OutboxDispatch(
                    delivery_id=delivery_id,
                    attempt_number=attempt_number,
                    body=entry.body,
                    body_sha256=entry.body_sha256,
                )
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

        if expired_unsent:
            raise OutboxExpiredUnsent(delivery_id)
        if dispatch is None:
            raise OutboxStateError("attempt was not durably claimed")
        return dispatch

    def record_unresolved(
        self,
        delivery_id: str,
        attempt_number: int,
        *,
        error_code: str,
        error_reason: str,
        now: datetime | None = None,
    ) -> OutboxEntry:
        checked_now = self._now(now)
        now_text = format_timestamp(checked_now)
        _require_non_blank(error_code, "error_code")
        _require_non_blank(error_reason, "error_reason")

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            entry = self._entry_from_row(self._required_row(connection, delivery_id))
            self._assert_current_attempt(entry, attempt_number)
            if entry.status is not OutboxStatus.IN_FLIGHT:
                raise OutboxStateError("only an IN_FLIGHT delivery can become UNRESOLVED")
            connection.execute(
                """
                UPDATE signal_outbox
                   SET status = ?, updated_at = ?, last_error_code = ?,
                       last_error_reason = ?
                 WHERE delivery_id = ?
                """,
                (
                    OutboxStatus.UNRESOLVED.value,
                    now_text,
                    error_code,
                    error_reason,
                    delivery_id,
                ),
            )
            self._finish_attempt(
                connection,
                delivery_id,
                attempt_number,
                completed_at=now_text,
                outcome=OutboxStatus.UNRESOLVED.value,
                error_code=error_code,
                error_reason=error_reason,
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        return self.get(delivery_id)

    def acknowledge(
        self,
        delivery_id: str,
        attempt_number: int,
        *,
        receipt_code: str,
        receipt: Mapping[str, object] | bytes | str,
        now: datetime | None = None,
    ) -> OutboxEntry:
        """Durably record a terminal typed receipt and close the delivery."""

        checked_now = self._now(now)
        now_text = format_timestamp(checked_now)
        _require_non_blank(receipt_code, "receipt_code")
        receipt_body = _receipt_bytes(receipt)
        receipt_sha256 = hashlib.sha256(receipt_body).hexdigest()

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            entry = self._entry_from_row(self._required_row(connection, delivery_id))
            self._assert_current_attempt(entry, attempt_number)
            if entry.status not in {OutboxStatus.IN_FLIGHT, OutboxStatus.UNRESOLVED}:
                raise OutboxStateError(
                    "only an attempted delivery can be ACKNOWLEDGED"
                )
            connection.execute(
                """
                UPDATE signal_outbox
                   SET status = ?, updated_at = ?, acknowledged_at = ?,
                       receipt_code = ?, receipt_body = ?, receipt_sha256 = ?,
                       last_error_code = NULL, last_error_reason = NULL
                 WHERE delivery_id = ?
                """,
                (
                    OutboxStatus.ACKNOWLEDGED.value,
                    now_text,
                    now_text,
                    receipt_code,
                    sqlite3.Binary(receipt_body),
                    receipt_sha256,
                    delivery_id,
                ),
            )
            self._finish_attempt(
                connection,
                delivery_id,
                attempt_number,
                completed_at=now_text,
                outcome=OutboxStatus.ACKNOWLEDGED.value,
                receipt_code=receipt_code,
                receipt_body=receipt_body,
                receipt_sha256=receipt_sha256,
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        return self.get(delivery_id)

    def recover_pending(self, *, now: datetime | None = None) -> tuple[OutboxEntry, ...]:
        """Recover a crashed process without treating attempted expiry as no-send."""

        checked_now = self._now(now)
        now_text = format_timestamp(checked_now)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT * FROM signal_outbox
                 WHERE status IN (?, ?)
                 ORDER BY created_at, delivery_id
                """,
                (OutboxStatus.PREPARED.value, OutboxStatus.IN_FLIGHT.value),
            ).fetchall()
            for row in rows:
                entry = self._entry_from_row(row)
                if entry.status is OutboxStatus.IN_FLIGHT:
                    connection.execute(
                        """
                        UPDATE signal_outbox
                           SET status = ?, updated_at = ?, last_error_code = ?,
                               last_error_reason = ?
                         WHERE delivery_id = ?
                        """,
                        (
                            OutboxStatus.UNRESOLVED.value,
                            now_text,
                            "process_restarted",
                            "process restarted while delivery was in flight",
                            entry.delivery_id,
                        ),
                    )
                    self._finish_attempt(
                        connection,
                        entry.delivery_id,
                        entry.attempt_count,
                        completed_at=now_text,
                        outcome=OutboxStatus.UNRESOLVED.value,
                        error_code="process_restarted",
                        error_reason="process restarted while delivery was in flight",
                    )
                elif is_expired(parse_signal_v2(entry.body), checked_now):
                    connection.execute(
                        """
                        UPDATE signal_outbox
                           SET status = ?, updated_at = ?
                         WHERE delivery_id = ?
                        """,
                        (
                            OutboxStatus.EXPIRED_UNSENT.value,
                            now_text,
                            entry.delivery_id,
                        ),
                    )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        return self.list_pending()

    def expire_unsent(self, *, now: datetime | None = None) -> tuple[OutboxEntry, ...]:
        """Expire PREPARED rows only; attempted rows must remain reconcilable."""

        self.recover_pending(now=now)
        return self.list_by_status(OutboxStatus.EXPIRED_UNSENT)

    def get(self, delivery_id: str) -> OutboxEntry:
        connection = self._connect()
        try:
            return self._entry_from_row(self._required_row(connection, delivery_id))
        finally:
            connection.close()

    def list_pending(self) -> tuple[OutboxEntry, ...]:
        return self._list_where(
            "status IN (?, ?, ?)",
            (
                OutboxStatus.PREPARED.value,
                OutboxStatus.IN_FLIGHT.value,
                OutboxStatus.UNRESOLVED.value,
            ),
        )

    def list_by_status(self, status: OutboxStatus) -> tuple[OutboxEntry, ...]:
        return self._list_where("status = ?", (status.value,))

    def list_attempts(self, delivery_id: str) -> tuple[OutboxAttempt, ...]:
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM signal_outbox_attempts
                 WHERE delivery_id = ?
                 ORDER BY attempt_number
                """,
                (delivery_id,),
            ).fetchall()
            return tuple(self._attempt_from_row(row) for row in rows)
        finally:
            connection.close()

    def database_pragmas(self) -> dict[str, object]:
        connection = self._connect()
        try:
            return {
                "journal_mode": connection.execute("PRAGMA journal_mode").fetchone()[0],
                "synchronous": connection.execute("PRAGMA synchronous").fetchone()[0],
                "foreign_keys": connection.execute("PRAGMA foreign_keys").fetchone()[0],
                "user_version": connection.execute("PRAGMA user_version").fetchone()[0],
            }
        finally:
            connection.close()

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS signal_outbox (
                    schema_version INTEGER NOT NULL,
                    delivery_id TEXT PRIMARY KEY,
                    decision_id TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    execution_mode TEXT NOT NULL,
                    market TEXT NOT NULL,
                    action TEXT NOT NULL,
                    body BLOB NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    decision_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN (
                        'PREPARED', 'IN_FLIGHT', 'UNRESOLVED',
                        'ACKNOWLEDGED', 'EXPIRED_UNSENT'
                    )),
                    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    first_attempt_at TEXT,
                    last_attempt_at TEXT,
                    acknowledged_at TEXT,
                    receipt_code TEXT,
                    receipt_body BLOB,
                    receipt_sha256 TEXT,
                    last_error_code TEXT,
                    last_error_reason TEXT
                );

                CREATE TABLE IF NOT EXISTS signal_outbox_attempts (
                    delivery_id TEXT NOT NULL,
                    attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
                    started_at TEXT NOT NULL,
                    completed_at TEXT,
                    outcome TEXT NOT NULL,
                    error_code TEXT,
                    error_reason TEXT,
                    receipt_code TEXT,
                    receipt_body BLOB,
                    receipt_sha256 TEXT,
                    PRIMARY KEY (delivery_id, attempt_number),
                    FOREIGN KEY (delivery_id) REFERENCES signal_outbox(delivery_id)
                );

                CREATE INDEX IF NOT EXISTS idx_signal_outbox_status_created
                    ON signal_outbox(status, created_at, delivery_id);
                """
            )
            connection.execute(f"PRAGMA user_version = {OUTBOX_SCHEMA_VERSION}")
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=self._busy_timeout_ms / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _validated_envelope(self, envelope: SignalV2Envelope) -> SignalV2Envelope:
        if not isinstance(envelope, SignalV2Envelope):
            raise OutboxStateError("prepare requires a validated SignalV2Envelope")
        try:
            parsed = parse_signal_v2(envelope.body)
        except SignalContractError as exc:
            raise OutboxStateError(f"signal body is invalid: {exc.code}") from exc
        if (
            envelope.delivery_id != parsed.delivery_id
            or envelope.decision_id != parsed.decision_id
            or envelope.request_body_sha256 != parsed.request_body_sha256
        ):
            raise OutboxCorruptionError("envelope metadata does not match exact body")
        return parsed

    def _assert_same_binding(self, row: sqlite3.Row, envelope: SignalV2Envelope) -> None:
        stored_body = bytes(row["body"])
        if (
            row["body_sha256"] != envelope.request_body_sha256
            or stored_body != envelope.body
        ):
            raise PayloadBindingConflict(envelope.delivery_id)

    def _entry_from_row(self, row: sqlite3.Row) -> OutboxEntry:
        try:
            if type(row["schema_version"]) is not int or row["schema_version"] != OUTBOX_SCHEMA_VERSION:
                raise OutboxCorruptionError("outbox schema version is unsupported")
            body = bytes(row["body"])
            body_sha256 = hashlib.sha256(body).hexdigest()
            if row["body_sha256"] != body_sha256:
                raise OutboxCorruptionError("stored exact body digest does not match body")
            envelope = parse_signal_v2(body)
            if (
                row["delivery_id"] != envelope.delivery_id
                or row["decision_id"] != envelope.decision_id
                or row["profile"] != envelope.payload["profile"]
                or row["execution_mode"] != envelope.payload["executionMode"]
                or row["market"] != envelope.payload["market"]
                or row["action"] != envelope.payload["action"]
                or row["decision_at"] != envelope.payload["decisionAt"]
                or row["expires_at"] != envelope.payload["expiresAt"]
            ):
                raise OutboxCorruptionError("stored columns do not match exact body")
            status = OutboxStatus(row["status"])
            receipt_body = _optional_bytes(row["receipt_body"])
            receipt_sha256 = row["receipt_sha256"]
            if receipt_body is not None:
                if receipt_sha256 != hashlib.sha256(receipt_body).hexdigest():
                    raise OutboxCorruptionError("stored receipt digest does not match receipt")
            elif receipt_sha256 is not None:
                raise OutboxCorruptionError("receipt digest exists without receipt body")
            return OutboxEntry(
                delivery_id=row["delivery_id"],
                decision_id=row["decision_id"],
                profile=row["profile"],
                execution_mode=row["execution_mode"],
                market=row["market"],
                action=row["action"],
                body=body,
                body_sha256=body_sha256,
                decision_at=parse_timestamp(row["decision_at"], "decision_at"),
                expires_at=parse_timestamp(row["expires_at"], "expires_at"),
                status=status,
                attempt_count=row["attempt_count"],
                created_at=parse_timestamp(row["created_at"], "created_at"),
                updated_at=parse_timestamp(row["updated_at"], "updated_at"),
                first_attempt_at=_optional_timestamp(row["first_attempt_at"]),
                last_attempt_at=_optional_timestamp(row["last_attempt_at"]),
                acknowledged_at=_optional_timestamp(row["acknowledged_at"]),
                receipt_code=row["receipt_code"],
                receipt_body=receipt_body,
                receipt_sha256=receipt_sha256,
                last_error_code=row["last_error_code"],
                last_error_reason=row["last_error_reason"],
            )
        except OutboxCorruptionError:
            raise
        except (KeyError, ValueError, TypeError, SignalContractError) as exc:
            raise OutboxCorruptionError("stored outbox row is invalid") from exc

    def _attempt_from_row(self, row: sqlite3.Row) -> OutboxAttempt:
        receipt_body = _optional_bytes(row["receipt_body"])
        receipt_sha256 = row["receipt_sha256"]
        if receipt_body is not None and receipt_sha256 != hashlib.sha256(receipt_body).hexdigest():
            raise OutboxCorruptionError("attempt receipt digest does not match receipt")
        return OutboxAttempt(
            delivery_id=row["delivery_id"],
            attempt_number=row["attempt_number"],
            started_at=parse_timestamp(row["started_at"], "started_at"),
            completed_at=_optional_timestamp(row["completed_at"]),
            outcome=row["outcome"],
            error_code=row["error_code"],
            error_reason=row["error_reason"],
            receipt_code=row["receipt_code"],
            receipt_body=receipt_body,
            receipt_sha256=receipt_sha256,
        )

    def _required_row(self, connection: sqlite3.Connection, delivery_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM signal_outbox WHERE delivery_id = ?",
            (delivery_id,),
        ).fetchone()
        if row is None:
            raise OutboxStateError(f"delivery is not prepared: {delivery_id}")
        return row

    @staticmethod
    def _assert_current_attempt(entry: OutboxEntry, attempt_number: int) -> None:
        if type(attempt_number) is not int or attempt_number <= 0:
            raise OutboxStateError("attempt number must be a positive integer")
        if attempt_number != entry.attempt_count:
            raise OutboxStateError("attempt number is stale or does not exist")

    @staticmethod
    def _finish_attempt(
        connection: sqlite3.Connection,
        delivery_id: str,
        attempt_number: int,
        *,
        completed_at: str,
        outcome: str,
        error_code: str | None = None,
        error_reason: str | None = None,
        receipt_code: str | None = None,
        receipt_body: bytes | None = None,
        receipt_sha256: str | None = None,
    ) -> None:
        cursor = connection.execute(
            """
            UPDATE signal_outbox_attempts
               SET completed_at = ?, outcome = ?, error_code = ?,
                   error_reason = ?, receipt_code = ?, receipt_body = ?,
                   receipt_sha256 = ?
             WHERE delivery_id = ? AND attempt_number = ?
               AND completed_at IS NULL
            """,
            (
                completed_at,
                outcome,
                error_code,
                error_reason,
                receipt_code,
                None if receipt_body is None else sqlite3.Binary(receipt_body),
                receipt_sha256,
                delivery_id,
                attempt_number,
            ),
        )
        if cursor.rowcount != 1:
            raise OutboxStateError("attempt is absent or already completed")

    def _list_where(self, clause: str, parameters: tuple[object, ...]) -> tuple[OutboxEntry, ...]:
        connection = self._connect()
        try:
            rows = connection.execute(
                f"SELECT * FROM signal_outbox WHERE {clause} ORDER BY created_at, delivery_id",
                parameters,
            ).fetchall()
            return tuple(self._entry_from_row(row) for row in rows)
        finally:
            connection.close()

    def _now(self, value: datetime | None) -> datetime:
        current = self._clock() if value is None else value
        if not isinstance(current, datetime) or current.tzinfo is None or current.utcoffset() is None:
            raise OutboxStateError("outbox clock must return a timezone-aware datetime")
        return current.astimezone(timezone.utc).replace(microsecond=0)


def _receipt_bytes(receipt: Mapping[str, object] | bytes | str) -> bytes:
    if isinstance(receipt, Mapping):
        try:
            return json.dumps(
                dict(receipt),
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise OutboxStateError("receipt is not JSON-compatible") from exc
    if isinstance(receipt, str):
        return receipt.encode("utf-8")
    if isinstance(receipt, bytes):
        return receipt
    raise OutboxStateError("receipt must be a mapping, text, or bytes")


def _optional_bytes(value: object) -> bytes | None:
    return None if value is None else bytes(value)  # type: ignore[arg-type]


def _optional_timestamp(value: object) -> datetime | None:
    return None if value is None else parse_timestamp(value, "stored timestamp")


def _require_non_blank(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise OutboxStateError(f"{field} must be non-blank text")

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import common.signal_sender_v2 as sender
from common.execution_guard import (
    ExecutionGuardError,
    ExecutionGuardStatus,
    ExecutionGuardStore,
)
from common.execution_result_client import (
    ExecutionResolution,
    ExecutionResult,
    ExecutionResultClient,
    recover_daemon_execution,
)
from common.signal_contract import build_signal_v2
from common.signal_outbox import OutboxStatus, SignalOutbox
from common.signal_receipt import CoreOrderStatus, ReceiptOutcome
from common.signal_sender_v2 import (
    recover_guarded_delivery_v2,
    deliver_signal_v2,
)


NOW = datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc)
CONFIG_DIGEST = "sha256:" + "b" * 64
SIGNAL_URL = "http://trade-core/api/signals"


class DaemonRecoveryBindingTest(unittest.TestCase):

    def test_configured_profile_and_mode_mismatch_perform_zero_http(self):
        for profile, mode in (
            ("other", "DRY_RUN"),
            (" test-btc", "DRY_RUN"),
            ("test-btc ", "DRY_RUN"),
            ("test-btc", "LIVE"),
            ("test-btc", "DRY_RUN "),
        ):
            with self.subTest(profile=profile, mode=mode):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    first, _ = _first_timeout(root)
                    signal_post = Mock()
                    with patch.object(ExecutionResultClient, "query") as query:
                        state = recover_daemon_execution(
                            "KRW-BTC",
                            signal_url=SIGNAL_URL,
                            profile=profile,
                            mode=mode,
                            signal_secret="test-secret",
                            query_secret="query-secret",
                            execution_state_dir=root / "state",
                            outbox_path=root / "outbox.sqlite3",
                            signal_http_post=signal_post,
                            now=NOW,
                        )

                    self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)
                    self.assertEqual(state.request_id, first.request_id)
                    signal_post.assert_not_called()
                    query.assert_not_called()
                    self.assertEqual(
                        SignalOutbox(root / "outbox.sqlite3")
                        .get(first.request_id)
                        .attempt_count,
                        1,
                    )

    def test_guard_and_outbox_binding_mutations_perform_zero_http(self):
        cases = (
            ("guard-profile", lambda root: _mutate_guard(root, profile="other")),
            ("guard-action", lambda root: _mutate_guard(root, action="SELL")),
            (
                "guard-decision",
                lambda root: _mutate_guard(root, decisionId="different-decision"),
            ),
            (
                "guard-body-hash",
                lambda root: _mutate_guard(root, requestBodySha256="f" * 64),
            ),
            (
                "outbox-market",
                lambda root: _mutate_outbox(root, "market", "KRW-ETH"),
            ),
            (
                "outbox-body",
                lambda root: _mutate_outbox(root, "body", b'{"tampered":true}'),
            ),
        )
        for name, mutate in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    _first_timeout(root)
                    mutate(root)
                    signal_post = Mock()
                    with patch.object(ExecutionResultClient, "query") as query:
                        state = recover_daemon_execution(
                            "KRW-BTC",
                            signal_url=SIGNAL_URL,
                            profile="test-btc",
                            mode="DRY_RUN",
                            signal_secret="test-secret",
                            query_secret="query-secret",
                            execution_state_dir=root / "state",
                            outbox_path=root / "outbox.sqlite3",
                            signal_http_post=signal_post,
                            now=NOW,
                        )

                    self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)
                    signal_post.assert_not_called()
                    query.assert_not_called()


    def test_noncanonical_guard_bindings_perform_zero_http(self):
        cases = (
            ("market", lambda value: value.lower()),
            ("profile", lambda value: f" {value}"),
            ("action", lambda value: value.lower()),
            ("mode", lambda value: value.lower()),
            ("decisionId", lambda value: f"{value} "),
            ("requestId", lambda value: f" {value}"),
            ("clientIdentifier", lambda value: f"{value} "),
            ("requestBodySha256", lambda value: f" {value}"),
            ("orderId", lambda value: " order-1"),
        )
        for field, mutate in cases:
            with self.subTest(field=field):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    _first_timeout(root)
                    _mutate_guard_value(root, field, mutate)
                    signal_post = Mock()
                    with patch.object(ExecutionResultClient, "query") as query:
                        with self.assertRaises(ExecutionGuardError):
                            recover_daemon_execution(
                                "KRW-BTC",
                                signal_url=SIGNAL_URL,
                                profile="test-btc",
                                mode="DRY_RUN",
                                signal_secret="test-secret",
                                query_secret="query-secret",
                                execution_state_dir=root / "state",
                                outbox_path=root / "outbox.sqlite3",
                                signal_http_post=signal_post,
                                now=NOW,
                            )

                    signal_post.assert_not_called()
                    query.assert_not_called()


class DaemonRecoveryOutcomeTest(unittest.TestCase):

    def test_acknowledged_receipt_restores_guard_without_http(self):
        for outcome in ("no_order", "filled"):
            with self.subTest(outcome=outcome):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    envelope = _envelope()
                    response = (
                        _core_no_order_payload(envelope.body)
                        if outcome == "no_order"
                        else _core_filled_payload(envelope.body)
                    )
                    _prepare_acknowledged(root, envelope, response)
                    post = Mock()

                    recovered = recover_guarded_delivery_v2(
                        "KRW-BTC",
                        SIGNAL_URL,
                        profile="test-btc",
                        execution_mode="DRY_RUN",
                        secret="test-secret",
                        http_post=post,
                        execution_state_dir=root / "state",
                        outbox_path=root / "outbox.sqlite3",
                        now=NOW,
                    )

                    expected = (
                        ExecutionGuardStatus.CLEAR
                        if outcome == "no_order"
                        else ExecutionGuardStatus.RESOLVED_FILLED
                    )
                    self.assertEqual(recovered.state.status, expected)
                    post.assert_not_called()
                    self.assertEqual(
                        SignalOutbox(root / "outbox.sqlite3")
                        .get(envelope.delivery_id)
                        .attempt_count,
                        1,
                    )

    def test_only_confirmed_no_order_or_no_fill_clears_after_retry(self):
        cases = (
            ("no_order", _core_no_order_payload, ExecutionGuardStatus.CLEAR),
            ("no_fill", _core_no_fill_payload, ExecutionGuardStatus.CLEAR),
            ("filled", _core_filled_payload, ExecutionGuardStatus.RESOLVED_FILLED),
            (
                "partial",
                _core_partial_payload,
                ExecutionGuardStatus.UNRESOLVED,
            ),
        )
        for name, payload_factory, expected in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    _, first_body = _first_timeout(root)
                    post = Mock(
                        side_effect=lambda *args, **kwargs: _FakeResponse(
                            200, payload_factory(kwargs["data"])
                        )
                    )

                    recovered = recover_guarded_delivery_v2(
                        "KRW-BTC",
                        SIGNAL_URL,
                        profile="test-btc",
                        execution_mode="DRY_RUN",
                        secret="test-secret",
                        http_post=post,
                        execution_state_dir=root / "state",
                        outbox_path=root / "outbox.sqlite3",
                        now=NOW,
                    )

                    self.assertEqual(post.call_args.kwargs["data"], first_body)
                    self.assertEqual(recovered.state.status, expected)

    def test_valid_unresolved_retry_uses_query_after_delivery_lock_is_released(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, first_body = _first_timeout(root)
            post = Mock(
                side_effect=lambda *args, **kwargs: _FakeResponse(
                    202,
                    _core_no_order_payload(
                        kwargs["data"],
                        code="idempotency_in_progress",
                    ),
                )
            )
            before = ExecutionGuardStore(root / "state").read("KRW-BTC")
            cancelled = _cancelled_result(before)

            with patch.object(
                ExecutionResultClient,
                "query",
                return_value=cancelled,
            ) as query:
                state = recover_daemon_execution(
                    "KRW-BTC",
                    signal_url=SIGNAL_URL,
                    profile="test-btc",
                    mode="DRY_RUN",
                    signal_secret="test-secret",
                    query_secret="query-secret",
                    execution_state_dir=root / "state",
                    outbox_path=root / "outbox.sqlite3",
                    signal_http_post=post,
                    now=NOW,
                )

            self.assertEqual(post.call_args.kwargs["data"], first_body)
            query.assert_called_once()
            self.assertEqual(state.status, ExecutionGuardStatus.CLEAR)


class DaemonRecoveryRaceTest(unittest.TestCase):

    def test_stale_retry_waiting_for_market_lock_cannot_send_after_clear(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, _ = _first_timeout(root)
            guard = ExecutionGuardStore(root / "state")
            signal_post = Mock()
            reached_binding = threading.Event()
            result: list[object] = []
            original = sender._recovery_binding_matches

            def observe_binding(*args, **kwargs):
                matched = original(*args, **kwargs)
                reached_binding.set()
                return matched

            with guard.market_lock("KRW-BTC"):
                with patch.object(
                    sender,
                    "_recovery_binding_matches",
                    side_effect=observe_binding,
                ):
                    thread = threading.Thread(
                        target=lambda: result.append(
                            recover_guarded_delivery_v2(
                                "KRW-BTC",
                                SIGNAL_URL,
                                profile="test-btc",
                                execution_mode="DRY_RUN",
                                secret="test-secret",
                                http_post=signal_post,
                                execution_state_dir=root / "state",
                                outbox_path=root / "outbox.sqlite3",
                                now=NOW,
                            )
                        )
                    )
                    thread.start()
                    self.assertTrue(reached_binding.wait(timeout=2))
                    current = guard.read("KRW-BTC")
                    cleared = guard.apply_reconciliation(_cancelled_result(current))
                    self.assertEqual(cleared.status, ExecutionGuardStatus.CLEAR)
                # Release the market lock only after the reconciler has cleared it.
            thread.join(timeout=2)

            self.assertFalse(thread.is_alive())
            signal_post.assert_not_called()
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].state.status, ExecutionGuardStatus.CLEAR)
            self.assertEqual(
                SignalOutbox(root / "outbox.sqlite3")
                .get(first.request_id)
                .attempt_count,
                1,
            )

    def test_stale_ack_restore_cannot_overwrite_reconciled_clear_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            envelope = _envelope()
            _prepare_acknowledged(
                root,
                envelope,
                _core_filled_payload(envelope.body),
            )
            guard = ExecutionGuardStore(root / "state")
            signal_post = Mock()
            reached_binding = threading.Event()
            result: list[object] = []
            original = sender._recovery_binding_matches

            def observe_binding(*args, **kwargs):
                matched = original(*args, **kwargs)
                reached_binding.set()
                return matched

            with guard.market_lock("KRW-BTC"):
                with patch.object(
                    sender,
                    "_recovery_binding_matches",
                    side_effect=observe_binding,
                ):
                    thread = threading.Thread(
                        target=lambda: result.append(
                            recover_guarded_delivery_v2(
                                "KRW-BTC",
                                SIGNAL_URL,
                                profile="test-btc",
                                execution_mode="DRY_RUN",
                                secret="test-secret",
                                http_post=signal_post,
                                execution_state_dir=root / "state",
                                outbox_path=root / "outbox.sqlite3",
                                now=NOW,
                            )
                        )
                    )
                    thread.start()
                    self.assertTrue(reached_binding.wait(timeout=2))
                    current = guard.read("KRW-BTC")
                    guard.apply_reconciliation(_cancelled_result(current))
            thread.join(timeout=2)

            self.assertFalse(thread.is_alive())
            signal_post.assert_not_called()
            self.assertEqual(guard.read("KRW-BTC").status, ExecutionGuardStatus.CLEAR)
            self.assertEqual(result[0].state.status, ExecutionGuardStatus.CLEAR)


def _first_timeout(root: Path):
    post = Mock(side_effect=requests.exceptions.Timeout("first daemon timeout"))
    receipt = _deliver(root, post)
    return receipt, post.call_args.kwargs["data"]


def _deliver(root: Path, post):
    return deliver_signal_v2(
        "KRW-BTC",
        "BUY",
        SIGNAL_URL,
        profile="test-btc",
        execution_mode="DRY_RUN",
        secret="test-secret",
        http_post=post,
        execution_state_dir=root / "state",
        outbox_path=root / "outbox.sqlite3",
        now=NOW,
        **_identity_args(),
    )


def _identity_args() -> dict[str, object]:
    return {
        "strategy_id": "avg_rsi",
        "strategy_version": "2.0.0",
        "config_digest": CONFIG_DIGEST,
        "timeframe": "minutes/5",
        "closed_candle_at": "2026-07-23T00:00:00Z",
        "decision_at": "2026-07-23T00:00:20Z",
        "expires_at": "2026-07-23T00:04:59Z",
        "reason_code": "entry_signal",
    }


def _envelope():
    return build_signal_v2(
        profile="test-btc",
        execution_mode="DRY_RUN",
        market="KRW-BTC",
        action="BUY",
        **_identity_args(),
    )


def _prepare_acknowledged(root: Path, envelope, response: dict) -> None:
    outbox = SignalOutbox(root / "outbox.sqlite3", clock=lambda: NOW)
    outbox.prepare(envelope, now=NOW)
    dispatch = outbox.claim_for_attempt(envelope.delivery_id, now=NOW)
    guard = ExecutionGuardStore(root / "state")
    with guard.market_lock("KRW-BTC"):
        guard.mark_submitting(
            market="KRW-BTC",
            action="BUY",
            decision_id=envelope.decision_id,
            request_id=envelope.delivery_id,
            request_body_sha256=envelope.request_body_sha256,
            profile="test-btc",
            mode="DRY_RUN",
        )
    outbox.acknowledge(
        envelope.delivery_id,
        dispatch.attempt_number,
        receipt_code=response["code"],
        receipt={"httpStatus": 200, "response": response},
        now=NOW,
    )


def _mutate_guard(root: Path, **changes) -> None:
    guard = ExecutionGuardStore(root / "state")
    path = guard.state_path("KRW-BTC")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.update(changes)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _mutate_guard_value(root: Path, field: str, mutate) -> None:
    guard = ExecutionGuardStore(root / "state")
    path = guard.state_path("KRW-BTC")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload[field] = mutate(payload[field])
    path.write_text(json.dumps(payload), encoding="utf-8")


def _mutate_outbox(root: Path, column: str, value: object) -> None:
    if column not in {"market", "body"}:
        raise AssertionError(column)
    connection = sqlite3.connect(root / "outbox.sqlite3")
    try:
        connection.execute(
            f"UPDATE signal_outbox SET {column} = ?",
            (sqlite3.Binary(value) if isinstance(value, bytes) else value,),
        )
        connection.commit()
    finally:
        connection.close()


def _correlation(body: bytes) -> dict[str, object]:
    import hashlib

    payload = json.loads(body)
    return {
        "decisionId": payload["decisionId"],
        "deliveryId": payload["deliveryId"],
        "correlationId": payload["deliveryId"],
        "requestBodySha256": hashlib.sha256(body).hexdigest(),
    }


def _core_no_order_payload(body: bytes, *, code: str = "risk_rejected") -> dict:
    return {
        "schemaVersion": 2,
        "executed": False,
        "submittedNow": False,
        "replayed": False,
        "reconciliationRequired": code == "idempotency_in_progress",
        **_correlation(body),
        "orderId": None,
        "side": None,
        "status": None,
        "dryRun": None,
        "reason": "safe reason",
        "code": code,
    }


def _core_no_fill_payload(body: bytes) -> dict:
    return {
        "schemaVersion": 2,
        "executed": False,
        "submittedNow": False,
        "replayed": False,
        "reconciliationRequired": False,
        **_correlation(body),
        "orderId": "order-1",
        "side": "BUY",
        "status": "CANCELLED",
        "dryRun": True,
        "reason": "cancelled without fill",
        "code": "definite_submit_failure",
    }


def _core_filled_payload(body: bytes) -> dict:
    return {
        "schemaVersion": 2,
        "executed": True,
        "submittedNow": False,
        "replayed": True,
        "reconciliationRequired": False,
        **_correlation(body),
        "orderId": "order-1",
        "side": "BUY",
        "status": "FILLED",
        "dryRun": True,
        "reason": "order filled",
        "code": "order_executed",
    }


def _core_partial_payload(body: bytes) -> dict:
    return {
        "schemaVersion": 2,
        "executed": False,
        "submittedNow": False,
        "replayed": True,
        "reconciliationRequired": True,
        **_correlation(body),
        "orderId": "order-1",
        "side": "BUY",
        "status": "PARTIALLY_FILLED",
        "dryRun": True,
        "reason": "partial fill",
        "code": "existing_order",
    }


def _cancelled_result(state) -> ExecutionResult:
    return ExecutionResult(
        schema_version=1,
        profile="test-btc",
        market="KRW-BTC",
        mode="DRY_RUN",
        order_id=state.order_id or "order-1",
        side="BUY",
        client_identifier=state.client_identifier,
        decision_id=state.decision_id,
        status=CoreOrderStatus.CANCELLED,
        terminal=True,
        resolution=ExecutionResolution.RESOLVED,
        executed_volume=Decimal("0"),
        executed_amount=Decimal("0"),
        average_fill_price=None,
        remaining_volume=Decimal("0.0001"),
        source="EXCHANGE_RECONCILIATION",
        as_of="2026-07-23T00:01:00Z",
        reconciled_at="2026-07-23T00:01:00Z",
    )


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


if __name__ == "__main__":
    unittest.main()

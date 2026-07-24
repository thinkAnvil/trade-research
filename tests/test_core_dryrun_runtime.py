from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from common.execution_guard import ExecutionGuardStore
from common.position_snapshot_client import (
    PositionSnapshot,
    PositionState,
)
from common.signal_contract import build_signal_v2
from common.signal_outbox import OutboxStatus, SignalOutbox
from common.signal_receipt import ReceiptOutcome, SignalReceipt
from strategy_api.v1 import DecisionAction, ExecutionPosition
from trade_research.runtime import (
    CoreDryRunExecutionSnapshotPort,
    CoreDryRunGuardError,
    CoreDryRunStartupGuard,
    CoreSignalCommand,
    DurableCoreDryRunSignalPort,
    ExecutionMode,
    RuntimeScope,
    secret_from_environment,
)


NOW = datetime(2026, 7, 23, 2, 0, tzinfo=timezone.utc)
CLOSED_AT = NOW


class CoreDryRunStartupGuardTest(unittest.TestCase):

    def test_clear_empty_scope_and_fresh_flat_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            position = _PositionClient(_snapshot(PositionState.FLAT))
            guard = _startup_guard(root, position)

            result = guard.check()

            self.assertEqual(result.execution_state.status.value, "CLEAR")
            self.assertEqual(result.position.position_state, PositionState.FLAT)
            self.assertEqual(result.pending_delivery_ids, ())
            self.assertEqual(position.require_flat_calls, 1)
            self.assertTrue(
                ExecutionGuardStore(root / "execution").marker_path("KRW-BTC").exists()
            )

    def test_pending_scoped_outbox_blocks_before_position_query(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outbox = SignalOutbox(root / "outbox.sqlite3", clock=lambda: NOW)
            outbox.prepare(_envelope(), now=NOW)
            position = _PositionClient(_snapshot(PositionState.FLAT))

            with self.assertRaisesRegex(CoreDryRunGuardError, "pending delivery"):
                _startup_guard(root, position).check()

            self.assertEqual(position.require_flat_calls, 0)

    def test_pending_other_execution_scope_does_not_block_this_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outbox = SignalOutbox(root / "outbox.sqlite3", clock=lambda: NOW)
            outbox.prepare(_envelope(profile="other-profile"), now=NOW)
            position = _PositionClient(_snapshot(PositionState.FLAT))

            result = _startup_guard(root, position).check()

            self.assertEqual(result.execution_state.status.value, "CLEAR")
            self.assertEqual(position.require_flat_calls, 1)

            other = _envelope(profile="other-profile")
            self.assertIs(
                outbox.get(other.delivery_id).status,
                OutboxStatus.PREPARED,
            )

    def test_legacy_scoped_pending_blocks_even_when_managed_store_is_empty(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            legacy_outbox = SignalOutbox(
                root / "legacy-outbox.sqlite3",
                clock=lambda: NOW,
            )
            legacy_outbox.prepare(_envelope(), now=NOW)
            position = _PositionClient(_snapshot(PositionState.FLAT))

            with self.assertRaisesRegex(CoreDryRunGuardError, "legacy.*pending"):
                _startup_guard(root, position).check()

            self.assertEqual(position.require_flat_calls, 0)
            self.assertFalse((root / "execution").exists())

    def test_unresolved_guard_must_recover_to_clear_or_startup_stops(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = ExecutionGuardStore(root / "execution")
            store.ensure_initialized("KRW-BTC")
            state = store.mark_submitting(
                market="KRW-BTC",
                action="BUY",
                decision_id="dec-v2-" + "a" * 64,
                request_id="del-v2-" + "b" * 64,
                request_body_sha256="c" * 64,
                profile="paper-main",
                mode="DRY_RUN",
            )
            position = _PositionClient(_snapshot(PositionState.FLAT))

            with patch(
                "trade_research.runtime.core_dryrun.recover_daemon_execution",
                return_value=state,
            ) as recover:
                with self.assertRaisesRegex(CoreDryRunGuardError, "not CLEAR"):
                    _startup_guard(root, position).check()

            recover.assert_called_once()
            self.assertEqual(position.require_flat_calls, 0)

    def test_open_unknown_stale_or_query_failure_is_fail_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            failures = (
                RuntimeError("transport"),
                RuntimeError("OPEN"),
                RuntimeError("UNKNOWN"),
                RuntimeError("stale"),
            )
            for failure in failures:
                with self.subTest(failure=failure):
                    position = _PositionClient(failure)
                    with self.assertRaisesRegex(
                        CoreDryRunGuardError,
                        "fresh FLAT",
                    ):
                        _startup_guard(root, position).check()

    def test_endpoint_origin_service_id_and_secret_must_match(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = _PositionClient(_snapshot(PositionState.FLAT))
            cases = (
                _PositionClient(
                    _snapshot(PositionState.FLAT),
                    url="http://other:8080/api/position-snapshots/query",
                ),
                _PositionClient(
                    _snapshot(PositionState.FLAT),
                    service_id="other-service",
                ),
                _PositionClient(_snapshot(PositionState.FLAT), secret="other-secret"),
            )
            self.assertEqual(base.profile, "paper-main")
            for position in cases:
                with self.subTest(position=position):
                    with self.assertRaises(CoreDryRunGuardError):
                        _startup_guard(root, position)


class CoreDryRunExecutionSnapshotPortTest(unittest.TestCase):

    def test_rechecks_clear_guard_and_returns_fresh_open(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            position = _PositionClient(_snapshot(PositionState.OPEN))
            port = CoreDryRunExecutionSnapshotPort(
                scope=_scope(),
                position_client=position,
                position_max_age=timedelta(seconds=10),
                execution_state_dir=root,
                clock=lambda: NOW + timedelta(seconds=1),
            )

            snapshot = port.load_execution_snapshot(
                profile="paper-main",
                market="KRW-BTC",
                execution_mode=ExecutionMode.DRY_RUN,
                evaluated_at=NOW,
            )

            self.assertEqual(snapshot.position, ExecutionPosition.OPEN)
            self.assertEqual(snapshot.as_of, NOW)
            self.assertEqual(position.query_calls, 1)

    def test_unknown_stale_future_scope_or_unresolved_guard_blocks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cases = (
                (_snapshot(PositionState.UNKNOWN), NOW + timedelta(seconds=1)),
                (_snapshot(PositionState.FLAT, as_of=NOW - timedelta(seconds=11)), NOW),
                (_snapshot(PositionState.FLAT, as_of=NOW + timedelta(seconds=1)), NOW),
            )
            for snapshot, checked_at in cases:
                with self.subTest(snapshot=snapshot, checked_at=checked_at):
                    port = CoreDryRunExecutionSnapshotPort(
                        scope=_scope(),
                        position_client=_PositionClient(snapshot),
                        position_max_age=timedelta(seconds=10),
                        execution_state_dir=root,
                        clock=lambda: checked_at,
                    )
                    with self.assertRaises(CoreDryRunGuardError):
                        port.load_execution_snapshot(
                            profile="paper-main",
                            market="KRW-BTC",
                            execution_mode=ExecutionMode.DRY_RUN,
                            evaluated_at=NOW,
                        )

            port = CoreDryRunExecutionSnapshotPort(
                scope=_scope(),
                position_client=_PositionClient(_snapshot(PositionState.FLAT)),
                position_max_age=timedelta(seconds=10),
                execution_state_dir=root,
                clock=lambda: NOW,
            )
            with self.assertRaisesRegex(CoreDryRunGuardError, "scope"):
                port.load_execution_snapshot(
                    profile="other",
                    market="KRW-BTC",
                    execution_mode=ExecutionMode.DRY_RUN,
                    evaluated_at=NOW,
                )


class DurableCoreDryRunSignalPortTest(unittest.TestCase):

    @patch("trade_research.runtime.core_dryrun.deliver_signal_v2")
    def test_exact_command_delegates_to_existing_g2_sender(self, deliver):
        receipt = _receipt()
        deliver.return_value = receipt
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port = DurableCoreDryRunSignalPort(
                scope=_scope(),
                signal_url="http://core:8080/api/signals",
                secret="query-secret",
                position_client=_PositionClient(_snapshot(PositionState.FLAT)),
                position_max_age=timedelta(seconds=10),
                signal_expires_after=timedelta(seconds=30),
                execution_state_dir=root,
                outbox_path=root / "outbox.sqlite3",
                clock=lambda: NOW,
            )

            actual = port.deliver(_command())

            self.assertIs(actual, receipt)
            kwargs = deliver.call_args.kwargs
            self.assertEqual(kwargs["profile"], "paper-main")
            self.assertEqual(kwargs["execution_mode"], "DRY_RUN")
            self.assertEqual(kwargs["strategy_id"], "fixture_threshold")
            self.assertEqual(kwargs["expires_at"], NOW + timedelta(seconds=30))
            self.assertEqual(kwargs["now"], NOW)

    @patch("trade_research.runtime.core_dryrun.deliver_signal_v2")
    def test_position_freshness_uses_clock_sampled_after_query(self, deliver):
        receipt = _receipt()
        deliver.return_value = receipt
        query_completed_at = NOW + timedelta(seconds=5)
        delivery_started_at = query_completed_at + timedelta(seconds=1)
        ticks = iter((NOW, query_completed_at, delivery_started_at))
        position = _PositionClient(
            _snapshot(PositionState.FLAT, as_of=query_completed_at),
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port = _signal_port(root, position=position, clock=lambda: next(ticks))

            actual = port.deliver(_command())

        self.assertIs(actual, receipt)
        self.assertEqual(position.query_calls, 1)
        self.assertEqual(deliver.call_args.kwargs["now"], delivery_started_at)

    @patch("trade_research.runtime.core_dryrun.deliver_signal_v2")
    def test_delivery_gate_fail_closed_matrix_never_reaches_sender(self, deliver):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            nonclear_root = root / "guard-nonclear"
            ExecutionGuardStore(nonclear_root).mark_submitting(
                market="KRW-BTC",
                action="BUY",
                decision_id="dec-v2-" + "1" * 64,
                request_id="del-v2-" + "2" * 64,
                request_body_sha256="3" * 64,
                profile="paper-main",
                mode="DRY_RUN",
            )
            blocked_port = _signal_port(
                nonclear_root,
                position=_PositionClient(_snapshot(PositionState.FLAT)),
            )
            with self.subTest(case="execution guard is not CLEAR"):
                with self.assertRaises(CoreDryRunGuardError):
                    blocked_port.deliver(_command())
                deliver.assert_not_called()

            pending_root = root / "scoped-pending"
            SignalOutbox(
                pending_root / "outbox.sqlite3",
                clock=lambda: NOW,
            ).prepare(_envelope(), now=NOW)
            pending_port = _signal_port(
                pending_root,
                position=_PositionClient(_snapshot(PositionState.FLAT)),
            )
            with self.subTest(case="scoped outbox pending is not zero"):
                with self.assertRaises(CoreDryRunGuardError):
                    pending_port.deliver(_command())
                deliver.assert_not_called()

            position_cases = (
                (
                    "position query failure",
                    RuntimeError("position transport failed"),
                    _command(),
                ),
                (
                    "position UNKNOWN",
                    _snapshot(PositionState.UNKNOWN),
                    _command(),
                ),
                (
                    "position stale",
                    _snapshot(
                        PositionState.FLAT,
                        as_of=NOW - timedelta(seconds=11),
                    ),
                    _command(),
                ),
                (
                    "position future-dated",
                    _snapshot(
                        PositionState.FLAT,
                        as_of=NOW + timedelta(seconds=1),
                    ),
                    _command(),
                ),
                (
                    "Core reports an open order",
                    _snapshot(PositionState.FLAT, has_open_orders=True),
                    _command(),
                ),
                (
                    "BUY requires FLAT",
                    _snapshot(PositionState.OPEN),
                    _command(action=DecisionAction.BUY),
                ),
                (
                    "SELL requires OPEN",
                    _snapshot(PositionState.FLAT),
                    _command(action=DecisionAction.SELL),
                ),
            )
            for index, (case, result, command) in enumerate(position_cases):
                with self.subTest(case=case):
                    case_root = root / f"position-{index}"
                    port = _signal_port(
                        case_root,
                        position=_PositionClient(result),
                    )

                    with self.assertRaises(CoreDryRunGuardError):
                        port.deliver(command)

                    deliver.assert_not_called()

    @patch("trade_research.runtime.core_dryrun.deliver_signal_v2")
    def test_pending_other_execution_scope_is_preserved_and_does_not_block(
        self,
        deliver,
    ):
        deliver.return_value = _receipt()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outbox = SignalOutbox(root / "outbox.sqlite3", clock=lambda: NOW)
            other = _envelope(profile="other-profile")
            outbox.prepare(other, now=NOW)
            port = _signal_port(
                root,
                position=_PositionClient(_snapshot(PositionState.FLAT)),
            )

            port.deliver(_command())

            deliver.assert_called_once()
            self.assertIs(
                outbox.get(other.delivery_id).status,
                OutboxStatus.PREPARED,
            )

    @patch("trade_research.runtime.core_dryrun.deliver_signal_v2")
    def test_mismatched_command_never_reaches_sender(self, deliver):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port = DurableCoreDryRunSignalPort(
                scope=_scope(),
                signal_url="http://core:8080/api/signals",
                secret="query-secret",
                position_client=_PositionClient(_snapshot(PositionState.FLAT)),
                position_max_age=timedelta(seconds=10),
                signal_expires_after=timedelta(seconds=30),
                execution_state_dir=root,
                outbox_path=root / "outbox.sqlite3",
            )
            command = _command(profile="other")

            with self.assertRaisesRegex(CoreDryRunGuardError, "identity"):
                port.deliver(command)

            deliver.assert_not_called()

    def test_ack_rejects_anything_except_exact_confirmed_fill(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            port = DurableCoreDryRunSignalPort(
                scope=_scope(),
                signal_url="http://core:8080/api/signals",
                secret="query-secret",
                position_client=_PositionClient(_snapshot(PositionState.FLAT)),
                position_max_age=timedelta(seconds=10),
                signal_expires_after=timedelta(seconds=30),
                execution_state_dir=root,
                outbox_path=root / "outbox.sqlite3",
            )
            with self.assertRaises(CoreDryRunGuardError):
                port.acknowledge_state_commit(_receipt(ReceiptOutcome.BLOCKED))

    def test_secret_env_is_required_unpadded_and_never_defaulted(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(CoreDryRunGuardError):
                secret_from_environment("TRADECORE_SIGNAL_SECRET")
        with patch.dict(
            os.environ,
            {"TRADECORE_SIGNAL_SECRET": " secret"},
            clear=True,
        ):
            with self.assertRaises(CoreDryRunGuardError):
                secret_from_environment("TRADECORE_SIGNAL_SECRET")
        with patch.dict(
            os.environ,
            {"TRADECORE_SIGNAL_SECRET": "secret"},
            clear=True,
        ):
            self.assertEqual(
                secret_from_environment("TRADECORE_SIGNAL_SECRET"),
                "secret",
            )


class _PositionClient:

    def __init__(
        self,
        result,
        *,
        url="http://core:8080/api/position-snapshots/query",
        service_id="trade-research",
        secret="query-secret",
    ):
        self.profile = "paper-main"
        self.mode = "DRY_RUN"
        self.url = url
        self.service_id = service_id
        self.secret = secret
        self.result = result
        self.query_calls = 0
        self.require_flat_calls = 0

    def query(self, *, market):
        self.query_calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def require_flat(self, *, market, max_age, now=None):
        self.require_flat_calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _scope() -> RuntimeScope:
    return RuntimeScope(
        profile="paper-main",
        market="KRW-BTC",
        execution_mode=ExecutionMode.DRY_RUN,
        strategy_id="fixture_threshold",
        strategy_version="1.2.3",
        config_digest="sha256:" + "a" * 64,
        timeframe="minutes/5",
    )


def _snapshot(
    state: PositionState,
    *,
    as_of: datetime = NOW,
    has_open_orders: bool | None = None,
) -> PositionSnapshot:
    known = state is not PositionState.UNKNOWN
    total = Decimal("0") if known else None
    return PositionSnapshot(
        schema_version=1,
        profile="paper-main",
        market="KRW-BTC",
        mode="DRY_RUN",
        position_state=state,
        base_currency="BTC" if known else None,
        available_volume=total,
        locked_volume=total,
        total_volume=total,
        has_open_orders=(
            has_open_orders
            if has_open_orders is not None
            else (False if known else None)
        ),
        source="DRY_RUN_VIRTUAL_LEDGER",
        as_of=as_of,
        code=(
            "position_snapshot_available"
            if known
            else "position_ledger_unavailable"
        ),
    )


def _startup_guard(root: Path, position) -> CoreDryRunStartupGuard:
    return CoreDryRunStartupGuard(
        scope=_scope(),
        signal_url="http://core:8080/api/signals",
        service_id="trade-research",
        secret="query-secret",
        position_client=position,
        position_max_age=timedelta(seconds=10),
        execution_state_dir=root / "execution",
        outbox_path=root / "outbox.sqlite3",
        clock=lambda: NOW,
        legacy_execution_state_dir=root / "legacy-execution",
        legacy_outbox_path=root / "legacy-outbox.sqlite3",
    )


def _signal_port(
    root: Path,
    *,
    position,
    clock=lambda: NOW,
) -> DurableCoreDryRunSignalPort:
    return DurableCoreDryRunSignalPort(
        scope=_scope(),
        signal_url="http://core:8080/api/signals",
        secret="query-secret",
        position_client=position,
        position_max_age=timedelta(seconds=10),
        signal_expires_after=timedelta(seconds=30),
        execution_state_dir=root,
        outbox_path=root / "outbox.sqlite3",
        clock=clock,
    )


def _envelope(*, profile: str = "paper-main"):
    return build_signal_v2(
        profile=profile,
        execution_mode="DRY_RUN",
        market="KRW-BTC",
        action="BUY",
        strategy_id="fixture_threshold",
        strategy_version="1.2.3",
        config_digest="sha256:" + "a" * 64,
        timeframe="minutes/5",
        closed_candle_at=CLOSED_AT,
        decision_at=NOW,
        expires_at=NOW + timedelta(seconds=30),
        reason_code="fixture_buy",
    )


def _command(**changes) -> CoreSignalCommand:
    values = {
        "profile": "paper-main",
        "execution_mode": ExecutionMode.DRY_RUN,
        "market": "KRW-BTC",
        "action": DecisionAction.BUY,
        "strategy_id": "fixture_threshold",
        "strategy_version": "1.2.3",
        "config_digest": "sha256:" + "a" * 64,
        "timeframe": "minutes/5",
        "closed_candle_at": CLOSED_AT,
        "decision_at": NOW,
        "reason_code": "fixture_buy",
    }
    return CoreSignalCommand(**{**values, **changes})


def _receipt(outcome: ReceiptOutcome = ReceiptOutcome.CONFIRMED_FILLED):
    return SignalReceipt(
        receipt_schema_version=2,
        outcome=outcome,
        market="KRW-BTC",
        action="BUY",
        decision_id="dec-v2-" + "a" * 64,
        request_id="del-v2-" + "b" * 64,
        request_body_sha256="c" * 64,
        received_at=NOW,
        http_status=200,
    )


if __name__ == "__main__":
    unittest.main()

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

from common.execution_guard import (
    ExecutionGuardError,
    ExecutionGuardMismatchError,
    ExecutionGuardPhase,
    ExecutionGuardStatus,
    ExecutionGuardStore,
    MarketBlockedError,
)
from common.execution_result_client import (
    ExecutionQueryError,
    ExecutionResolution,
    ExecutionResult,
    ExecutionResultClient,
    ExecutionResultContractError,
    _signature,
    parse_execution_result,
    reconcile_unresolved_execution,
)
from common.signal_client import (
    EXECUTION_MODE_ENV,
    EXECUTION_PROFILE_ENV,
    SIGNAL_SECRET_ENV,
)
from tests.legacy_signal_client_test_adapter import (
    send_signal_v2_contract_test_adapter,
)
from common.signal_receipt import (
    CoreOrderStatus,
    CoreSignalResponse,
    ReceiptOutcome,
    SignalReceipt,
)
from trade_research.cli import main as cli_main


EXECUTION_ENV = {
    SIGNAL_SECRET_ENV: "signal-secret",
    EXECUTION_PROFILE_ENV: "test-btc",
    EXECUTION_MODE_ENV: "DRY_RUN",
}
REQUEST_1_CLIENT_IDENTIFIER = (
    "tc-19f1064b619d49d35392eac7261cd7266c720671"
)


class ExecutionResultContractTest(unittest.TestCase):

    def test_parse_terminal_filled_result_with_required_side(self):
        result = parse_execution_result(_payload())

        self.assertEqual(result.resolution, ExecutionResolution.RESOLVED)
        self.assertEqual(result.status, CoreOrderStatus.FILLED)
        self.assertEqual(result.side, "BUY")
        self.assertEqual(result.executed_amount, Decimal("5500.00000000"))
        self.assertEqual(
            result.average_fill_price,
            Decimal("55000000.00000000"),
        )

    def test_status_terminal_resolution_matrix_is_bidirectional(self):
        valid = (
            _payload(
                status="PENDING",
                terminal=False,
                resolution="UNRESOLVED",
                executed_volume="0",
                executed_amount="0",
                average_fill_price=None,
                remaining_volume="0.0001",
                source="CORE_LOCAL_PENDING",
            ),
            _payload(
                status="PARTIALLY_FILLED",
                terminal=False,
                resolution="UNRESOLVED",
                remaining_volume="0.00005",
            ),
            _payload(),
            _payload(
                status="CANCELLED_PARTIALLY_FILLED",
                terminal=True,
                resolution="RESOLVED_PARTIAL",
                remaining_volume="0.00005",
            ),
            _payload(
                status="CANCELLED",
                terminal=True,
                resolution="RESOLVED",
                executed_volume="0",
                executed_amount="0",
                average_fill_price=None,
                remaining_volume="0.0001",
            ),
            _payload(
                status="FAILED",
                terminal=True,
                resolution="RESOLVED",
                executed_volume="0",
                executed_amount="0",
                average_fill_price=None,
                remaining_volume="0.0001",
                source="CORE_CONFIRMED_FAILURE",
            ),
            _payload(
                status="FAILED",
                terminal=True,
                resolution="UNRESOLVED",
                executed_volume="0",
                executed_amount="0",
                average_fill_price=None,
                remaining_volume="0.0001",
                source="CORE_TIMEOUT",
            ),
        )
        for payload in valid:
            with self.subTest(status=payload["status"], resolution=payload["resolution"]):
                parse_execution_result(payload)

        contradictions = (
            {**_payload(), "terminal": False},
            {**_payload(), "resolution": "UNRESOLVED"},
            {
                **valid[0],
                "resolution": "RESOLVED",
            },
            {
                **valid[3],
                "resolution": "RESOLVED",
            },
            {
                **valid[5],
                "source": "CORE_TIMEOUT",
            },
            {
                **valid[6],
                "source": "CORE_CONFIRMED_FAILURE",
            },
        )
        for payload in contradictions:
            with self.subTest(payload=payload):
                with self.assertRaises(ExecutionResultContractError):
                    parse_execution_result(payload)

    def test_numeric_fields_reject_negative_nan_and_infinity(self):
        for field in (
            "executedVolume",
            "executedAmount",
            "averageFillPrice",
            "remainingVolume",
        ):
            for value in ("-1", "NaN", "Infinity", "-Infinity"):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ExecutionResultContractError):
                        parse_execution_result({**_payload(), field: value})

    def test_fill_shape_requires_exact_average_and_conservative_remaining(self):
        invalid = (
            _payload(average_fill_price="54999999.99999999"),
            _payload(
                status="PENDING",
                terminal=False,
                resolution="UNRESOLVED",
                remaining_volume="0.0001",
                source="CORE_LOCAL_PENDING",
            ),
            _payload(
                status="CANCELLED",
                terminal=True,
                resolution="RESOLVED",
                executed_volume="0",
                executed_amount="0",
                average_fill_price=None,
                remaining_volume=None,
            ),
            _payload(
                status="CANCELLED_PARTIALLY_FILLED",
                terminal=True,
                resolution="RESOLVED_PARTIAL",
                remaining_volume="0",
            ),
        )
        for payload in invalid:
            with self.subTest(status=payload["status"]):
                with self.assertRaises(ExecutionResultContractError):
                    parse_execution_result(payload)

    def test_timestamps_must_be_timezone_aware_iso(self):
        for field, value in (
            ("asOf", "2026-07-20T00:00:00"),
            ("asOf", "not-a-time"),
            ("reconciledAt", "2026-07-20T00:00:00"),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(ExecutionResultContractError):
                    parse_execution_result({**_payload(), field: value})

    def test_execution_result_field_set_is_exact(self):
        base = _payload()
        cases = (
            {key: value for key, value in base.items() if key != "reconciledAt"},
            {**base, "unknownField": "must-fail-closed"},
        )
        for payload in cases:
            with self.subTest(fields=tuple(payload)):
                with self.assertRaisesRegex(
                    ExecutionResultContractError,
                    "exact schema",
                ):
                    parse_execution_result(payload)

    def test_all_response_text_fields_reject_boundary_whitespace(self):
        fields = (
            "profile",
            "market",
            "mode",
            "orderId",
            "side",
            "clientIdentifier",
            "decisionId",
            "source",
            "asOf",
            "reconciledAt",
        )
        base = _payload()
        for field in fields:
            value = base[field]
            assert isinstance(value, str)
            for padded in (f" {value}", f"{value} "):
                with self.subTest(field=field, value=repr(padded)):
                    with self.assertRaisesRegex(
                        ExecutionResultContractError,
                        "leading or trailing whitespace",
                    ):
                        parse_execution_result({**base, field: padded})

    def test_optional_response_text_fields_preserve_explicit_null(self):
        result = parse_execution_result({
            **_payload(),
            "clientIdentifier": None,
            "decisionId": None,
            "reconciledAt": None,
        })

        self.assertIsNone(result.client_identifier)
        self.assertIsNone(result.decision_id)
        self.assertIsNone(result.reconciled_at)

    def test_response_mode_and_side_reject_noncanonical_case(self):
        for field, value in (("mode", "dry_run"), ("side", "buy")):
            with self.subTest(field=field):
                with self.assertRaises(ExecutionResultContractError):
                    parse_execution_result({**_payload(), field: value})


class ExecutionResultClientTest(unittest.TestCase):

    def test_hmac_fixed_known_vector(self):
        signature = _signature(
            "query-secret",
            "trade-research",
            "1784736000",
            "00112233445566778899aabbccddeeff",
            b'{"decisionId":"decision-1","market":"KRW-BTC"}',
        )

        self.assertEqual(
            signature,
            "f406d14a07d42cb7c7610c7bb5510936035c6d95d6b583adf936fc9ef17a64cb",
        )
        self.assertEqual(
            _signature(
                "fixed-secret",
                "trade-research",
                "1710000000",
                "nonce-001",
                b'{"schemaVersion":1}',
            ),
            "0de875f133f1c5538b3e54f54949fe3758d8fb6356700e2a795a7803fb6ad586",
        )

    def test_client_rejects_boundary_whitespace_in_secret(self):
        for secret in (" query-secret", "query-secret ", "\tquery-secret"):
            with self.subTest(secret=repr(secret)):
                with self.assertRaisesRegex(
                    ExecutionResultContractError,
                    "leading or trailing whitespace",
                ):
                    ExecutionResultClient(
                        url="http://trade-core/api/execution-results/query",
                        profile="test-btc",
                        mode="DRY_RUN",
                        service_id="trade-research",
                        secret=secret,
                    )

    @patch("common.execution_result_client.requests.post")
    def test_client_signs_exact_body_and_scope(self, post):
        post.return_value = _FakeResponse(200, _payload())
        client = _client()

        result = client.query(market="  krw-btc  ", decision_id="decision-1")

        self.assertEqual(result.order_id, "order-1")
        body = post.call_args.kwargs["data"]
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(
            headers["X-TradeCore-Signature"],
            _signature(
                "query-secret",
                headers["X-TradeCore-Service-Id"],
                headers["X-TradeCore-Timestamp"],
                headers["X-TradeCore-Nonce"],
                body,
            ),
        )
        sent = json.loads(body)
        self.assertEqual(sent["market"], "KRW-BTC")
        self.assertEqual(sent["decisionId"], "decision-1")
        self.assertEqual(sent["profile"], "test-btc")
        self.assertEqual(sent["mode"], "DRY_RUN")

    @patch("common.execution_result_client.requests.post")
    def test_scope_and_each_selector_mismatch_are_rejected(self, post):
        cases = (
            (
                {"profile": "other"},
                {"decision_id": "decision-1"},
            ),
            (
                {"market": "KRW-ETH"},
                {"decision_id": "decision-1"},
            ),
            (
                {"mode": "LIVE"},
                {"decision_id": "decision-1"},
            ),
            (
                {"decisionId": "other"},
                {"decision_id": "decision-1"},
            ),
            (
                {"clientIdentifier": "other"},
                {"client_identifier": "client-1"},
            ),
            (
                {"orderId": "other"},
                {"order_id": "order-1"},
            ),
        )
        for payload_changes, selector in cases:
            with self.subTest(payload_changes=payload_changes):
                post.return_value = _FakeResponse(
                    200,
                    {**_payload(), **payload_changes},
                )
                with self.assertRaises(ExecutionResultContractError):
                    _client().query(market="KRW-BTC", **selector)

    def test_selector_requires_exactly_one_non_blank_value(self):
        client = _client()
        with self.assertRaises(ValueError):
            client.query(market="KRW-BTC")
        with self.assertRaises(ValueError):
            client.query(market="KRW-BTC", decision_id="  ")
        with self.assertRaises(ValueError):
            client.query(
                market="KRW-BTC",
                decision_id="decision-1",
                order_id="order-1",
            )


class ExecutionReconciliationTest(unittest.TestCase):

    def test_reconcile_rejects_padded_secret_before_query(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            store = _unresolved_store(path)
            before = store.read("KRW-BTC")

            with patch.object(ExecutionResultClient, "query") as query:
                unchanged = reconcile_unresolved_execution(
                    "KRW-BTC",
                    profile="test-btc",
                    mode="DRY_RUN",
                    service_id="trade-research",
                    secret=" padded-secret ",
                    execution_state_dir=path,
                )

            query.assert_not_called()
            self.assertEqual(unchanged, before)

    def test_filled_is_known_but_blocks_until_strategy_state_ack(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _unresolved_store(Path(directory))

            state = store.apply_reconciliation(_result())

            self.assertEqual(state.status, ExecutionGuardStatus.RESOLVED_FILLED)
            self.assertEqual(
                state.phase,
                ExecutionGuardPhase.AWAITING_STATE_COMMIT,
            )
            self.assertEqual(state.executed_amount, "5500")
            with self.assertRaises(MarketBlockedError):
                ExecutionGuardStore(Path(directory)).assert_clear("KRW-BTC")

    def test_authoritative_zero_fill_cancel_and_failure_clear(self):
        cases = (
            _result(
                status=CoreOrderStatus.CANCELLED,
                resolution=ExecutionResolution.RESOLVED,
                executed_volume=Decimal("0"),
                executed_amount=Decimal("0"),
                average_fill_price=None,
                remaining_volume=Decimal("0.0001"),
                source="EXCHANGE_RECONCILIATION",
            ),
            _result(
                status=CoreOrderStatus.FAILED,
                resolution=ExecutionResolution.RESOLVED,
                executed_volume=Decimal("0"),
                executed_amount=Decimal("0"),
                average_fill_price=None,
                remaining_volume=Decimal("0.0001"),
                source="CORE_CONFIRMED_FAILURE",
            ),
        )
        for result in cases:
            with self.subTest(status=result.status):
                with tempfile.TemporaryDirectory() as directory:
                    store = _unresolved_store(Path(directory))
                    state = store.apply_reconciliation(result)
                    self.assertEqual(state.status, ExecutionGuardStatus.CLEAR)

    def test_terminal_partial_remains_blocked_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            store = _unresolved_store(path)
            partial = _result(
                status=CoreOrderStatus.CANCELLED_PARTIALLY_FILLED,
                resolution=ExecutionResolution.RESOLVED_PARTIAL,
                remaining_volume=Decimal("0.00005"),
            )

            state = store.apply_reconciliation(partial)
            reloaded = ExecutionGuardStore(path).read("KRW-BTC")

            self.assertEqual(state.status, ExecutionGuardStatus.RESOLVED_PARTIAL)
            self.assertEqual(reloaded.status, ExecutionGuardStatus.RESOLVED_PARTIAL)
            with self.assertRaises(MarketBlockedError):
                ExecutionGuardStore(path).assert_clear("KRW-BTC")

    def test_non_terminal_result_stays_unresolved(self):
        with tempfile.TemporaryDirectory() as directory:
            store = _unresolved_store(Path(directory))
            pending = _result(
                status=CoreOrderStatus.PENDING,
                resolution=ExecutionResolution.UNRESOLVED,
                terminal=False,
                executed_volume=Decimal("0"),
                executed_amount=Decimal("0"),
                average_fill_price=None,
                remaining_volume=Decimal("0.0001"),
                source="CORE_LOCAL_PENDING",
            )

            state = store.apply_reconciliation(pending)

            self.assertEqual(state.status, ExecutionGuardStatus.UNRESOLVED)
            self.assertEqual(state.error_code, "execution_still_unresolved")

    def test_side_scope_and_identifier_mismatch_preserve_state(self):
        changes = (
            {"side": "SELL"},
            {"profile": "other"},
            {"mode": "LIVE"},
            {"decision_id": "other"},
            {"client_identifier": "other"},
        )
        for change in changes:
            with self.subTest(change=change):
                with tempfile.TemporaryDirectory() as directory:
                    store = _unresolved_store(Path(directory))
                    before = store.read("KRW-BTC")
                    with self.assertRaises(ExecutionGuardMismatchError):
                        store.apply_reconciliation(replace(_result(), **change))
                    self.assertEqual(store.read("KRW-BTC"), before)

        with tempfile.TemporaryDirectory() as directory:
            store = _unresolved_store(Path(directory))
            before = store.read("KRW-BTC")
            with self.assertRaises(ExecutionGuardMismatchError):
                store.apply_reconciliation(
                    replace(_result(), market="KRW-ETH"),
                    expected_market="KRW-BTC",
                )
            self.assertEqual(store.read("KRW-BTC"), before)

        with tempfile.TemporaryDirectory() as directory:
            store = _unresolved_store(Path(directory))
            store.finish(_pending_receipt_with_order())
            before = store.read("KRW-BTC")
            with self.assertRaises(ExecutionGuardMismatchError):
                store.apply_reconciliation(
                    replace(_result(), order_id="other-order")
                )
            self.assertEqual(store.read("KRW-BTC"), before)

    def test_function_success_failure_and_corruption_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            _unresolved_store(path)
            cancelled = _result(
                status=CoreOrderStatus.CANCELLED,
                resolution=ExecutionResolution.RESOLVED,
                executed_volume=Decimal("0"),
                executed_amount=Decimal("0"),
                average_fill_price=None,
                remaining_volume=Decimal("0.0001"),
            )
            with patch.object(
                ExecutionResultClient,
                "query",
                return_value=cancelled,
            ):
                cleared = reconcile_unresolved_execution(
                    "KRW-BTC",
                    profile="test-btc",
                    mode="DRY_RUN",
                    service_id="trade-research",
                    secret="secret",
                    execution_state_dir=path,
                )
            self.assertEqual(cleared.status, ExecutionGuardStatus.CLEAR)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            store = _unresolved_store(path)
            before = store.read("KRW-BTC")
            with patch.object(
                ExecutionResultClient,
                "query",
                side_effect=ExecutionQueryError("query failed"),
            ):
                unchanged = reconcile_unresolved_execution(
                    "KRW-BTC",
                    profile="test-btc",
                    mode="DRY_RUN",
                    service_id="trade-research",
                    secret="secret",
                    execution_state_dir=path,
                )
            self.assertEqual(unchanged, before)

            store.state_path("KRW-BTC").write_text("{broken", encoding="utf-8")
            with self.assertRaises(ExecutionGuardError):
                reconcile_unresolved_execution(
                    "KRW-BTC",
                    profile="test-btc",
                    mode="DRY_RUN",
                    service_id="trade-research",
                    secret="secret",
                    execution_state_dir=path,
                )

    @patch.dict(os.environ, EXECUTION_ENV, clear=True)
    @patch("common.signal_client._record_signal")
    def test_buy_and_sell_timeout_query_filled_restart_blocks_next_http(
        self,
        record_signal,
    ):
        for action in ("BUY", "SELL"):
            with self.subTest(action=action):
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory)
                    with patch(
                        "tests.legacy_signal_client_test_adapter.requests.post",
                        side_effect=requests.exceptions.Timeout("timeout"),
                    ):
                        receipt = send_signal_v2_contract_test_adapter(
                            "KRW-BTC",
                            action,
                            execution_state_dir=path,
                            outbox_path=path / "signal_outbox.sqlite3",
                            now=G2_NOW,
                            **_v2_signal_identity(f"{action}-request"),
                        )
                    self.assertEqual(receipt.outcome, ReceiptOutcome.UNRESOLVED)
                    unresolved = ExecutionGuardStore(path).read("KRW-BTC")

                    filled = _result(
                        side=action,
                        decision_id=unresolved.decision_id,
                        client_identifier=unresolved.client_identifier,
                    )
                    with patch.object(
                        ExecutionResultClient,
                        "query",
                        return_value=filled,
                    ):
                        reconciled = reconcile_unresolved_execution(
                            "KRW-BTC",
                            service_id="trade-research",
                            secret="secret",
                            execution_state_dir=path,
                        )
                    self.assertEqual(
                        reconciled.status,
                        ExecutionGuardStatus.RESOLVED_FILLED,
                    )
                    self.assertEqual(
                        ExecutionGuardStore(path).read("KRW-BTC").status,
                        ExecutionGuardStatus.RESOLVED_FILLED,
                    )

                    with patch("tests.legacy_signal_client_test_adapter.requests.post") as next_post:
                        blocked = send_signal_v2_contract_test_adapter(
                            "KRW-BTC",
                            action,
                            execution_state_dir=path,
                            outbox_path=path / "signal_outbox.sqlite3",
                            now=G2_NOW,
                            **_v2_signal_identity(f"{action}-next"),
                        )
                    self.assertEqual(blocked.outcome, ReceiptOutcome.BLOCKED)
                    next_post.assert_not_called()


class ExecutionReconcileCliTest(unittest.TestCase):

    def test_cli_reports_clear_success_and_blocked_failure(self):
        for status, phase, expected_code in (
            (ExecutionGuardStatus.CLEAR, ExecutionGuardPhase.IDLE, 0),
            (
                ExecutionGuardStatus.RESOLVED_FILLED,
                ExecutionGuardPhase.AWAITING_STATE_COMMIT,
                2,
            ),
        ):
            with self.subTest(status=status):
                state = SimpleNamespace(
                    status=status,
                    phase=phase,
                    market="KRW-BTC",
                )
                stdout = io.StringIO()
                with (
                    patch(
                        "trade_research.cli.reconcile_unresolved_execution",
                        return_value=state,
                    ),
                    contextlib.redirect_stdout(stdout),
                ):
                    code = cli_main([
                        "reconcile-execution",
                        "--market",
                        "KRW-BTC",
                    ])
                self.assertEqual(code, expected_code)
                self.assertIn(status.value, stdout.getvalue())

    def test_cli_does_not_swallow_guard_corruption(self):
        stderr = io.StringIO()
        with (
            patch(
                "trade_research.cli.reconcile_unresolved_execution",
                side_effect=ExecutionGuardError("private path"),
            ),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli_main([
                "reconcile-execution",
                "--market",
                "KRW-BTC",
            ])

        self.assertEqual(code, 2)
        self.assertEqual(stderr.getvalue(), "BLOCKED execution guard is unreadable\n")


def _client() -> ExecutionResultClient:
    return ExecutionResultClient(
        url="http://trade-core/api/execution-results/query",
        profile="test-btc",
        mode="DRY_RUN",
        service_id="trade-research",
        secret="query-secret",
    )


def _unresolved_store(directory: Path) -> ExecutionGuardStore:
    store = ExecutionGuardStore(directory)
    store.ensure_initialized("KRW-BTC")
    store.mark_submitting(
        market="KRW-BTC",
        action="BUY",
        decision_id="decision-1",
        request_id="request-1",
        request_body_sha256="a" * 64,
        profile="test-btc",
        mode="DRY_RUN",
    )
    return store


def _result(
    *,
    status: CoreOrderStatus = CoreOrderStatus.FILLED,
    resolution: ExecutionResolution = ExecutionResolution.RESOLVED,
    terminal: bool = True,
    side: str = "BUY",
    decision_id: str = "decision-1",
    client_identifier: str = REQUEST_1_CLIENT_IDENTIFIER,
    executed_volume: Decimal = Decimal("0.0001"),
    executed_amount: Decimal = Decimal("5500"),
    average_fill_price: Decimal | None = Decimal("55000000"),
    remaining_volume: Decimal | None = Decimal("0"),
    source: str = "EXCHANGE_RECONCILIATION",
) -> ExecutionResult:
    return ExecutionResult(
        schema_version=1,
        profile="test-btc",
        market="KRW-BTC",
        mode="DRY_RUN",
        order_id="order-1",
        side=side,
        client_identifier=client_identifier,
        decision_id=decision_id,
        status=status,
        terminal=terminal,
        resolution=resolution,
        executed_volume=executed_volume,
        executed_amount=executed_amount,
        average_fill_price=average_fill_price,
        remaining_volume=remaining_volume,
        source=source,
        as_of="2026-07-20T00:00:00Z",
        reconciled_at="2026-07-20T00:00:01Z",
    )


def _pending_receipt_with_order() -> SignalReceipt:
    return SignalReceipt(
        receipt_schema_version=2,
        outcome=ReceiptOutcome.UNRESOLVED,
        market="KRW-BTC",
        action="BUY",
        decision_id="decision-1",
        request_id="request-1",
        request_body_sha256="a" * 64,
        received_at=datetime.now(timezone.utc),
        http_status=200,
        core_response=CoreSignalResponse(
            schema_version=2,
            executed=True,
            submitted_now=True,
            replayed=False,
            reconciliation_required=False,
            decision_id="decision-1",
            delivery_id="request-1",
            correlation_id="request-1",
            request_body_sha256="a" * 64,
            order_id="known-order",
            side="BUY",
            status=CoreOrderStatus.PENDING,
            dry_run=False,
            reason="pending",
            code="order_executed",
            raw_fields={},
            extra_fields={},
        ),
        error_code="unresolved_core_result",
        error_reason="core result requires reconciliation",
    )


G2_NOW = datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc)


def _v2_signal_identity(seed: str) -> dict:
    return {
        "strategy_id": "avg_rsi",
        "strategy_version": "2.0.0",
        "config_digest": "sha256:" + hashlib.sha256(seed.encode("utf-8")).hexdigest(),
        "timeframe": "minutes/5",
        "closed_candle_at": "2026-07-23T00:00:00Z",
        "decision_at": "2026-07-23T00:00:20Z",
        "expires_at": "2026-07-23T00:04:59Z",
        "reason_code": "entry_signal",
    }


def _payload(
    *,
    status: str = "FILLED",
    terminal: bool = True,
    resolution: str = "RESOLVED",
    executed_volume: str = "0.00010000",
    executed_amount: str = "5500.00000000",
    average_fill_price: str | None = "55000000.00000000",
    remaining_volume: str | None = "0",
    source: str = "EXCHANGE_RECONCILIATION",
) -> dict:
    return {
        "schemaVersion": 1,
        "profile": "test-btc",
        "market": "KRW-BTC",
        "mode": "DRY_RUN",
        "orderId": "order-1",
        "side": "BUY",
        "clientIdentifier": "client-1",
        "decisionId": "decision-1",
        "status": status,
        "terminal": terminal,
        "resolution": resolution,
        "executedVolume": executed_volume,
        "executedAmount": executed_amount,
        "averageFillPrice": average_fill_price,
        "remainingVolume": remaining_volume,
        "source": source,
        "asOf": "2026-07-20T00:00:00Z",
        "reconciledAt": "2026-07-20T00:00:01Z",
    }


class _FakeResponse:

    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self.text = json.dumps(payload)


if __name__ == "__main__":
    unittest.main()

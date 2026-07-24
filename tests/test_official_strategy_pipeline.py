from __future__ import annotations

import hashlib
import json
import math
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from common.execution_guard import ExecutionGuardStatus, ExecutionGuardStore
from common.position_snapshot_client import PositionSnapshot, PositionState
from common.signal_outbox import OutboxStatus, SignalOutbox
from common.signal_receipt import ReceiptOutcome, SignalReceipt
from strategy_api.v1 import ClosedCandle, DecisionAction, MarketContext, StrategyState
from strategy_catalog import LaunchIntent, StrategyRegistry
from trade_research.runtime import (
    CommonStrategyRunner,
    CoreDryRunExecutionSnapshotPort,
    DurableCoreDryRunSignalPort,
    ExecutionMode,
    ProcessStatusPublisher,
    RuntimeConfig,
    RuntimeScope,
    StrategyStateStore,
)


ROOT = Path(__file__).resolve().parents[1]
CATALOG_ROOT = ROOT / "strategy_plugins"
AVG_RSI_FIXTURE = ROOT / "tests" / "fixtures" / "decisions" / "avg_rsi_golden.json"
SCALPING_FIXTURE = ROOT / "tests" / "fixtures" / "decisions" / "scalping_golden.json"


class OfficialStrategyPipelineTest(unittest.TestCase):

    def test_avg_rsi_then_scalping_use_one_typed_durable_pipeline(self):
        results = []

        for strategy_id, market in (
            ("avg_rsi", _avg_rsi_market()),
            ("scalping", _scalping_market()),
        ):
            with self.subTest(strategy_id=strategy_id), tempfile.TemporaryDirectory() as temporary:
                results.append(
                    self._run_filled_buy(
                        strategy_id=strategy_id,
                        market=market,
                        root=Path(temporary),
                    )
                )

        self.assertEqual(
            [item["decision_action"] for item in results],
            [DecisionAction.BUY, DecisionAction.BUY],
        )
        self.assertEqual(
            [item["receipt_type"] for item in results],
            [SignalReceipt, SignalReceipt],
        )
        self.assertEqual(
            [item["receipt_outcome"] for item in results],
            [ReceiptOutcome.CONFIRMED_FILLED, ReceiptOutcome.CONFIRMED_FILLED],
        )
        self.assertEqual(
            [item["signal_port_type"] for item in results],
            [DurableCoreDryRunSignalPort, DurableCoreDryRunSignalPort],
        )
        self.assertTrue(all(item["state_committed"] for item in results))
        self.assertTrue(all(item["outbox_acknowledged"] for item in results))
        self.assertTrue(all(item["execution_guard_clear"] for item in results))
        self.assertTrue(all(item["strategy_plan_committed"] for item in results))

    def test_tracked_examples_select_the_official_plugins_without_send(self):
        examples = (
            (ROOT / "config" / "runtime.avg-rsi.example.yaml", "avg_rsi"),
            (ROOT / "config" / "runtime.scalping.example.yaml", "scalping"),
        )
        for path, expected_strategy in examples:
            with self.subTest(path=path.name):
                config = RuntimeConfig.load(path)
                registry = StrategyRegistry.from_trusted_root(
                    config.catalog_root,
                    config_overrides={
                        config.active_strategy: config.strategy_config,
                    },
                    active_strategy_id=config.active_strategy,
                    intent=config.launch_intent,
                )

                self.assertEqual(config.active_strategy, expected_strategy)
                self.assertIs(config.launch_intent, LaunchIntent.EVALUATE_ONLY)
                self.assertEqual(config.interval_seconds, 0)
                self.assertFalse(registry.get(expected_strategy).manifest.test_only)

    def _run_filled_buy(
        self,
        *,
        strategy_id: str,
        market: MarketContext,
        root: Path,
    ) -> dict[str, object]:
        registry = StrategyRegistry.from_trusted_root(
            CATALOG_ROOT,
            active_strategy_id=strategy_id,
            intent=LaunchIntent.CORE_DRYRUN,
        )
        registered = registry.get(strategy_id)
        scope = RuntimeScope.from_registered(
            registered,
            profile="g4-paper",
            market=market.market,
            execution_mode=ExecutionMode.DRY_RUN,
            timeframe=market.timeframe,
        )
        operation_now = market.candles[-1].closed_at + timedelta(seconds=2)
        execution_root = root / "execution"
        outbox_path = root / "signal-outbox.sqlite3"
        ExecutionGuardStore(execution_root).ensure_initialized(scope.market)
        position_client = _PositionClient(
            profile=scope.profile,
            market=scope.market,
            as_of=operation_now,
        )
        state_store = StrategyStateStore(root / "strategy-state")
        status = ProcessStatusPublisher(
            root / "status",
            scope,
            LaunchIntent.CORE_DRYRUN,
            pid=4321,
            clock=lambda: operation_now,
        )
        signal_port = DurableCoreDryRunSignalPort(
            scope=scope,
            signal_url="http://core:8080/api/signals",
            secret="g4-test-secret",
            signal_expires_after=timedelta(seconds=30),
            position_client=position_client,
            position_max_age=timedelta(seconds=10),
            execution_state_dir=execution_root,
            outbox_path=outbox_path,
            http_post=_core_filled_response,
            clock=lambda: operation_now,
        )
        execution_port = CoreDryRunExecutionSnapshotPort(
            scope=scope,
            position_client=position_client,
            position_max_age=timedelta(seconds=10),
            execution_state_dir=execution_root,
            clock=lambda: operation_now,
        )
        runner = CommonStrategyRunner(
            registry=registry,
            scope=scope,
            market_data=_StaticMarketData(market),
            execution_snapshots=execution_port,
            state_store=state_store,
            status_publisher=status,
            launch_intent=LaunchIntent.CORE_DRYRUN,
            signal_port=signal_port,
            initial_state=StrategyState(1, {}),
            clock=lambda: operation_now,
        )

        result = runner.run_once()

        self.assertIsNotNone(result.delivery)
        receipt = result.delivery
        assert receipt is not None
        state = state_store.load(scope, expected_schema_version=1)
        outbox_entry = SignalOutbox(outbox_path).get(receipt.request_id)
        guard = ExecutionGuardStore(execution_root).read(scope.market)
        process_status = status.read()
        self.assertEqual(process_status.last_delivery_outcome, "CONFIRMED_FILLED")
        self.assertEqual(process_status.status, "success")
        self.assertGreaterEqual(position_client.query_calls, 2)

        return {
            "decision_action": result.evaluation.decision.action,
            "receipt_type": type(receipt),
            "receipt_outcome": receipt.outcome,
            "signal_port_type": type(signal_port),
            "state_committed": result.state_committed,
            "outbox_acknowledged": outbox_entry.status is OutboxStatus.ACKNOWLEDGED,
            "execution_guard_clear": guard.status is ExecutionGuardStatus.CLEAR,
            "strategy_plan_committed": "open_trade_plan" in state.values,
        }


class _StaticMarketData:

    def __init__(self, context: MarketContext) -> None:
        self.context = context

    def load_closed_market(self, *, market, timeframe, evaluated_at):
        if market != self.context.market or timeframe != self.context.timeframe:
            raise AssertionError("runner requested an unexpected market scope")
        return replace(
            self.context,
            fetched_at=evaluated_at,
            evaluated_at=evaluated_at,
        )


class _PositionClient:

    def __init__(self, *, profile: str, market: str, as_of) -> None:
        self.profile = profile
        self.mode = "DRY_RUN"
        self.url = "http://core:8080/api/position-snapshots/query"
        self.service_id = "trade-research"
        self.secret = "g4-test-secret"
        self.market = market
        self.as_of = as_of
        self.query_calls = 0

    def query(self, *, market):
        if market != self.market:
            raise AssertionError("position query market mismatch")
        self.query_calls += 1
        return PositionSnapshot(
            schema_version=1,
            profile=self.profile,
            market=self.market,
            mode=self.mode,
            position_state=PositionState.FLAT,
            base_currency="BTC",
            available_volume=Decimal("0"),
            locked_volume=Decimal("0"),
            total_volume=Decimal("0"),
            has_open_orders=False,
            source="DRY_RUN_VIRTUAL_LEDGER",
            as_of=self.as_of,
            code="position_snapshot_available",
        )


def _avg_rsi_market() -> MarketContext:
    fixture = json.loads(AVG_RSI_FIXTURE.read_text(encoding="utf-8"))
    candles = _generated_candles(fixture["generator"], timedelta(days=1))
    return MarketContext(
        market="KRW-BTC",
        timeframe="days",
        candles=candles,
        source="avg-rsi-golden-v1",
        fetched_at=candles[-1].closed_at,
        evaluated_at=candles[-1].closed_at,
    )


def _scalping_market() -> MarketContext:
    fixture = json.loads(SCALPING_FIXTURE.read_text(encoding="utf-8"))
    candles = _generated_candles(fixture["generators"]["buy"], timedelta(minutes=1))
    return MarketContext(
        market="KRW-BTC",
        timeframe="minutes/1",
        candles=candles,
        source="scalping-golden-v1",
        fetched_at=candles[-1].closed_at,
        evaluated_at=candles[-1].closed_at,
    )


def _generated_candles(spec: dict, duration: timedelta) -> tuple[ClosedCandle, ...]:
    start = datetime.fromisoformat(spec["start_opened_at"]).astimezone(timezone.utc)
    candles = []
    for index in range(spec["count"]):
        close = (
            spec["base"]
            + spec["drift"] * index
            + spec["amplitude"]
            * math.sin(spec["frequency"] * index + spec["phase"])
        )
        volume = spec["volume"]
        volume_mode = spec.get("volume_mode")
        if volume_mode == "last_low" and index >= spec["count"] - 3:
            volume = 20.0
        if volume_mode == "last_high" and index >= spec["count"] - 3:
            volume = 300.0
        opened_at = start + duration * index
        candles.append(
            ClosedCandle(
                opened_at=opened_at,
                closed_at=opened_at + duration,
                open=close,
                high=close + spec["wick"],
                low=close - spec["wick"],
                close=close,
                volume=volume,
            )
        )
    return tuple(candles)


def _core_filled_response(*args, **kwargs):
    body = kwargs["data"]
    payload = json.loads(body)
    return _FakeResponse(200, {
        "schemaVersion": 2,
        "executed": True,
        "submittedNow": True,
        "replayed": False,
        "reconciliationRequired": False,
        "decisionId": payload["decisionId"],
        "deliveryId": payload["deliveryId"],
        "correlationId": payload["deliveryId"],
        "requestBodySha256": hashlib.sha256(body).hexdigest(),
        "orderId": "g4-dryrun-order",
        "side": "BUY",
        "status": "FILLED",
        "dryRun": True,
        "reason": "dry-run order executed",
        "code": "order_executed",
    })


class _FakeResponse:

    def __init__(self, status_code: int, payload: dict[str, object]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.g5_release_gate import (
    GateFailure,
    _assert_rejected_min_notional_replay,
    _assert_replay_response,
    _build_fixture,
    _stored_receipt_response,
    _write_exact_json,
)
from strategy_api.v1 import (
    DecisionAction,
    EvaluationRequest,
    ExecutionPosition,
    ExecutionSnapshot,
    StrategyConfig,
    StrategyState,
)
from strategy_catalog import LaunchIntent, StrategyRegistry
from trade_research.runtime.release_fixture import ReleaseFixtureMarketDataPort


ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


class G5ReleaseGateFixtureTest(unittest.TestCase):

    def test_fixture_drives_buy_stop_sell_and_restart_hold(self):
        first = datetime(2026, 7, 24, 1, 0, tzinfo=UTC)
        stop = first + timedelta(minutes=1)
        restart = stop + timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fixture.json"
            digest = _write_exact_json(
                path,
                _build_fixture("KRW-BTC", first, stop, restart),
            )

            avg_market = ReleaseFixtureMarketDataPort(
                count=62,
                path=path,
                expected_sha256=digest,
            )
            avg = StrategyRegistry.from_trusted_root(
                ROOT / "strategy_plugins",
                active_strategy_id="avg_rsi",
                intent=LaunchIntent.CORE_DRYRUN,
            ).get("avg_rsi")
            initial_state = StrategyState(1, {})
            buy = avg.evaluate(_request(
                avg_market.load_closed_market(
                    market="KRW-BTC",
                    timeframe="minutes/1",
                    evaluated_at=first,
                ),
                ExecutionPosition.FLAT,
                initial_state,
                avg.config.values,
            ))
            sell = avg.evaluate(_request(
                avg_market.load_closed_market(
                    market="KRW-BTC",
                    timeframe="minutes/1",
                    evaluated_at=stop,
                ),
                ExecutionPosition.OPEN,
                buy.next_strategy_state,
                avg.config.values,
            ))

            scalping_market = ReleaseFixtureMarketDataPort(
                count=500,
                path=path,
                expected_sha256=digest,
            )
            scalping = StrategyRegistry.from_trusted_root(
                ROOT / "strategy_plugins",
                active_strategy_id="scalping",
                intent=LaunchIntent.CORE_DRYRUN,
            ).get("scalping")
            hold = scalping.evaluate(_request(
                scalping_market.load_closed_market(
                    market="KRW-BTC",
                    timeframe="minutes/1",
                    evaluated_at=restart,
                ),
                ExecutionPosition.FLAT,
                initial_state,
                scalping.config.values,
            ))

        self.assertEqual(buy.decision.action, DecisionAction.BUY)
        self.assertEqual(buy.decision.reason_code, "GOLDEN_CROSS")
        self.assertEqual(sell.decision.action, DecisionAction.SELL)
        self.assertEqual(sell.decision.reason_code, "STOP_LOSS")
        self.assertEqual(hold.decision.action, DecisionAction.HOLD)
        self.assertEqual(hold.decision.reason_code, "SCALPING_SELL_WHILE_FLAT")


    def test_stored_receipt_reads_the_outbox_envelope(self):
        body = (
            b'{"httpStatus":200,"response":{"code":"order_executed",'
            b'"dryRun":true,"orderId":"order-1","status":"FILLED"}}'
        )

        self.assertEqual(
            _stored_receipt_response(body),
            {
                "code": "order_executed",
                "dryRun": True,
                "orderId": "order-1",
                "status": "FILLED",
            },
        )

    def test_stored_receipt_rejects_a_bare_core_response(self):
        with self.assertRaises(GateFailure):
            _stored_receipt_response(b'{"code":"order_executed"}')

    def test_exact_sell_replay_requires_same_stored_filled_order(self):
        _assert_replay_response(
            http_status=200,
            payload={
                "replayed": True,
                "code": "order_executed",
                "status": "FILLED",
                "dryRun": True,
                "orderId": "order-1",
                "requestBodySha256": "sha256-1",
            },
            expected_order_id="order-1",
            expected_body_sha256="sha256-1",
        )

    def test_exact_sell_replay_rejects_a_different_order(self):
        with self.assertRaises(GateFailure):
            _assert_replay_response(
                http_status=200,
                payload={
                    "replayed": True,
                    "code": "order_executed",
                    "status": "FILLED",
                    "dryRun": True,
                    "orderId": "order-2",
                    "requestBodySha256": "sha256-1",
                },
                expected_order_id="order-1",
                expected_body_sha256="sha256-1",
            )

    def test_minimum_notional_replay_has_no_order_or_execution(self):
        _assert_rejected_min_notional_replay(
            http_status=200,
            payload={
                "replayed": True,
                "code": "rejected_min_notional",
                "executed": False,
                "submittedNow": False,
                "orderId": None,
                "side": None,
                "status": None,
                "dryRun": None,
                "requestBodySha256": "sha256-1",
            },
            expected_body_sha256="sha256-1",
        )

    def test_minimum_notional_replay_rejects_execution_work(self):
        with self.assertRaises(GateFailure):
            _assert_rejected_min_notional_replay(
                http_status=200,
                payload={
                    "replayed": True,
                    "code": "rejected_min_notional",
                    "executed": True,
                    "submittedNow": False,
                    "orderId": None,
                    "side": None,
                    "status": None,
                    "dryRun": None,
                    "requestBodySha256": "sha256-1",
                },
                expected_body_sha256="sha256-1",
            )


def _request(market, position, state, config) -> EvaluationRequest:
    return EvaluationRequest(
        market=market,
        execution=ExecutionSnapshot(position=position, as_of=market.evaluated_at),
        strategy_state=state,
        config=StrategyConfig(config),
    )


if __name__ == "__main__":
    unittest.main()

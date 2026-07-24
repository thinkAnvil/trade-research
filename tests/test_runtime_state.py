from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from strategy_api.v1 import StrategyState
from strategy_catalog import LaunchIntent
from trade_research.runtime import (
    ExecutionMode,
    NamespaceError,
    ProcessStatusError,
    ProcessStatusPublisher,
    RuntimeScope,
    StrategyStateStore,
    StrategyStateStoreError,
)


NOW = datetime(2026, 7, 23, 1, 2, 3, tzinfo=timezone.utc)


class RuntimeNamespaceAndStateTest(unittest.TestCase):

    def test_state_execution_and_process_namespaces_do_not_overlap(self):
        first = _scope(strategy_id="alpha", config="a")
        second = _scope(strategy_id="beta", config="b")
        root = Path("runtime")
        status_dir = Path("status")

        self.assertNotEqual(first.strategy_state_path(root), second.strategy_state_path(root))
        self.assertEqual(first.execution_state_dir(root), second.execution_state_dir(root))
        self.assertEqual(
            first.process_status_path(status_dir),
            second.process_status_path(status_dir),
        )
        self.assertIn("minutes%2F10", str(first.strategy_state_path(root)))
        self.assertEqual(first.execution_namespace(), {
            "kind": "execution",
            "profile": "paper-main",
            "market": "KRW-BTC",
            "execution_mode": "DRY_RUN",
        })

    def test_profile_cannot_escape_any_runtime_namespace(self):
        for profile in (".", "..", "../escape", "Paper-Main"):
            with self.subTest(profile=profile):
                with self.assertRaises(NamespaceError):
                    _scope(profile=profile)


    def test_strategy_state_initializes_and_round_trips_in_exact_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StrategyStateStore(Path(temporary))
            scope = _scope()

            initial = store.load_or_initialize(
                scope,
                expected_schema_version=3,
                initial_state=StrategyState(3, {"count": 0, "nested": {"ok": True}}),
            )
            store.save(
                scope,
                StrategyState(3, {"count": 1, "series": (1, 2)}),
                expected_schema_version=3,
            )
            loaded = store.load(scope, expected_schema_version=3)

            self.assertEqual(initial.values["count"], 0)
            self.assertEqual(loaded.values["count"], 1)
            self.assertEqual(loaded.values["series"], (1, 2))
            payload = json.loads(store.path_for(scope).read_text(encoding="utf-8"))
            self.assertEqual(payload["namespace"]["kind"], "strategy")
            self.assertEqual(payload["namespace"]["config_digest"], scope.config_digest)
            self.assertNotIn("position", payload["strategy_state"])

    def test_missing_state_after_initialization_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StrategyStateStore(Path(temporary))
            scope = _scope()
            store.load_or_initialize(scope, expected_schema_version=1)
            store.path_for(scope).unlink()

            with self.assertRaises(StrategyStateStoreError):
                store.load_or_initialize(scope, expected_schema_version=1)

    def test_corrupt_initialization_marker_fails_even_when_state_is_valid(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StrategyStateStore(Path(temporary))
            scope = _scope()
            store.load_or_initialize(scope, expected_schema_version=1)
            store.marker_path_for(scope).write_text("{broken", encoding="utf-8")

            with self.assertRaises(StrategyStateStoreError):
                store.load(scope, expected_schema_version=1)

    def test_corrupt_duplicate_unknown_and_wrong_schema_state_fail_closed(self):
        cases = (
            '{"schema_version":1,"schema_version":1}',
            json.dumps({
                "schema_version": 1,
                "namespace": _scope().state_namespace(),
                "strategy_state": {"schema_version": 1, "values": {}},
                "unknown": True,
            }),
            json.dumps({
                "schema_version": 1,
                "namespace": _scope().state_namespace(),
                "strategy_state": {"schema_version": 2, "values": {}},
            }),
        )
        for document in cases:
            with self.subTest(document=document), tempfile.TemporaryDirectory() as temporary:
                store = StrategyStateStore(Path(temporary))
                scope = _scope()
                path = store.path_for(scope)
                path.parent.mkdir(parents=True)
                path.write_text(document, encoding="utf-8")

                with self.assertRaises(StrategyStateStoreError):
                    store.load(scope, expected_schema_version=1)

    def test_scope_mismatch_is_never_treated_as_current_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StrategyStateStore(Path(temporary))
            scope = _scope()
            store.load_or_initialize(scope, expected_schema_version=1)
            payload = json.loads(store.path_for(scope).read_text(encoding="utf-8"))
            payload["namespace"]["profile"] = "other-profile"
            store.path_for(scope).write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaises(StrategyStateStoreError):
                store.load(scope, expected_schema_version=1)

    def test_execution_owned_fields_cannot_enter_strategy_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StrategyStateStore(Path(temporary))
            scope = _scope()

            with self.assertRaises(StrategyStateStoreError):
                store.save(
                    scope,
                    StrategyState(1, {"nested": {"order_id": "order-1"}}),
                    expected_schema_version=1,
                )

            self.assertFalse(store.path_for(scope).exists())

    def test_failed_atomic_replace_preserves_previous_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = StrategyStateStore(Path(temporary))
            scope = _scope()
            store.load_or_initialize(
                scope,
                expected_schema_version=1,
                initial_state=StrategyState(1, {"count": 1}),
            )

            with patch(
                "trade_research.runtime.atomic_json.os.replace",
                side_effect=OSError("replace denied"),
            ):
                with self.assertRaises(StrategyStateStoreError):
                    store.save(
                        scope,
                        StrategyState(1, {"count": 2}),
                        expected_schema_version=1,
                    )

            self.assertEqual(
                store.load(scope, expected_schema_version=1).values["count"],
                1,
            )
            self.assertEqual(list(store.path_for(scope).parent.glob("*.tmp")), [])


class ProcessStatusPublisherTest(unittest.TestCase):

    def test_writes_legacy_metrics_fields_and_reduced_g3_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            scope = _scope()
            publisher = ProcessStatusPublisher(
                Path(temporary),
                scope,
                LaunchIntent.EVALUATE_ONLY,
                stale_after_seconds=240,
                pid=1234,
                clock=lambda: NOW,
            )

            publisher.mark_started()
            publisher.mark_cycle_success(
                decision_action="BUY",
                delivery_outcome="NOT_SENT_EVALUATE_ONLY",
            )
            payload = json.loads(publisher.path.read_text(encoding="utf-8"))

            legacy = {
                "strategy", "market", "pid", "status", "mode", "send_enabled",
                "updated_at", "last_success_at", "last_error_at",
                "stale_after_seconds", "consecutive_errors",
            }
            extended = {
                "strategy_version", "config_digest", "profile", "execution_mode",
                "launch_intent", "timeframe", "last_decision_action",
                "last_delivery_outcome",
            }
            self.assertTrue(legacy <= payload.keys())
            self.assertTrue(extended <= payload.keys())
            self.assertEqual(payload["strategy"], scope.strategy_id)
            self.assertEqual(payload["status"], "success")
            self.assertEqual(payload["mode"], "DryRun")
            self.assertFalse(payload["send_enabled"])
            self.assertEqual(payload["updated_at"], "2026-07-23T01:02:03Z")
            self.assertEqual(payload["last_decision_action"], "BUY")
            self.assertEqual(payload["last_delivery_outcome"], "NOT_SENT_EVALUATE_ONLY")
            self.assertEqual(publisher.read().scope, scope)

    def test_corrupt_or_unknown_status_document_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            scope = _scope()
            path = scope.process_status_path(Path(temporary))
            path.write_text("{broken", encoding="utf-8")

            with self.assertRaises(ProcessStatusError):
                ProcessStatusPublisher(
                    Path(temporary), scope, pid=1234, clock=lambda: NOW,
                )

            path.unlink()
            publisher = ProcessStatusPublisher(
                Path(temporary), scope, pid=1234, clock=lambda: NOW,
            )
            publisher.mark_started()
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["surprise"] = True
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ProcessStatusError):
                publisher.read()

    def test_valid_previous_strategy_in_same_process_slot_can_be_replaced(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = _scope(strategy_id="alpha", config="a")
            second = _scope(strategy_id="beta", config="b")
            first_publisher = ProcessStatusPublisher(
                Path(temporary), first, pid=1234, clock=lambda: NOW,
            )
            first_publisher.mark_stopped()

            second_publisher = ProcessStatusPublisher(
                Path(temporary), second, pid=5678, clock=lambda: NOW,
            )
            second_publisher.mark_started()

            payload = json.loads(second_publisher.path.read_text(encoding="utf-8"))
            self.assertEqual(payload["strategy"], "beta")
            self.assertEqual(payload["pid"], 5678)


def _scope(
    *,
    strategy_id: str = "alpha",
    config: str = "a",
    profile: str = "paper-main",
) -> RuntimeScope:
    return RuntimeScope(
        profile=profile,
        market="KRW-BTC",
        execution_mode=ExecutionMode.DRY_RUN,
        strategy_id=strategy_id,
        strategy_version="1.2.3",
        config_digest=f"sha256:{config * 64}",
        timeframe="minutes/10",
    )


if __name__ == "__main__":
    unittest.main()

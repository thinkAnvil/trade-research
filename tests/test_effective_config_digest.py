from __future__ import annotations

import unittest
from pathlib import Path

from common.signal_contract import build_decision_id
from trade_research.runtime.namespace import (
    ExecutionMode,
    NamespaceError,
    RuntimeScope,
    derive_effective_config_digest,
)


class EffectiveConfigDigestTest(unittest.TestCase):

    def test_same_inputs_are_deterministic(self):
        kwargs = {
            "candle_count": 120,
            "interval_seconds": 10,
            "evaluation_position": "FLAT",
            "signal_expires_after_seconds": 30,
        }
        first = derive_effective_config_digest(_raw("a"), **kwargs)
        second = derive_effective_config_digest(_raw("a"), **kwargs)

        self.assertEqual(first, second)
        self.assertRegex(first, r"^sha256:[0-9a-f]{64}$")

    def test_every_runtime_behavior_input_splits_state_and_signal_identity(self):
        baseline = derive_effective_config_digest(
            _raw("a"),
            candle_count=120,
            interval_seconds=10,
            evaluation_position="FLAT",
            signal_expires_after_seconds=30,
        )
        variants = (
            derive_effective_config_digest(
                _raw("b"), candle_count=120, interval_seconds=10,
                evaluation_position="FLAT", signal_expires_after_seconds=30,
            ),
            derive_effective_config_digest(
                _raw("a"), candle_count=121, interval_seconds=10,
                evaluation_position="FLAT", signal_expires_after_seconds=30,
            ),
            derive_effective_config_digest(
                _raw("a"), candle_count=120, interval_seconds=11,
                evaluation_position="FLAT", signal_expires_after_seconds=30,
            ),
            derive_effective_config_digest(
                _raw("a"), candle_count=120, interval_seconds=10,
                evaluation_position="OPEN", signal_expires_after_seconds=30,
            ),
            derive_effective_config_digest(
                _raw("a"), candle_count=120, interval_seconds=10,
                evaluation_position="FLAT", signal_expires_after_seconds=31,
            ),
        )

        for variant in variants:
            with self.subTest(variant=variant):
                self.assertNotEqual(baseline, variant)
                self.assertNotEqual(
                    _scope(baseline).strategy_state_path(Path("runtime")),
                    _scope(variant).strategy_state_path(Path("runtime")),
                )
                self.assertNotEqual(
                    _decision_id(baseline),
                    _decision_id(variant),
                )

    def test_invalid_runtime_identity_inputs_are_rejected(self):
        cases = (
            ("bad", 1, 0, "FLAT", 1),
            (_raw("a"), 0, 0, "FLAT", 1),
            (_raw("a"), True, 0, "FLAT", 1),
            (_raw("a"), 1, -1, "FLAT", 1),
            (_raw("a"), 1, True, "FLAT", 1),
            (_raw("a"), 1, 0, "INVALID", 1),
            (_raw("a"), 1, 0, None, 1),
            (_raw("a"), 1, 0, "FLAT", 0),
            (_raw("a"), 1, 0, "FLAT", True),
        )
        for digest, count, interval, position, ttl in cases:
            with self.subTest(
                digest=digest,
                count=count,
                interval=interval,
                position=position,
                ttl=ttl,
            ):
                with self.assertRaises(NamespaceError):
                    derive_effective_config_digest(
                        digest,
                        candle_count=count,
                        interval_seconds=interval,
                        evaluation_position=position,
                        signal_expires_after_seconds=ttl,
                    )


def _raw(character: str) -> str:
    return "sha256:" + character * 64


def _scope(digest: str) -> RuntimeScope:
    return RuntimeScope(
        profile="paper-main",
        market="KRW-BTC",
        execution_mode=ExecutionMode.DRY_RUN,
        strategy_id="fixture_threshold",
        strategy_version="1.0.0",
        config_digest=digest,
        timeframe="minutes/5",
    )


def _decision_id(digest: str) -> str:
    return build_decision_id(
        strategy_id="fixture_threshold",
        strategy_version="1.0.0",
        config_digest=digest,
        market="KRW-BTC",
        timeframe="minutes/5",
        closed_candle_at="2026-07-23T00:05:00Z",
    )


if __name__ == "__main__":
    unittest.main()

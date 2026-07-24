from __future__ import annotations

import hashlib
import hmac
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common.signal_contract import (
    BODY_NOT_CANONICAL,
    CONTRACT_INVALID,
    DECISION_ID_MISMATCH,
    DELIVERY_ID_MISMATCH,
    SIGNAL_EXPIRED,
    TIME_INVALID,
    SignalContractError,
    build_client_identifier,
    build_delivery_id,
    build_signal_v2,
    canonical_json_bytes,
    hmac_signature,
    parse_signal_v2,
)


FIXTURE_PATH = Path(__file__).parent / "fixtures" / "contracts" / "signal_v2_golden.json"


class SignalV2ContractTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.vector = cls.fixture["vector"]

    def test_golden_vector_matches_every_exact_artifact(self):
        envelope = self._build()

        self.assertEqual(envelope.decision_id, self.vector["decisionId"])
        self.assertEqual(envelope.delivery_id, self.vector["deliveryId"])
        self.assertEqual(envelope.client_identifier, self.vector["clientIdentifier"])
        self.assertEqual(envelope.body.decode("utf-8"), self.vector["body"])
        self.assertEqual(envelope.request_body_sha256, self.vector["requestBodySha256"])
        self.assertEqual(
            hmac_signature(
                self.vector["hmac"]["secret"],
                self.vector["hmac"]["timestamp"],
                envelope.body,
            ),
            self.vector["hmac"]["signature"],
        )

        parsed = parse_signal_v2(self.vector["body"].encode("utf-8"))
        self.assertEqual(parsed, envelope)

    def test_hmac_secret_is_exact_utf8_and_rejects_boundary_whitespace(self):
        body = b'{"schemaVersion":2}'
        timestamp = "1784736000"
        secret = "internal space 비밀"
        expected = hmac.new(
            secret.encode("utf-8"),
            timestamp.encode("ascii") + b"." + body,
            hashlib.sha256,
        ).hexdigest()

        self.assertEqual(hmac_signature(secret, timestamp, body), expected)

        for invalid in (
            " leading",
            "trailing ",
            "\tleading",
            "trailing\n",
            "   ",
        ):
            with self.subTest(secret=repr(invalid)):
                with self.assertRaises(SignalContractError) as raised:
                    hmac_signature(invalid, timestamp, body)
                self.assertEqual(raised.exception.code, CONTRACT_INVALID)

    def test_mode_and_profile_change_delivery_but_not_decision(self):
        base = self._build()
        live_delivery = build_delivery_id(
            profile="btc",
            execution_mode="LIVE",
            decision_id=base.decision_id,
        )
        shadow_delivery = build_delivery_id(
            profile="btc-shadow",
            execution_mode="DRY_RUN",
            decision_id=base.decision_id,
        )

        self.assertEqual(live_delivery, self.vector["modeVariants"]["liveDeliveryId"])
        self.assertEqual(
            shadow_delivery,
            self.vector["modeVariants"]["shadowDryRunDeliveryId"],
        )
        self.assertNotEqual(live_delivery, base.delivery_id)
        self.assertEqual(
            build_client_identifier(base.delivery_id),
            self.vector["clientIdentifier"],
        )

    def test_action_and_reason_are_body_bound_but_not_identity_material(self):
        buy = self._build()
        sell = self._build(action="SELL", reason_code="fixture_sell")

        self.assertEqual(sell.decision_id, buy.decision_id)
        self.assertEqual(sell.delivery_id, buy.delivery_id)
        self.assertNotEqual(sell.body, buy.body)
        self.assertNotEqual(sell.request_body_sha256, buy.request_body_sha256)

    def test_unknown_null_duplicate_and_noncanonical_bodies_fail_closed(self):
        payload = json.loads(self.vector["body"])

        with self.subTest(case="unknown"):
            unknown = dict(payload, surprise="x")
            self._assert_code(CONTRACT_INVALID, canonical_json_bytes(unknown))

        with self.subTest(case="null"):
            null_value = dict(payload, reasonCode=None)
            self._assert_code(CONTRACT_INVALID, canonical_json_bytes(null_value))

        with self.subTest(case="duplicate"):
            duplicate = self.vector["body"].replace(
                '{"action":"BUY"',
                '{"action":"BUY","action":"BUY"',
                1,
            )
            self._assert_code(CONTRACT_INVALID, duplicate.encode("utf-8"))

        with self.subTest(case="noncanonical"):
            pretty = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
            self._assert_code(BODY_NOT_CANONICAL, pretty)

    def test_boolean_versions_and_noncanonical_identifiers_are_rejected(self):
        payload = json.loads(self.vector["body"])
        for field, value in (
            ("schemaVersion", True),
            ("identityVersion", True),
            ("profile", " BTC "),
            ("market", "krw-btc"),
            ("strategyId", "fixture-cross"),
            ("reasonCode", "Fixture Buy"),
        ):
            with self.subTest(field=field):
                changed = dict(payload)
                changed[field] = value
                self._assert_code(CONTRACT_INVALID, canonical_json_bytes(changed))

    def test_decision_and_delivery_id_tampering_have_distinct_stable_codes(self):
        payload = json.loads(self.vector["body"])

        wrong_decision = dict(payload)
        wrong_decision["decisionId"] = _flip_last_hex(payload["decisionId"])
        self._assert_code(DECISION_ID_MISMATCH, canonical_json_bytes(wrong_decision))

        wrong_delivery = dict(payload)
        wrong_delivery["deliveryId"] = _flip_last_hex(payload["deliveryId"])
        self._assert_code(DELIVERY_ID_MISMATCH, canonical_json_bytes(wrong_delivery))

    def test_time_window_is_bounded_by_one_closed_candle_timeframe(self):
        closed = datetime(2026, 7, 23, 0, 5, tzinfo=timezone.utc)

        with self.subTest(case="decision_before_closed"):
            self._assert_build_code(
                TIME_INVALID,
                closed_candle_at=closed,
                decision_at=closed - timedelta(seconds=1),
                expires_at=closed + timedelta(seconds=1),
            )

        with self.subTest(case="empty_window"):
            self._assert_build_code(
                TIME_INVALID,
                closed_candle_at=closed,
                decision_at=closed + timedelta(seconds=1),
                expires_at=closed + timedelta(seconds=1),
            )

        with self.subTest(case="beyond_timeframe"):
            self._assert_build_code(
                TIME_INVALID,
                closed_candle_at=closed,
                decision_at=closed + timedelta(seconds=1),
                expires_at=closed + timedelta(minutes=5, seconds=1),
            )

    def test_exact_expiry_boundary_is_expired(self):
        envelope = self._build()
        parse_signal_v2(
            envelope.body,
            now=envelope.expires_at - timedelta(microseconds=1),
        )
        self._assert_code(SIGNAL_EXPIRED, envelope.body, now=envelope.expires_at)

    def test_unicode_digits_are_rejected_for_java_python_parity(self):
        self._assert_build_code(
            CONTRACT_INVALID,
            strategy_version="1١.0.0",
        )
        self._assert_build_code(
            TIME_INVALID,
            closed_candle_at="2026-07-2٢T00:00:00Z",
        )

    def test_timestamp_and_timeframe_formats_are_strict(self):
        self._assert_build_code(
            TIME_INVALID,
            closed_candle_at="2026-07-23T09:05:00+09:00",
        )
        self._assert_build_code(TIME_INVALID, timeframe="5m")
        self._assert_build_code(TIME_INVALID, timeframe="minutes/2")
        self._assert_build_code(TIME_INVALID, timeframe="hours/1")
        self._assert_build_code(
            TIME_INVALID,
            decision_at=datetime(2026, 7, 23, 0, 5, 1, 1, tzinfo=timezone.utc),
        )

    def _build(self, **changes):
        values = {
            "profile": self.vector["profile"],
            "execution_mode": self.vector["executionMode"],
            "market": self.vector["market"],
            "action": self.vector["action"],
            "strategy_id": self.vector["strategyId"],
            "strategy_version": self.vector["strategyVersion"],
            "config_digest": self.vector["configDigest"],
            "timeframe": self.vector["timeframe"],
            "closed_candle_at": self.vector["closedCandleAt"],
            "decision_at": self.vector["decisionAt"],
            "expires_at": self.vector["expiresAt"],
            "reason_code": self.vector["reasonCode"],
        }
        values.update(changes)
        return build_signal_v2(**values)

    def _assert_code(self, code: str, body: bytes, **kwargs) -> None:
        with self.assertRaises(SignalContractError) as raised:
            parse_signal_v2(body, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def _assert_build_code(self, code: str, **changes) -> None:
        with self.assertRaises(SignalContractError) as raised:
            self._build(**changes)
        self.assertEqual(raised.exception.code, code)


def _flip_last_hex(value: str) -> str:
    return value[:-1] + ("0" if value[-1] != "0" else "1")


if __name__ == "__main__":
    unittest.main()

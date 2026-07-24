"""Focused contract tests for the TCG-13B Research consumer."""

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import requests

from common.position_snapshot_client import (
    PositionSnapshotBlockedError,
    PositionSnapshotClient,
    PositionSnapshotContractError,
    PositionSnapshotQueryError,
    PositionState,
    _signature,
    parse_position_snapshot,
)


NOW = datetime(2026, 7, 23, 0, 0, 30, tzinfo=timezone.utc)


class PositionSnapshotContractTest(unittest.TestCase):

    def test_parse_flat_open_and_unknown_shapes(self):
        flat = parse_position_snapshot(_payload())
        open_balance = parse_position_snapshot(_payload(
            positionState="OPEN",
            availableVolume=Decimal("0.001"),
            totalVolume=Decimal("0.001"),
        ))
        open_order = parse_position_snapshot(_payload(
            positionState="OPEN",
            hasOpenOrders=True,
        ))
        unknown = parse_position_snapshot(_payload(
            positionState="UNKNOWN",
            availableVolume=None,
            lockedVolume=None,
            totalVolume=None,
            hasOpenOrders=None,
            code="position_ledger_unavailable",
        ))

        self.assertEqual(flat.position_state, PositionState.FLAT)
        self.assertEqual(flat.total_volume, Decimal("0"))
        self.assertEqual(flat.as_of, NOW)
        self.assertEqual(open_balance.position_state, PositionState.OPEN)
        self.assertEqual(open_balance.total_volume, Decimal("0.001"))
        self.assertTrue(open_order.has_open_orders)
        self.assertEqual(unknown.position_state, PositionState.UNKNOWN)
        self.assertIsNone(unknown.available_volume)
        self.assertIsNone(unknown.has_open_orders)

    def test_response_fields_must_match_exact_schema(self):
        payload = _payload()
        cases = (
            None,
            [],
            {key: value for key, value in payload.items() if key != "code"},
            {**payload, "extra": "not-allowed"},
        )
        for candidate in cases:
            with self.subTest(candidate=candidate):
                with self.assertRaisesRegex(
                    PositionSnapshotContractError,
                    "exact schema",
                ):
                    parse_position_snapshot(candidate)

    def test_schema_version_rejects_bool_and_unsupported_integer(self):
        for version in (True, 0, 2, "1"):
            with self.subTest(version=version):
                with self.assertRaises(PositionSnapshotContractError):
                    parse_position_snapshot(_payload(schemaVersion=version))

    def test_scope_enums_strings_source_and_base_currency_are_strict(self):
        cases = (
            {"profile": ""},
            {"profile": " test-btc"},
            {"market": "krw-btc"},
            {"mode": "dry_run"},
            {"mode": "PAPER"},
            {"positionState": "flat"},
            {"positionState": "CLOSED"},
            {"source": "UPBIT_ACCOUNT"},
            {"baseCurrency": "btc"},
            {"baseCurrency": "ETH"},
            {"code": " position_snapshot_available"},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                with self.assertRaises(PositionSnapshotContractError):
                    parse_position_snapshot(_payload(**changes))

        live = parse_position_snapshot(_payload(
            mode="LIVE",
            source="UPBIT_ACCOUNT",
        ))
        self.assertEqual(live.mode, "LIVE")

    def test_unknown_requires_null_exposure_and_non_available_code(self):
        base = {
            "positionState": "UNKNOWN",
            "availableVolume": None,
            "lockedVolume": None,
            "totalVolume": None,
            "hasOpenOrders": None,
            "code": "position_ledger_unavailable",
        }
        for field, value in (
            ("availableVolume", 0),
            ("lockedVolume", 0),
            ("totalVolume", 0),
            ("hasOpenOrders", False),
            ("code", "position_snapshot_available"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(PositionSnapshotContractError):
                    parse_position_snapshot(_payload(**{**base, field: value}))

        unknown_without_derived_base = parse_position_snapshot(_payload(
            market="INVALID",
            baseCurrency=None,
            **base,
        ))
        self.assertIsNone(unknown_without_derived_base.base_currency)

    def test_known_volumes_are_exact_nonnegative_json_numbers(self):
        invalid = (
            "0",
            True,
            0.0,
            -1,
            Decimal("-0.1"),
            Decimal("NaN"),
            Decimal("Infinity"),
            None,
        )
        for field in ("availableVolume", "lockedVolume", "totalVolume"):
            for value in invalid:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(PositionSnapshotContractError):
                        parse_position_snapshot(_payload(**{field: value}))

    def test_known_volume_sum_state_and_open_order_consistency(self):
        invalid = (
            {"availableVolume": 1, "lockedVolume": 1, "totalVolume": 1},
            {"positionState": "FLAT", "availableVolume": 1, "totalVolume": 1},
            {"positionState": "FLAT", "hasOpenOrders": True},
            {"positionState": "OPEN"},
            {"hasOpenOrders": None},
            {"hasOpenOrders": 0},
            {"code": "position_ledger_unavailable"},
            {"baseCurrency": None},
        )
        for changes in invalid:
            with self.subTest(changes=changes):
                with self.assertRaises(PositionSnapshotContractError):
                    parse_position_snapshot(_payload(**changes))

    def test_as_of_requires_canonical_utc_timestamp(self):
        accepted = parse_position_snapshot(_payload(
            asOf="2026-07-23T00:00:30.123456789Z",
        ))
        self.assertEqual(accepted.as_of.tzinfo, timezone.utc)
        self.assertEqual(accepted.as_of.microsecond, 123456)

        invalid = (
            None,
            "",
            "2026-07-23T00:00:30",
            "2026-07-23T00:00:30+00:00",
            "2026-07-23T09:00:30+09:00",
            "2026-07-23 00:00:30Z",
            "2026-07-23T00:00Z",
            "2026-02-30T00:00:30Z",
            "2026-07-23T00:00:30.1234567890Z",
            "２０２６-07-23T00:00:30Z",
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(PositionSnapshotContractError):
                    parse_position_snapshot(_payload(asOf=value))


class PositionSnapshotClientTest(unittest.TestCase):

    @patch("common.position_snapshot_client.requests.post")
    def test_query_sends_exact_scope_and_signs_exact_body(self, post):
        post.return_value = _FakeResponse(200, _payload())

        snapshot = _client().query(market="  krw-btc ")

        self.assertEqual(snapshot.position_state, PositionState.FLAT)
        post.assert_called_once()
        body = post.call_args.kwargs["data"]
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(
            set(json.loads(body)),
            {"schemaVersion", "profile", "market", "mode"},
        )
        self.assertEqual(
            json.loads(body),
            {
                "schemaVersion": 1,
                "profile": "test-btc",
                "market": "KRW-BTC",
                "mode": "DRY_RUN",
            },
        )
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
        self.assertEqual(headers["X-TradeCore-Service-Id"], "trade-research")

    def test_hmac_reuses_execution_query_known_vector(self):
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

    @patch("common.position_snapshot_client.requests.post")
    def test_query_rejects_each_response_scope_mismatch(self, post):
        for changes in (
            {"profile": "other"},
            {"market": "KRW-ETH", "baseCurrency": "ETH"},
            {"mode": "LIVE", "source": "UPBIT_ACCOUNT"},
        ):
            with self.subTest(changes=changes):
                post.return_value = _FakeResponse(200, _payload(**changes))
                with self.assertRaisesRegex(
                    PositionSnapshotContractError,
                    "scope mismatch",
                ):
                    _client().query(market="KRW-BTC")

    @patch("common.position_snapshot_client.requests.post")
    def test_transport_and_all_non_200_results_fail_closed(self, post):
        post.side_effect = requests.exceptions.Timeout("timeout")
        with self.assertRaises(PositionSnapshotQueryError):
            _client().query(market="KRW-BTC")

        post.side_effect = None
        for status in (400, 401, 403, 404, 409, 500, 503):
            with self.subTest(status=status):
                post.return_value = _FakeResponse(
                    status,
                    {"code": "hidden"},
                )
                with self.assertRaises(PositionSnapshotQueryError):
                    _client().query(market="KRW-BTC")

    @patch("common.position_snapshot_client.requests.post")
    def test_invalid_duplicate_and_nonfinite_json_fail_contract(self, post):
        bodies = (
            "{broken",
            "[]",
            json.dumps(_payload())[:-1] + ',"code":"duplicate"}',
            json.dumps(_payload()).replace(
                '"availableVolume": 0',
                '"availableVolume": NaN',
            ),
        )
        for body in bodies:
            with self.subTest(body=body):
                post.return_value = _FakeResponse(200, raw_text=body)
                with self.assertRaises(PositionSnapshotContractError):
                    _client().query(market="KRW-BTC")

    def test_constructor_rejects_invalid_auth_mode_timeout_and_scope(self):
        base = {
            "url": "http://trade-core/api/position-snapshots/query",
            "profile": "test-btc",
            "mode": "DRY_RUN",
            "service_id": "trade-research",
            "secret": "query-secret",
        }
        cases = (
            {"url": ""},
            {"profile": " test-btc"},
            {"mode": "PAPER"},
            {"service_id": " trade-research"},
            {"secret": "query-secret "},
            {"timeout": True},
            {"timeout": 0},
            {"timeout": -1},
            {"timeout": float("nan")},
            {"timeout": float("inf")},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                with self.assertRaises((ValueError, PositionSnapshotContractError)):
                    PositionSnapshotClient(**{**base, **changes})

        with self.assertRaises(ValueError):
            _client().query(market=" ")


class RequireFlatTest(unittest.TestCase):

    def test_fresh_flat_is_returned_including_max_age_boundary(self):
        client = _client()
        snapshot = parse_position_snapshot(_payload(
            asOf="2026-07-23T00:00:00Z",
        ))
        with patch.object(client, "query", return_value=snapshot) as query:
            result = client.require_flat(
                market="KRW-BTC",
                max_age=timedelta(seconds=30),
                now=NOW,
            )

        self.assertEqual(result, snapshot)
        query.assert_called_once_with(market="KRW-BTC")

    def test_default_now_is_sampled_after_core_returns_snapshot(self):
        client = _client()
        template = parse_position_snapshot(_payload())

        def core_query(*, market):
            self.assertEqual(market, "KRW-BTC")
            return replace(template, as_of=datetime.now(timezone.utc))

        with patch.object(client, "query", side_effect=core_query):
            result = client.require_flat(
                market="KRW-BTC",
                max_age=timedelta(seconds=1),
            )

        self.assertEqual(result.position_state, PositionState.FLAT)

    def test_stale_future_open_and_unknown_all_block(self):
        flat = parse_position_snapshot(_payload(
            asOf="2026-07-23T00:00:00Z",
        ))
        open_snapshot = parse_position_snapshot(_payload(
            positionState="OPEN",
            availableVolume=1,
            totalVolume=1,
        ))
        unknown = parse_position_snapshot(_payload(
            positionState="UNKNOWN",
            availableVolume=None,
            lockedVolume=None,
            totalVolume=None,
            hasOpenOrders=None,
            code="position_ledger_unavailable",
        ))
        cases = (
            (flat, timedelta(seconds=29), NOW, "stale"),
            (
                replace(flat, as_of=NOW + timedelta(microseconds=1)),
                timedelta(seconds=30),
                NOW,
                "future",
            ),
            (open_snapshot, timedelta(seconds=30), NOW, "OPEN"),
            (unknown, timedelta(seconds=30), NOW, "UNKNOWN"),
        )
        for snapshot, max_age, now, message in cases:
            with self.subTest(message=message):
                client = _client()
                with (
                    patch.object(client, "query", return_value=snapshot),
                    self.assertRaisesRegex(
                        PositionSnapshotBlockedError,
                        message,
                    ),
                ):
                    client.require_flat(
                        market="KRW-BTC",
                        max_age=max_age,
                        now=now,
                    )

    def test_invalid_freshness_policy_blocks_before_http(self):
        for max_age in (None, 30, timedelta(0), timedelta(seconds=-1)):
            with self.subTest(max_age=max_age):
                client = _client()
                with (
                    patch.object(client, "query") as query,
                    self.assertRaises(ValueError),
                ):
                    client.require_flat(
                        market="KRW-BTC",
                        max_age=max_age,
                        now=NOW,
                    )
                query.assert_not_called()

        client = _client()
        with (
            patch.object(client, "query") as query,
            self.assertRaises(ValueError),
        ):
            client.require_flat(
                market="KRW-BTC",
                max_age=timedelta(seconds=30),
                now=datetime(2026, 7, 23, 0, 0, 30),
            )
        query.assert_not_called()

    @patch("common.position_snapshot_client.requests.post")
    def test_auth_non_200_schema_and_scope_failures_are_not_swallowed(
        self,
        post,
    ):
        client = _client()
        post.side_effect = requests.exceptions.Timeout("timeout")
        with self.assertRaises(PositionSnapshotQueryError):
            client.require_flat(
                market="KRW-BTC",
                max_age=timedelta(seconds=30),
                now=NOW,
            )

        post.side_effect = None
        cases = (
            (
                _FakeResponse(401, {"code": "unauthorized"}),
                PositionSnapshotQueryError,
            ),
            (
                _FakeResponse(200, {**_payload(), "schemaVersion": 2}),
                PositionSnapshotContractError,
            ),
            (
                _FakeResponse(200, {**_payload(), "profile": "other"}),
                PositionSnapshotContractError,
            ),
        )
        for response, error in cases:
            with self.subTest(error=error):
                post.return_value = response
                with self.assertRaises(error):
                    client.require_flat(
                        market="KRW-BTC",
                        max_age=timedelta(seconds=30),
                        now=NOW,
                    )


def _client() -> PositionSnapshotClient:
    return PositionSnapshotClient(
        url="http://trade-core/api/position-snapshots/query",
        profile="test-btc",
        mode="DRY_RUN",
        service_id="trade-research",
        secret="query-secret",
    )


def _payload(**changes) -> dict:
    payload = {
        "schemaVersion": 1,
        "profile": "test-btc",
        "market": "KRW-BTC",
        "mode": "DRY_RUN",
        "positionState": "FLAT",
        "baseCurrency": "BTC",
        "availableVolume": 0,
        "lockedVolume": 0,
        "totalVolume": 0,
        "hasOpenOrders": False,
        "source": "DRY_RUN_VIRTUAL_LEDGER",
        "asOf": "2026-07-23T00:00:30Z",
        "code": "position_snapshot_available",
    }
    payload.update(changes)
    return payload


class _FakeResponse:

    def __init__(
        self,
        status_code: int,
        payload: dict | None = None,
        *,
        raw_text: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = raw_text if raw_text is not None else json.dumps(payload)


if __name__ == "__main__":
    unittest.main()

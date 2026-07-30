from __future__ import annotations

import hashlib
import json
import unittest
from decimal import Decimal
from pathlib import Path

from trade_research.paper_trading import (
    FeeRateSource,
    ForwardFillPolicy,
    ForwardGrossMarkPolicy,
    HistoricalFillPolicy,
    HistoricalGrossMarkPolicy,
    LiquidationMarkPolicy,
    MddEquityBasis,
    PaperTradingPolicies,
    PaperTradingSettings,
    RoundingPolicy,
    UnclosedPositionPolicy,
    calculate_buy,
    calculate_risk_point,
    calculate_sell,
    calculate_valuation,
)


FIXTURE_PATH = (
    Path(__file__).parent / "fixtures" / "contracts" / "paper_trading_v1_golden.json"
)
FIXTURE_SHA256 = "11cae958251c5bdeb3ec91a36bcd99ffd9a30b7f30c0b949ad4462df28843603"


class PaperTradingGoldenContractTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        fixture_bytes = FIXTURE_PATH.read_bytes()
        digest = hashlib.sha256(fixture_bytes).hexdigest()
        if digest != FIXTURE_SHA256:
            raise AssertionError(f"paper trading golden fixture SHA-256 changed: {digest}")
        cls.golden = json.loads(fixture_bytes)
        cls.settings = _settings(cls.golden["settings"])

    def test_freezes_required_settings_rate_unit_rounding_and_policy_names(self):
        self.assertEqual(self.golden["contract"], "paper-trading-accounting-v1")
        self.assertEqual(self.golden["schemaVersion"], 1)
        self.assertEqual(
            self.golden["units"]["feeRate"],
            "DECIMAL_MULTIPLIER_ONE_IS_100_PERCENT",
        )
        self.assertEqual(Decimal(self.golden["units"]["feeRateExample"]["rate"]), Decimal("0.0005"))
        self.assertEqual(Decimal(self.golden["units"]["feeRateExample"]["percent"]), Decimal("0.05"))
        self.assertEqual(self.golden["rounding"]["volumeRounding"], "DOWN")
        self.assertEqual(
            self.golden["rounding"]["intermediateMoneyRounding"], "NONE_EXACT_DECIMAL"
        )
        self.assertEqual(
            self.golden["rounding"]["ratioRounding"], "PRECISION_38_HALF_EVEN"
        )
        required = set(self.golden["requiredSettings"])
        self.assertEqual(
            required,
            {
                "initialCashKrw",
                "buyOrderNotionalKrw",
                "bidFeeRate",
                "askFeeRate",
                "feeRateSource",
                "minOrderNotionalKrw",
                "volumeQuantum",
            },
        )
        self.assertTrue(required.isdisjoint({"bidFeePercent", "askFeePercent", "feePctPerSide"}))

        minimum_order = self.golden["minimumOrder"]
        self.assertEqual(Decimal(minimum_order["notionalKrw"]), Decimal("5500"))
        self.assertEqual(
            Decimal(minimum_order["exchangeObservedMinimumNotionalKrw"]),
            Decimal("5000"),
        )
        self.assertEqual(
            minimum_order["policySource"],
            "PROJECT_CONSERVATIVE_GATE_USER_DECISION_2026_07_28",
        )

        policies = self.golden["policies"]
        parsed = PaperTradingPolicies(
            HistoricalFillPolicy(policies["historicalFill"]),
            ForwardFillPolicy(policies["forwardFill"]),
            HistoricalGrossMarkPolicy(policies["historicalGrossMark"]),
            ForwardGrossMarkPolicy(policies["forwardGrossMark"]),
            LiquidationMarkPolicy(policies["liquidationMark"]),
            MddEquityBasis(policies["mddEquityBasis"]),
            UnclosedPositionPolicy(policies["unclosedPosition"]),
            RoundingPolicy(self.golden["rounding"]["policy"]),
        )
        self.assertIs(parsed.mdd_equity_basis, MddEquityBasis.LIQUIDATION_EQUITY_V1)
        with self.assertRaises(ValueError):
            HistoricalFillPolicy("NEXT_CANDLE_OPEN_FULL")

    def test_calculates_every_buy_and_sell_golden_vector(self):
        for vector in self.golden["vectors"]["buy"]:
            with self.subTest(vector=vector["id"]):
                actual = calculate_buy(self.settings, Decimal(vector["fillPriceKrw"]))
                _assert_order(self, vector["expected"], actual)
        for vector in self.golden["vectors"]["sell"]:
            with self.subTest(vector=vector["id"]):
                actual = calculate_sell(
                    self.settings,
                    Decimal(vector["strategyOwnedRemainingVolume"]),
                    Decimal(vector["fillPriceKrw"]),
                    Decimal(vector["executedVolume"]),
                )
                _assert_order(self, vector["expected"], actual)

    def test_separates_gross_and_liquidation_equity_and_uses_liquidation_for_mdd(self):
        for vector in self.golden["vectors"]["valuation"]:
            with self.subTest(vector=vector["id"]):
                actual = calculate_valuation(
                    self.settings,
                    Decimal(vector["cashBalanceKrw"]),
                    Decimal(vector["assetVolume"]),
                    Decimal(vector["grossMarkPriceKrw"]),
                    Decimal(vector["estimatedSellFillPriceKrw"]),
                )
                expected = vector["expected"]
                self.assertEqual(actual.gross_equity_krw, Decimal(expected["grossEquityKrw"]))
                self.assertEqual(
                    actual.liquidation_gross_amount_krw,
                    Decimal(expected["liquidationGrossAmountKrw"]),
                )
                self.assertEqual(actual.liquidation_fee_krw, Decimal(expected["liquidationFeeKrw"]))
                self.assertEqual(
                    actual.liquidation_equity_krw,
                    Decimal(expected["liquidationEquityKrw"]),
                )
        for vector in self.golden["vectors"]["risk"]:
            with self.subTest(vector=vector["id"]):
                actual = calculate_risk_point(
                    Decimal(vector["previousPeakEquityKrw"]),
                    Decimal(vector["previousMdd"]),
                    Decimal(vector["liquidationEquityKrw"]),
                )
                expected = vector["expected"]
                self.assertEqual(actual.peak_equity_krw, Decimal(expected["peakEquityKrw"]))
                self.assertEqual(actual.drawdown, Decimal(expected["drawdown"]))
                self.assertEqual(actual.mdd, Decimal(expected["mdd"]))

    def test_fails_closed_for_missing_or_invalid_required_values_and_oversell(self):
        valid = self.golden["settings"]
        with self.assertRaisesRegex(ValueError, "initialCashKrw is required"):
            _settings({**valid, "initialCashKrw": None})
        with self.assertRaisesRegex(ValueError, "initialCashKrw must be positive"):
            _settings({**valid, "initialCashKrw": "0"})
        with self.assertRaisesRegex(ValueError, r"bidFeeRate must be in \[0, 1\)"):
            _settings({**valid, "bidFeeRate": "-0.0005"})
        with self.assertRaisesRegex(
            ValueError, "executedVolume must not exceed strategyOwnedRemainingVolume"
        ):
            calculate_sell(
                self.settings,
                Decimal("0.00005802"),
                Decimal("100000000"),
                Decimal("0.00005803"),
            )


def _settings(node: dict[str, object]) -> PaperTradingSettings:
    def required_decimal(field: str) -> Decimal | None:
        value = node[field]
        return None if value is None else Decimal(str(value))

    return PaperTradingSettings(
        required_decimal("initialCashKrw"),  # type: ignore[arg-type]
        required_decimal("buyOrderNotionalKrw"),  # type: ignore[arg-type]
        required_decimal("bidFeeRate"),  # type: ignore[arg-type]
        required_decimal("askFeeRate"),  # type: ignore[arg-type]
        FeeRateSource(str(node["feeRateSource"])),
        required_decimal("minOrderNotionalKrw"),  # type: ignore[arg-type]
        required_decimal("volumeQuantum"),  # type: ignore[arg-type]
    )


def _assert_order(test: unittest.TestCase, expected: dict[str, str], actual: object) -> None:
    test.assertEqual(actual.outcome.value, expected["outcome"])
    test.assertEqual(actual.position.value, expected["position"])
    fields = {
        "requestedNotionalKrw": "requested_notional_krw",
        "requestedVolume": "requested_volume",
        "requestedGrossAmountKrw": "requested_gross_amount_krw",
        "executedVolume": "executed_volume",
        "grossAmountKrw": "gross_amount_krw",
        "feeRate": "fee_rate",
        "feeAmountKrw": "fee_amount_krw",
        "cashDeltaKrw": "cash_delta_krw",
        "assetDelta": "asset_delta",
        "strategyRemainingVolume": "strategy_remaining_volume",
    }
    for fixture_field, attribute in fields.items():
        test.assertEqual(getattr(actual, attribute), Decimal(expected[fixture_field]), fixture_field)


if __name__ == "__main__":
    unittest.main()

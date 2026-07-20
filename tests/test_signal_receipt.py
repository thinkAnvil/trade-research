import unittest

from common.signal_receipt import (
    ReceiptOutcome,
    SignalResponseContractError,
    classify_core_signal_response,
    parse_core_signal_response,
)


class SignalReceiptClassifierTest(unittest.TestCase):

    def test_all_core_order_statuses_have_explicit_outcomes(self):
        cases = (
            ("PENDING", True, ReceiptOutcome.UNRESOLVED),
            ("PARTIALLY_FILLED", True, ReceiptOutcome.UNRESOLVED),
            ("FILLED", True, ReceiptOutcome.CONFIRMED_FILLED),
            ("CANCELLED_PARTIALLY_FILLED", True, ReceiptOutcome.UNRESOLVED),
            ("CANCELLED", False, ReceiptOutcome.CONFIRMED_NO_FILL),
            ("FAILED", False, ReceiptOutcome.CONFIRMED_NO_FILL),
        )

        for status, executed, expected in cases:
            with self.subTest(status=status):
                response = parse_core_signal_response(
                    _order_payload(status=status, executed=executed),
                    expected_action="BUY",
                )
                outcome = classify_core_signal_response(200, response)
                self.assertEqual(outcome, expected)

    def test_executed_true_is_not_used_as_full_fill_boolean(self):
        response = parse_core_signal_response(
            _order_payload(status="PENDING", executed=True),
            expected_action="BUY",
        )

        self.assertTrue(response.executed)
        self.assertEqual(
            classify_core_signal_response(200, response),
            ReceiptOutcome.UNRESOLVED,
        )

    def test_reason_text_does_not_change_machine_outcome(self):
        outcomes = []
        for reason in ("order executed", "완료", "arbitrary human text"):
            response = parse_core_signal_response(
                {**_order_payload(status="FILLED", executed=True), "reason": reason},
                expected_action="BUY",
            )
            outcomes.append(classify_core_signal_response(200, response))

        self.assertEqual(outcomes, [ReceiptOutcome.CONFIRMED_FILLED] * 3)

    def test_extra_fields_are_allowed_and_preserved(self):
        response = parse_core_signal_response(
            {
                **_order_payload(status="FILLED", executed=True),
                "correlationId": "future-correlation",
            },
            expected_action="BUY",
        )

        self.assertEqual(
            response.extra_fields,
            {"correlationId": "future-correlation"},
        )

    def test_missing_wrong_schema_wrong_type_and_side_mismatch_fail_closed(self):
        valid = _order_payload(status="FILLED", executed=True)
        cases = (
            {key: value for key, value in valid.items() if key != "schemaVersion"},
            {**valid, "schemaVersion": 2},
            {**valid, "schemaVersion": True},
            {**valid, "executed": 1},
            {**valid, "side": "SELL"},
            {**valid, "status": "UNKNOWN"},
        )

        for payload in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(SignalResponseContractError):
                    parse_core_signal_response(payload, expected_action="BUY")


def _order_payload(*, status: str, executed: bool) -> dict:
    return {
        "schemaVersion": 1,
        "executed": executed,
        "submittedNow": True,
        "reconciliationRequired": False,
        "orderId": "order-1",
        "side": "BUY",
        "status": status,
        "dryRun": False,
        "reason": "order executed",
        "code": "order_executed",
    }


if __name__ == "__main__":
    unittest.main()

import unittest

from common.signal_receipt import (
    ReceiptOutcome,
    SignalResponseContractError,
    classify_core_signal_response,
    parse_core_signal_response,
)


DECISION_ID = "dec-v2-" + "1" * 64
DELIVERY_ID = "del-v2-" + "2" * 64
BODY_SHA256 = "3" * 64


class SignalReceiptClassifierTest(unittest.TestCase):

    def test_all_new_order_statuses_have_explicit_outcomes(self):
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
                response = _parse(_order_payload(status=status, executed=executed))
                self.assertEqual(classify_core_signal_response(200, response), expected)

    def test_executed_true_is_not_used_as_full_fill_boolean(self):
        response = _parse(_order_payload(status="PENDING", executed=True))
        self.assertTrue(response.executed)
        self.assertEqual(
            classify_core_signal_response(200, response),
            ReceiptOutcome.UNRESOLVED,
        )

    def test_replayed_filled_is_confirmed_and_replayed_pending_is_unresolved(self):
        filled = _parse(_replayed_order_payload(status="FILLED", executed=True))
        pending = _parse(_replayed_order_payload(status="PENDING", executed=True))

        self.assertTrue(filled.replayed)
        self.assertEqual(
            classify_core_signal_response(200, filled),
            ReceiptOutcome.CONFIRMED_FILLED,
        )
        self.assertEqual(
            classify_core_signal_response(200, pending),
            ReceiptOutcome.UNRESOLVED,
        )

    def test_replay_cannot_claim_a_new_submission(self):
        with self.assertRaises(SignalResponseContractError):
            _parse({
                **_replayed_order_payload(status="FILLED", executed=True),
                "submittedNow": True,
            })

    def test_reason_text_does_not_change_machine_outcome(self):
        outcomes = []
        for reason in ("order executed", "완료", "arbitrary human text"):
            response = _parse({
                **_order_payload(status="FILLED", executed=True),
                "reason": reason,
            })
            outcomes.append(classify_core_signal_response(200, response))
        self.assertEqual(outcomes, [ReceiptOutcome.CONFIRMED_FILLED] * 3)

    def test_existing_terminal_order_always_requires_authoritative_query(self):
        for status in ("FILLED", "CANCELLED_PARTIALLY_FILLED", "CANCELLED", "FAILED"):
            with self.subTest(status=status):
                response = _parse(_existing_order_payload(status=status))
                self.assertTrue(response.reconciliation_required)
                self.assertEqual(
                    classify_core_signal_response(200, response),
                    ReceiptOutcome.UNRESOLVED,
                )

    def test_existing_order_flags_are_strict(self):
        invalid = (
            {**_existing_order_payload(status="FILLED"), "executed": True},
            {**_existing_order_payload(status="FILLED"), "submittedNow": True},
            {**_existing_order_payload(status="FILLED"), "reconciliationRequired": False},
        )
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(SignalResponseContractError):
                    _parse(payload)

    def test_http_202_is_always_unresolved(self):
        response = _parse(_no_order_payload(code="idempotency_in_progress"))
        self.assertEqual(
            classify_core_signal_response(202, response),
            ReceiptOutcome.UNRESOLVED,
        )

    def test_expired_binding_is_confirmed_no_order(self):
        response = _parse(_no_order_payload(code="signal_expired"))
        self.assertEqual(
            classify_core_signal_response(410, response),
            ReceiptOutcome.CONFIRMED_NO_ORDER,
        )

    def test_project_minimum_rejection_is_terminal_confirmed_no_order(self):
        response = _parse(_no_order_payload(code="rejected_min_notional"))

        self.assertEqual(
            classify_core_signal_response(200, response),
            ReceiptOutcome.CONFIRMED_NO_ORDER,
        )

    def test_exact_response_fields_reject_missing_and_unknown(self):
        valid = _order_payload(status="FILLED", executed=True)
        invalid = (
            {key: value for key, value in valid.items() if key != "requestBodySha256"},
            {**valid, "futureField": "not-frozen"},
        )
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(SignalResponseContractError):
                    _parse(payload)

    def test_all_response_correlations_must_match_exact_request(self):
        valid = _order_payload(status="FILLED", executed=True)
        cases = (
            ({**valid, "decisionId": "different"}, "response_correlation_mismatch"),
            ({**valid, "deliveryId": "different", "correlationId": "different"}, "response_correlation_mismatch"),
            ({**valid, "correlationId": "different"}, "response_correlation_mismatch"),
            ({**valid, "requestBodySha256": "4" * 64}, "response_correlation_mismatch"),
            ({**valid, "requestBodySha256": "sha256:" + BODY_SHA256}, "invalid_response_contract"),
            ({**valid, "requestBodySha256": "A" * 64}, "invalid_response_contract"),
        )
        for payload, code in cases:
            with self.subTest(code=code, payload=payload):
                with self.assertRaises(SignalResponseContractError) as caught:
                    _parse(payload)
                self.assertEqual(caught.exception.code, code)

    def test_response_strings_reject_boundary_whitespace(self):
        valid = _order_payload(status="FILLED", executed=True)
        invalid = (
            {**valid, "decisionId": f" {DECISION_ID}"},
            {
                **valid,
                "deliveryId": f"{DELIVERY_ID} ",
                "correlationId": f"{DELIVERY_ID} ",
            },
            {**valid, "reason": " order executed"},
            {**valid, "code": "order_executed\t"},
        )
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(SignalResponseContractError) as caught:
                    _parse(payload)
                self.assertEqual(
                    caught.exception.code,
                    "invalid_response_contract",
                )

    def test_wrong_schema_type_side_and_status_fail_closed(self):
        valid = _order_payload(status="FILLED", executed=True)
        invalid = (
            {**valid, "schemaVersion": 1},
            {**valid, "schemaVersion": True},
            {**valid, "executed": 1},
            {**valid, "replayed": 0},
            {**valid, "side": "SELL"},
            {**valid, "status": "UNKNOWN"},
        )
        for payload in invalid:
            with self.subTest(payload=payload):
                with self.assertRaises(SignalResponseContractError):
                    _parse(payload)


def _parse(payload: dict):
    return parse_core_signal_response(
        payload,
        expected_action="BUY",
        expected_decision_id=DECISION_ID,
        expected_delivery_id=DELIVERY_ID,
        expected_request_body_sha256=BODY_SHA256,
    )


def _base_payload() -> dict:
    return {
        "schemaVersion": 2,
        "executed": False,
        "submittedNow": False,
        "replayed": False,
        "reconciliationRequired": False,
        "decisionId": DECISION_ID,
        "deliveryId": DELIVERY_ID,
        "correlationId": DELIVERY_ID,
        "requestBodySha256": BODY_SHA256,
        "orderId": None,
        "side": None,
        "status": None,
        "dryRun": None,
        "reason": "safe public reason",
        "code": "no_order",
    }


def _order_payload(*, status: str, executed: bool) -> dict:
    return {
        **_base_payload(),
        "executed": executed,
        "submittedNow": True,
        "orderId": "order-1",
        "side": "BUY",
        "status": status,
        "dryRun": False,
        "reason": "order executed",
        "code": "order_executed",
    }


def _replayed_order_payload(*, status: str, executed: bool) -> dict:
    return {
        **_order_payload(status=status, executed=executed),
        "submittedNow": False,
        "replayed": True,
    }


def _existing_order_payload(*, status: str) -> dict:
    return {
        **_order_payload(status=status, executed=False),
        "submittedNow": False,
        "reconciliationRequired": True,
        "code": "existing_order",
    }


def _no_order_payload(*, code: str) -> dict:
    return {**_base_payload(), "code": code}


if __name__ == "__main__":
    unittest.main()

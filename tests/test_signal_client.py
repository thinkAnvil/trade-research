import hashlib
import hmac
import unittest

from common.signal_client import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    _canonical_body,
    _signature_headers,
)


class SignalClientSigningTest(unittest.TestCase):

    def test_canonical_body_is_stable(self):
        body = _canonical_body({"market": "KRW-BTC", "action": "BUY"})

        self.assertEqual(body, b'{"action":"BUY","market":"KRW-BTC"}')

    def test_signature_headers_match_trade_core_contract(self):
        body = b'{"action":"BUY","market":"KRW-BTC"}'
        headers = _signature_headers(body, "secret", timestamp=123)
        expected = hmac.new(b"secret", b"123." + body, hashlib.sha256).hexdigest()

        self.assertEqual(headers[TIMESTAMP_HEADER], "123")
        self.assertEqual(headers[SIGNATURE_HEADER], expected)
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_signature_requires_secret(self):
        with self.assertRaises(ValueError):
            _signature_headers(b"{}", "")


if __name__ == "__main__":
    unittest.main()

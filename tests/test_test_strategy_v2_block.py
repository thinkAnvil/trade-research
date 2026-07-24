from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import strategy.test_strategy as test_strategy


class SyntheticStrategyV2BlockTest(unittest.TestCase):

    def test_unbound_synthetic_actions_never_reach_http(self):
        args = SimpleNamespace(
            market="KRW-BTC",
            interval=15,
            trade_core_url="http://trade-core/api/signals",
        )
        with (
            patch.object(test_strategy, "parse_args", return_value=args),
            patch.object(test_strategy, "setup_logging"),
            patch("requests.post") as post,
        ):
            test_strategy.main()

        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()

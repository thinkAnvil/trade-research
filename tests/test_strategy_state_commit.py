import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

import strategy.avg_rsi.core as avg_rsi_core
import strategy.live_strategy as live_strategy


class LiveStrategyStateCommitTest(unittest.TestCase):

    def test_failed_buy_or_sell_does_not_commit_next_position(self):
        for action in ("BUY", "SELL"):
            with self.subTest(action=action):
                _, _, send_signal, save_state = self._run(action, signal_result=None)

                send_signal.assert_called_once()
                save_state.assert_not_called()

    def test_successful_buy_or_sell_commits_next_position(self):
        for action in ("BUY", "SELL"):
            with self.subTest(action=action):
                _, next_state, send_signal, save_state = self._run(
                    action,
                    signal_result=_receipt(True, "CONFIRMED_FILLED"),
                )

                send_signal.assert_called_once()
                save_state.assert_called_once_with(Path("state.json"), next_state)

    def test_hold_and_dry_run_preserve_non_order_state_rules(self):
        cases = (
            ("HOLD", True, False, None, False),
            ("HOLD", True, True, None, True),
            ("BUY", False, False, None, False),
            ("SELL", False, False, None, False),
        )
        for action, send, send_hold, signal_result, expected_send in cases:
            with self.subTest(action=action, send=send, send_hold=send_hold):
                _, next_state, send_signal, save_state = self._run(
                    action,
                    send=send,
                    send_hold=send_hold,
                    signal_result=signal_result,
                )

                if expected_send:
                    send_signal.assert_called_once()
                else:
                    send_signal.assert_not_called()
                save_state.assert_called_once_with(Path("state.json"), next_state)

    def test_news_filter_block_keeps_current_state_instead_of_buy_state(self):
        current_state = SimpleNamespace(position="FLAT", entry_price=None)
        next_state = object()
        decision = _decision("BUY")

        with (
            patch.object(live_strategy, "fetch_candles", return_value=_candles()),
            patch.object(live_strategy, "ExecutionGuardStore", return_value=_ClearGuard()),
            patch.object(live_strategy, "add_indicators", return_value=object()),
            patch.object(live_strategy, "load_state", return_value=current_state),
            patch.object(live_strategy, "decide", return_value=(decision, next_state)),
            patch.object(live_strategy, "news_filter", return_value=("HOLD", "blocked")),
            patch.object(live_strategy, "send_signal") as send_signal,
            patch.object(live_strategy, "save_state") as save_state,
        ):
            live_strategy.run_cycle(
                SimpleNamespace(market="KRW-BTC"),
                Path("state.json"),
                "minutes/10",
                10,
                True,
                False,
                "http://trade-core/api/signals",
            )

        send_signal.assert_not_called()
        save_state.assert_called_once_with(Path("state.json"), current_state)
        self.assertEqual(decision.position_after, "FLAT")
        self.assertIsNone(decision.entry_price)
        self.assertIn("news filter: blocked", decision.reason)

    def _run(
        self,
        action: str,
        *,
        send: bool = True,
        send_hold: bool = False,
        signal_result=None,
    ):
        current_state = object()
        next_state = object()
        decision = _decision(action)

        if send and action in {"BUY", "SELL"} and signal_result is None:
            signal_result = _receipt(False, "UNRESOLVED")

        with (
            patch.object(live_strategy, "fetch_candles", return_value=_candles()),
            patch.object(live_strategy, "ExecutionGuardStore", return_value=_ClearGuard()),
            patch.object(live_strategy, "add_indicators", return_value=object()),
            patch.object(live_strategy, "load_state", return_value=current_state),
            patch.object(live_strategy, "decide", return_value=(decision, next_state)),
            patch.object(live_strategy, "news_filter", return_value=(action, "allowed")),
            patch.object(live_strategy, "send_signal", return_value=signal_result) as send_signal,
            patch.object(live_strategy, "save_state") as save_state,
        ):
            live_strategy.run_cycle(
                SimpleNamespace(market="KRW-BTC"),
                Path("state.json"),
                "minutes/10",
                10,
                send,
                send_hold,
                "http://trade-core/api/signals",
            )

        return current_state, next_state, send_signal, save_state


class AvgRsiStateCommitTest(unittest.TestCase):

    def test_failed_buy_or_sell_does_not_commit_next_position(self):
        for action in ("BUY", "SELL"):
            with self.subTest(action=action):
                _, send_signal, save_state = self._run(action, signal_result=None)

                send_signal.assert_called_once()
                save_state.assert_not_called()

    def test_successful_buy_or_sell_commits_next_position(self):
        for action in ("BUY", "SELL"):
            with self.subTest(action=action):
                next_state, send_signal, save_state = self._run(
                    action,
                    signal_result=_receipt(True, "CONFIRMED_FILLED"),
                )

                send_signal.assert_called_once()
                save_state.assert_called_once_with(Path("state.json"), next_state)

    def test_hold_and_dry_run_preserve_non_order_state_rules(self):
        cases = (
            ("HOLD", True, False, None, False),
            ("HOLD", True, True, None, True),
            ("BUY", False, False, None, False),
            ("SELL", False, False, None, False),
        )
        for action, send, send_hold, signal_result, expected_send in cases:
            with self.subTest(action=action, send=send, send_hold=send_hold):
                next_state, send_signal, save_state = self._run(
                    action,
                    send=send,
                    send_hold=send_hold,
                    signal_result=signal_result,
                )

                if expected_send:
                    send_signal.assert_called_once()
                else:
                    send_signal.assert_not_called()
                save_state.assert_called_once_with(Path("state.json"), next_state)

    def test_no_save_state_flag_still_prevents_state_write(self):
        _, _, save_state = self._run(
            "BUY",
            send=False,
            no_save_state=True,
        )

        save_state.assert_not_called()

    def _run(
        self,
        action: str,
        *,
        send: bool = True,
        send_hold: bool = False,
        signal_result=None,
        no_save_state: bool = False,
    ):
        args = SimpleNamespace(
            market="KRW-BTC",
            data_dir=Path("data"),
            allow_trend_entry=False,
            reset_state=False,
            send=send,
            send_hold=send_hold,
            no_save_state=no_save_state,
            trade_core_url="http://trade-core/api/signals",
        )
        next_state = object()
        decision = _decision(action)

        if send and action in {"BUY", "SELL"} and signal_result is None:
            signal_result = _receipt(False, "UNRESOLVED")

        with (
            patch.object(avg_rsi_core, "parse_args", return_value=args),
            patch.object(avg_rsi_core, "state_path_for", return_value=Path("state.json")),
            patch.object(avg_rsi_core, "ExecutionGuardStore", return_value=_ClearGuard()),
            patch.object(avg_rsi_core, "load_data", return_value=object()),
            patch.object(avg_rsi_core, "add_indicators", return_value=object()),
            patch.object(avg_rsi_core, "load_state", return_value=object()),
            patch.object(avg_rsi_core, "decide", return_value=(decision, next_state)),
            patch.object(avg_rsi_core, "print_decision"),
            patch.object(avg_rsi_core, "send_signal", return_value=signal_result) as send_signal,
            patch.object(avg_rsi_core, "save_state") as save_state,
        ):
            avg_rsi_core.main()

        return next_state, send_signal, save_state


class AvgRsiParityTest(unittest.TestCase):

    def test_script_and_package_core_are_byte_identical(self):
        package_core = Path(avg_rsi_core.__file__)
        script_copy = package_core.parents[1] / "avg_rsi.py"

        self.assertEqual(script_copy.read_bytes(), package_core.read_bytes())


class _ClearGuard:

    def market_lock(self, market):
        return nullcontext()

    def assert_clear(self, market):
        return None


def _receipt(confirmed_filled: bool, outcome: str):
    return SimpleNamespace(
        confirmed_filled=confirmed_filled,
        outcome=SimpleNamespace(value=outcome),
    )
def _decision(action: str):
    position_before = "LONG" if action == "SELL" else "FLAT"
    position_after = "LONG" if action == "BUY" else "FLAT"
    return SimpleNamespace(
        market="KRW-BTC",
        action=action,
        reason="test decision",
        position_before=position_before,
        position_after=position_after,
        close=100_000_000.0,
        rsi=50.0,
        atr_pct=0.01,
        volume_ratio=1.0,
        entry_price=100_000_000.0 if position_after == "LONG" else None,
        date="2026-07-18T00:00:00Z",
    )


def _candles():
    return pd.DataFrame({"date": ["2026-07-18T00:00:00Z"]})


if __name__ == "__main__":
    unittest.main()

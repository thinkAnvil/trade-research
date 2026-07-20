import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

import strategy.scalping.live as scalping_live


class ScalpingStateCommitTest(unittest.TestCase):

    def test_buy_only_saves_position_after_confirmed_fill(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                with self._patch_cycle(
                    signal="BUY",
                    position=None,
                    receipt=_receipt(confirmed),
                ) as patched:
                    scalping_live.run_cycle(
                        patched.strategy,
                        patched.cfg,
                        True,
                        "http://trade-core/api/signals",
                        Path("data/scalping_position_KRW_BTC.json"),
                    )

                if confirmed:
                    patched.save_position.assert_called_once()
                else:
                    patched.save_position.assert_not_called()

    def test_sell_only_clears_position_after_confirmed_fill(self):
        position = {
            "entry_price": 90.0,
            "entry_time": "2026-07-20T00:00:00+00:00",
            "stop_price": None,
            "max_hold_minutes": None,
        }
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                with self._patch_cycle(
                    signal="SELL",
                    position=position,
                    receipt=_receipt(confirmed),
                ) as patched:
                    scalping_live.run_cycle(
                        patched.strategy,
                        patched.cfg,
                        True,
                        "http://trade-core/api/signals",
                        Path("data/scalping_position_KRW_BTC.json"),
                    )

                if confirmed:
                    patched.clear_position.assert_called_once()
                else:
                    patched.clear_position.assert_not_called()

    def _patch_cycle(self, *, signal: str, position, receipt):
        frame = pd.DataFrame([{
            "date": "2026-07-20T00:00:00Z",
            "signal": signal,
            "state": "bull",
            "conviction": 1.0,
            "close": 100.0,
            "atr": None,
        }])
        strategy = SimpleNamespace(generate_signals=lambda value: value)
        market = SimpleNamespace(symbol="KRW-BTC", unit="minutes/1", candle_count=1)
        cfg = SimpleNamespace(
            market=market,
            atr_stop=None,
            all_states=lambda: [],
            state=lambda value: None,
        )

        stack = ExitStack()
        stack.enter_context(patch.object(scalping_live, "ExecutionGuardStore", return_value=_ClearGuard()))
        stack.enter_context(patch.object(scalping_live, "fetch_candles", return_value=frame.copy()))
        stack.enter_context(patch.object(scalping_live, "_load_position", return_value=position))
        send_signal = stack.enter_context(
            patch.object(scalping_live, "send_signal", return_value=receipt)
        )
        save_position = stack.enter_context(patch.object(scalping_live, "_save_position"))
        clear_position = stack.enter_context(patch.object(scalping_live, "_clear_position"))
        patched = SimpleNamespace(
            strategy=strategy,
            cfg=cfg,
            send_signal=send_signal,
            save_position=save_position,
            clear_position=clear_position,
        )

        class _Context:

            def __enter__(self):
                return patched

            def __exit__(self, exc_type, exc, tb):
                stack.close()
                return False

        return _Context()


class _ClearGuard:

    def market_lock(self, market):
        return nullcontext()

    def assert_clear(self, market):
        return None


def _receipt(confirmed: bool):
    return SimpleNamespace(
        confirmed_filled=confirmed,
        outcome=SimpleNamespace(
            value="CONFIRMED_FILLED" if confirmed else "UNRESOLVED"
        ),
    )


if __name__ == "__main__":
    unittest.main()

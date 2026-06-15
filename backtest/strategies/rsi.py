"""
RSI 역추세 전략.

실행:
    .venv/bin/python -m backtest.strategies.rsi
"""

import pandas as pd

from backtest.strategies.engine import BaseStrategy


class RsiStrategy(BaseStrategy):

    name = "rsi"

    def __init__(self, market="KRW-BTC", unit="minutes/5",
                 period=14, oversold=30, overbought=70, stop_loss=None):
        super().__init__(market, unit, stop_loss=stop_loss,
                         period=period, oversold=oversold, overbought=overbought)
        self.period = period
        self.oversold = oversold
        self.overbought = overbought

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        delta = df["close"].diff()
        gain = delta.clip(lower=0).rolling(self.period).mean()
        loss = (-delta.clip(upper=0)).rolling(self.period).mean()
        rs = gain / loss.replace(0, float("nan"))
        df["rsi"] = 100 - 100 / (1 + rs)

        df["signal"] = None
        df.loc[df["rsi"] < self.oversold,  "signal"] = "BUY"
        df.loc[df["rsi"] > self.overbought, "signal"] = "SELL"
        return df


if __name__ == "__main__":
    from common.store import init_db
    init_db()
    RsiStrategy().run()

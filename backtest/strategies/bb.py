"""
볼린저밴드 수축 돌파 전략.

실행:
    .venv/bin/python -m backtest.strategies.bb
"""

import pandas as pd

from backtest.strategies.engine import BaseStrategy


class BollingerStrategy(BaseStrategy):

    name = "bb"

    def __init__(self, market="KRW-BTC", unit="minutes/5",
                 period=20, std_dev=2.0, squeeze_window=5):
        super().__init__(market, unit, period=period,
                         std_dev=std_dev, squeeze_window=squeeze_window)
        self.period = period
        self.std_dev = std_dev
        self.squeeze_window = squeeze_window

    def generate_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        mid   = df["close"].rolling(self.period).mean()
        std   = df["close"].rolling(self.period).std()
        upper = mid + self.std_dev * std
        lower = mid - self.std_dev * std
        bw    = (upper - lower) / mid

        bw_min = bw.rolling(self.squeeze_window).min()
        squeeze = bw == bw_min

        df["signal"] = None
        df.loc[squeeze & (df["close"] > upper.shift(1)), "signal"] = "BUY"
        df.loc[squeeze & (df["close"] < lower.shift(1)), "signal"] = "SELL"
        return df


if __name__ == "__main__":
    from common.store import init_db
    init_db()
    BollingerStrategy().run()

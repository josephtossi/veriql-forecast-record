"""Example Freqtrade strategy that follows VeriQL Forecast ranges. An example, not a tuned system.

Copy this file and veriql_ranges.py into user_data/strategies/, export VERIQL_API_KEY, and run it in dry-run first.

What it does (long only, spot):
  * bot_loop_start: once per window per pair, fetch the range (the client never refetches inside a window).
  * entry: opens a long when the last close is in the lower part of the published 80% range.
  * custom_stoploss: moves the stop to the low of the range (a fixed fallback stop applies when VeriQL has no data).
  * custom_exit: leaves at the top of the range, or when the chance of the price touching a level
    `exit_drop` below the entry is above `exit_touch_odds`.

The entry logic reads live values only, so a backtest does not mean anything for this file.
Ranges and odds are statistical and can miss. Forecast, not financial advice.
"""
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import DecimalParameter, IStrategy, stoploss_from_absolute

sys.path.insert(0, str(Path(__file__).resolve().parent))
import veriql_ranges as vq  # noqa: E402

logger = logging.getLogger(__name__)


class VeriQLRangeStrategy(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "5m"
    can_short = False
    stoploss = -0.10  # used when VeriQL has no live range
    minimal_roi = {"0": 100}  # exits come from custom_exit
    use_custom_stoploss = True
    process_only_new_candles = True
    startup_candle_count = 1

    entry_in_lower = DecimalParameter(0.1, 0.5, default=0.3, space="buy", optimize=False)
    exit_drop = DecimalParameter(0.01, 0.08, default=0.03, space="sell", optimize=False)
    exit_touch_odds = DecimalParameter(0.2, 0.9, default=0.5, space="sell", optimize=False)

    veriql_horizon = "24h"
    veriql_coverage = 0.8

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._vq = vq.RangeClient(api_key_env="VERIQL_API_KEY")  # key from the environment, never from this file
        self._ranges: Dict[str, Optional[vq.Forecast]] = {}
        self._warned = False

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        """Fetch here, once per loop. The client keeps each answer until its window ends."""
        for pair in self.dp.current_whitelist():
            asset = vq.asset_from_pair(pair)
            if asset is None:
                continue
            try:
                self._ranges[pair] = self._vq.get(asset, self.veriql_horizon)
            except (vq.KeyRequiredError, vq.PaymentError) as e:
                if not self._warned:
                    logger.error("VeriQL: %s Running without ranges.", e)
                    self._warned = True
                self._ranges[pair] = None

    def _fc(self, pair: str) -> Optional[vq.Forecast]:
        return vq.fresh(self._ranges.get(pair), current_time_s())

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["enter_long"] = 0
        fc = self._fc(metadata["pair"])
        bounds = vq.grid_bounds(fc, self.veriql_coverage) if fc else None
        if bounds and len(dataframe) > 0:
            low, high = bounds
            if dataframe["close"].iloc[-1] <= low + float(self.entry_in_lower.value) * (high - low):
                dataframe.loc[dataframe.index[-1], ["enter_long", "enter_tag"]] = (1, "veriql_lower_range")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        return dataframe

    def custom_stoploss(self, pair: str, trade: Trade, current_time: datetime, current_rate: float,
                        current_profit: float, after_fill: bool, **kwargs) -> Optional[float]:
        fc = self._fc(pair)
        bounds = vq.grid_bounds(fc, self.veriql_coverage) if fc else None
        if bounds is None:
            return None  # keep the fixed stoploss
        return stoploss_from_absolute(bounds[0], current_rate, is_short=trade.is_short, leverage=trade.leverage)

    def custom_exit(self, pair: str, trade: Trade, current_time: datetime, current_rate: float,
                    current_profit: float, **kwargs) -> Optional[str]:
        fc = self._fc(pair)
        if fc is None:
            return None
        bounds = vq.grid_bounds(fc, self.veriql_coverage)
        if bounds and current_rate >= bounds[1]:
            return "veriql_range_high"
        p = vq.touch_prob(fc, trade.open_rate * (1 - float(self.exit_drop.value)))
        if p is not None and p >= float(self.exit_touch_odds.value):
            return "veriql_touch_odds"
        return None


def current_time_s() -> float:
    import time
    return time.time()

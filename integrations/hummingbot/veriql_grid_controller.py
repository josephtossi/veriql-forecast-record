"""GridStrike with VeriQL Forecast bounds (Hummingbot V2 controller).

Copy this file and veriql_ranges.py into `controllers/generic/` of your Hummingbot install, put your key in
the environment variable named by `veriql_api_key_env`, and create a config with controller_name
`veriql_grid_controller`.

Each window the grid's start_price and end_price follow VeriQL's published price range, and limit_price (the
level where the grid gives up) is set where the chance of the price touching it has fallen to `touch_threshold`.
When VeriQL has no live range, or a call fails, the config keeps whatever values it already has.

Ranges and odds are statistical and can miss. Forecast, not financial advice.

Note on the base class: GridStrike only creates a grid executor when none is active, so new bounds apply to
the next executor it creates, not to one already running. Stop the executor (or let it finish) to pick up a new window.
"""
import asyncio
import logging
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Optional

from pydantic import Field

# Import the module under an alias, never the class by name: Hummingbot's get_controller_class() returns the first
# ControllerBase subclass it finds in this module (sorted by name), which would be GridStrike itself.
import controllers.generic.grid_strike as _grid_strike

sys.path.insert(0, str(Path(__file__).resolve().parent))
import veriql_ranges as vq  # noqa: E402

logger = logging.getLogger(__name__)


class VeriQLGridControllerConfig(_grid_strike.GridStrikeConfig):
    controller_name: str = "veriql_grid_controller"

    veriql_asset: str = Field(
        default="BTC",
        json_schema_extra={"prompt": "VeriQL asset (BTC, ETH, XRP, SOL, NEAR, XAU, XAG): ", "prompt_on_new": True},
    )
    veriql_horizon: str = Field(default="24h", json_schema_extra={"prompt": "Window (24h or 8h): ", "prompt_on_new": True})
    veriql_coverage: float = Field(
        default=0.8,
        json_schema_extra={"prompt": "Range to use as grid bounds (0.8 or 0.9): ", "prompt_on_new": True},
    )
    touch_threshold: float = Field(
        default=0.10,
        json_schema_extra={
            "prompt": "limit_price goes where the chance of touching it is this low (0.01 to 0.5): ",
            "prompt_on_new": True,
        },
    )
    veriql_api_key_env: str = Field(
        default="VERIQL_API_KEY",
        json_schema_extra={"prompt": "Name of the environment variable that holds your VeriQL key: ", "prompt_on_new": True},
    )
    veriql_mode: str = Field(default="key", json_schema_extra={"prompt": "Payment mode (key or x402): ", "prompt_on_new": False})


class VeriQLGridController(_grid_strike.GridStrike):
    def __init__(self, config: VeriQLGridControllerConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self.config = config
        self._vq = vq.RangeClient(api_key_env=config.veriql_api_key_env, mode=config.veriql_mode)
        self._warned_key = False
        self.last_forecast: Optional[vq.Forecast] = None

    async def update_processed_data(self):
        cfg = self.config
        try:
            # the client caches until the window ends, so most ticks return at once; the thread keeps a fetch off the event loop
            fc = await asyncio.to_thread(self._vq.get, cfg.veriql_asset, cfg.veriql_horizon)
        except (vq.KeyRequiredError, vq.PaymentError) as e:
            if not self._warned_key:
                logger.error("VeriQL: %s Keeping the configured grid.", e)
                self._warned_key = True
            return
        except ValueError as e:
            logger.error("VeriQL config problem: %s", e)
            return
        fc = vq.fresh(fc)
        self.last_forecast = fc
        if fc is None:
            return  # stale or missing: keep our own settings
        bounds = vq.grid_bounds(fc, cfg.veriql_coverage)
        if bounds is None:
            return
        low, high = Decimal(str(bounds[0])), Decimal(str(bounds[1]))
        if low >= high:
            return
        cfg.start_price, cfg.end_price = low, high
        # limit_price sits beyond the bound on the side the grid can lose on: below start for BUY, above end for SELL
        buy = str(cfg.side).upper().endswith("BUY") or getattr(cfg.side, "value", None) == 1
        level = vq.level_at_touch_prob(fc, cfg.touch_threshold, "dn" if buy else "up")
        if level is not None:
            lim = Decimal(str(level))
            if (buy and lim < low) or (not buy and lim > high):
                cfg.limit_price = lim

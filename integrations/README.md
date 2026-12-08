# VeriQL Forecast for trading bots

Two small integrations that let a bot read VeriQL Forecast price ranges and touch odds, and use them for grid
bounds and stop logic. Ranges and odds are statistical and can miss. This is a forecast, not financial advice,
and nothing here promises a profit.

Check how often past ranges held before you rely on them: the public track record is at
https://forecast.veriql.app/scorecard (every forecast is published before the outcome and scored after it,
misses included).

## What a call costs

The live forecast routes are not open to scripts. A bot pays one of two ways:

| Way | Cost | How |
| --- | --- | --- |
| API key | 49 USD per month | Plans: https://forecast.veriql.app/#plans . The key goes in the header `Authorization: Bearer <key>`. |
| x402, per call | 0.01 USD per call to `/api/v1/forecast` and to `/api/v1/forecast-odds` | No account. USDC on Base (more chains listed in the 402 answer). Endpoint: https://veriql.app/api/v1/forecast?asset=BTC |

Without either, the API answers HTTP 402 `{"error":"key_required",...}`, and the client raises an error that says
how to get a key.

The client keeps each answer until its window ends (the answer carries when the next window starts) and never
fetches again inside a window. Key mode makes two calls per window for a crypto asset (range plus touch samples)
and one for gold or silver. x402 mode makes one call per window.

Assets: BTC, ETH, XRP, SOL, NEAR, and gold (`XAU`) and silver (`XAG`). Windows: `24h` (the 00:00 UTC day) or `8h`.
Touch samples (any price) exist for the five crypto assets; for gold and silver the client interpolates the
published levels (1% to 13% from the window start).

## Hummingbot (V2 GridStrike)

1. Copy `python/veriql_ranges.py` and `hummingbot/veriql_grid_controller.py` into `controllers/generic/`.
2. Get a key at https://forecast.veriql.app/#plans .
3. Set the secret: `export VERIQL_API_KEY=...` (or name another variable in the config field `veriql_api_key_env`).
4. Create a controller config with `controller_name: veriql_grid_controller` and your usual GridStrike fields.
5. Set `veriql_asset` (for example `BTC`), `veriql_coverage` (0.8 or 0.9) and `touch_threshold` (for example 0.10).
6. Start it. Each window, `start_price` and `end_price` follow the published range, and `limit_price` is placed
   where the chance of touching it has fallen to `touch_threshold`.
7. When VeriQL has no live range, or a call fails, the controller keeps the values already in the config.

GridStrike creates an executor only when none is active, so new bounds apply to the next executor.

## Freqtrade

1. Copy `python/veriql_ranges.py` and `freqtrade/VeriQLRangeStrategy.py` into `user_data/strategies/`.
2. Get a key at https://forecast.veriql.app/#plans .
3. Set the secret: `export VERIQL_API_KEY=...`.
4. Run in dry-run: `freqtrade trade --strategy VeriQLRangeStrategy --dry-run`.
5. The strategy fetches once per window in `bot_loop_start`; the stop follows the low of the range and exits use the
   range high and the touch odds. It is an example with minimal logic, for live or dry-run use only (backtests do not
   replay past forecasts).

## Pay per call with x402 (Python, optional)

x402 mode is written against the official `x402` package (2.30.0) and its `requests` client, which retries a 402
with a `PAYMENT-SIGNATURE` header. It has not been run against a funded wallet yet, so test it with a small balance.

1. `pip install "x402[evm,requests]"`
2. `export VERIQL_X402_PRIVATE_KEY=...` (an EVM key that holds a little USDC on Base; use a dedicated wallet).
3. In your bot use `veriql_ranges.RangeClient(mode="x402")`. In the Hummingbot config set `veriql_mode: x402`.

## Use the helpers in your own code

```python
from veriql_ranges import RangeClient, grid_bounds, touch_prob, fresh

client = RangeClient()                        # key from VERIQL_API_KEY
fc = fresh(client.get("BTC", "24h"))          # None when stale or missing: keep your own settings
if fc:
    low, high = grid_bounds(fc, coverage=0.8)
    p = touch_prob(fc, 0.97 * fc.start_price) # chance of trading there at least once, from the window start
```

Touch odds are set at the window start. They do not update with the price during the window.

## Tests

`python -m pytest integrations -q` (no Hummingbot or Freqtrade needed; HTTP is mocked).

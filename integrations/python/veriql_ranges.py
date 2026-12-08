"""VeriQL Forecast ranges and touch odds for a trading bot.

One small client with no required dependencies (standard library only). It reads the forecast
window for one asset, keeps the answer until the window ends, and gives a bot three plain
helpers: grid_bounds, touch_prob and fresh.

Every range and every odds figure is statistical and can miss. Forecast, not financial advice.

How a call is paid (the live API is not open to scripts without payment):
  * key mode  : the keyed API at https://forecast.veriql.app/v1, sent as
                `Authorization: Bearer <key>` (plan: https://forecast.veriql.app/#plans)
  * x402 mode : pay per call at https://veriql.app/api/v1/forecast (USDC, no account).
                Needs the optional extra `pip install "x402[evm,requests]"`.
                NOTE: written against x402 2.30.0 from its source; not run against a funded wallet.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
import urllib.error
import urllib.request
from bisect import bisect_left
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("veriql_ranges")

BASE_URL = "https://forecast.veriql.app"
X402_URL = "https://veriql.app/api/v1/forecast"
PLANS_URL = "https://forecast.veriql.app/#plans"
TRACK_RECORD_URL = "https://forecast.veriql.app/scorecard"

# Names the API uses. Gold and silver are XAU and XAG.
CRYPTO_ASSETS = ("BTC", "ETH", "XRP", "SOL", "NEAR")
METAL_ASSETS = ("XAU", "XAG")
ASSETS = CRYPTO_ASSETS + METAL_ASSETS
ALIASES = {"GOLD": "XAU", "SILVER": "XAG", "PAXG": "XAU", "XAUT": "XAU"}
HORIZONS = ("24h", "8h")

# A user-agent that is not a known crawler: the API refuses those even with a key header.
USER_AGENT = "veriql-ranges/0.1 (python)"

RETRY_AFTER_FAILURE_S = 60.0
RETRY_AFTER_ROLLOVER_S = 120.0


class VeriQLError(Exception):
    """Base class for errors from this module."""


class KeyRequiredError(VeriQLError):
    """HTTP 402: the call needs a key (or an x402 payment)."""


class PaymentError(VeriQLError):
    """x402 mode could not pay or the payment was refused."""


def normalize_asset(asset: str) -> str:
    a = asset.strip().upper()
    a = ALIASES.get(a, a)
    if a not in ASSETS:
        raise ValueError(f"unknown asset {asset!r}; use one of {', '.join(ASSETS)} (gold=XAU, silver=XAG)")
    return a


def asset_from_pair(pair: str) -> Optional[str]:
    """'BTC/USDT' or 'ETH/USDT:USDT' or 'BTC-USDT' -> 'BTC'. None when the base asset is not covered."""
    base = pair.replace("-", "/").split("/")[0].split(":")[0]
    try:
        return normalize_asset(base)
    except ValueError:
        return None


@dataclass(frozen=True)
class TouchRow:
    """One fixed level from the forecast: `move` is the fraction from the window start (0.02 = 2%)."""
    move: float
    side: str  # "up" or "dn"
    chance: float  # chance the price trades there at least once before the window ends, set at the window start


@dataclass(frozen=True)
class Samples:
    """The touch endpoint's samples (crypto only): they give a chance at any price."""
    sigma_now: float
    e_up: Tuple[float, ...]
    e_dn: Tuple[float, ...]
    z: Tuple[float, ...]


@dataclass(frozen=True)
class Forecast:
    asset: str
    horizon: str
    start_price: Optional[float]
    generated_at: Optional[float]  # unix seconds
    ends_at: Optional[float]  # unix seconds: when this window ends and the next one starts
    status: str
    fit_stale: bool
    range80: Optional[Tuple[float, float]]
    range90: Optional[Tuple[float, float]]
    touch_rows: Tuple[TouchRow, ...] = ()
    samples: Optional[Samples] = None
    held80: Optional[float] = None  # share of past 80% ranges that held, from the record
    checks: Optional[int] = None


# ---------------------------------------------------------------- parsing

def _num(x: Any) -> Optional[float]:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def _band(b: Any) -> Optional[Tuple[float, float]]:
    if not isinstance(b, dict):
        return None
    lo, hi = _num(b.get("low")), _num(b.get("high"))
    return (lo, hi) if lo is not None and hi is not None and lo < hi else None


def _rows(items: Any, move_key: str = "level", chance_key: str = "chance") -> Tuple[TouchRow, ...]:
    out: List[TouchRow] = []
    for t in items if isinstance(items, list) else []:
        if not isinstance(t, dict):
            continue
        move, chance = _num(t.get(move_key)), _num(t.get(chance_key))
        side = {"up": "up", "dn": "dn", "down": "dn"}.get(t.get("side"))
        if move is not None and chance is not None and side is not None and move > 0:
            out.append(TouchRow(move, side, chance))
    return tuple(out)


def parse_latest(payload: Dict[str, Any], horizon: str = "24h") -> Optional[Forecast]:
    """Parse GET /v1/latest/{asset}. Shape: {generated_at, asset, horizons: {"24h": {...}, "8h": {...}}}."""
    entry = (payload.get("horizons") or {}).get(horizon)
    if not isinstance(entry, dict):
        return None
    rec = entry.get("record") if isinstance(entry.get("record"), dict) else {}
    checks = rec.get("checks")
    return Forecast(
        asset=str(payload.get("asset", "")),
        horizon=horizon,
        start_price=_num(entry.get("start_price")),
        generated_at=_num(payload.get("generated_at")),
        ends_at=_num(entry.get("ends_at")),
        status=str(entry.get("status", "unknown")),
        fit_stale=bool(entry.get("fit_stale", False)),
        range80=_band(entry.get("range80")),
        range90=_band(entry.get("range90")),
        touch_rows=_rows(entry.get("touch")),
        held80=_num(rec.get("held80")),
        checks=checks if isinstance(checks, int) else None,
    )


def _iso_to_unix(s: Any) -> Optional[float]:
    if not isinstance(s, str):
        return None
    try:
        from datetime import datetime, timezone
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def parse_x402(payload: Dict[str, Any], horizon: str = "24h") -> Optional[Forecast]:
    """Parse GET veriql.app/api/v1/forecast. Shape: {result: {asset, generatedAt, windows: [{horizon, ...}]}}."""
    result = payload.get("result") or {}
    win = next((w for w in result.get("windows") or [] if isinstance(w, dict) and w.get("horizon") == horizon), None)
    if win is None:
        return None
    rec = win.get("record") if isinstance(win.get("record"), dict) else {}
    checks = rec.get("checks")
    return Forecast(
        asset=str(result.get("asset", "")),
        horizon=horizon,
        start_price=_num(win.get("startPrice")),
        generated_at=_iso_to_unix(result.get("generatedAt")),
        ends_at=_iso_to_unix(win.get("endsAt")),
        status=str(win.get("status", "unknown")),
        fit_stale=False,
        range80=_band(win.get("range80")),
        range90=_band(win.get("range90")),
        touch_rows=_rows(win.get("touch"), "move", "touchChance"),
        held80=_num(rec.get("held80")),
        checks=checks if isinstance(checks, int) else None,
    )


def parse_samples(payload: Dict[str, Any], forecast: Forecast) -> Optional[Samples]:
    """Parse GET /v1/touch/{asset}/{h}; None when it is not this forecast's window."""
    s = payload.get("samples") or {}
    sigma, p0, n = _num(payload.get("sigma_now")), _num(payload.get("p0")), payload.get("n")
    if payload.get("horizon") != forecast.horizon or sigma is None or sigma <= 0 or p0 is None:
        return None
    if forecast.ends_at is not None and _num(payload.get("ends_at")) != forecast.ends_at:
        return None
    try:
        e_up, e_dn, z = (tuple(sorted(float(v) for v in s[k])) for k in ("e_up", "e_dn", "z"))
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(n, int) or n <= 0 or not (len(e_up) == len(e_dn) == len(z) == n):
        return None
    if not all(math.isfinite(v) for v in e_up + e_dn + z):
        return None
    return Samples(sigma, e_up, e_dn, z)


# ---------------------------------------------------------------- pure helpers

def grid_bounds(forecast: Forecast, coverage: float = 0.8) -> Optional[Tuple[float, float]]:
    """(low, high) of the published range. coverage is 0.8 or 0.9 (the two ranges the API publishes).
    None when the forecast has no live range; the bot then keeps its own settings."""
    if coverage not in (0.8, 0.9):
        raise ValueError("coverage must be 0.8 or 0.9, the two ranges VeriQL publishes")
    return forecast.range80 if coverage == 0.8 else forecast.range90


def _share_ge(sorted_xs: Tuple[float, ...], x: float) -> float:
    return (len(sorted_xs) - bisect_left(sorted_xs, x)) / len(sorted_xs)


def _sample_chance(s: Samples, p0: float, level: float) -> float:
    x = abs(math.log(level / p0)) / s.sigma_now
    up = level > p0
    touch = _share_ge(s.e_up if up else s.e_dn, x)
    end = _share_ge(s.z if up else tuple(sorted(-v for v in s.z)), x)
    return max(touch, end)  # touching is never less likely than ending beyond


def _row_chance(rows: Tuple[TouchRow, ...], p0: float, level: float) -> Optional[float]:
    up = level > p0
    d = (level / p0 - 1.0) if up else (1.0 - level / p0)
    pts = sorted((r.move, r.chance) for r in rows if r.side == ("up" if up else "dn"))
    if not pts:
        return None
    pts = [(0.0, 1.0)] + pts
    for (d0, c0), (d1, c1) in zip(pts, pts[1:]):
        if d0 <= d <= d1:
            return c0 + (c1 - c0) * (d - d0) / (d1 - d0) if d1 > d0 else c1
    if abs(d - pts[-1][0]) < 1e-9:  # float noise at the last published level
        return pts[-1][1]
    return None  # farther than the last published level: unknown


def touch_prob(forecast: Forecast, level: float) -> Optional[float]:
    """Chance (0..1) that the price trades at `level` at least once before the window ends, as set at the
    window start. Uses the touch samples when the forecast has them (any price), else interpolates the
    published levels (1% to 13% from the start). None when it cannot say."""
    p0 = forecast.start_price
    if p0 is None or p0 <= 0 or not (isinstance(level, (int, float)) and math.isfinite(level) and level > 0):
        return None
    if level == p0:
        return 1.0
    if forecast.samples is not None:
        return _sample_chance(forecast.samples, p0, level)
    return _row_chance(forecast.touch_rows, p0, level)


def level_at_touch_prob(forecast: Forecast, prob: float, side: str) -> Optional[float]:
    """The price on `side` ("up" or "dn") nearest the start where touch_prob falls to `prob`.
    None when the data does not reach that far. Bisection on touch_prob."""
    p0 = forecast.start_price
    if p0 is None or side not in ("up", "dn") or not 0.0 < prob < 1.0:
        return None

    def price(d: float) -> float:
        return p0 * (1 + d) if side == "up" else p0 * (1 - d)

    if forecast.samples is not None:
        lo, hi = 1e-6, 0.95
    else:
        moves = [r.move for r in forecast.touch_rows if r.side == side]
        if not moves:
            return None
        lo, hi = 1e-6, max(moves)
    far = touch_prob(forecast, price(hi))
    if far is None or far > prob:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        c = touch_prob(forecast, price(mid))
        if c is None:
            return None
        if c > prob:
            lo = mid
        else:
            hi = mid
    return price(hi)


def fresh(forecast: Optional[Forecast], now: Optional[float] = None) -> Optional[Forecast]:
    """The stale guard. Returns the forecast only when it is live, not marked stale, has a range and its window
    has not ended. Otherwise None: the bot keeps its own settings."""
    if forecast is None:
        return None
    now = time.time() if now is None else now
    if forecast.status != "live" or forecast.fit_stale:
        return None
    if forecast.range80 is None and forecast.range90 is None:
        return None
    if forecast.ends_at is None or now >= forecast.ends_at:
        return None
    return forecast


# ---------------------------------------------------------------- http

HttpGet = Callable[[str, Dict[str, str], float], Tuple[int, Any]]


def _urllib_get(url: str, headers: Dict[str, str], timeout: float) -> Tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (https, fixed host)
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            body: Any = json.loads(e.read().decode("utf-8"))
        except (ValueError, OSError):
            body = None
        return e.code, body


def key_required_message(body: Any = None) -> str:
    return (
        "VeriQL answered 402: this call needs a key. Get an API key on the monthly plan at "
        f"{PLANS_URL} and put it in an environment variable, or pay per call with x402 "
        "(https://veriql.app/api/v1/forecast, 0.01 USD per call). "
        f"Server said: {json.dumps(body)[:200] if body else 'no body'}"
    )


class RangeClient:
    """Fetches and caches forecasts. One cache entry per (asset, horizon), kept until its window ends.

    mode "key"  : api_key (or the env var named by api_key_env). Two calls per window for crypto
                  (latest + touch samples), one for metals.
    mode "x402" : pays per call with the EVM private key in env var `x402_key_env`. One call per window.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_key_env: str = "VERIQL_API_KEY",
        mode: str = "key",
        x402_key_env: str = "VERIQL_X402_PRIVATE_KEY",
        timeout: float = 10.0,
        clock: Callable[[], float] = time.time,
        http_get: Optional[HttpGet] = None,
        use_touch_samples: bool = True,
    ) -> None:
        if mode not in ("key", "x402"):
            raise ValueError("mode must be 'key' or 'x402'")
        self.mode = mode
        self._api_key = api_key if api_key is not None else os.environ.get(api_key_env, "")
        self._api_key_env = api_key_env
        self._x402_key_env = x402_key_env
        self.timeout = timeout
        self._clock = clock
        self._http_get = http_get or _urllib_get
        self._use_samples = use_touch_samples
        self._cache: Dict[Tuple[str, str], Forecast] = {}
        self._retry_at: Dict[Tuple[str, str], float] = {}
        self.fetches = 0  # fetch rounds made, for the bot's own accounting

    def get(self, asset: str, horizon: str = "24h") -> Optional[Forecast]:
        """The current window's forecast, or None (keep your own settings). Raises KeyRequiredError on 402.
        Never fetches again inside a window."""
        asset = normalize_asset(asset)
        if horizon not in HORIZONS:
            raise ValueError("horizon must be '24h' or '8h'")
        k = (asset, horizon)
        now = self._clock()
        cached = self._cache.get(k)
        if cached is not None and fresh(cached, now) is not None:
            return cached
        if now < self._retry_at.get(k, 0.0):
            return None
        try:
            fc = self._fetch(asset, horizon)
        except (KeyRequiredError, PaymentError):
            raise
        except Exception as e:  # network trouble must not stop the bot: keep its own settings
            log.warning("VeriQL fetch failed for %s %s: %s", asset, horizon, e)
            self._retry_at[k] = now + RETRY_AFTER_FAILURE_S
            return None
        if fc is not None:
            self._cache[k] = fc
        if fresh(fc, now) is None:
            # the next window is not published yet, or the market is closed: look again shortly, not every tick
            self._retry_at[k] = now + RETRY_AFTER_ROLLOVER_S
            return None
        return fc

    def _fetch(self, asset: str, horizon: str) -> Optional[Forecast]:
        self.fetches += 1
        if self.mode == "x402":
            return self._fetch_x402(asset, horizon)
        if not self._api_key:
            raise KeyRequiredError(
                f"No API key found in environment variable {self._api_key_env}. " + key_required_message()
            )
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json", "User-Agent": USER_AGENT}
        status, body = self._http_get(f"{BASE_URL}/v1/latest/{asset}", headers, self.timeout)
        if status == 402:
            raise KeyRequiredError(key_required_message(body))
        if status != 200 or not isinstance(body, dict):
            raise VeriQLError(f"latest/{asset} answered HTTP {status}")
        fc = parse_latest(body, horizon)
        if fc is None or not self._use_samples or asset not in CRYPTO_ASSETS or fresh(fc, self._clock()) is None:
            return fc
        status, tbody = self._http_get(f"{BASE_URL}/v1/touch/{asset}/{horizon}", headers, self.timeout)
        if status == 402:
            raise KeyRequiredError(key_required_message(tbody))
        if status == 200 and isinstance(tbody, dict):
            s = parse_samples(tbody, fc)
            if s is not None:
                fc = replace(fc, samples=s)
        return fc

    def _fetch_x402(self, asset: str, horizon: str) -> Optional[Forecast]:
        # TODO(x402): this follows the x402 2.30.0 Python client source (x402_requests session,
        # ExactEvmScheme, PAYMENT-SIGNATURE retry). It has not been run against a funded wallet.
        try:
            from eth_account import Account
            from x402 import x402ClientSync
            from x402.http.clients import x402_requests
            from x402.mechanisms.evm import EthAccountSigner
            from x402.mechanisms.evm.exact.register import register_exact_evm_client
        except ImportError as e:
            raise PaymentError('x402 mode needs the extra: pip install "x402[evm,requests]"') from e
        pk = os.environ.get(self._x402_key_env, "")
        if not pk:
            raise PaymentError(f"Set {self._x402_key_env} to an EVM private key that holds USDC on Base.")
        client = register_exact_evm_client(x402ClientSync(), EthAccountSigner(Account.from_key(pk)))
        session = x402_requests(client)
        try:
            r = session.get(X402_URL, params={"asset": asset}, headers={"User-Agent": USER_AGENT}, timeout=self.timeout)
        except Exception as e:
            raise PaymentError(f"x402 payment call failed: {e}") from e
        if r.status_code == 402:
            raise PaymentError("x402 payment was not accepted (empty wallet, wrong network, or price above your cap)")
        if r.status_code != 200:
            raise VeriQLError(f"forecast answered HTTP {r.status_code}")
        return parse_x402(r.json(), horizon)

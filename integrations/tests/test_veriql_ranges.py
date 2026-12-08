"""Tests for veriql_ranges. HTTP is mocked; no Hummingbot, Freqtrade or network needed."""
import math
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
import veriql_ranges as vq  # noqa: E402

T0 = 1_800_000_000.0
ENDS = T0 + 3600.0


def latest_payload(asset="BTC", ends=ENDS, status="live", fit_stale=False):
    entry = {
        "start_price": 100.0,
        "range90": {"low": 94.0, "high": 106.0, "low_pct": -6, "high_pct": 6},
        "range80": {"low": 96.0, "high": 104.0, "low_pct": -4, "high_pct": 4},
        "ends_at": ends,
        "status": status,
        "fit_stale": fit_stale,
        "touch": [
            {"level": 0.01, "side": "up", "chance": 0.60, "beyond_end": 0.3},
            {"level": 0.05, "side": "up", "chance": 0.10, "beyond_end": 0.05},
            {"level": 0.01, "side": "dn", "chance": 0.60, "beyond_end": 0.3},
            {"level": 0.05, "side": "dn", "chance": 0.20, "beyond_end": 0.1},
        ],
        "record": {"checks": 40, "held90": 0.9, "held80": 0.8},
    }
    return {"api": "v1", "generated_at": T0, "asset": asset, "name": asset, "horizons": {"24h": entry, "8h": entry}}


def touch_payload(ends=ENDS):
    n = 10
    return {
        "api": "v1", "asset": "BTC", "horizon": "24h", "t": T0, "ends_at": ends, "p0": 100.0, "sigma_now": 0.02, "n": n,
        "samples": {
            "e_up": [0.5, 1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5],
            "e_dn": [0.2, 0.4, 0.6, 0.8, 1, 1.2, 1.4, 1.6, 1.8, 2],
            "z": [-2, -1, -0.5, 0, 0.5, 1, 1.5, 2, 2.5, 3],
        },
    }


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.urls, self.headers = routes, [], []

    def __call__(self, url, headers, timeout):
        self.urls.append(url)
        self.headers.append(headers)
        for suffix, answer in self.routes.items():
            if url.endswith(suffix):
                return answer
        return 404, None


class Clock:
    def __init__(self, t=T0 + 10):
        self.t = t

    def __call__(self):
        return self.t


def client(routes, clock=None, **kw):
    http = FakeHttp(routes)
    return vq.RangeClient(api_key="k123", http_get=http, clock=clock or Clock(), **kw), http


# ---- helpers

def test_grid_bounds_80_and_90():
    fc = vq.parse_latest(latest_payload())
    assert vq.grid_bounds(fc) == (96.0, 104.0)
    assert vq.grid_bounds(fc, coverage=0.9) == (94.0, 106.0)
    with pytest.raises(ValueError):
        vq.grid_bounds(fc, coverage=0.5)


def test_grid_bounds_none_without_range():
    p = latest_payload()
    p["horizons"]["24h"]["range80"] = None
    assert vq.grid_bounds(vq.parse_latest(p)) is None


def test_touch_prob_interpolates_rows():
    fc = vq.parse_latest(latest_payload())
    assert vq.touch_prob(fc, 101.0) == pytest.approx(0.60)
    assert vq.touch_prob(fc, 103.0) == pytest.approx(0.35)  # halfway between 1% (0.60) and 5% (0.10)
    assert vq.touch_prob(fc, 97.0) == pytest.approx(0.60 + (0.20 - 0.60) * (0.03 - 0.01) / 0.04)
    assert vq.touch_prob(fc, 100.5) == pytest.approx(0.80)  # between the start (1.0) and the 1% row
    assert vq.touch_prob(fc, 100.0) == 1.0
    assert vq.touch_prob(fc, 120.0) is None  # past the last published level
    assert vq.touch_prob(fc, -5) is None
    assert vq.touch_prob(fc, float("nan")) is None


def test_touch_prob_from_samples_matches_engine_rule():
    fc = vq.parse_latest(latest_payload())
    s = vq.parse_samples(touch_payload(), fc)
    assert s is not None
    fc = replace(fc, samples=s)
    level = 100.0 * math.exp(1.95 * 0.02)  # x = 1.95
    # up: touch share e_up >= 1.95 is 7/10, end share z >= 1.95 is 3/10, the chance is the larger
    assert vq.touch_prob(fc, level) == pytest.approx(0.7)
    level_dn = 100.0 * math.exp(-0.95 * 0.02)  # x = 0.95
    # dn: e_dn >= 0.95 is 6/10; end share (z <= -0.95) is 2/10
    assert vq.touch_prob(fc, level_dn) == pytest.approx(0.6)


def test_level_at_touch_prob():
    fc = vq.parse_latest(latest_payload())
    lvl = vq.level_at_touch_prob(fc, 0.20, "dn")
    assert lvl == pytest.approx(95.0, abs=0.01)  # 5% below the start, where the row says 0.20
    assert vq.level_at_touch_prob(fc, 0.05, "dn") is None  # data does not reach that far
    assert vq.level_at_touch_prob(fc, 1.5, "dn") is None


def test_stale_guard():
    fc = vq.parse_latest(latest_payload())
    assert vq.fresh(fc, T0 + 5) is fc
    assert vq.fresh(fc, ENDS) is None  # window over
    assert vq.fresh(None) is None
    assert vq.fresh(vq.parse_latest(latest_payload(status="market_closed")), T0 + 5) is None
    assert vq.fresh(vq.parse_latest(latest_payload(fit_stale=True)), T0 + 5) is None
    p = latest_payload()
    p["horizons"]["24h"]["range80"] = p["horizons"]["24h"]["range90"] = None
    assert vq.fresh(vq.parse_latest(p), T0 + 5) is None


def test_asset_names():
    assert vq.normalize_asset("gold") == "XAU"
    assert vq.normalize_asset(" silver ") == "XAG"
    assert vq.asset_from_pair("ETH/USDT:USDT") == "ETH"
    assert vq.asset_from_pair("DOGE/USDT") is None
    with pytest.raises(ValueError):
        vq.normalize_asset("DOGE")


def test_parse_x402_shape():
    payload = {"result": {"asset": "BTC", "generatedAt": "2026-11-25T08:25:15Z", "windows": [{
        "horizon": "8h", "status": "live", "endsAt": "2026-11-25T16:00:00Z", "startPrice": 58661.5,
        "range90": {"low": 56577.2, "high": 60703.5}, "range80": {"low": 57146.1, "high": 60141.4},
        "touch": [{"move": 0.01, "side": "up", "price": 59248.12, "touchChance": 0.578, "endsBeyondChance": 0.277}],
        "record": {"checks": 0, "held90": None, "held80": None}}]}}
    fc = vq.parse_x402(payload, "8h")
    assert fc.range80 == (57146.1, 60141.4) and fc.ends_at == datetime(2026, 11, 25, 16, tzinfo=timezone.utc).timestamp()
    assert fc.touch_rows[0].chance == 0.578
    assert vq.parse_x402(payload, "24h") is None


# ---- client

def test_cache_per_window_no_refetch():
    c, http = client({"/v1/latest/BTC": (200, latest_payload()), "/v1/touch/BTC/24h": (200, touch_payload())})
    a = c.get("BTC")
    n = len(http.urls)
    assert n == 2  # latest + touch samples
    for _ in range(5):
        assert c.get("BTC") is a
    assert len(http.urls) == n
    assert a.samples is not None


def test_refetch_after_window_ends():
    clock = Clock()
    nxt = latest_payload(ends=ENDS + 86400)
    answers = [(200, latest_payload()), (200, nxt)]
    http_calls = []

    def http(url, headers, timeout):
        http_calls.append(url)
        if "/v1/touch/" in url:
            return 404, None
        return answers[min(len([u for u in http_calls if "/latest/" in u]) - 1, 1)]

    c = vq.RangeClient(api_key="k", http_get=http, clock=clock)
    first = c.get("BTC")
    clock.t = ENDS + 1
    second = c.get("BTC")
    assert first is not second and second.ends_at == ENDS + 86400
    assert len([u for u in http_calls if "/latest/" in u]) == 2


def test_rollover_not_published_yet_backs_off():
    clock = Clock()
    c, http = client({"/v1/latest/BTC": (200, latest_payload()), "/v1/touch/BTC/24h": (404, None)}, clock)
    c.get("BTC")
    clock.t = ENDS + 1  # still the old window in the answer
    assert c.get("BTC") is None
    n = len(http.urls)
    clock.t = ENDS + 30
    assert c.get("BTC") is None
    assert len(http.urls) == n  # no hammering inside the retry gap


def test_sends_bearer_and_non_crawler_user_agent():
    c, http = client({"/v1/latest/BTC": (200, latest_payload())})
    c.get("BTC")
    h = http.headers[0]
    assert h["Authorization"] == "Bearer k123"
    assert "bot" not in h["User-Agent"].lower()


def test_402_raises_clear_error():
    body = {"error": "key_required", "plans": "https://forecast.veriql.app/#plans"}
    c, _ = client({"/v1/latest/BTC": (402, body)})
    with pytest.raises(vq.KeyRequiredError) as e:
        c.get("BTC")
    assert "forecast.veriql.app/#plans" in str(e.value) and "x402" in str(e.value)


def test_missing_key_raises_without_a_call(monkeypatch):
    monkeypatch.delenv("VERIQL_API_KEY", raising=False)
    http = FakeHttp({})
    c = vq.RangeClient(http_get=http, clock=Clock())
    with pytest.raises(vq.KeyRequiredError) as e:
        c.get("BTC")
    assert "VERIQL_API_KEY" in str(e.value) and http.urls == []


def test_network_error_returns_none_and_backs_off():
    clock = Clock()
    calls = []

    def boom(url, headers, timeout):
        calls.append(url)
        raise OSError("down")

    c = vq.RangeClient(api_key="k", http_get=boom, clock=clock)
    assert c.get("BTC") is None
    assert c.get("BTC") is None
    assert len(calls) == 1


def test_metal_skips_touch_call_and_uses_rows():
    c, http = client({"/v1/latest/XAU": (200, latest_payload("XAU"))})
    fc = c.get("gold")
    assert http.urls == [f"{vq.BASE_URL}/v1/latest/XAU"]
    assert fc.samples is None and vq.touch_prob(fc, 101.0) == pytest.approx(0.6)


def test_stale_window_in_touch_payload_is_ignored():
    c, _ = client({"/v1/latest/BTC": (200, latest_payload()), "/v1/touch/BTC/24h": (200, touch_payload(ends=ENDS - 1))})
    assert c.get("BTC").samples is None


def test_x402_without_extra_is_a_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "x402", None)
    c = vq.RangeClient(mode="x402", clock=Clock())
    with pytest.raises(vq.PaymentError):
        c.get("BTC")

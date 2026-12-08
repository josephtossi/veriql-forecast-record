# Veriql Forecast record

A public, append-only copy of the sealed record behind [Veriql Forecast](https://forecast.veriql.app/): published 8-hour and 24-hour price ranges and touch chances for BTC, ETH, SOL, XRP, NEAR, gold, silver and the gold/silver ratio, each checked later against what the price did.

Every row the forecast writes goes into a hash chain. Each link of the chain (a "seal") is time-stamped by [FreeTSA](https://freetsa.org), an outside RFC 3161 time-stamp service. This repository copies the seals, the scorecard and the change log every six hours, so anyone can watch the record grow and spot it if it is ever rewritten.

Forecast, not financial advice.

## What is in `data/`

| File | What it holds | Copied from |
|---|---|---|
| `seals/YYYY-MM-DD.json` | every seal written that UTC day: hashes, counts, row ids, times and the FreeTSA time-stamp | `/v1/seals/{day}` |
| `seals/latest.json` | the newest seal and the list of days | `/v1/seals` |
| `heads.tsv` | one line per seal: number, time, whether it was stamped, chain head | built from the day files |
| `scorecard.json` | each test of the forecast, how many checks it has, how many it needs, and pass or fail once it has enough | `/v1/scorecard` |
| `record.json` | how the published ranges and touch chances did against what happened | `/v1/record` |
| `evolution.json` | every change to the model and every nightly self-check, dated | `/v1/evolution` |

A seal holds hashes, counts, ids and times. It holds no forecast row and no price.

## How the copy works

[`.github/workflows/mirror.yml`](.github/workflows/mirror.yml) runs [`scripts/mirror.py`](scripts/mirror.py) every six hours. It:

1. fetches the seals of every day and adds the new ones;
2. keeps the old copy and marks the run as failed if a seal already copied here comes back different, or a day disappears;
3. checks the whole chain with [`scripts/check_seals.py`](scripts/check_seals.py);
4. updates the scorecard, record and change log when their content changes;
5. commits only what changed.

## Check it yourself

You need Python 3 and OpenSSL, nothing else.

```sh
git clone https://github.com/josephtossi/veriql-forecast-record
cd veriql-forecast-record
python3 scripts/check_seals.py data/seals/20*.json
```

It prints `ok` for each seal that fits the one before it, and saves each FreeTSA time-stamp as `<seq>.tsr`. To check a time-stamp, download FreeTSA's two certificates from its own site ([cacert.pem](https://freetsa.org/files/cacert.pem), [tsa.crt](https://freetsa.org/files/tsa.crt)) and run this with the head the script printed for that seal:

```sh
openssl ts -verify -digest <head> -in 21.tsr -CAfile cacert.pem -untrusted tsa.crt
openssl ts -reply -in 21.tsr -text | grep "Time stamp"
```

`Verification: OK` means FreeTSA signed that exact head, at the time the second command prints. A warning that `tsa.crt` is not a CA certificate is expected.

How a row becomes a leaf and how leaves become a head is in [How to check the record](https://forecast.veriql.app/api#ref-how-to-check-the-record).

## What this shows, and what it does not

- The chain proves rows were not rewritten after stamping; it does not prove a window started when we say.
- The FreeTSA time is the only outside clock. `sealed_at` is the forecast server's own clock, and the commit times in this repository come from GitHub Actions.
- A chain rebuilt from scratch would pass `check_seals.py` on its own. It would not match the heads already copied here, or the ones in any fork or clone. Keeping those copies is what this repository is for.
- A seal does not show that a forecast was right. `record.json` and `scorecard.json` show that, and the live record is young: it started on 2026-11-25, and on 2026-12-01 the BTC 24-hour tests had 5 of the 330 checks they need before they can pass or fail.

## Use the data

- Free JSON API, no key and no sign-up: [forecast.veriql.app/api](https://forecast.veriql.app/api)
- Live scorecard: [forecast.veriql.app/scorecard](https://forecast.veriql.app/scorecard)
- Change log: [forecast.veriql.app/evolution](https://forecast.veriql.app/evolution)
- To cite the record, see [`CITATION.cff`](CITATION.cff).

Price data: Bitstamp. Metal prices: gold-api.com.

Forecast, not financial advice.

## Use the ranges in a trading bot

[`integrations/`](integrations/) holds a Hummingbot grid controller, a Freqtrade example strategy and a small Python client that read the live ranges and touch chances once per forecast window. Live calls need an API key or pay per call in USDC (x402); setup and prices are in [`integrations/README.md`](integrations/README.md). Ranges and chances are statistical and can miss; check them against this record first.

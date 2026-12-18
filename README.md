# bytex-hyperliquid-data

Frozen snapshot of Hyperliquid perpetual-futures market data: 1h OHLCV candles and hourly funding for every perp in the default Hyperliquid perp dex.

- **Capture time:** 2026-12-18 18:33:38 UTC
- **Source:** public read-only info endpoint, `https://api.hyperliquid.xyz/info` (no API key required)
- **Coverage:** 179 coins (178 active perps plus 1 delisted perp, PNUT, that still traded inside the active window). 56 delisted perps whose last candle is older than 7 days before the latest active candle are excluded.
- **Date range:** candles 2026-05-23 03:00 UTC to 2026-12-18 17:00 UTC; funding 2026-05-23 03:00 UTC to 2026-12-18 18:00 UTC
- **Rows:** 883,979 hourly candle bars and 884,184 hourly funding rows
- **Requests:** `metaAndAssetCtxs`, `candleSnapshot` (interval `1h`), `fundingHistory` (paginated, 500 rows per call)

The venue serves roughly the most recent 5,000 1h candles per coin, which sets the start of the range. Coins listed later start at their first available hour. Candles whose close time is at or after the capture time (the still-forming hour) are dropped. Raw venue rows are stored unchanged.

## Files

The data files are attached to the [v2026-12-18 release](https://github.com/andrewtheiss/bytex-hyperliquid-data/releases/tag/v2026-12-18). `MANIFEST.json` and `SHA256SUMS.txt` are also committed in this repository.

| File | Description | Size (bytes) |
| --- | --- | ---: |
| `candles_1h.json.gz` | gzip JSON object `{coin: [candle rows]}`, rows sorted by open time | 22,828,701 |
| `funding_1h.json.gz` | gzip JSON object `{coin: [funding rows]}`, rows sorted by time | 10,103,473 |
| `meta_and_asset_ctxs.json` | raw `metaAndAssetCtxs` response at capture time (universe, delisting flags, mark/oracle prices, 24h volume, open interest, current funding) | 96,834 |
| `MANIFEST.json` | capture metadata, coin list, per-coin counts, first/last timestamps, gap counts, field definitions | 57,955 |
| `SHA256SUMS.txt` | SHA-256 checksums of the four files above | 341 |

### Schema

Candle row fields:

| Field | Meaning |
| --- | --- |
| `t` | open time, ms since epoch |
| `T` | close time, ms since epoch |
| `s` | coin |
| `i` | interval (`1h`) |
| `o`, `h`, `l`, `c` | open, high, low, close (strings) |
| `v` | base-asset volume (string) |
| `n` | number of trades |

Funding row fields:

| Field | Meaning |
| --- | --- |
| `coin` | coin |
| `fundingRate` | hourly funding rate (string) |
| `premium` | premium (string) |
| `time` | payment time, ms since epoch |

## Download and verify

```bash
gh release download v2026-12-18 --repo andrewtheiss/bytex-hyperliquid-data
sha256sum -c SHA256SUMS.txt
```

Expected checksums:

```
d8622bbb8833a83d5003ee2b56416e5c0120fb30bb100e23e369424b7b496675  meta_and_asset_ctxs.json
23125a5dff740298873a480d470428b76e17e7ba1483f76cc26b0bf6d74fe074  candles_1h.json.gz
ddd7ed05d764ade41c25287fc61e412ec9c46334e0a0ecc4dd5afb5d20a6abfd  funding_1h.json.gz
2a69d3135bde2941f449d1497ed967b7643637f5ef113812ce9bc1f2ca71e226  MANIFEST.json
```

Load in Python:

```python
import gzip, json

with gzip.open("candles_1h.json.gz", "rt") as f:
    candles = json.load(f)
with gzip.open("funding_1h.json.gz", "rt") as f:
    funding = json.load(f)

print(len(candles), len(candles["BTC"]))
```

## Reproduce

```bash
python3 scripts/fetch_hyperliquid_snapshot.py --out data/hyperliquid-snapshot-2026-12-18
```

The script uses only the Python standard library. It paces requests under the venue's 1,200 weight-per-minute limit (default budget 1,000) and saves each coin to `_partial/`, so an interrupted run resumes where it stopped. A new run captures the market as of its own start time, so row counts and the date range will differ from this frozen snapshot; the frozen files are the ones published in the release.

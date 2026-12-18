#!/usr/bin/env python3
"""Download a frozen snapshot of Hyperliquid 1h candles and hourly funding.

Uses only the public, read-only info endpoint (https://api.hyperliquid.xyz/info);
no API key is needed.

Requests:
  metaAndAssetCtxs  universe, delisting flags, mark/oracle prices, 24h volume,
                    open interest and current funding at capture time
  candleSnapshot    1h OHLCV, interval "1h", as far back as the venue serves
                    (about 5,000 bars per coin)
  fundingHistory    hourly funding, paginated (the venue returns at most 500
                    rows per call)

Universe: every non-delisted perp in the default Hyperliquid perp dex, plus any
delisted perp that still returns candles inside the active window (recorded in
MANIFEST.json). Builder-deployed (HIP-3) perp dexes are not included.

Output (in --out):
  meta_and_asset_ctxs.json   raw metaAndAssetCtxs response
  candles_1h.json.gz         {coin: [raw candle rows sorted by open time]}
  funding_1h.json.gz         {coin: [raw funding rows sorted by time]}
  MANIFEST.json, SHA256SUMS.txt

Raw venue rows are stored unchanged. Candles whose close time is at or after the
capture time (the still-forming hour) are dropped.

Usage:
  python3 scripts/fetch_hyperliquid_snapshot.py --out data/hyperliquid-snapshot-2026-12-18
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

INFO_URL = "https://api.hyperliquid.xyz/info"
HOUR_MS = 3_600_000
FUNDING_PAGE = 500


class Pacer:
    """Sliding one-minute request-weight budget."""

    def __init__(self, budget_per_min: int) -> None:
        self.budget = budget_per_min
        self.events: deque[tuple[float, int]] = deque()

    def wait(self, weight: int) -> None:
        while True:
            now = time.monotonic()
            while self.events and now - self.events[0][0] >= 60:
                self.events.popleft()
            used = sum(w for _, w in self.events)
            if used + weight <= self.budget or not self.events:
                self.events.append((now, weight))
                return
            time.sleep(max(0.2, 60 - (now - self.events[0][0]) + 0.05))

    def charge(self, extra: int) -> None:
        if extra > 0 and self.events:
            t, w = self.events[-1]
            self.events[-1] = (t, w + extra)


def post_info(body: dict, pacer: Pacer, base_weight: int, tries: int = 8):
    last = None
    for k in range(tries):
        pacer.wait(base_weight)
        try:
            req = urllib.request.Request(
                INFO_URL,
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code == 429:
                time.sleep(min(60, 10 * (k + 1)))
            elif 500 <= exc.code < 600:
                time.sleep(3 * (k + 1))
            else:
                raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ConnectionError) as exc:
            last = exc
            time.sleep(3 * (k + 1))
    raise RuntimeError(f"{body.get('type')} failed after {tries} tries: {last}")


def iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_candles(coin: str, start_ms: int, end_ms: int, pacer: Pacer) -> list[dict]:
    rows = post_info(
        {"type": "candleSnapshot",
         "req": {"coin": coin, "interval": "1h", "startTime": start_ms, "endTime": end_ms}},
        pacer, 20,
    )
    rows = rows or []
    pacer.charge(len(rows) // 60)
    out = {}
    for r in rows:
        t = int(r["t"])
        close_t = int(r.get("T", t + HOUR_MS - 1))
        if close_t >= end_ms:
            continue  # still-forming hour
        out[t] = r
    return [out[t] for t in sorted(out)]


def fetch_funding(coin: str, start_ms: int, end_ms: int, pacer: Pacer) -> list[dict]:
    rows: dict[int, dict] = {}
    cursor = start_ms
    while cursor <= end_ms:
        page = post_info(
            {"type": "fundingHistory", "coin": coin, "startTime": cursor, "endTime": end_ms},
            pacer, 20,
        ) or []
        pacer.charge(len(page) // 20)
        if not page:
            break
        new = 0
        for r in page:
            t = int(r["time"])
            if start_ms <= t <= end_ms and t not in rows:
                rows[t] = r
                new += 1
        last_t = max(int(r["time"]) for r in page)
        if len(page) < FUNDING_PAGE or new == 0 or last_t >= end_ms:
            break
        cursor = last_t + 1
    return [rows[t] for t in sorted(rows)]


def gaps(times: list[int], step: int) -> int:
    return sum(1 for a, b in zip(times, times[1:]) if b - a != step)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_gz_json(path: Path, obj) -> None:
    data = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode()
    with path.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
            gz.write(data)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--budget", type=int, default=1000, help="request weight per minute (venue limit 1200)")
    ap.add_argument("--lookback-days", type=int, default=230)
    args = ap.parse_args()

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    partial = out / "_partial"
    partial.mkdir(exist_ok=True)
    pacer = Pacer(args.budget)

    state_path = partial / "state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text())
        capture_ms = state["capture_ms"]
        mac = json.loads((out / "meta_and_asset_ctxs.json").read_text())
    else:
        capture_ms = int(time.time() * 1000)
        mac = post_info({"type": "metaAndAssetCtxs"}, pacer, 20)
        (out / "meta_and_asset_ctxs.json").write_text(json.dumps(mac, indent=1) + "\n")
        state_path.write_text(json.dumps({"capture_ms": capture_ms}))

    meta, ctxs = mac
    universe = meta["universe"]
    active = [u["name"] for u in universe if not u.get("isDelisted")]
    delisted = [u["name"] for u in universe if u.get("isDelisted")]
    start_ms = capture_ms - args.lookback_days * 24 * HOUR_MS

    candles: dict[str, list] = {}
    funding: dict[str, list] = {}
    failed: dict[str, str] = {}

    def load_or_fetch(coin: str) -> None:
        cp = partial / f"{coin}.json"
        if cp.exists():
            d = json.loads(cp.read_text())
        else:
            d = {"candles": fetch_candles(coin, start_ms, capture_ms, pacer)}
            last = int(d["candles"][-1]["t"]) if d["candles"] else 0
            if coin in delisted and last < capture_ms - 8 * 24 * HOUR_MS:
                d["funding"] = []  # stale delisted market, excluded from the snapshot
                d["skipped_stale"] = True
            elif d["candles"]:
                f_start = int(d["candles"][0]["t"])
                d["funding"] = fetch_funding(coin, f_start, capture_ms, pacer)
            else:
                d["funding"] = []
            cp.write_text(json.dumps(d, separators=(",", ":")))
        candles[coin] = d["candles"]
        funding[coin] = d["funding"]

    order = active + delisted
    for i, coin in enumerate(order, 1):
        for attempt in range(3):
            try:
                load_or_fetch(coin)
                failed.pop(coin, None)
                break
            except Exception as exc:  # keep going, record at the end
                failed[coin] = repr(exc)
                time.sleep(10 * (attempt + 1))
        print(f"[{i}/{len(order)}] {coin}: {len(candles.get(coin, []))} candles, "
              f"{len(funding.get(coin, []))} funding", flush=True)

    # Delisted coins are kept only if they traded inside the active window.
    active_last = max((int(c[-1]["t"]) for n, c in candles.items() if n in active and c), default=0)
    kept_delisted = []
    stale_delisted = []
    for coin in delisted:
        c = candles.get(coin) or []
        if c and int(c[-1]["t"]) >= active_last - 7 * 24 * HOUR_MS:
            kept_delisted.append(coin)
        else:
            stale_delisted.append(coin)
            candles.pop(coin, None)
            funding.pop(coin, None)

    coins = [c for c in active + kept_delisted if c in candles]
    empty_candles = [c for c in coins if not candles[c]]
    empty_funding = [c for c in coins if not funding[c]]

    write_gz_json(out / "candles_1h.json.gz", {c: candles[c] for c in coins})
    write_gz_json(out / "funding_1h.json.gz", {c: funding[c] for c in coins})

    vol_rank = sorted(
        ((u["name"], float(x.get("dayNtlVlm") or 0.0)) for u, x in zip(universe, ctxs)),
        key=lambda r: -r[1],
    )
    per_coin = {}
    for c in coins:
        ct = [int(r["t"]) for r in candles[c]]
        ft = [int(r["time"]) for r in funding[c]]
        per_coin[c] = {
            "candles": len(ct),
            "candle_first_open_utc": iso(ct[0]) if ct else None,
            "candle_last_open_utc": iso(ct[-1]) if ct else None,
            "candle_missing_hours": gaps(ct, HOUR_MS) if ct else None,
            "funding_rows": len(ft),
            "funding_first_utc": iso(ft[0]) if ft else None,
            "funding_last_utc": iso(ft[-1]) if ft else None,
        }

    all_ct = [int(r["t"]) for c in coins for r in candles[c]]
    all_ft = [int(r["time"]) for c in coins for r in funding[c]]
    manifest = {
        "name": "Hyperliquid 1h candles and hourly funding snapshot",
        "capture_time_utc": iso(capture_ms),
        "capture_time_ms": capture_ms,
        "api_endpoint": INFO_URL,
        "requests": {
            "meta": {"type": "metaAndAssetCtxs"},
            "candles": {"type": "candleSnapshot", "req": {"interval": "1h"}},
            "funding": {"type": "fundingHistory"},
        },
        "universe_rule": (
            "All non-delisted perps in the default Hyperliquid perp dex at capture time, "
            "plus delisted perps whose last served 1h candle is within 7 days of the latest "
            "active candle. Builder-deployed (HIP-3) perp dexes are excluded."
        ),
        "coin_count": len(coins),
        "active_coin_count": len([c for c in coins if c in active]),
        "delisted_coins_kept": kept_delisted,
        "delisted_coins_excluded_stale": stale_delisted,
        "coins": coins,
        "failed_coins": {k: v for k, v in failed.items() if k in coins or k in active},
        "coins_with_no_candles": empty_candles,
        "coins_with_no_funding": empty_funding,
        "candle_first_open_utc": iso(min(all_ct)) if all_ct else None,
        "candle_last_open_utc": iso(max(all_ct)) if all_ct else None,
        "total_candle_bars": len(all_ct),
        "funding_first_utc": iso(min(all_ft)) if all_ft else None,
        "funding_last_utc": iso(max(all_ft)) if all_ft else None,
        "total_funding_rows": len(all_ft),
        "incomplete_hour_dropped": True,
        "volume_rank_by_24h_notional_at_capture": [n for n, _ in vol_rank],
        "candle_fields": {"t": "open time ms", "T": "close time ms", "s": "coin", "i": "interval",
                          "o": "open", "h": "high", "l": "low", "c": "close",
                          "v": "base volume", "n": "trade count"},
        "funding_fields": {"coin": "coin", "fundingRate": "hourly funding rate",
                           "premium": "premium", "time": "payment time ms"},
        "per_coin": per_coin,
    }
    (out / "MANIFEST.json").write_text(json.dumps(manifest, indent=1) + "\n")

    files = ["meta_and_asset_ctxs.json", "candles_1h.json.gz", "funding_1h.json.gz", "MANIFEST.json"]
    (out / "SHA256SUMS.txt").write_text("".join(f"{sha256(out / f)}  {f}\n" for f in files))
    print(json.dumps({k: manifest[k] for k in (
        "capture_time_utc", "coin_count", "total_candle_bars", "total_funding_rows",
        "candle_first_open_utc", "candle_last_open_utc", "failed_coins",
        "coins_with_no_candles", "coins_with_no_funding", "delisted_coins_kept")}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

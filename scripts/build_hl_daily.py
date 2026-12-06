#!/usr/bin/env python3
"""Build data/hl_whales_daily.json — the 3-month BTC net-position series for the
'BTC 순포지션' tab.

Source (free, attribution required):
  bykaranteli.com — "Hyperliquid whales daily"
  https://bykaranteli.com/api/v1/public/datasets/hl-whales-daily.json
  One row per UTC day and coin: long/short notional across Hyperliquid's large
  accounts, from the day's last scan.

  The download is a browser download; a scripted GET needs a free API key, so
  this script reads a BTC-only CSV that was pulled from the dataset
  (.tmp/btc_rows.csv: date,long_notional_usd,short_notional_usd,long_share_pct,
  accounts,longs,shorts,top_long_notional_usd,top_short_notional_usd).

Net position in BTC, per day:
  netBtc = (long_notional_usd - short_notional_usd) / btc_close
  btc_close = close of Hyperliquid's BTC 1d candle that opens on that UTC day
  (the same source the dashboard's price axis uses).

Usage:  python3 scripts/build_hl_daily.py [path/to/btc_rows.csv]
"""
import csv
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SRC = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, ".tmp", "btc_rows.csv")
OUT = os.path.join(ROOT, "data", "hl_whales_daily.json")
HL_INFO = "https://api.hyperliquid.xyz/info"
SCOPE_CHANGE = "2026-11-21"


def hl_daily(from_ms, to_ms):
    body = json.dumps({
        "type": "candleSnapshot",
        "req": {"coin": "BTC", "interval": "1d", "startTime": from_ms, "endTime": to_ms},
    }).encode()
    req = urllib.request.Request(HL_INFO, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def main():
    rows = list(csv.DictReader(open(SRC, encoding="utf-8")))
    rows.sort(key=lambda r: r["date"])
    first = time.strptime(rows[0]["date"], "%Y-%m-%d")
    from_ms = int(time.mktime(first) - time.timezone) * 1000  # 00:00 UTC of the first day
    to_ms = int(time.time() * 1000) + 2 * 86400 * 1000
    candles = hl_daily(from_ms, to_ms)
    close = {}
    for c in candles:
        day = time.strftime("%Y-%m-%d", time.gmtime(c["t"] / 1000))
        close[day] = float(c["c"])

    out = []
    for r in rows:
        d = r["date"]
        px = close.get(d)
        if not px:
            continue
        lng = int(r["long_notional_usd"])
        sht = int(r["short_notional_usd"])
        out.append({
            "date": d,
            "longUsd": lng,
            "shortUsd": sht,
            "btcClose": round(px, 1),
            "netBtc": round((lng - sht) / px, 2),
            "longShare": float(r["long_share_pct"]),
            "accounts": int(r["accounts"]),
        })

    doc = {
        "meta": {
            "title": "Hyperliquid whales — BTC net position, daily",
            "source": "bykaranteli.com — Hyperliquid whales daily",
            "sourceUrl": "https://bykaranteli.com/api/v1/public/datasets/hl-whales-daily.json",
            "sourcePage": "https://bykaranteli.com/data",
            "licence": "ByKaranteli Data Licence: personal/research use with visible attribution",
            "coin": "BTC",
            "from": out[0]["date"],
            "to": out[-1]["date"],
            "rows": len(out),
            "scope": "Hyperliquid large accounts: every account with $250,000+ in open positions and the 1,000 largest by equity (builder-deployed markets included).",
            "scopeHistory": "Until 2026-11-21: the 1,000 largest accounts by equity on the main dex (the 300 largest before 2026-09-30) — the series steps up on 2026-11-21.",
            "scopeChangeDate": SCOPE_CHANGE,
            "priceSource": "Hyperliquid BTC 1d candle close (api.hyperliquid.xyz/info candleSnapshot)",
            "netBtcFormula": "(long_notional_usd - short_notional_usd) / btc_close",
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
        "rows": out,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote", OUT, len(out), "rows", out[0]["date"], "->", out[-1]["date"])


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Create a public, display-only snapshot from the bot's private state.json."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

TIMEFRAMES = ["M", "W", "D", "H4"]
MARKETS = {
    "FOREX": [
        "EUR/USD", "EUR/GBP", "EUR/AUD", "EUR/CAD", "EUR/JPY", "EUR/CHF", "EUR/NZD",
        "GBP/USD", "GBP/AUD", "GBP/CAD", "GBP/JPY", "GBP/CHF", "GBP/NZD",
        "AUD/USD", "AUD/CAD", "AUD/JPY", "AUD/CHF", "AUD/NZD",
        "NZD/USD", "NZD/CAD", "NZD/JPY", "NZD/CHF",
        "USD/CAD", "USD/JPY", "USD/CHF", "CAD/JPY", "CAD/CHF", "CHF/JPY",
    ],
    "CRYPTO": [
        "BTC/USDT", "ETH/USDT", "BNB/USDT", "SOL/USDT", "XRP/USDT",
        "ADA/USDT", "DOGE/USDT", "TRX/USDT", "LINK/USDT", "LTC/USDT",
    ],
}
GROUPS = ["4TF BUYS", "4TF SELLS", "3TF BUYS", "3TF SELLS", "OTHER ALIGNMENTS"]


def classify(directions):
    if len(directions) == 4 and all(x == "BULLISH" for x in directions):
        return "4TF BUYS"
    if len(directions) == 4 and all(x == "BEARISH" for x in directions):
        return "4TF SELLS"
    for window in (directions[:3], directions[1:4]):
        if len(window) == 3 and all(x == "BULLISH" for x in window):
            return "3TF BUYS"
        if len(window) == 3 and all(x == "BEARISH" for x in window):
            return "3TF SELLS"
    return "OTHER ALIGNMENTS"


def build(state):
    result = {
        "last_updated": state.get("last_run_utc"),
        "timeframes": TIMEFRAMES,
        "groups": {g: [] for g in GROUPS},
        "markets": [],
        "scan_warnings": len(state.get("scan_errors", [])),
        "note": "Oil markets are temporarily excluded pending a verified free data source.",
    }
    sources = {
        "FOREX": state.get("pairs", {}),
        "CRYPTO": state.get("crypto_weex", {}),
    }
    for market_type, configured in MARKETS.items():
        stored = sources[market_type]
        for symbol in configured:
            market_state = stored.get(symbol, {})
            directions = [market_state.get(tf, {}).get("direction") for tf in TIMEFRAMES]
            category = classify(directions)
            item = {
                "symbol": symbol,
                "type": market_type,
                "directions": directions,
                "category": category,
            }
            result["markets"].append(item)
            result["groups"][category].append(item)
    result["counts"] = {
        "markets": len(result["markets"]),
        "forex": len(MARKETS["FOREX"]),
        "crypto": len(MARKETS["CRYPTO"]),
        "bullish_4tf": len(result["groups"]["4TF BUYS"]),
        "bearish_4tf": len(result["groups"]["4TF SELLS"]),
    }
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", default="state.json")
    parser.add_argument("--output", default="dashboard_data.json")
    args = parser.parse_args()
    state = json.loads(Path(args.state).read_text(encoding="utf-8"))
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(build(state), indent=2), encoding="utf-8")
    print(f"Wrote public dashboard snapshot: {output}")


if __name__ == "__main__":
    main()

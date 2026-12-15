import html
import json
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from av_engine import process_candles

# ---------------------------------------------------------------------------
# Data providers
# ---------------------------------------------------------------------------
TWELVE_DATA_URL = "https://api.twelvedata.com/time_series"
WEEX_FUTURES_KLINE_URL = "https://api-contract.weex.com/capi/v3/market/klines"
TG_URL = "https://api.telegram.org/bot{}/{}"
STATE_FILE = Path("state.json")

TWELVE_DATA_KEY = os.environ["TWELVE_DATA_API_KEY"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CONFIGURED_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# WEEX public futures market-data endpoints do not require an API key.
# This scanner only reads candles; it does not place trades.

# ---------------------------------------------------------------------------
# Market configuration
# ---------------------------------------------------------------------------
FOREX = {
    "EUR/USD": "EUR/USD",
    "EUR/GBP": "EUR/GBP",
    "EUR/AUD": "EUR/AUD",
    "EUR/CAD": "EUR/CAD",
    "EUR/JPY": "EUR/JPY",
    "EUR/CHF": "EUR/CHF",
    "EUR/NZD": "EUR/NZD",
    "GBP/USD": "GBP/USD",
    "GBP/AUD": "GBP/AUD",
    "GBP/CAD": "GBP/CAD",
    "GBP/JPY": "GBP/JPY",
    "GBP/CHF": "GBP/CHF",
    "GBP/NZD": "GBP/NZD",
    "AUD/USD": "AUD/USD",
    "AUD/CAD": "AUD/CAD",
    "AUD/JPY": "AUD/JPY",
    "AUD/CHF": "AUD/CHF",
    "AUD/NZD": "AUD/NZD",
    "NZD/USD": "NZD/USD",
    "NZD/CAD": "NZD/CAD",
    "NZD/JPY": "NZD/JPY",
    "NZD/CHF": "NZD/CHF",
    "USD/CAD": "USD/CAD",
    "USD/JPY": "USD/JPY",
    "USD/CHF": "USD/CHF",
    "CAD/JPY": "CAD/JPY",
    "CAD/CHF": "CAD/CHF",
    "CHF/JPY": "CHF/JPY",
}

# USDT perpetual markets on WEEX Futures.
CRYPTO = {
    "BTC/USDT": "BTCUSDT",
    "ETH/USDT": "ETHUSDT",
    "BNB/USDT": "BNBUSDT",
    "SOL/USDT": "SOLUSDT",
    "XRP/USDT": "XRPUSDT",
    "ADA/USDT": "ADAUSDT",
    "DOGE/USDT": "DOGEUSDT",
    "TRX/USDT": "TRXUSDT",
    "LINK/USDT": "LINKUSDT",
    "LTC/USDT": "LTCUSDT",
}

# Oil symbols are intentionally disabled until a verified free candle source is configured.
ENERGY = {}

TIMEFRAMES = {
    "M": {"twelve": ("1month", "month"), "weex": (None, "month")},
    "W": {"twelve": ("1week", "week"), "weex": ("1w", "week")},
    "D": {"twelve": ("1day", "day"), "weex": ("1d", "day")},
    "H4": {"twelve": ("4h", "4h"), "weex": ("4h", "4h")},
}

ARROWS = {"BULLISH": "↑", "BEARISH": "↓", None: "—"}
TWELVE_DATA_DELAY = 7.6
_last_twelve_request = None
MAX_EVENT_LOG = 300


# ---------------------------------------------------------------------------
# Time and request helpers
# ---------------------------------------------------------------------------
def now_utc():
    return datetime.now(timezone.utc)


def parse_dt(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def dt_text(value):
    return value.astimezone(timezone.utc).isoformat()


def candle_end(start, kind):
    if kind == "4h":
        return start + timedelta(hours=4)
    if kind == "day":
        return start + timedelta(days=1)
    if kind == "week":
        return start + timedelta(days=7)
    if kind == "month":
        if start.month == 12:
            return start.replace(year=start.year + 1, month=1, day=1)
        return start.replace(month=start.month + 1, day=1)
    raise ValueError(kind)


def pace_twelve_data():
    global _last_twelve_request
    if _last_twelve_request is not None:
        wait = TWELVE_DATA_DELAY - (time.monotonic() - _last_twelve_request)
        if wait > 0:
            time.sleep(wait)
    _last_twelve_request = time.monotonic()



# ---------------------------------------------------------------------------
# Persistent state
# ---------------------------------------------------------------------------
def load_state():
    if not STATE_FILE.exists():
        return {
            "pairs": {},
            "crypto": {},
            "energy": {},
            "telegram": {"chat_id": CONFIGURED_CHAT_ID, "message_id": None},
            "recent_events": [],
            "pending_rejection_alerts": [],
        }

    with STATE_FILE.open(encoding="utf-8") as f:
        state = json.load(f)

    state.setdefault("pairs", {})
    state.setdefault("crypto", {})
    state.setdefault("energy", {})
    state.setdefault("telegram", {})
    state["telegram"].setdefault("chat_id", CONFIGURED_CHAT_ID)
    state["telegram"].setdefault("message_id", None)
    state.setdefault("recent_events", [])
    state.setdefault("pending_rejection_alerts", [])
    return state


def save_state(state):
    temp = STATE_FILE.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    temp.replace(STATE_FILE)


# ---------------------------------------------------------------------------
# Candle data providers
# ---------------------------------------------------------------------------
def fetch_twelve_data_candles(symbol, interval, kind, outputsize=500):
    pace_twelve_data()
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": outputsize,
        "timezone": "UTC",
        "apikey": TWELVE_DATA_KEY,
    }
    response = requests.get(TWELVE_DATA_URL, params=params, timeout=45)
    response.raise_for_status()
    payload = response.json()
    if "values" not in payload:
        raise RuntimeError(
            f"Twelve Data error ({symbol}, {interval}): {payload}"
        )

    now = now_utc()
    candles = []
    for item in payload["values"]:
        start = parse_dt(item["datetime"])
        if candle_end(start, kind) > now:
            continue
        candles.append({
            "datetime": dt_text(start),
            "open": float(item["open"]),
            "high": float(item["high"]),
            "low": float(item["low"]),
            "close": float(item["close"]),
        })
    return sorted(candles, key=lambda c: c["datetime"])


def fetch_weex_raw_candles(symbol, interval, limit=500):
    """Fetch public WEEX futures klines and return raw rows."""
    params = {"symbol": symbol, "interval": interval, "limit": limit}
    response = requests.get(
        WEEX_FUTURES_KLINE_URL, params=params, timeout=30
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        raise RuntimeError(f"WEEX error ({symbol}, {interval}): {payload}")
    if not payload:
        raise RuntimeError(f"WEEX returned no candles for {symbol} ({interval})")
    return payload


def normalize_weex_rows(rows, kind):
    """Convert WEEX kline arrays to the common completed-candle format."""
    now = now_utc()
    candles = []
    for row in rows:
        # WEEX futures kline: [open time ms, open, high, low, close, ...]
        start = datetime.fromtimestamp(int(row[0]) / 1000, tz=timezone.utc)
        if candle_end(start, kind) > now:
            continue
        candles.append({
            "datetime": dt_text(start),
            "open": float(row[1]),
            "high": float(row[2]),
            "low": float(row[3]),
            "close": float(row[4]),
        })
    return sorted(candles, key=lambda candle: candle["datetime"])


def aggregate_monthly_from_daily(daily_candles):
    """Build completed UTC monthly candles from daily OHLC data.

    The current/incomplete month is excluded. A first partial month is also
    excluded so its OHLC is not mistaken for a complete monthly candle.
    """
    now = now_utc()
    buckets = {}
    for candle in daily_candles:
        start = parse_dt(candle["datetime"])
        key = (start.year, start.month)
        bucket = buckets.setdefault(key, {
            "datetime": dt_text(start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)),
            "open": candle["open"],
            "high": candle["high"],
            "low": candle["low"],
            "close": candle["close"],
            "first_day": start.day,
            "last_day": start.day,
        })
        bucket["high"] = max(bucket["high"], candle["high"])
        bucket["low"] = min(bucket["low"], candle["low"])
        bucket["close"] = candle["close"]
        bucket["last_day"] = start.day

    monthly = []
    for (year, month), bucket in sorted(buckets.items()):
        month_start = datetime(year, month, 1, tzinfo=timezone.utc)
        if candle_end(month_start, "month") > now:
            continue
        if bucket["first_day"] != 1:
            continue
        # Do not require every calendar day: exchange maintenance or missing
        # daily rows should not invalidate an otherwise complete month.
        monthly.append({k: bucket[k] for k in ("datetime", "open", "high", "low", "close")})
    return monthly


def fetch_weex_candles(symbol, interval, kind, limit=500):
    """Fetch WEEX futures candles; synthesize M candles from daily OHLC."""
    if kind == "month":
        rows = fetch_weex_raw_candles(symbol, "1d", limit=1000)
        daily = normalize_weex_rows(rows, "day")
        candles = aggregate_monthly_from_daily(daily)
        if not candles:
            raise RuntimeError(f"WEEX has insufficient completed daily data to build M candles for {symbol}")
        return candles

    rows = fetch_weex_raw_candles(symbol, interval, limit=limit)
    return normalize_weex_rows(rows, kind)


# ---------------------------------------------------------------------------
# A/V engine integration
# ---------------------------------------------------------------------------
def empty_instrument():
    return {
        "levels": [],
        "active_levels": [],
        "direction": None,
        "last_processed": None,
        "previous_candle": None,
    }


def event_key(market, timeframe, event):
    return "|".join([
        market,
        timeframe,
        event.get("event_type", ""),
        event.get("level_id", ""),
        event.get("datetime", ""),
    ])


def update_instrument(existing, candles, market, timeframe, state):
    """
    Run the persistent A/V engine, update sticky timeframe bias, and queue
    rejection alerts independently of the alignment dashboard.
    """
    if existing is None:
        existing = empty_instrument()

    previous_last = existing.get("last_processed")
    updated, events = process_candles(existing, candles)

    events_by_candle = defaultdict(list)
    for event in events:
        events_by_candle[event["datetime"]].append(event)

    direction = existing.get("direction")
    stats = {
        "candles": 0,
        "breakouts": 0,
        "rejections": 0,
        "changes": 0,
        "conflicts": 0,
    }

    new_candles = sorted(
        (
            candle for candle in candles
            if not previous_last or candle["datetime"] > previous_last
        ),
        key=lambda candle: candle["datetime"],
    )
    stats["candles"] = len(new_candles)

    for candle in new_candles:
        candle_events = events_by_candle.get(candle["datetime"], [])
        breakout_sides = {
            event["direction"]
            for event in candle_events
            if event["event_type"] == "BREAKOUT"
        }

        stats["breakouts"] += sum(
            event["event_type"] == "BREAKOUT" for event in candle_events
        )
        stats["rejections"] += sum(
            event["event_type"] == "REJECTION" for event in candle_events
        )

        if len(breakout_sides) > 1:
            stats["conflicts"] += 1
            print(
                f"WARNING: opposing A/V breakouts on {market} {timeframe} "
                f"{candle['datetime']}; previous bias retained."
            )
        elif len(breakout_sides) == 1:
            side = next(iter(breakout_sides))
            new_direction = "BULLISH" if side == "BUY" else "BEARISH"
            if new_direction != direction:
                direction = new_direction
                stats["changes"] += 1

    updated["direction"] = direction
    # Keep the old state key during migration and for backward compatibility.
    updated["active_levels"] = updated.get("levels", [])

    recent = state.setdefault("recent_events", [])
    pending = state.setdefault("pending_rejection_alerts", [])
    known = {
        item.get("event_key")
        for item in recent
        if isinstance(item, dict)
    }
    pending_keys = {
        item.get("event_key")
        for item in pending
        if isinstance(item, dict)
    }

    for event in events:
        key = event_key(market, timeframe, event)
        record = {
            **event,
            "market": market,
            "timeframe": timeframe,
            "event_key": key,
        }

        if key not in known:
            recent.append(record)
            known.add(key)

        # Historical rejections are logged but not sent as fresh notifications.
        if (
            event["event_type"] == "REJECTION"
            and previous_last is not None
            and event["datetime"] > previous_last
            and key not in pending_keys
        ):
            pending.append(record)
            pending_keys.add(key)

    state["recent_events"] = recent[-MAX_EVENT_LOG:]
    state["pending_rejection_alerts"] = pending
    return updated, stats


def timeframe_due(existing, kind):
    if existing is None or not existing.get("last_processed"):
        return True
    return now_utc() >= candle_end(parse_dt(existing["last_processed"]), kind)


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
def telegram(method, payload=None):
    response = requests.post(
        TG_URL.format(BOT_TOKEN, method),
        json=payload or {},
        timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {result}")
    return result["result"]


def discover_chat_id():
    updates = telegram("getUpdates")
    for update in reversed(updates):
        msg = update.get("message") or update.get("edited_message")
        if msg and msg.get("chat", {}).get("type") == "private":
            return str(msg["chat"]["id"])
    return None


def format_event_time(value):
    try:
        return parse_dt(value).strftime("%d %b %Y %H:%M UTC")
    except (TypeError, ValueError):
        return str(value or "Unknown")


def publish_rejection_alerts(state):
    pending = state.setdefault("pending_rejection_alerts", [])
    if not pending:
        return

    tg = state["telegram"]
    chat_id = tg.get("chat_id") or CONFIGURED_CHAT_ID or discover_chat_id()
    if not chat_id:
        raise RuntimeError(
            "No private chat found. Open your Telegram bot and send /start, "
            "then rerun the workflow."
        )
    tg["chat_id"] = str(chat_id)

    while pending:
        event = pending[0]
        text = (
            "<b>MARKET REJECTION</b>\n"
            f"<b>{event['market']} | {event['timeframe']}</b>\n"
            f"Direction: <b>{event['direction']}</b>\n"
            f"Level: <code>{event['level']}</code>\n"
            f"Type: {event['level_type']} level\n"
            f"Formed: {format_event_time(event.get('formed_at'))}\n"
            f"Rejected: {format_event_time(event.get('datetime'))}"
        )
        telegram("sendMessage", {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        pending.pop(0)
        save_state(state)


def alignment_group(directions):
    """Classify only four-way or consecutive three-timeframe alignment.

    Timeframe order is M, W, D, H4. Valid 3TF windows are M/W/D and
    W/D/H4; a scattered 3-of-4 match is not a 3TF alignment.
    """
    if len(directions) != 4:
        return "OTHER ALIGNMENTS"

    if all(direction == "BULLISH" for direction in directions):
        return "4TF BUYS"
    if all(direction == "BEARISH" for direction in directions):
        return "4TF SELLS"

    windows = (directions[0:3], directions[1:4])
    for window in windows:
        if all(direction == "BULLISH" for direction in window):
            return "3TF BUYS"
        if all(direction == "BEARISH" for direction in window):
            return "3TF SELLS"

    return "OTHER ALIGNMENTS"



def dashboard(state):
    groups = {
        "4TF BUYS": [],
        "4TF SELLS": [],
        "3TF BUYS": [],
        "3TF SELLS": [],
        "OTHER ALIGNMENTS": [],
    }

    market_sections = [
        ("FOREX", state.get("pairs", {}), FOREX),
        ("CRYPTO · WEEX USDT PERPETUALS", state.get("crypto_weex", {}), CRYPTO),
    ]

    for section_name, stored_markets, configured_markets in market_sections:
        for display_name in configured_markets:
            market_state = stored_markets.get(display_name, {})
            directions = [
                market_state.get(tf, {}).get("direction")
                for tf in TIMEFRAMES
            ]
            group = alignment_group(directions)
            arrows = " ".join(
                ARROWS.get(direction, "—") for direction in directions
            )
            groups[group].append(
                f"{display_name:<9} {arrows}  [{section_name}]"
            )

    last_update = state.get("last_run_utc")
    if last_update:
        try:
            updated_at = parse_dt(last_update).strftime("%d %b %Y %H:%M UTC")
        except (TypeError, ValueError):
            updated_at = "Unavailable"
    else:
        updated_at = "Not available"

    lines = [
        "<b>BREAKOUT ALIGNMENT DASHBOARD</b>",
        f"<i>Last updated: {updated_at}</i>",
        "<i>Timeframes: M  W  D  H4</i>",
        "",
    ]

    for heading, entries in groups.items():
        lines.append(f"<b>{heading} ({len(entries)})</b>")
        if entries:
            lines.extend(f"<code>{entry}</code>" for entry in entries)
        else:
            lines.append("<i>None</i>")
        lines.append("")

    lines.append("↑ Bullish   ↓ Bearish   — Not established")
    lines.append("<i>Oil markets are temporarily excluded pending a verified free data source.</i>")

    errors = state.get("scan_errors", [])
    if errors:
        lines.append("")
        lines.append(f"<b>SCAN WARNINGS ({len(errors)})</b>")
        for error in errors[:8]:
            lines.append(f"<code>{html.escape(error[:180])}</code>")

    return "\n".join(lines)


def publish_dashboard(state):
    tg = state["telegram"]
    chat_id = tg.get("chat_id") or CONFIGURED_CHAT_ID or discover_chat_id()
    if not chat_id:
        raise RuntimeError(
            "No private chat found. Open your Telegram bot and send /start, "
            "then rerun the workflow."
        )

    text = dashboard(state)
    message_id = tg.get("message_id")

    if message_id:
        try:
            telegram("editMessageText", {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })
        except Exception as exc:
            print(f"Dashboard edit failed; sending a replacement: {exc}")
            sent = telegram("sendMessage", {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })
            message_id = sent["message_id"]
    else:
        sent = telegram("sendMessage", {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        message_id = sent["message_id"]

    tg.update({"chat_id": str(chat_id), "message_id": message_id})


# ---------------------------------------------------------------------------
# Scan orchestration
# ---------------------------------------------------------------------------
def scan_market_group(state, state_key, markets, provider, stats_total, errors):
    stored_group = state.setdefault(state_key, {})

    for display_name, provider_symbol in markets.items():
        market_state = stored_group.setdefault(display_name, {})

        for timeframe, provider_config in TIMEFRAMES.items():
            existing = market_state.get(timeframe)
            if provider == "twelve":
                interval, kind = provider_config["twelve"]
            else:
                interval, kind = provider_config["weex"]

            if timeframe != "H4" and not timeframe_due(existing, kind):
                continue

            try:
                if provider == "twelve":
                    candles = fetch_twelve_data_candles(
                        provider_symbol, interval, kind, outputsize=500
                    )
                    stats_total["twelve_data_calls"] += 1
                else:
                    candles = fetch_weex_candles(
                        provider_symbol, interval, kind, limit=500
                    )
                    stats_total["weex_calls"] += 1

                updated, stats = update_instrument(
                    existing, candles, display_name, timeframe, state
                )
                market_state[timeframe] = updated

                for key in (
                    "candles", "breakouts", "rejections", "changes", "conflicts"
                ):
                    stats_total[key] += stats[key]

                print(
                    f"{display_name:9} {timeframe:2} | "
                    f"candles={stats['candles']:3} "
                    f"breakouts={stats['breakouts']:3} "
                    f"rejections={stats['rejections']:3} "
                    f"bias={updated['direction'] or 'UNSET':8} "
                    f"levels={len(updated.get('levels', []))}"
                )

            except Exception as exc:
                message = f"{display_name} {timeframe}: {str(exc)[:220]}"
                errors.append(message)
                print("SCAN ERROR:", message)


def main():
    state = load_state()
    stats_total = {
        "twelve_data_calls": 0,
        "weex_calls": 0,
        "candles": 0,
        "breakouts": 0,
        "rejections": 0,
        "changes": 0,
        "conflicts": 0,
    }
    errors = []

    # Forex remains on Twelve Data; WEEX USDT perpetuals handle crypto. Oil is disabled.
    scan_market_group(
        state, "pairs", FOREX, "twelve", stats_total, errors
    )
    scan_market_group(
        state, "crypto_weex", CRYPTO, "weex", stats_total, errors
    )

    state["last_run_utc"] = dt_text(now_utc())
    state["last_run_stats"] = stats_total
    state["scan_errors"] = errors

    # Save first so a Telegram outage does not lose market-state updates.
    save_state(state)
    publish_rejection_alerts(state)
    publish_dashboard(state)
    save_state(state)

    print("\nScan completed:", stats_total)
    print("Scan warnings:", len(errors))
    print("Telegram dashboard updated.")


if __name__ == "__main__":
    main()

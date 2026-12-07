import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

API_URL = "https://api.twelvedata.com/time_series"
TG_URL = "https://api.telegram.org/bot{}/{}"
STATE_FILE = Path("state.json")

API_KEY = os.environ["TWELVE_DATA_API_KEY"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CONFIGURED_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

# 28 unique forex pairs, using standard market quote conventions.
# The old USD/GBP becomes GBP/USD; USD/AUD becomes AUD/USD;
# and JPY/CHF becomes CHF/JPY.
PAIRS = [
    "EUR/USD", "EUR/GBP", "EUR/AUD", "EUR/CAD", "EUR/JPY", "EUR/CHF", "EUR/NZD",
    "GBP/USD", "GBP/AUD", "GBP/CAD", "GBP/JPY", "GBP/CHF", "GBP/NZD",
    "AUD/USD", "AUD/CAD", "AUD/JPY", "AUD/CHF", "AUD/NZD",
    "NZD/USD", "NZD/CAD", "NZD/JPY", "NZD/CHF",
    "USD/CAD", "USD/JPY", "USD/CHF",
    "CAD/JPY", "CAD/CHF",
    "CHF/JPY",
]

TIMEFRAMES = {
    "M": ("1month", "month"),
    "W": ("1week", "week"),
    "D": ("1day", "day"),
    "H4": ("4h", "4h"),
}
ARROWS = {"BULLISH": "↑", "BEARISH": "↓", None: "—"}
REQUEST_DELAY = 7.6
_last_request = None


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


def pace_request():
    global _last_request
    if _last_request is not None:
        wait = REQUEST_DELAY - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
    _last_request = time.monotonic()


def load_state():
    if not STATE_FILE.exists():
        return {
            "pairs": {},
            "telegram": {"chat_id": CONFIGURED_CHAT_ID, "message_id": None},
        }
    with STATE_FILE.open(encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("pairs", {})
    state.setdefault("telegram", {})
    state["telegram"].setdefault("chat_id", CONFIGURED_CHAT_ID)
    state["telegram"].setdefault("message_id", None)
    return state


def save_state(state):
    temp = STATE_FILE.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    temp.replace(STATE_FILE)


def fetch_candles(symbol, interval, kind, outputsize=500):
    pace_request()
    params = {
        "symbol": symbol,
        "interval": interval,
        "outputsize": outputsize,
        "timezone": "UTC",
        "apikey": API_KEY,
    }
    response = requests.get(API_URL, params=params, timeout=45)
    response.raise_for_status()
    payload = response.json()
    if "values" not in payload:
        raise RuntimeError(f"Twelve Data error ({symbol}, {interval}): {payload}")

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


def empty_instrument():
    return {
        "active_levels": [],
        "direction": None,
        "last_processed": None,
        "previous_candle": None,
    }


def process_candle(candle, previous, active_levels, direction):
    close = candle["close"]
    remaining = []
    breakout_directions = []

    # Test existing levels first. A level is consumed by its first breakout.
    for level in active_levels:
        price = float(level["level"])
        if level["type"] == "A" and close > price:
            breakout_directions.append("BULLISH")
        elif level["type"] == "V" and close < price:
            breakout_directions.append("BEARISH")
        else:
            remaining.append(level)

    # Then form a new level from two consecutive opposing candles.
    new_level = None
    if previous is not None:
        prev_bull = previous["close"] > previous["open"]
        prev_bear = previous["close"] < previous["open"]
        curr_bull = candle["close"] > candle["open"]
        curr_bear = candle["close"] < candle["open"]

        if prev_bull and curr_bear:
            new_level = {
                "type": "A",
                "level": float(previous["close"]),
                "formed_at": previous["datetime"],
            }
        elif prev_bear and curr_bull:
            new_level = {
                "type": "V",
                "level": float(previous["close"]),
                "formed_at": previous["datetime"],
            }

    if new_level is not None:
        remaining.append(new_level)

    # If both directions break on one candle, retain the prior direction
    # rather than allowing the order of levels in the list to decide.
    unique_directions = set(breakout_directions)
    conflict = len(unique_directions) > 1
    changed = False
    if len(unique_directions) == 1:
        new_direction = next(iter(unique_directions))
        if new_direction != direction:
            direction = new_direction
            changed = True

    return remaining, direction, len(breakout_directions), changed, conflict


def update_instrument(existing, candles):
    if existing is None:
        existing = empty_instrument()

    active = existing["active_levels"]
    direction = existing["direction"]
    previous = existing["previous_candle"]
    last = existing["last_processed"]

    if last is None:
        to_process = candles
    else:
        to_process = [c for c in candles if c["datetime"] > last]

    stats = {"candles": 0, "breakouts": 0, "changes": 0, "conflicts": 0}
    for candle in to_process:
        active, direction, count, changed, conflict = process_candle(
            candle, previous, active, direction
        )
        stats["candles"] += 1
        stats["breakouts"] += count
        stats["changes"] += int(changed)
        stats["conflicts"] += int(conflict)
        if conflict:
            print(f"WARNING: opposing breakouts on {candle['datetime']}; direction retained.")
        previous = candle
        last = candle["datetime"]

    existing.update({
        "active_levels": active,
        "direction": direction,
        "previous_candle": previous,
        "last_processed": last,
    })
    return existing, stats


def timeframe_due(existing, kind):
    if existing is None or not existing.get("last_processed"):
        return True
    return now_utc() >= candle_end(parse_dt(existing["last_processed"]), kind)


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


def dashboard(state):
    """Build a Telegram dashboard grouped by multi-timeframe alignment."""
    groups = {
        "4TF BUYS": [],
        "4TF SELLS": [],
        "3TF BUYS": [],
        "3TF SELLS": [],
        "OTHER ALIGNMENTS": [],
    }

    for pair in PAIRS:
        pair_state = state["pairs"].get(pair, {})
        directions = [
            pair_state.get(tf, {}).get("direction")
            for tf in TIMEFRAMES
        ]
        bullish = directions.count("BULLISH")
        bearish = directions.count("BEARISH")

        if bullish == 4:
            group = "4TF BUYS"
        elif bearish == 4:
            group = "4TF SELLS"
        elif bullish == 3 and bearish == 1:
            group = "3TF BUYS"
        elif bearish == 3 and bullish == 1:
            group = "3TF SELLS"
        else:
            group = "OTHER ALIGNMENTS"

        arrows = " ".join(ARROWS.get(direction, "—") for direction in directions)
        groups[group].append(f"{pair:<7}  {arrows}")

    last_update = state.get("last_run_utc")
    if last_update:
        try:
            updated_at = parse_dt(last_update).strftime("%d %b %Y %H:%M UTC")
        except (TypeError, ValueError):
            updated_at = "Unavailable"
    else:
        updated_at = "Not available"

    lines = [
        "<b>FOREX BREAKOUT ALIGNMENT</b>",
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


def main():
    state = load_state()
    stats_total = {
        "api_calls": 0, "candles": 0, "breakouts": 0,
        "changes": 0, "conflicts": 0,
    }

    for pair in PAIRS:
        pair_state = state["pairs"].setdefault(pair, {})
        for label, (interval, kind) in TIMEFRAMES.items():
            existing = pair_state.get(label)

            # H4 is checked every scheduled run. M/W/D are fetched when
            # their latest stored candle should have closed.
            if label != "H4" and not timeframe_due(existing, kind):
                continue

            candles = fetch_candles(pair, interval, kind, outputsize=500)
            stats_total["api_calls"] += 1
            updated, stats = update_instrument(existing, candles)
            pair_state[label] = updated

            stats_total["candles"] += stats["candles"]
            stats_total["breakouts"] += stats["breakouts"]
            stats_total["changes"] += stats["changes"]
            stats_total["conflicts"] += stats["conflicts"]

            print(
                f"{pair:7} {label:2} | candles={stats['candles']:3} "
                f"breakouts={stats['breakouts']:3} "
                f"direction={updated['direction'] or 'UNSET':8} "
                f"active={len(updated['active_levels'])}"
            )

    state["last_run_utc"] = dt_text(now_utc())
    state["last_run_stats"] = stats_total
    save_state(state)

    publish_dashboard(state)
    save_state(state)

    print("\nScan completed:", stats_total)
    print("Telegram dashboard updated.")


if __name__ == "__main__":
    main()

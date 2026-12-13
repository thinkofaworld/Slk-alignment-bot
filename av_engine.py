"""
Persistent A/V market-structure engine.

Rules:
- A level forms when a bullish candle is followed by a bearish candle.
  Its price is the first candle's close and its initial rejection role is SELL.
- V level forms when a bearish candle is followed by a bullish candle.
  Its price is the first candle's close and its initial rejection role is BUY.
- A completed close crossing a level flips its role:
      close above -> BUY role
      close below -> SELL role
- Levels are never deleted merely because they are disrespected.
- A rejection requires the candle range to touch the level and the close
  to finish on the level's current rejection side.
- A breakout candle cannot also produce a rejection alert for that level.
"""

from __future__ import annotations

from typing import Any


def _close_side(close: float, level_price: float) -> str | None:
    if close > level_price:
        return "ABOVE"
    if close < level_price:
        return "BELOW"
    return None


def _is_bullish(candle: dict[str, Any]) -> bool:
    return float(candle["close"]) > float(candle["open"])


def _is_bearish(candle: dict[str, Any]) -> bool:
    return float(candle["close"]) < float(candle["open"])


def _level_id(level_type: str, formed_at: str, price: float) -> str:
    return f"{level_type}:{formed_at}:{format(float(price), '.12g')}"


def form_level(previous: dict[str, Any] | None,
               current: dict[str, Any]) -> dict[str, Any] | None:
    """Return a newly formed A/V level, or None."""
    if previous is None:
        return None

    prev_close = float(previous["close"])
    current_close = float(current["close"])

    if _is_bullish(previous) and _is_bearish(current):
        level_type = "A"
        initial_role = "SELL"
    elif _is_bearish(previous) and _is_bullish(current):
        level_type = "V"
        initial_role = "BUY"
    else:
        return None

    return {
        "id": _level_id(level_type, previous["datetime"], prev_close),
        "type": level_type,
        "level": prev_close,
        "formed_at": previous["datetime"],
        "role": initial_role,
        # The formation candle establishes the side from which future
        # closes must cross before the role can flip.
        "last_close_side": _close_side(current_close, prev_close),
        "last_rejection_at": None,
        "breakout_count": 0,
    }


def process_candle(
    candle: dict[str, Any],
    previous_candle: dict[str, Any] | None,
    levels: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Process one fully closed candle.

    Returns (updated_levels, events). Events have event_type BREAKOUT
    or REJECTION. The caller is responsible for persisting both the
    updated levels and any alert outbox.
    """
    close = float(candle["close"])
    high = float(candle["high"])
    low = float(candle["low"])
    candle_time = candle["datetime"]

    updated_levels: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []

    for original in levels:
        level = dict(original)
        price = float(level["level"])
        level_type = level.get("type")

        # Migrate old state entries that only stored type/level/formed_at.
        if level.get("role") not in ("BUY", "SELL"):
            level["role"] = "SELL" if level_type == "A" else "BUY"

        if "last_close_side" not in level:
            if previous_candle is not None:
                level["last_close_side"] = _close_side(
                    float(previous_candle["close"]), price
                )
            else:
                level["last_close_side"] = None

        current_side = _close_side(close, price)
        prior_side = level.get("last_close_side")
        breakout = None

        # A breakout is a close crossing from one side of the level to
        # the other. A gap through the level counts; a wick alone does not.
        if current_side and prior_side and current_side != prior_side:
            breakout = "BUY" if current_side == "ABOVE" else "SELL"
            old_role = level["role"]
            level["role"] = breakout
            level["breakout_count"] = int(level.get("breakout_count", 0)) + 1
            events.append({
                "event_type": "BREAKOUT",
                "level_id": level.get("id") or _level_id(
                    level_type, level.get("formed_at", ""), price
                ),
                "level_type": level_type,
                "level": price,
                "direction": breakout,
                "previous_role": old_role,
                "new_role": breakout,
                "formed_at": level.get("formed_at"),
                "datetime": candle_time,
            })

        if current_side:
            level["last_close_side"] = current_side

        # The breakout candle itself cannot simultaneously be a rejection.
        # A later candle must revisit the level to create a fresh rejection.
        touched = low <= price <= high
        rejected = (
            not breakout
            and touched
            and (
                (level["role"] == "SELL" and close < price)
                or (level["role"] == "BUY" and close > price)
            )
        )

        if rejected and level.get("last_rejection_at") != candle_time:
            events.append({
                "event_type": "REJECTION",
                "level_id": level.get("id") or _level_id(
                    level_type, level.get("formed_at", ""), price
                ),
                "level_type": level_type,
                "level": price,
                "direction": level["role"],
                "formed_at": level.get("formed_at"),
                "datetime": candle_time,
            })
            level["last_rejection_at"] = candle_time

        updated_levels.append(level)

    # Form the new level only after existing levels have been processed.
    # This prevents the formation candle from generating a rejection or
    # breakout against a level that did not exist until that candle closed.
    new_level = form_level(previous_candle, candle)
    if new_level is not None:
        existing_ids = {item.get("id") for item in updated_levels}
        if new_level["id"] not in existing_ids:
            updated_levels.append(new_level)

    return updated_levels, events


def empty_instrument_state() -> dict[str, Any]:
    return {
        "levels": [],
        "direction": None,
        "last_processed": None,
        "previous_candle": None,
    }


def process_candles(
    state: dict[str, Any] | None,
    candles: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    Process candles chronologically and return updated instrument state
    plus all newly generated events. Existing legacy active_levels are
    migrated without deleting their records.
    """
    instrument = dict(state or empty_instrument_state())
    levels = list(instrument.get("levels") or instrument.get("active_levels") or [])
    previous = instrument.get("previous_candle")
    last_processed = instrument.get("last_processed")

    # Normalize/migrate old A/V records even when there are no new candles.
    migrated_levels = []
    for original in levels:
        level = dict(original)
        level_type = level.get("type")
        price = float(level["level"])
        if level.get("role") not in ("BUY", "SELL"):
            level["role"] = "SELL" if level_type == "A" else "BUY"
        if "last_close_side" not in level:
            level["last_close_side"] = (
                _close_side(float(previous["close"]), price)
                if previous is not None else None
            )
        level.setdefault("id", _level_id(level_type, level.get("formed_at", ""), price))
        level.setdefault("last_rejection_at", None)
        level.setdefault("breakout_count", 0)
        migrated_levels.append(level)
    levels = migrated_levels

    ordered = sorted(candles, key=lambda item: item["datetime"])
    if last_processed:
        ordered = [c for c in ordered if c["datetime"] > last_processed]

    all_events: list[dict[str, Any]] = []
    for candle in ordered:
        levels, events = process_candle(candle, previous, levels)
        all_events.extend(events)
        previous = candle
        last_processed = candle["datetime"]

    instrument["levels"] = levels
    # Keep the legacy key during migration so the existing bot/dashboard
    # is not broken until the full integration is deployed.
    instrument["active_levels"] = levels
    instrument["previous_candle"] = previous
    instrument["last_processed"] = last_processed
    return instrument, all_events

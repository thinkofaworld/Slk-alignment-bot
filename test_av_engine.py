import unittest

from av_engine import form_level, process_candle, process_candles


def candle(ts, open_, high, low, close):
    return {
        "datetime": ts,
        "open": float(open_),
        "high": float(high),
        "low": float(low),
        "close": float(close),
    }


class AVEngineTests(unittest.TestCase):
    def test_a_level_forms_with_sell_role(self):
        previous = candle("2026-01-01T00:00:00+00:00", 9, 11, 9, 10)
        current = candle("2026-01-01T04:00:00+00:00", 10, 10.5, 8, 9)
        level = form_level(previous, current)
        self.assertEqual(level["type"], "A")
        self.assertEqual(level["level"], 10)
        self.assertEqual(level["role"], "SELL")
        self.assertEqual(level["last_close_side"], "BELOW")

    def test_v_level_forms_with_buy_role(self):
        previous = candle("2026-01-01T00:00:00+00:00", 10, 10, 8, 9)
        current = candle("2026-01-01T04:00:00+00:00", 9, 11, 9, 10)
        level = form_level(previous, current)
        self.assertEqual(level["type"], "V")
        self.assertEqual(level["role"], "BUY")
        self.assertEqual(level["last_close_side"], "ABOVE")

    def test_a_level_flips_buy_then_sell_and_is_retained(self):
        level = {
            "id": "A:test:10", "type": "A", "level": 10,
            "formed_at": "test", "role": "SELL",
            "last_close_side": "BELOW", "breakout_count": 0,
        }
        up = candle("t1", 9.5, 10.5, 9.4, 10.2)
        levels, events = process_candle(up, None, [level])
        self.assertEqual(levels[0]["role"], "BUY")
        self.assertEqual([e["direction"] for e in events], ["BUY"])
        self.assertEqual(len(levels), 1)

        down = candle("t2", 10.2, 10.4, 9.5, 9.8)
        levels, events = process_candle(down, up, levels)
        self.assertEqual(levels[0]["role"], "SELL")
        self.assertEqual([e["direction"] for e in events], ["SELL"])
        self.assertEqual(levels[0]["breakout_count"], 2)

    def test_v_level_flips_sell_then_buy(self):
        level = {
            "id": "V:test:10", "type": "V", "level": 10,
            "formed_at": "test", "role": "BUY",
            "last_close_side": "ABOVE", "breakout_count": 0,
        }
        down = candle("t1", 10.5, 10.6, 9.5, 9.8)
        levels, events = process_candle(down, None, [level])
        self.assertEqual(levels[0]["role"], "SELL")
        self.assertEqual(events[0]["direction"], "SELL")

        up = candle("t2", 9.8, 10.5, 9.6, 10.2)
        levels, events = process_candle(up, down, levels)
        self.assertEqual(levels[0]["role"], "BUY")
        self.assertEqual(events[0]["direction"], "BUY")

    def test_a_level_can_reject_after_becoming_buy_level(self):
        level = {
            "id": "A:test:10", "type": "A", "level": 10,
            "formed_at": "test", "role": "BUY",
            "last_close_side": "ABOVE", "breakout_count": 1,
        }
        retest = candle("t2", 10.3, 10.5, 9.9, 10.2)
        levels, events = process_candle(retest, None, [level])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "REJECTION")
        self.assertEqual(events[0]["direction"], "BUY")
        self.assertEqual(levels[0]["role"], "BUY")

    def test_v_level_can_reject_after_becoming_sell_level(self):
        level = {
            "id": "V:test:10", "type": "V", "level": 10,
            "formed_at": "test", "role": "SELL",
            "last_close_side": "BELOW", "breakout_count": 1,
        }
        retest = candle("t2", 9.7, 10.1, 9.5, 9.8)
        levels, events = process_candle(retest, None, [level])
        self.assertEqual(events[0]["event_type"], "REJECTION")
        self.assertEqual(events[0]["direction"], "SELL")

    def test_wick_through_without_close_cross_does_not_flip(self):
        level = {
            "id": "A:test:10", "type": "A", "level": 10,
            "formed_at": "test", "role": "SELL",
            "last_close_side": "BELOW", "breakout_count": 0,
        }
        wick = candle("t1", 9.5, 10.5, 9.2, 9.8)
        levels, events = process_candle(wick, None, [level])
        self.assertEqual(levels[0]["role"], "SELL")
        self.assertFalse(any(e["event_type"] == "BREAKOUT" for e in events))
        self.assertTrue(any(e["event_type"] == "REJECTION" for e in events))

    def test_breakout_candle_does_not_also_emit_rejection(self):
        level = {
            "id": "A:test:10", "type": "A", "level": 10,
            "formed_at": "test", "role": "SELL",
            "last_close_side": "BELOW", "breakout_count": 0,
        }
        breakout = candle("t1", 9.8, 10.5, 9.7, 10.2)
        levels, events = process_candle(breakout, None, [level])
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "BREAKOUT")
        self.assertEqual(levels[0]["role"], "BUY")

    def test_legacy_active_levels_are_migrated(self):
        old_state = {
            "active_levels": [{
                "type": "A", "level": 10, "formed_at": "old"
            }],
            "direction": "BEARISH",
            "last_processed": None,
            "previous_candle": candle("t0", 9, 9.8, 8.8, 9.5),
        }
        new_state, events = process_candles(old_state, [])
        self.assertEqual(len(new_state["levels"]), 1)
        self.assertEqual(new_state["levels"][0]["role"], "SELL")
        self.assertEqual(new_state["levels"][0]["last_close_side"], "BELOW")
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

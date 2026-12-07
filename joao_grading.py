"""Grade Joao's BTC price levels against the daily price path. Pure functions.

A level is a support / resistance / on-chain cost-basis zone [low, high] (high ==
low for a single price). Rule, on DAILY candles after the post day:
  support     touched: Low  <= high edge        broken: Close < low edge
  resistance  touched: High >= low edge         broken: Close > high edge
  cost basis  acts as support if the post-day close was above the zone, as
              resistance if below; inside the zone it is not graded.
A zone whose post-day close is already beyond it (a "support" under which price
already closed) is not graded ("na"). State: open (never touched), held (touched,
never closed through), broken (first close through; `end` = that day), na.
A wick through the zone that closes back is NOT a break.
"""

GRADED_KINDS = {"support", "resistance", "onchain_cost_basis"}


def grade_level(level, candles):
    """candles: [(date 'YYYY-MM-DD', high, low, close)] ascending. Returns
    {"side", "state", "start", "end", "touched"} or None if not gradable."""
    if level.get("kind") not in GRADED_KINDS or not candles:
        return None
    lo = level.get("low")
    if not isinstance(lo, (int, float)):
        return None
    hi = level.get("high") if isinstance(level.get("high"), (int, float)) else lo
    lo, hi = min(lo, hi), max(lo, hi)
    day = (level.get("posted_at") or "")[:10]
    after = [c for c in candles if c[0] > day]
    ref = next((c for c in candles if c[0] == day), None) or next((c for c in candles if c[0] > day), None)
    if ref is None:
        return None
    close = ref[3]
    kind = level["kind"]
    if kind == "support" or (kind == "onchain_cost_basis" and close >= hi):
        side = "support"
    elif kind == "resistance" or (kind == "onchain_cost_basis" and close <= lo):
        side = "resistance"
    else:
        return {"side": "inside", "state": "na", "start": day, "end": candles[-1][0], "touched": None}
    last = candles[-1][0]
    if (side == "support" and close < lo) or (side == "resistance" and close > hi):
        return {"side": side, "state": "na", "start": day, "end": day, "touched": None}
    touched = None
    for d, high, low, cl in after:
        if touched is None and ((side == "support" and low <= hi) or (side == "resistance" and high >= lo)):
            touched = d
        if (side == "support" and cl < lo) or (side == "resistance" and cl > hi):
            return {"side": side, "state": "broken", "start": day, "end": d, "touched": touched}
    return {"side": side, "state": "held" if touched else "open", "start": day, "end": last,
            "touched": touched}

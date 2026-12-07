"""Offline tests for joao_grading and the Joao levels chart."""
import pandas as pd

import dashboard as dash
import joao_grading as jg


def candles(*rows):          # (day, high, low, close)
    return [(f"2026-10-{d:02d}", h, l, c) for d, h, l, c in rows]


def lvl(kind="support", low=100, high=None, day="2026-10-01"):
    return {"tweet_id": "t", "posted_at": f"{day}T10:00:00+00:00", "kind": kind, "low": low, "high": high,
            "asset": "BTC", "note": "n", "direction": "none"}


def test_support_open_held_broken():
    base = [(1, 130, 120, 125)]
    open_ = jg.grade_level(lvl(), candles(*base, (2, 128, 118, 120)))
    assert open_["state"] == "open"
    held = jg.grade_level(lvl(), candles(*base, (2, 125, 99, 110)))          # wick below, closes above
    assert held["state"] == "held" and held["touched"] == "2026-10-02"
    broken = jg.grade_level(lvl(), candles(*base, (2, 125, 99, 110), (3, 110, 90, 95), (4, 99, 80, 85)))
    assert broken["state"] == "broken" and broken["end"] == "2026-10-03"


def test_resistance_and_band():
    base = [(1, 90, 80, 85)]
    assert jg.grade_level(lvl("resistance", 100), candles(*base, (2, 101, 90, 95)))["state"] == "held"
    assert jg.grade_level(lvl("resistance", 100, 105), candles(*base, (2, 110, 95, 106)))["state"] == "broken"
    assert jg.grade_level(lvl("resistance", 100, 105), candles(*base, (2, 104, 95, 103)))["state"] == "held"


def test_cost_basis_side_follows_post_day_close():
    up = jg.grade_level(lvl("onchain_cost_basis", 100), candles((1, 130, 120, 125), (2, 126, 90, 95)))
    assert up["side"] == "support" and up["state"] == "broken"
    down = jg.grade_level(lvl("onchain_cost_basis", 100), candles((1, 90, 80, 85), (2, 101, 88, 99)))
    assert down["side"] == "resistance" and down["state"] == "held"
    assert jg.grade_level(lvl("onchain_cost_basis", 100, 110), candles((1, 112, 98, 105)))["state"] == "na"


def test_support_already_below_is_not_graded_and_other_kinds_ignored():
    assert jg.grade_level(lvl(low=100), candles((1, 95, 85, 90), (2, 99, 90, 95)))["state"] == "na"
    assert jg.grade_level(lvl("liquidation_cluster_long", 100), candles((1, 130, 120, 125))) is None
    assert jg.grade_level(lvl("own_entry", 100), candles((1, 130, 120, 125))) is None
    assert jg.grade_level(lvl(), []) is None


def test_chart_builds_and_hides_na(monkeypatch):
    idx = pd.date_range("2026-09-25", periods=30).strftime("%Y-%m-%d")
    df = pd.DataFrame({"Open": 90.0, "High": 95.0, "Low": 85.0, "Close": 90.0}, index=idx)
    monkeypatch.setattr(dash, "get_ohlc", lambda *a, **k: df)
    rows = [lvl(low=80, day="2026-10-01"), lvl("resistance", 100, 105, day="2026-10-02"),
            lvl(low=120, day="2026-10-03"),                                     # already below -> na
            {**lvl("own_entry", 97, day="2026-10-04"), "direction": "short"}]
    candles_ = dash._lv_candles()
    grades = {dash._lv_key(r): jg.grade_level(r, candles_) for r in rows}
    graph = dash._lv_chart(rows, grades, candles_)
    names = [t.name for t in graph.figure.data]
    assert names.count("Támasz") == 1             # the low=120 support is "na": not drawn
    assert "Ellenállás" in names and "Saját pozíció" in names
    assert all(t.showlegend for t in graph.figure.data if t.name in ("Támasz", "Ellenállás"))
    assert dash._lv_chart([], {}, candles_) is None and dash._lv_chart(rows, grades, []) is None


def _row(kind, low, day, **kw):
    return {**lvl(kind, low, day=day), **kw}


def test_merge_segments_counts_remention_while_alive_and_splits_after_break():
    c = candles((1, 130, 120, 125), (2, 126, 99, 110), (3, 110, 90, 95), (4, 100, 90, 98), (5, 100, 90, 99))
    a, b, later = _row("support", 100, "2026-10-01"), _row("support", 100.3, "2026-10-02"), _row("support", 100, "2026-10-04")
    drawn = [(r, jg.grade_level(r, c)) for r in (a, b, later) if jg.grade_level(r, c)["state"] in ("held", "open", "broken")]
    segs = dash._lv_merge_segments(drawn)
    # a (broken 10-03) absorbs b (10-02, before the break); the 10-04 mention is a new life -> not drawn
    assert segs[0]["n"] == 2 and segs[0]["last"] == "2026-10-02"
    assert all(s["g"]["start"] != "2026-10-04" or s["n"] == 1 for s in segs)


def test_pnl_short_long_and_symbol_sanity(monkeypatch):
    monkeypatch.setattr(dash, "get_price", lambda sym: 60.0)
    assert dash._lv_pnl("BTC", "short", 100.0) == (60.0, 40.0)
    assert dash._lv_pnl("BTC", "long", 50.0)[1] == 20.0
    assert dash._lv_pnl("BTC", "none", 100.0) is None
    assert dash._lv_pnl("BTC", "short", 1.0) is None            # 60x the entry: wrong symbol, no PnL
    monkeypatch.setattr(dash, "get_price", lambda sym: None)
    assert dash._lv_pnl("TAKE", "short", 0.2) is None


def test_own_positions_merge_near_requotes_and_show_pnl(monkeypatch):
    monkeypatch.setattr(dash, "get_price", lambda sym: 58000.0)
    rows = [{**_row("own_entry", 97000, "2026-06-27", direction="short", source="text", asset="BTC")},
            {**_row("own_entry", 96690.54, "2026-10-08", direction="short", source="chart", asset="BTC")}]
    out = dash._lv_own_positions(rows)
    assert len(out) == 1
    text = str(out[0])
    assert "96,690.54" in text and "2× említve" in text and "+40.0%" in text

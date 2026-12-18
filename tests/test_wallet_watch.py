"""Offline tests for the wallet watcher. Fake address, fake exchange, no network,
no real credentials and nothing written outside tmp_path."""
import json
import os
from datetime import datetime, timezone

import pytest

import telegram_notifications as tg
import wallet_watch as ww

ADDR = "0x" + "0" * 39 + "1"


def at(hour, minute=0, day=7):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).timestamp() * 1000)


class Exchange:
    def __init__(self):
        self.fills, self.positions, self.mids, self.calls = [], {}, {"BTC": 100.0, "ETH": 10.0}, []
        self.orders = []
        self._tid = 0

    def fill(self, coin, side, size, px, start, when, pnl=0, liquidated=False):
        self._tid += 1
        row = {"coin": coin, "side": side, "sz": str(size), "px": str(px), "startPosition": str(start),
               "time": when, "closedPnl": str(pnl), "tid": self._tid, "dir": "x"}
        if liquidated:
            row["liquidation"] = {"liquidatedUser": ADDR}
        self.fills.append(row)
        return row

    def hold(self, coin, size, entry=100.0):
        self.positions[coin] = {"coin": coin, "szi": str(size), "entryPx": str(entry),
                                "positionValue": str(abs(size) * entry), "unrealizedPnl": "0",
                                "liquidationPx": "50", "leverage": {"type": "isolated", "value": 20}}

    def __call__(self, body):
        self.calls.append(body["type"])
        kind = body["type"]
        if kind == "userFillsByTime":
            return [f for f in self.fills if f["time"] >= body["startTime"]]
        if kind == "clearinghouseState":
            rows = [p for c, p in self.positions.items() if ww.dex_of(c) == body.get("dex", "")]
            return {"assetPositions": [{"position": p} for p in rows]}
        if kind == "frontendOpenOrders":
            return [o for o in self.orders if ww.dex_of(o["coin"]) == body.get("dex", "")]
        if kind == "allMids":
            return {k: str(v) for k, v in self.mids.items() if ww.dex_of(k) == body.get("dex", "")}
        return [["allTime", {"accountValueHistory": [[0, "1000"]], "pnlHistory": [[0, "25"]]}]]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    config = tmp_path / "cfg.json"
    config.write_text(json.dumps({"address": ADDR, "label": "Teszt"}))
    monkeypatch.setattr(ww, "CONFIG_PATH", str(config))
    monkeypatch.setattr(ww, "STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(ww, "FILLS_PATH", str(tmp_path / "fills.jsonl"))
    monkeypatch.setattr(ww, "METRICS_PATH", str(tmp_path / "wallet_watch.prom"))
    monkeypatch.setattr(ww, "SNAPSHOT_PATH", str(tmp_path / "snapshot.json"))
    monkeypatch.setattr(tg, "SHARED_ENV", str(tmp_path / "no-such-env"))
    for key in (tg.TOKEN_KEY, tg.CHAT_KEY, tg.ENABLED_KEY):
        monkeypatch.delenv(key, raising=False)


def state():
    with open(ww.STATE_PATH) as handle:
        return json.load(handle)


def started(exchange, now=at(12)):
    """Baseline run."""
    sent = []
    assert ww.run(info=exchange, send=sent.append, now_ms=now) == 0
    return sent


def poll(exchange, now):
    sent = []
    assert ww.run(info=exchange, send=sent.append, now_ms=now) == 0
    return sent


def test_track_open_add_flip_and_liquidation():
    ex, positions = Exchange(), {}
    ex.fill("BTC", "B", 1, 100, 0, 1)
    ex.fill("BTC", "B", 1, 110, 1, 2)
    ex.fill("BTC", "A", 3, 120, 2, 3, pnl=30)                    # long 2 -> short 1
    ex.fill("BTC", "B", 1, 90, -1, 4, pnl=-5, liquidated=True)
    events = ww.track(positions, ex.fills, ADDR)
    assert [(e["kind"], e["side"]) for e in events] == [
        ("open", "long"), ("close", "long"), ("open", "short"), ("close", "short")]
    assert events[1]["realized"] == 30 and events[1]["exit_px"] == 120 and not events[1]["liquidated"]
    assert events[3]["liquidated"] and positions == {}


def test_partial_liquidation_and_spot_are_handled():
    ex, positions = Exchange(), {}
    ex.fill("@107", "B", 5, 1, 0, 1)
    ex.fill("PURR/USDC", "B", 5, 1, 0, 1)
    ex.fill("BTC", "A", 1, 90, 5, 2, pnl=-10, liquidated=True)
    events = ww.track(positions, ex.fills, ADDR)
    assert [e["kind"] for e in events] == ["partial_liq"] and positions["BTC"]["size"] == 4


def test_baseline_alerts_nothing_and_is_not_shadowed():
    ex = Exchange()
    ex.fill("BTC", "B", 2, 100, 0, at(9))
    ex.hold("BTC", 2)
    sent = started(ex)
    assert sent == []
    assert state()["shadow"] == [] and state()["positions"]["BTC"]["size"] == 2


def test_open_then_close_alerts_once_and_measures_the_follower():
    ex = Exchange()
    started(ex)
    ex.fill("BTC", "B", 1, 95, 0, at(12, 1))
    ex.hold("BTC", 1, entry=95)
    ex.mids["BTC"] = 100.0
    first = poll(ex, at(12, 2))
    assert len(first) == 1 and "ÚJ BTC LONG 20x" in first[0] and "+5.26%" in first[0]
    assert poll(ex, at(12, 4)) == []                              # same fill, not repeated
    ex.fill("BTC", "A", 1, 111, 1, at(13), pnl=16)
    ex.positions.clear()
    ex.mids["BTC"] = 110.0
    closed = poll(ex, at(13, 2))
    assert "ZÁRVA: BTC LONG" in closed[0] and "+16.00 USD" in closed[0]
    row = state()["shadow"][0]
    assert row["entry"] == 100 and row["exit"] == 110 and row["his_entry"] == 95
    assert row["result_pct"] == pytest.approx(10 - 2 * ww.FEE_PCT)


def test_opened_and_closed_between_polls_is_reported_but_not_followed():
    ex = Exchange()
    started(ex)
    ex.fill("ETH", "A", 1, 10, 0, at(12, 1))
    ex.fill("ETH", "B", 1, 9, -1, at(12, 1) + 5000, pnl=1)
    sent = poll(ex, at(12, 2))
    assert "ÚJ ETH SHORT" in sent[0] and "ZÁRVA: ETH SHORT" in sent[0]
    assert state()["shadow"] == []


def test_size_change_needs_a_quarter_and_waits_an_hour():
    ex = Exchange()
    started(ex)
    ex.fill("BTC", "B", 1, 100, 0, at(12, 1))
    ex.hold("BTC", 1)
    poll(ex, at(12, 2))
    ex.fill("BTC", "B", 0.5, 100, 1, at(12, 10))
    assert poll(ex, at(12, 12)) == []                             # inside the hour
    later = poll(ex, at(13, 5))
    assert "bővítve: 100 -> 150 USD" in later[0]
    ex.fill("BTC", "B", 0.1, 100, 1.5, at(14, 30))
    assert poll(ex, at(14, 31)) == []                             # below 25%


def test_hip3_coin_uses_its_own_dex():
    ex = Exchange()
    started(ex)
    ex.mids["xyz:NVDA"] = 150.0
    ex.fill("xyz:NVDA", "A", 1, 150, 0, at(12, 1))
    ex.hold("xyz:NVDA", -1, entry=150)
    sent = poll(ex, at(12, 2))
    assert "ÚJ xyz:NVDA SHORT 20x" in sent[0]


def test_quiet_poll_only_reads_orders_and_fills():
    ex = Exchange()
    started(ex)
    ex.calls.clear()
    assert poll(ex, at(12, 2)) == []
    assert ex.calls == ["frontendOpenOrders", "frontendOpenOrders", "userFillsByTime"]


def test_no_daily_summary():
    ex = Exchange()
    started(ex)
    ex.fill("BTC", "B", 1, 100, 0, at(12, 1))
    ex.hold("BTC", 1)
    assert len(poll(ex, at(12, 2))) == 1
    assert poll(ex, at(7, 0, day=8)) == []


def test_api_failure_keeps_the_cursor():
    ex = Exchange()
    started(ex)
    before = state()

    def broken(body):
        raise OSError("offline")

    assert ww.run(info=broken, send=lambda _: None, now_ms=at(12, 2)) == 1
    after = state()
    assert after["cursor"] == before["cursor"]
    assert after["positions"] == before["positions"]


def test_failed_send_is_retried_and_not_duplicated():
    ex = Exchange()
    started(ex)
    ex.fill("BTC", "B", 1, 100, 0, at(12, 1))
    ex.hold("BTC", 1)

    def refuse(_):
        raise tg.SendError("down")

    assert ww.run(info=ex, send=refuse, now_ms=at(12, 2)) == 1
    assert len(state()["outbox"]) == 1
    assert "ÚJ BTC LONG" in poll(ex, at(12, 4))[0]
    assert state()["outbox"] == [] and poll(ex, at(12, 6)) == []


def test_switch_off_prints_and_drops_the_message(capsys):
    ex = Exchange()
    started(ex)
    ex.fill("BTC", "B", 1, 100, 0, at(12, 1))
    assert ww.run(info=ex, now_ms=at(12, 2)) == 0
    assert "alerts disabled" in capsys.readouterr().out and state()["outbox"] == []


def metrics():
    with open(ww.METRICS_PATH) as handle:
        return dict(line.split() for line in handle if not line.startswith("#"))


def test_metrics_follow_successful_polls_only():
    ex = Exchange()
    started(ex)
    ex.fill("BTC", "B", 1, 100, 0, at(12, 1))
    ex.hold("BTC", 1)

    def refuse(_):
        raise tg.SendError("down")

    ww.run(info=ex, send=refuse, now_ms=at(12, 2))
    seen = metrics()
    assert seen["wallet_watch_last_success_timestamp_seconds"] == str(at(12, 2) // 1000)
    assert seen["wallet_watch_outbox_messages"] == "1"
    assert seen["wallet_watch_last_fill_timestamp_seconds"] == str(at(12, 1) // 1000)
    assert os.stat(ww.METRICS_PATH).st_mode & 0o777 == 0o644

    def broken(body):
        raise OSError("offline")

    ww.run(info=broken, send=lambda _: None, now_ms=at(12, 30))
    assert metrics() == seen                                      # a failed poll goes stale
    poll(ex, at(12, 32))
    assert metrics()["wallet_watch_outbox_messages"] == "0"


def test_dry_run_writes_no_state(tmp_path):
    assert ww.run(dry_run=True, info=Exchange(), now_ms=at(12)) == 0
    assert not (tmp_path / "state.json").exists()
    assert not (tmp_path / "wallet_watch.prom").exists()


def test_missing_address_is_a_loud_error(tmp_path, monkeypatch):
    monkeypatch.setattr(ww, "CONFIG_PATH", str(tmp_path / "absent.json"))
    with pytest.raises(ValueError, match="No valid address"):
        ww.run(info=Exchange(), now_ms=at(12))


def test_fill_log_backfills_once_then_appends_without_duplicates():
    ex = Exchange()
    ex.fill("BTC", "B", 1, 100, 0, at(11))
    started(ex)
    tids = lambda: [json.loads(line)["tid"] for line in open(ww.FILLS_PATH)]
    assert tids() == [1]
    os.remove(ww.FILLS_PATH)                      # state exists, log missing -> one-off backfill
    poll(ex, at(12, 2))
    assert tids() == [1]
    ex.fill("BTC", "A", 1, 110, 1, at(12, 3), pnl=10)
    poll(ex, at(12, 4))
    poll(ex, at(12, 6))
    assert tids() == [1, 2]
    assert oct(os.stat(ww.FILLS_PATH).st_mode & 0o777) == "0o600"


def test_snapshot_has_no_identifiers_and_refreshes_on_a_new_fill_or_after_ten_minutes():
    ex = Exchange()
    first = ex.fill("BTC", "B", 1, 100, 0, at(11))
    first.update(hash="0xdeadbeef", oid=77)
    ex.hold("BTC", 1)
    started(ex)
    read = lambda: json.loads(open(ww.SNAPSHOT_PATH).read())
    raw = open(ww.SNAPSHOT_PATH).read()
    assert ADDR not in raw and "0xdeadbeef" not in raw and '"oid"' not in raw and '"tid"' not in raw
    assert read()["positions"][0]["coin"] == "BTC" and read()["account_value"] == 1000.0
    assert read()["trades"][0]["usd"] == 100.0
    stamp = read()["at"]
    ww.run(info=ex, send=lambda _: None, now_ms=stamp + 120_000)
    assert read()["at"] == stamp                                   # quiet and recent: untouched
    ww.run(info=ex, send=lambda _: None, now_ms=stamp + ww.SNAPSHOT_MS)
    assert read()["at"] == stamp + ww.SNAPSHOT_MS
    ex.fill("BTC", "A", 1, 110, 1, at(13), pnl=10)
    ex.positions.clear()
    ww.run(info=ex, send=lambda _: None, now_ms=stamp + ww.SNAPSHOT_MS + 120_000)
    assert read()["positions"] == [] and read()["trades"][0]["pnl"] == 10.0


def test_snapshot_lists_stop_and_take_profit_orders():
    ex = Exchange()
    ex.hold("BTC", 2)
    order = lambda kind, px, **extra: {"coin": "BTC", "orderType": kind, "triggerPx": str(px), "sz": "2",
                                       "isTrigger": True, "reduceOnly": True, **extra}
    ex.orders = [order("Stop Market", 90), order("Take Profit Limit", 130, sz="0.0"),
                 order("Limit", 80, isTrigger=False), order("Stop Market", 140, reduceOnly=False)]
    ex.fill("BTC", "B", 2, 100, 0, at(11))
    started(ex)
    with open(ww.SNAPSHOT_PATH) as handle:
        position = json.load(handle)["positions"][0]
    assert position["sl"] == [{"px": 90.0, "size": 2.0}] and position["tp"] == [{"px": 130.0, "size": 0.0}]
    assert position["size"] == 2.0


def test_stop_and_take_profit_changes_are_alerted():
    ex = Exchange()
    ex.fill("BTC", "B", 2, 100, 0, at(11))
    ex.hold("BTC", 2)
    order = lambda kind, px: {"coin": "BTC", "orderType": kind, "triggerPx": str(px), "sz": "2",
                              "isTrigger": True, "reduceOnly": True}
    ex.orders = [order("Stop Market", 90)]
    assert started(ex) == [] and poll(ex, at(12, 2)) == []            # existing stop = baseline
    ex.orders = [order("Stop Market", 95), order("Take Profit Market", 130)]
    sent = poll(ex, at(12, 4))
    assert "BTC LONG stop loss: 90.00 -> 95.00" in sent[0] or "BTC LONG stop loss: 90 -> 95" in sent[0]
    assert "BTC LONG take profit: új: 130" in sent[0]
    with open(ww.SNAPSHOT_PATH) as handle:
        assert json.load(handle)["at"] == at(12, 4)                   # dashboard updated at once
    ex.orders = [order("Take Profit Market", 130)]
    assert "BTC LONG stop loss: törölve (volt: 95" in poll(ex, at(12, 6))[0]
    ex.fill("BTC", "A", 2, 130, 2, at(12, 7), pnl=60)                 # closed: its orders go with it
    ex.positions.clear()
    ex.orders = []
    closed = poll(ex, at(12, 8))[0]
    assert "ZÁRVA: BTC LONG" in closed and "take profit" not in closed
    assert state()["levels"] == {}

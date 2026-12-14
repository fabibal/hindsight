"""Read-only watcher for ONE public Hyperliquid address (stdlib only).

Telegram message on position changes, a morning summary only if the positions
changed since the last one (so silence is NOT a sign of life) and a "shadow"
measurement of what following each new position would have returned.
It never trades and holds no key.

The address lives only in the gitignored data/wallet_watch.json:
    {"address": "0x...", "label": "..."}
Telegram credentials and the on/off switch are those of the trade alerts
(telegram_notifications). With the switch off, messages are only printed.

Usage:  wallet_watch.py [--dry-run]     one poll (cron)
        wallet_watch.py report          print the shadow measurement
"""
import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

import telegram_notifications as tg
from storage import ledger_lock, load_ledger, write_json_atomic

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CONFIG_PATH = os.path.join(DATA_DIR, "wallet_watch.json")
STATE_PATH = os.path.join(DATA_DIR, "wallet_watch_state.json")
FILLS_PATH = os.path.join(DATA_DIR, "wallet_fills.jsonl")   # append-only fill log, one raw fill per line
# What the dashboard (behind its login) shows. Never the address, a tx hash or an order id.
SNAPSHOT_PATH = os.path.join(DATA_DIR, "wallet_snapshot.json")
SNAPSHOT_MS = 600_000             # refresh this often, and at once on a new fill
SNAPSHOT_TRADES = 30
API = "https://api.hyperliquid.xyz/info"
# node-exporter textfile, read by Prometheus/Grafana
METRICS_PATH = os.path.expanduser("~/monitoring/textfile_collector/wallet_watch.prom")

SIZE_STEP = 0.25                  # alert on a size change of at least this share ...
SIZE_COOLDOWN_MS = 3_600_000      # ... at most once per coin per hour
SUMMARY_HOUR_UTC = 7              # summary check: first poll at or after this hour
FEE_PCT = 0.05                    # follower's assumed fee per side, percent
MAX_SEND_ATTEMPTS = 720           # one per poll: about a day at */2
PAGE = 2000                       # userFillsByTime response cap
EPS = 1e-9


def hl_info(body):
    req = urllib.request.Request(API, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "client"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def fetch_fills(info, address, since_ms):
    fills, start = [], since_ms
    while True:
        batch = info({"type": "userFillsByTime", "user": address, "startTime": start,
                      "aggregateByTime": True})
        fills += batch
        if len(batch) < PAGE or batch[-1]["time"] <= start:
            return list({f["tid"]: f for f in fills}.values())
        start = batch[-1]["time"]


def log_fills(fills):
    """Append fills not yet in the log (by tid), oldest first. The API keeps only recent history."""
    known = set()
    if os.path.exists(FILLS_PATH):
        with open(FILLS_PATH) as handle:
            known = {json.loads(line)["tid"] for line in handle if line.strip()}
    rows = [f for f in sorted(fills, key=lambda f: f["time"]) if f["tid"] not in known]
    fd = os.open(FILLS_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)   # created even if empty
    with os.fdopen(fd, "a") as handle:
        if rows:
            handle.write("".join(json.dumps(f, sort_keys=True) + "\n" for f in rows))


def dex_of(coin):
    return coin.split(":")[0] if ":" in coin else ""


def snapshot(info, address, dexes):
    """coin -> open position as the exchange reports it."""
    out = {}
    for dex in sorted(dexes):
        body = {"type": "clearinghouseState", "user": address}
        if dex:
            body["dex"] = dex
        for row in info(body)["assetPositions"]:
            out[row["position"]["coin"]] = row["position"]
    return out


def mid_prices(info, dexes):
    out = {}
    for dex in sorted(dexes):
        out.update({k: float(v) for k, v in
                    info({"type": "allMids", **({"dex": dex} if dex else {})}).items()})
    return out


# ---------------------------------------------------------------- tracking
def _side(size):
    return "long" if size > 0 else "short"


def _episode(size, opened_ms):
    return {"size": size, "opened": opened_ms, "realized": 0.0, "exit_ntl": 0.0, "exit_sz": 0.0,
            "alert_size": abs(size), "alert_ms": 0}


def _spot(coin):
    return coin.startswith("@") or "/" in coin


def _sizes(positions):
    return {coin: pos["size"] for coin, pos in positions.items()}


def track(positions, fills, address):
    """Advance positions (coin -> open episode) over perp fills; return the events."""
    events = []
    for fill in sorted(fills, key=lambda f: f["time"]):
        coin = fill["coin"]
        if _spot(coin):
            continue
        px, size, when = float(fill["px"]), float(fill["sz"]), fill["time"]
        before = float(fill["startPosition"])
        after = before + (size if fill["side"] == "B" else -size)
        after = 0.0 if abs(after) < EPS else after
        liquidated = ((fill.get("liquidation") or {}).get("liquidatedUser") or "").lower() == address.lower()
        pos = positions.get(coin)
        if abs(before) < EPS:
            pos = None
        elif pos is None:
            pos = positions[coin] = _episode(before, when)
        if pos and (before > 0) != (fill["side"] == "B"):
            closing = min(size, abs(before))
            pos["realized"] += float(fill.get("closedPnl") or 0)
            pos["exit_ntl"] += closing * px
            pos["exit_sz"] += closing
        if pos and (not after or (before > 0) != (after > 0)):
            events.append({"kind": "close", "coin": coin, "side": _side(before), "time": when,
                           "realized": pos["realized"], "exit_px": pos["exit_ntl"] / pos["exit_sz"],
                           "liquidated": liquidated})
            del positions[coin]
            pos = None
        elif pos and liquidated:
            events.append({"kind": "partial_liq", "coin": coin, "side": _side(before), "time": when,
                           "px": px})
        if pos:
            pos["size"] = after
        elif after:
            positions[coin] = _episode(after, when)
            events.append({"kind": "open", "coin": coin, "side": _side(after), "time": when, "px": px})
    return events


def size_events(positions, now_ms, skip=()):
    events = []
    for coin, pos in positions.items():
        old, new = pos["alert_size"], abs(pos["size"])
        if (coin in skip or abs(new - old) < SIZE_STEP * old
                or now_ms - pos["alert_ms"] < SIZE_COOLDOWN_MS):
            continue
        events.append({"kind": "size", "coin": coin, "side": _side(pos["size"]), "time": now_ms,
                       "old": old, "new": new})
        pos["alert_size"], pos["alert_ms"] = new, now_ms
    return events


# ------------------------------------------------------- shadow follower
def follower_pct(side, entry, exit_px):
    move = exit_px / entry - 1 if side == "long" else 1 - exit_px / entry
    return move * 100 - 2 * FEE_PCT


def shadow_update(shadow, events, positions, snap, mids, now_ms):
    """Follow the open only (at the price when we alert), leave on his full close."""
    for event in events:
        coin, mid = event["coin"], mids.get(event["coin"])
        if mid is None:
            continue
        if event["kind"] == "close":
            row = next((r for r in shadow if r["coin"] == coin and r["exit"] is None), None)
            if row:
                row.update(exit=mid, exit_signal_ms=now_ms, closed_ms=event["time"],
                           his_exit=event["exit_px"], his_realized=event["realized"],
                           liquidated=event["liquidated"],
                           result_pct=follower_pct(row["side"], row["entry"], mid))
                event["follower_pct"] = row["result_pct"]
        elif event["kind"] == "open":
            pos = positions.get(coin)
            if not pos or pos["opened"] != event["time"]:    # already gone: nothing to follow
                continue
            shadow.append({"coin": coin, "side": event["side"], "opened_ms": event["time"],
                           "signal_ms": now_ms, "entry": mid, "exit": None, "result_pct": None,
                           "his_entry": float(snap[coin]["entryPx"]) if coin in snap else event["px"]})


def shadow_lines(shadow, mids):
    closed = [r for r in shadow if r["exit"] is not None]
    still_open = [r for r in shadow if r["exit"] is None]
    total = sum(r["result_pct"] for r in closed)
    wins = sum(r["result_pct"] > 0 for r in closed)
    lines = [f"Árnyék követés (tőkeáttét nélkül, díjjal): {len(closed)} lezárt, {wins} nyerő, "
             f"összesen {total:+.2f}%; nyitott: {len(still_open)}"]
    for row in still_open:
        mid = mids.get(row["coin"])
        if mid is not None:
            lines.append(f"  {row['coin']} {row['side']}: követő belépő {num(row['entry'])}, "
                         f"most {follower_pct(row['side'], row['entry'], mid):+.2f}%")
    return lines


# --------------------------------------------------------------- messages
def usd(value):
    return f"{value:,.0f}".replace(",", " ")


def num(value):
    value = float(value)
    if abs(value) >= 1000:
        return usd(value)
    return f"{value:.2f}" if abs(value) >= 1 else f"{value:.5g}"


def when_text(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%m-%d %H:%M UTC")


def _lev(pos):
    lev = pos.get("leverage") or {}
    return f" {lev['value']}x ({lev.get('type', '?')})" if lev.get("value") else ""


def _position_line(pos):
    liq = pos.get("liquidationPx")
    return (f"Átlag belépő: {num(pos['entryPx'])} | Méret: {usd(float(pos['positionValue']))} USD"
            f" | Likvidáció: {num(liq) if liq else '-'}")


def render_event(event, snap, mids):
    coin, side = event["coin"], event["side"].upper()
    pos, mid = snap.get(coin), mids.get(coin)
    kind = event["kind"]
    if kind == "open":
        current = pos if pos and (float(pos["szi"]) > 0) == (event["side"] == "long") else None
        lines = [f"ÚJ {coin} {side}{_lev(current) if current else ''}",
                 _position_line(current) if current else f"Első kötés ára: {num(event['px'])}"]
        if mid is not None:
            entry = float(current["entryPx"]) if current else event["px"]
            lines.append(f"Ár most: {num(mid)} ({(mid / entry - 1) * 100:+.2f}% az ő belépőjéhez képest)")
    elif kind == "close":
        lines = [f"{'LIKVIDÁLVA' if event['liquidated'] else 'ZÁRVA'}: {coin} {side}",
                 f"Realizált: {event['realized']:+.2f} USD (díj nélkül) | Átlag kilépő: {num(event['exit_px'])}"]
        if "follower_pct" in event:
            lines.append(f"Árnyék követőként: {event['follower_pct']:+.2f}% (tőkeáttét nélkül, díjjal)")
    elif kind == "partial_liq":
        lines = [f"RÉSZLEGES LIKVIDÁLÁS: {coin} {side}", f"Ár: {num(event['px'])}"]
        if pos:
            lines.append(_position_line(pos))
    else:
        price = mid if mid is not None else float((pos or {}).get("entryPx") or 0)
        lines = [f"{coin} {side} {'bővítve' if event['new'] > event['old'] else 'csökkentve'}: "
                 f"{usd(event['old'] * price)} -> {usd(event['new'] * price)} USD (mai áron)"]
        if pos:
            lines.append(_position_line(pos))
    return "\n".join(lines + [f"({when_text(event['time'])})"])


def change_lines(before, positions, closed, mids):
    """What differs from the last summary. before: coin -> signed size then."""
    lines = [f"• {'LIKVIDÁLVA' if c['liquidated'] else 'ZÁRVA'}: {c['coin']} {c['side']}, "
             f"realizált {c['realized']:+.2f} USD" for c in closed]
    reopened = {c["coin"] for c in closed}
    for coin, pos in sorted(positions.items()):
        size, old = pos["size"], before.get(coin, 0.0)
        if not old or coin in reopened or (old > 0) != (size > 0):
            lines.append(f"• ÚJ: {coin} {_side(size)}")
        elif abs(size - old) > EPS:
            text = (f"• {coin} {_side(size)} {'bővítve' if abs(size) > abs(old) else 'csökkentve'} "
                    f"({(abs(size) / abs(old) - 1) * 100:+.1f}%)")
            price = mids.get(coin)
            if price:
                text += f": {usd(abs(old) * price)} -> {usd(abs(size) * price)} USD (mai áron)"
            lines.append(text)
    if closed:
        lines.append(f"Zárások: {len(closed)}, realizált {sum(c['realized'] for c in closed):+.2f} USD "
                     "(díj nélkül)")
    return lines or ["• volt kötése, de a nyitott méretek ugyanazok"]


def render_summary(label, state, snap, mids, portfolio, now_ms):
    history = dict(portfolio)["allTime"]
    lines = [f"WALLET · {label}: változás a pozíciókban ({when_text(now_ms)})", "",
             "Az előző összefoglaló óta:",
             *change_lines(state["summary_positions"], state["positions"], state["closed"], mids), "",
             f"Számlaérték: {usd(float(history['accountValueHistory'][-1][1]))} USD | "
             f"összes eredmény: {float(history['pnlHistory'][-1][1]):+.0f} USD",
             f"Nyitott pozíciók: {len(snap)}"]
    for coin, pos in sorted(snap.items(), key=lambda kv: -float(kv[1]["positionValue"])):
        liq, mid = pos.get("liquidationPx"), mids.get(coin)
        text = (f"• {coin} {_side(float(pos['szi']))}{_lev(pos)}: {usd(float(pos['positionValue']))} USD, "
                f"belépő {num(pos['entryPx'])}, {float(pos['unrealizedPnl']):+.0f} USD")
        if liq and mid:
            text += f", likvidáció {num(liq)} ({(float(liq) / mid - 1) * 100:+.1f}%)"
        lines.append(text)
    lines += ["", f"Utolsó kötése: {when_text(state['last_fill_ms']) if state['last_fill_ms'] else '-'}"]
    lines += shadow_lines(state["shadow"], mids)
    lines += [f"Sikertelen lekérdezés az előző összefoglaló óta: {state['failures']}",
              "Összefoglaló csak akkor jön, ha változtak a pozíciók."]
    return "\n".join(lines)


# -------------------------------------------------------------------- run
def poll(config, state, info, now_ms):
    """One poll: update state in place and queue messages. A first run (empty state)
    takes the history as the baseline and alerts on nothing in it."""
    address, label = config["address"], config.get("label") or "wallet"
    baseline = not state
    if baseline:
        state.update(cursor=0, seen=[], positions={}, closed=[], shadow=[], outbox=[],
                     summary_date=None, failures=0, last_fill_ms=0)
    if "changed" not in state:       # new state, or one written before the summary needed a change
        state.update(changed=False, closed=[], summary_positions=_sizes(state["positions"]))
    seen = set(state["seen"])
    fills = fetch_fills(info, address, state["cursor"])
    new = [f for f in fills if f["tid"] not in seen]
    events = track(state["positions"], new, address)
    if new:
        state["cursor"] = max(f["time"] for f in new)
        state["seen"] = [f["tid"] for f in fills if f["time"] == state["cursor"]]
        state["last_fill_ms"] = state["cursor"]
    state["closed"] += [{k: e[k] for k in ("coin", "side", "time", "realized", "liquidated")}
                        for e in events if e["kind"] == "close"]
    if baseline:
        for pos in state["positions"].values():
            pos["alert_size"] = abs(pos["size"])
        state.update(closed=[], summary_positions=_sizes(state["positions"]))
        events = []
    else:
        if any(not _spot(f["coin"]) for f in new):
            state["changed"] = True
        opened = {e["coin"] for e in events if e["kind"] == "open"}
        for coin in opened & set(state["positions"]):
            state["positions"][coin].update(alert_size=abs(state["positions"][coin]["size"]),
                                            alert_ms=now_ms)
        events += size_events(state["positions"], now_ms, skip=opened)

    now = datetime.fromtimestamp(now_ms / 1000, timezone.utc)
    today = now.strftime("%Y-%m-%d")
    summary_due = False
    if now.hour >= SUMMARY_HOUR_UTC and state["summary_date"] != today:
        state["summary_date"] = today           # one check a day, whether or not it sends
        summary_due = state["changed"]
    if not events and not summary_due:
        return new
    dexes = {"", "xyz"} | {dex_of(e["coin"]) for e in events} | {dex_of(c) for c in state["positions"]}
    snap = snapshot(info, address, dexes)
    mids = mid_prices(info, dexes)
    texts = []
    if events:
        shadow_update(state["shadow"], events, state["positions"], snap, mids, now_ms)
        texts.append("\n\n".join([f"WALLET · {label}"] + [render_event(e, snap, mids) for e in events]))
    if summary_due:
        portfolio = info({"type": "portfolio", "user": address})
        texts.append(render_summary(label, state, snap, mids, portfolio, now_ms))
        state.update(failures=0, changed=False, closed=[],
                     summary_positions=_sizes(state["positions"]))
    state["outbox"] += [{"text": text, "attempts": 0} for text in texts]
    return new


def flush(state, send, save):
    """Send queued messages in order; stop at the first failure and retry next poll."""
    while state["outbox"]:
        item = state["outbox"][0]
        try:
            send(item["text"])
        except tg.SendError as exc:
            item["attempts"] += 1
            if item["attempts"] >= MAX_SEND_ATTEMPTS:
                state["outbox"].pop(0)
            save()
            print(f"[wallet] send failed: {exc}", file=sys.stderr)
            return False
        state["outbox"].pop(0)
        save()
        print(f"[wallet] sent:\n{item['text']}")
    return True


def recent_trades(limit=SNAPSHOT_TRADES):
    """Newest first from the fill log: one row per coin, direction and UTC minute."""
    rows = {}
    with open(FILLS_PATH) as handle:
        for line in handle:
            if not line.strip():
                continue
            fill = json.loads(line)
            if _spot(fill["coin"]):
                continue
            row = rows.setdefault((fill["time"] // 60_000, fill["coin"], fill["dir"]),
                                  {"time": fill["time"], "coin": fill["coin"], "dir": fill["dir"],
                                   "size": 0.0, "usd": 0.0, "pnl": 0.0})
            size = float(fill["sz"])
            row["size"] += size
            row["usd"] += size * float(fill["px"])
            row["pnl"] += float(fill.get("closedPnl") or 0)
    return [{"time": r["time"], "coin": r["coin"], "dir": r["dir"], "px": r["usd"] / r["size"],
             "usd": r["usd"], "pnl": r["pnl"]}
            for r in sorted(rows.values(), key=lambda r: -r["time"])[:limit]]


def write_snapshot(config, state, info, now_ms, *, force):
    """Open positions, account totals and recent trades for the dashboard. Never fails a poll."""
    try:
        if (not force and os.path.exists(SNAPSHOT_PATH)
                and now_ms - load_ledger(SNAPSHOT_PATH, {}, records=False).get("at", 0) < SNAPSHOT_MS):
            return
        address = config["address"]
        dexes = {"", "xyz"} | {dex_of(c) for c in state["positions"]}
        snap, mids = snapshot(info, address, dexes), mid_prices(info, dexes)
        history = dict(info({"type": "portfolio", "user": address}))["allTime"]
        positions = [{"coin": coin, "side": _side(float(p["szi"])),
                      "leverage": (p.get("leverage") or {}).get("value"),
                      "margin": (p.get("leverage") or {}).get("type"),
                      "value": float(p["positionValue"]), "entry": float(p["entryPx"]),
                      "mid": mids.get(coin), "upnl": float(p["unrealizedPnl"]),
                      "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None}
                     for coin, p in snap.items()]
        write_json_atomic(SNAPSHOT_PATH, {
            "at": now_ms, "label": config.get("label") or "wallet",
            "account_value": float(history["accountValueHistory"][-1][1]),
            "total_pnl": float(history["pnlHistory"][-1][1]),
            "positions": sorted(positions, key=lambda p: -p["value"]),
            "trades": recent_trades()})
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        print(f"[wallet] snapshot not written: {type(exc).__name__}: {exc}", file=sys.stderr)


def write_metrics(state, now_ms):
    """Health numbers for Grafana. No address and no positions. Never fails a poll."""
    values = (("wallet_watch_last_success_timestamp_seconds", "Last poll that read the exchange",
               now_ms // 1000),
              ("wallet_watch_outbox_messages", "Telegram messages still waiting to be sent",
               len(state["outbox"])),
              ("wallet_watch_last_fill_timestamp_seconds", "Newest fill of the watched account",
               state["last_fill_ms"] // 1000))
    text = "".join(f"# HELP {name} {help_}\n# TYPE {name} gauge\n{name} {value}\n"
                   for name, help_, value in values)
    try:
        with open(METRICS_PATH + ".tmp", "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(METRICS_PATH + ".tmp", 0o644)          # node-exporter runs as another user
        os.replace(METRICS_PATH + ".tmp", METRICS_PATH)
    except OSError as exc:
        print(f"[wallet] metrics not written: {exc}", file=sys.stderr)


def load_config():
    config = load_ledger(CONFIG_PATH, {}, records=False)
    address = config.get("address", "")
    if not (address.startswith("0x") and len(address) == 42):
        raise ValueError(f"No valid address in {CONFIG_PATH}")
    return config


def run(*, dry_run=False, info=hl_info, send=None, now_ms=None):
    config = load_config()
    now_ms = now_ms or int(time.time() * 1000)
    with ledger_lock(STATE_PATH):
        state = load_ledger(STATE_PATH, {}, records=False)
        try:
            if state and not dry_run and not os.path.exists(FILLS_PATH):
                log_fills(fetch_fills(info, config["address"], 0))     # one-off backfill
            new = poll(config, state, info, now_ms)
            if not dry_run:
                log_fills(new)
        except (OSError, ValueError, KeyError) as exc:
            saved = load_ledger(STATE_PATH, {}, records=False)   # drop the half-updated copy
            if saved and not dry_run:
                saved["failures"] += 1
                write_json_atomic(STATE_PATH, saved)
            print(f"[wallet] poll failed {when_text(now_ms)}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        if dry_run:
            for item in state["outbox"]:
                print(item["text"] + "\n")
            return 0

        def save():
            write_json_atomic(STATE_PATH, state)

        save()
        try:
            if not state["outbox"]:
                return 0
            if send is None:
                if not tg.flag(tg.ENABLED_KEY):
                    for item in state["outbox"]:
                        print(f"[wallet] alerts disabled, not sent:\n{item['text']}")
                    state["outbox"] = []
                    save()
                    return 0
                token, chat = tg.get_config()

                def send(text):
                    tg.send_message(token, chat, text)

            return 0 if flush(state, send, save) else 1
        finally:
            write_metrics(state, now_ms)          # after sending: the outbox count is what is left
            write_snapshot(config, state, info, now_ms, force=bool(new))


def report():
    state = load_ledger(STATE_PATH, {}, records=False)
    if not state.get("shadow"):
        print("No shadow positions yet.")
        return
    for row in state["shadow"]:
        lag_min = (row["signal_ms"] - row["opened_ms"]) / 60000
        gap = follower_pct(row["side"], row["his_entry"], row["entry"]) + 2 * FEE_PCT
        result = "open" if row["exit"] is None else f"{row['result_pct']:+.2f}%"
        print(f"{when_text(row['opened_ms'])} {row['coin']:10} {row['side']:5} lag {lag_min:5.1f} min "
              f"his {num(row['his_entry'])} follower {num(row['entry'])} ({gap:+.2f}% against us) -> {result}")
    done = [r["result_pct"] for r in state["shadow"] if r["exit"] is not None]
    print(f"closed {len(done)}, winners {sum(x > 0 for x in done)}, sum {sum(done):+.2f}%")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", default="run", choices=("run", "report"))
    parser.add_argument("--dry-run", action="store_true", help="print only; no state write, no send")
    args = parser.parse_args()
    if args.command == "report":
        report()
        return 0
    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())

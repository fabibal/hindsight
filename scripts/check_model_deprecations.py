#!/usr/bin/env python3
"""
check_model_deprecations.py - monthly check for Gemini model shutdown dates.

Fetches Google's official deprecations page (the plain-text markdown variant,
`.md.txt`; its tables are HTML since 2026-12) and checks every Gemini
model this pipeline actually calls RIGHT NOW (read live from monitor.py /
youtube_monitor.py / twitter_digest.py's own MODEL constants -- never a
separately hand-maintained list, so this can't drift out of sync with
production config). Logs a warning if any tracked model is within WARN_DAYS
of its announced shutdown date, or already past it.

  python scripts/check_model_deprecations.py            # normal run
  python scripts/check_model_deprecations.py --dry-run  # compatibility flag; all output is local

Requires no notification credentials. Output goes to stdout/stderr.
"""
import argparse
import os
import re
import sys
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import monitor
import youtube_monitor
import twitter_digest

DEPRECATIONS_URL = "https://ai.google.dev/gemini-api/docs/deprecations.md.txt"
WARN_DAYS = 60  # monthly polling must leave time to act after a new announcement
_MODEL_CELL_RE = re.compile(r"^`([^`]+)`$")
_REPL_CELL_RE = re.compile(r"^`([^`]+)`")  # may be followed by a (note)
_ROUTED_RE = re.compile(r"no longer available.*\bautomatically routes\b", re.I)


def fetch_deprecations():
    """Return {model_name: (shutdown_date|None, replacement|None, routed)}
    parsed from Google's deprecations table (see parse_deprecations). A row
    with no announced shutdown date (the common case for a healthy model) maps
    to (None, None, False) -- nothing to warn about."""
    req = urllib.request.Request(DEPRECATIONS_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        text = resp.read().decode("utf-8")
    return parse_deprecations(text)


def _table_rows(text):
    """Cell lists of every table row: HTML `<tr>` tables (current), and the older
    pipe tables and `{% table %}` blocks (one `* cell` bullet per cell, rows split by `---`,
    unbulleted lines continue the previous cell)."""
    rows = [[" ".join(cell.split()) for cell in re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row, re.S)]
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", text, re.S)]
    cur, in_table = None, False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("|") and line.endswith("|"):
            rows.append([c.strip() for c in line[1:-1].split("|")])
        elif line == "{% table %}":
            in_table, cur = True, []
        elif in_table and (line == "---" or line == "{% /table %}"):
            if cur:
                rows.append(cur)
            cur = []
            in_table = line == "---"
        elif in_table and (line == "*" or line.startswith("* ")):
            cur.append(line[1:].strip())
        elif in_table and line and cur:
            cur[-1] = f"{cur[-1]} {line}"
    return rows


def parse_deprecations(text):
    """Reject document drift instead of reporting an unparsed table as healthy.
    Returns {model: (shutdown_date|None, replacement|None, routed)}; routed =
    Google says the model is no longer available and requests are already
    served by the replacement."""

    out = {}
    for cells in _table_rows(text):
        if len(cells) != 4:
            continue
        model_m = _MODEL_CELL_RE.match(cells[0])
        if not model_m:
            continue  # header/separator/"Preview models" rows have no backtick-wrapped name
        shutdown_date = None
        if "no shutdown" not in cells[2].lower() and cells[2].upper() != "N/A":
            try:
                shutdown_date = datetime.strptime(cells[2], "%B %d, %Y").date()
            except ValueError:
                raise ValueError(f"Unrecognized shutdown date for {model_m.group(1)}: {cells[2]}") from None
        repl_m = _REPL_CELL_RE.match(cells[3])
        routed = bool(_ROUTED_RE.search(cells[3]))   # present tense only: "will ... route" is a future date
        out[model_m.group(1)] = (shutdown_date, repl_m.group(1) if repl_m else None, routed)
    if not out:
        raise ValueError("No model rows found in deprecations document")
    return out


def models_in_use():
    """Every model called by an active pipeline, read from its constants."""
    return sorted({
        monitor.MODEL, monitor.VISION_MODEL,
        youtube_monitor.MODEL,
        twitter_digest.MODEL,
    })


def main():
    ap = argparse.ArgumentParser(description="Monthly Gemini model deprecation check")
    ap.add_argument("--dry-run", action="store_true",
                    help="compatibility flag; checks only print local diagnostics")
    args = ap.parse_args()

    deprecations = fetch_deprecations()
    today = datetime.now(timezone.utc).date()
    in_use = models_in_use()
    missing = set(in_use) - deprecations.keys()
    if missing:
        message = f"Model status unknown (missing from deprecations table): {', '.join(sorted(missing))}"
        print(message, file=sys.stderr)
        sys.exit(1)

    warnings = []
    for model in in_use:
        shutdown_date, replacement, routed = deprecations.get(model, (None, None, False))
        if routed:
            warnings.append((model, None, None, replacement))
            continue
        if shutdown_date is None:
            continue
        days_left = (shutdown_date - today).days
        if days_left <= WARN_DAYS:
            warnings.append((model, shutdown_date, days_left, replacement))

    if not warnings:
        print(f"OK: {len(in_use)} model(s) checked ({', '.join(in_use)}), "
              f"none within {WARN_DAYS} days of a known shutdown date.")
        return

    lines = ["Gemini model deprecation warning:"]
    for model, shutdown_date, days_left, replacement in warnings:
        if shutdown_date is None:
            lines.append(f"- {model} is no longer available; Google already serves its "
                         f"requests with {replacement or 'another model'} (pin it explicitly or choose)")
            continue
        status = f"OVERDUE by {-days_left}d" if days_left < 0 else f"{days_left}d left"
        repl_note = f" -> migrate to {replacement}" if replacement else " (no replacement listed yet)"
        lines.append(f"- {model} shuts down {shutdown_date.isoformat()} ({status}){repl_note}")
    message = "\n".join(lines)
    print(message)

    sys.exit(1)  # scheduled checks must expose an impending shutdown to cron


if __name__ == "__main__":
    try:
        main()
    except (SystemExit, KeyboardInterrupt):
        raise
    except BaseException:
        traceback.print_exc()
        sys.exit(1)

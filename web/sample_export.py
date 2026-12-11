"""Build the site's JSON from one short collector run plus saved state.

The hourly GitHub Actions job starts with an empty database, collects for about
20 minutes, and throws the raw data away. What has to survive between runs lives
in state.json, which is published next to the site data and read back next hour:

  runs     per-run clip measurements (kept 24h) and feed health (kept 7 days)
  windows  2h totals for the time-of-day view (kept 14 days)
  daily    daily totals for the trend chart (kept 180 days)

Each run stores at most MAX_CLIPS evenly spaced clips per venue, asset and size,
so a busy hour can't outweigh the others in the 24h medians. Clip counts are
always the true totals.

  python web/sample_export.py --db data/fills.db --state old/state.json --out site/data
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from statistics import median

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # repo root

from analysis import fees, funding, league  # noqa: E402
from analysis.reconstruct import METHOD, RUNGS, touch_floor_bps  # noqa: E402
from analysis.rollup import GAP_EVENTS  # noqa: E402
from collector.storage import connect  # noqa: E402
from web.export import (  # noqa: E402
    ASSETS, VENUES, build_headline, calc_payload, cell_json, funding_payload,
)

HOUR, DAY = 3600, 86400
CELL_HOURS, HEALTH_DAYS, WINDOW_DAYS, DAILY_DAYS = 24, 7, 14, 180
WINDOW_MS, MIN_SAMPLES, MAX_CLIPS = 150, 5, 40
LIMITATIONS = [
    "We only collect data for part of each hour, so we miss some large trades and short "
    "market moves.",
    "Pacifica's order book changes faster than its public feed shows, so its trade costs "
    "are less certain than the other venues'.",
    "Hyperliquid's public order book shows only 20 price levels on each side, so trades too "
    "large to fill within them are left out.",
]


def empty_state():
    return {"version": 1, "runs": [], "windows": {}, "daily": {}}


def load_state(path):
    if not path or not os.path.exists(path):
        return empty_state()
    with open(path) as f:
        state = json.load(f)  # a corrupt file must stop the run, not reset history
    if state.get("version") != 1:
        raise SystemExit(f"unknown state version in {path}")
    return state


def had_gap(conn, venue, coin):
    """Did this feed drop or go silent during the run? The collector's own
    shutdown is logged as a disconnect, so that one is ignored."""
    marks = ",".join("?" * len(GAP_EVENTS))
    return conn.execute(
        f"SELECT 1 FROM integrity_log WHERE venue=? AND (coin IS NULL OR coin=?) "
        f"AND event IN ({marks}) AND detail != 'shutdown' LIMIT 1",
        (venue, coin, *GAP_EVENTS)).fetchone() is not None


def thin(ms):
    if len(ms) <= MAX_CLIPS:
        return ms
    return [ms[i * len(ms) // MAX_CLIPS] for i in range(MAX_CLIPS)]


def measure_run(conn, now):
    run = {"t": now, "cells": {}, "floors": {}, "health": {}}
    for v in VENUES:
        n_trades = conn.execute("SELECT COUNT(*) FROM trades WHERE venue=?", (v,)).fetchone()[0]
        venue_gap = any(had_gap(conn, v, a) for a in ASSETS)
        run["health"][v] = bool(n_trades) and not venue_gap
        for a in ASSETS:
            if had_gap(conn, v, a):
                continue
            since = conn.execute(
                "SELECT MIN(ts_ns) FROM book_snapshots WHERE venue=? AND coin=?",
                (v, a)).fetchone()[0]
            if since is None:
                continue
            per_rung, _ = league.collect(conn, v, a, since, WINDOW_MS)
            floor = touch_floor_bps(conn, v, a, since)
            if floor is not None:
                run["floors"].setdefault(a, {})[v] = round(floor, 4)
            for rung, ms in per_rung.items():
                run["cells"].setdefault(a, {}).setdefault(str(rung), {})[v] = {
                    "n": len(ms),
                    "real": round(median(m["realized_bps"] for m in ms), 4),
                    "gap": round(median(m["gap_bps"] for m in ms), 4),
                    "clips": [[round(m["realized_bps"], 3), round(m["advertised_bps"], 3)]
                              for m in thin(ms)],
                }
    return run


def add_totals(bucket, cells, period):
    for a, rungs in cells.items():
        for r, venues in rungs.items():
            for v, c in venues.items():
                t = bucket.setdefault(a, {}).setdefault(r, {}).setdefault(v, {}) \
                    .setdefault(period, [0, 0.0, 0.0])
                t[0] += c["n"]
                t[1] = round(t[1] + c["real"] * c["n"], 4)
                t[2] = round(t[2] + c["gap"] * c["n"], 4)


def prune_totals(bucket, oldest):
    for rungs in bucket.values():
        for venues in rungs.values():
            for periods in venues.values():
                for k in [k for k in periods if k < oldest]:
                    del periods[k]


def day_key(t):
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def window_key(t):
    return f"{int(t) // (2 * HOUR) * (2 * HOUR):012d}"  # zero-padded so it sorts as text


def update_state(state, run, now):
    state["runs"].append(run)
    state["runs"] = [r for r in state["runs"] if r["t"] > now - HEALTH_DAYS * DAY]
    for r in state["runs"]:
        if r["t"] <= now - CELL_HOURS * HOUR:
            r["cells"], r["floors"] = {}, {}
    add_totals(state["windows"], run["cells"], window_key(now))
    add_totals(state["daily"], run["cells"], day_key(now))
    prune_totals(state["windows"], window_key(now - WINDOW_DAYS * DAY))
    prune_totals(state["daily"], day_key(now - DAILY_DAYS * DAY))


def pooled_gap(runs):
    """{asset: {rung: {venue: cell|None}}} over the runs that still hold clips."""
    gap = {}
    for a in ASSETS:
        for rung in RUNGS:
            cells = {}
            for v in VENUES:
                parts = [c for r in runs
                         if (c := r["cells"].get(a, {}).get(str(rung), {}).get(v))]
                if not parts:
                    cells[v] = None
                    continue
                floors = [f for r in runs
                          if (f := r["floors"].get(a, {}).get(v)) is not None]
                ms = [{"realized_bps": x, "advertised_bps": y, "book_age_ms": 0.0}
                      for p in parts for x, y in p["clips"]]
                cell = league.build_cell(v, ms, median(floors) if floors else None, MIN_SAMPLES)
                cell["n"] = sum(p["n"] for p in parts)
                cells[v] = cell
            if any(cells.values()):
                gap.setdefault(a, {})[rung] = cells
    return gap


def history_payload(state):
    def rows(periods, key, name):
        totals = {}
        for p, (n, real, gap) in periods.items():
            t = totals.setdefault(key(p), [0, 0.0, 0.0])
            t[0] += n
            t[1] += real
            t[2] += gap
        return [{name: k, "realized": round(t[1] / t[0], 3), "gap": round(t[2] / t[0], 3),
                 "n": t[0]} for k, t in sorted(totals.items()) if t[0]]

    out = {}
    for a, rungs in state["daily"].items():
        for r, venues in rungs.items():
            for v, days in venues.items():
                wins = state["windows"].get(a, {}).get(r, {}).get(v, {})
                out.setdefault(a, {}).setdefault(r, {})[v] = {
                    "daily": rows(days, lambda d: d, "t"),
                    "session": rows(wins, lambda w: int(w) % DAY // (2 * HOUR), "b"),
                }
    return out


def coverage_payload(state):
    venues = []
    for v in VENUES:
        seen = [r["health"][v] for r in state["runs"] if v in r["health"]]
        venues.append({"venue": v, "method": METHOD[v], "windows": len(seen),
                       "clean_pct": round(100 * sum(seen) / len(seen), 1) if seen else None})
    return {"venues": venues, "seams": LIMITATIONS}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="data/fills.db")
    ap.add_argument("--state", help="state.json from the last publish; missing = first run")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    state = load_state(args.state)
    conn = connect(args.db)
    fees.ensure_schema(conn)
    funding.ensure_schema(conn)
    now = int(time.time())

    run = measure_run(conn, now)
    n_clips = sum(c["n"] for rungs in run["cells"].values()
                  for venues in rungs.values() for c in venues.values())
    if not n_clips:
        raise SystemExit("no clips measured on any venue; not publishing")
    # shown as a warning on the Actions run page
    for v in VENUES:
        if not run["health"][v]:
            print(f"::warning::{v}: no data or feed interruption this run")
    update_state(state, run, now)

    gap = pooled_gap(state["runs"])
    slippage = {a: {str(r): {v: (round(c["real"], 3) if (c := cells.get(v))
                                 and not c["bad_realized"] else None) for v in VENUES}
                    for r, cells in rungs.items()} for a, rungs in gap.items()}
    files = {
        "gap": {a: {str(r): {v: cell_json(cells.get(v)) for v in VENUES}
                    for r, cells in rungs.items()} for a, rungs in gap.items()},
        "calc": calc_payload(conn, slippage),
        "funding": funding_payload(conn),
        "history": history_payload(state),
        "coverage": coverage_payload(state),
        "meta": {"generated_at": now, "hours": CELL_HOURS, "venues": VENUES,
                 "assets": ASSETS, "headline": build_headline(gap)},
        "state": state,
    }
    # serialize everything before touching the output, so an error leaves no partial site
    blobs = {name: json.dumps(obj, separators=(",", ":"), allow_nan=False)
             for name, obj in files.items()}
    os.makedirs(args.out, exist_ok=True)
    for name, blob in blobs.items():
        path = os.path.join(args.out, f"{name}.json")
        with open(path + ".tmp", "w") as f:
            f.write(blob)
        os.replace(path + ".tmp", path)
    print(f"{n_clips} clips this run, {len(state['runs'])} runs in state; sizes: "
          + ", ".join(f"{k} {len(b)}" for k, b in blobs.items()))


if __name__ == "__main__":
    main()

# perp-dex-fill-analysis — collector

Always-on, read-only ingestion of **trades** (realized) and **order book**
(advertised) feeds from Hyperliquid, Lighter, and Pacifica, normalized onto a
common clock and written to SQLite. No orders, no keys, no wallet — public
data only. See `collector-spec.md` (build brief) and
`perp-execution-quality-prd.md` (product rationale).

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

# everything (3 venues x 5 assets) -> data/fills.db
.venv/bin/python -m collector

# subset
.venv/bin/python -m collector --venues hyperliquid --coins BTC --db data/spike.db
```

Stop with Ctrl-C (flushes cleanly). Designed to sit under systemd/supervisor
on a small VPS; the process reconnects forever on feed drops.

### Spike analysis (clip reconstruction + the gap)

```bash
.venv/bin/python -m analysis.spike --db data/spike.db --venue hyperliquid --coin BTC
```

Reconstructs clips from prints, matches each against the most recent book
snapshot ≤ clip start (tolerance 1s, actual `book_age_ms` reported per clip),
and prints advertised vs realized cost in bps per clip-size rung.

### Rollup / retention (run daily from cron)

```bash
.venv/bin/python -m analysis.rollup --db data/fills.db        # summarize + prune >90d
.venv/bin/python -m analysis.rollup --db data/fills.db --no-prune
```

Summarizes completed 2h UTC windows into `window_summaries`, marking any
window overlapping a disconnect/gap/stale integrity event as `has_gap=1`
(excluded from published numbers, never silently averaged). Granular rows
older than 90 days are pruned only after their windows are summarized.

## How the live site updates

`.github/workflows/update-site.yml` runs every hour on GitHub Actions, at no
cost. It collects about 20 minutes of data, discards the raw data afterwards,
and publishes to the `gh-pages` branch. GitHub may start scheduled runs late or
skip them. Saved state between runs is in `data/state.json` on `gh-pages`; see
`web/sample_export.py` for what it holds. To update the site right away, open
the Actions tab, choose "Update site" and click "Run workflow".

The sampled site leaves out the stress and maker sections, which need
continuous data. The VPS setup below still collects continuously, but it isn't
what publishes the site.

## Deploy to a VPS (one command)

On a fresh Ubuntu 22.04/24.04 box (~$5/month, 1 vCPU / 1GB is plenty):

```bash
# optional but recommended — free alerting via healthchecks.io:
export HEALTHCHECK_URL=https://hc-ping.com/<your-uuid>
curl -fsSL https://raw.githubusercontent.com/minhdonz/perp-dex-fill-analysis/main/deploy/setup.sh | bash
```

This installs deps, clones the repo, starts the collector under systemd
(`KillSignal=SIGINT` so stops flush cleanly, `Restart=always`), and adds cron
entries for the nightly rollup and a 5-minute liveness healthcheck
(`scripts/healthcheck.py` — flags any venue whose book feed is >5 min silent
or trade feed >60 min silent, and pings/fails the heartbeat URL so you get an
alert within minutes, per PRD §8.1). Re-running the script updates the deploy.

Watch it: `journalctl -u collector -f`

## Layout

```
collector/
  models.py            TradeRecord / BookSnapshot / MarketStats (spec §1)
  storage.py           SQLite (WAL), batched writes, integrity log, schema
  base.py              reconnect loop, per-feed liveness, stale flagging
  venues/hyperliquid.py  trades + l2Book (spec §2.1)
  venues/lighter.py      trades + book deltas w/ nonce continuity + market_stats (§2.2)
  venues/pacifica.py     trades + book + REST backfill after disconnect (§2.3)
analysis/
  reconstruct.py       canonical clip reconstruction + gap measurement library
  league.py            cross-venue league table — PRD §6.1 "The Gap" (headline)
  cost.py              net cost (slippage+fee+funding), entry vs round-trip — §5.3
  history.py           time-series net cost: daily + 12 session windows (P1, the moat)
  fees.py / funding.py / netcost.py   fee + funding models + shared net-cost math
  gap_rollup.py        per-window gap precompute -> gap_windows (before book thinning)
  stress.py            Behavior Under Stress — OKX-liquidation cascade detection +
                       per-venue execution degradation vs baseline (PRD §6.3)
  edition.py           assembles all sections into one markdown report (PRD §6, P0)
  clips.py             single-venue calibration + grouping audit + gap
  spike.py             original BTC spike (superseded by reconstruct/clips)
  rollup.py            2h summaries + gap_rollup + gap marking + 90d retention (§5, §6)
scripts/probe_ws.py    one-off payload probe used during the spike
scripts/healthcheck.py cron liveness check + heartbeat ping (PRD §8.1)
scripts/backfill_taker_order_id.py  one-time Lighter order-id backfill
deploy/                systemd unit + one-command VPS bootstrap
```

## Analysis pipeline (the product)

```bash
# The headline: advertised vs realized gap, venues ranked per rung, all assets
.venv/bin/python -m analysis.league --db data/fills.db --hours 6

# Single-venue calibration + grouping audit (per-clip detail)
.venv/bin/python -m analysis.clips --db data/fills.db --venue lighter --coin BTC --hours 4

# Net cost to execute + hold = slippage + taker fee + funding (entry vs round-trip)
.venv/bin/python scripts/fetch_hl_fees.py data/fills.db --top 500   # refresh real HL fees
.venv/bin/python scripts/fetch_funding.py data/fills.db --days 14   # refresh funding rates
.venv/bin/python -m analysis.cost --db data/fills.db --volume 200e6 --hold-days 7 --side long

# Net cost OVER TIME — daily trend + 12 Asia/EU/US session windows (the moat, P1)
.venv/bin/python -m analysis.history --db data/fills.db --assets BTC --rung 100000 --volume 200e6 --hold-days 7

# Behavior Under Stress — liquidation-cascade detection + per-venue degradation
.venv/bin/python -m analysis.stress --db data/fills.db --threshold 5e6 --days 7

# Assemble the full monthly edition (markdown) — The Gap + True Cost + Stress + Methodology
.venv/bin/python -m analysis.edition --db data/fills.db --hours 24 --volume 200e6 --hold-days 7 --out edition.md
```

**The time dimension (PRD P1 / G3 — "history is the product").** `gap_rollup.py`
precomputes the advertised-vs-realized gap per 2h window per clip-rung into
`gap_windows`, and `fetch_funding.py` fills `funding_windows` — because the gap
**can't be recomputed once books are thinned** (21d). `history.py` then reads
those tables to show net cost evolving by day and by the 12 session windows
(time-of-day fairness, §5.4), excluding gap-marked windows. The precompute runs
inside the daily `rollup.py`, before thinning. Value compounds as history accrues.

**Funding (Phase 2, PRD §5.3) — the fund SETS the hold length, so no hold
attribution is needed.** All three venues settle funding hourly, but the rate
units differ (verified): HL/Pacifica publish a fraction/hour, **Lighter
publishes percent/hour (÷100)** — a 100× trap if missed. Rates are a trailing
14-day average per venue+asset, normalized to a fraction/hour, validated by
cross-venue agreement (BTC funding HL +8.0% vs Lighter +7.1% APR). Funding is
signed: `+` you pay, `−` you're paid (e.g. ZEC's deeply negative funding pays
you to hold long).

**The crossover this surfaces:** fees dominate net cost for short holds, but
funding dominates for multi-day holds — and the cheapest venue *changes* with
hold length. "Cheapest to enter" ≠ "cheapest to hold."

**Funding stability** (`funding_rates.flip_rate`, `pct_positive`): the mean
alone is misleading — a low average is only useful if it's dependable. We store
how often funding flips sign (high = unstable/unpredictable carry, e.g. SOL
~16%/hr) and how persistently one-directional it is (e.g. HYPE ~98% positive =
reliably costs longs). Shown as `flip%` in the cost view header so a desk sees
the carry's reliability, not just its average.

**Fees (Phase 1 of "true cost", PRD §5.3) are real where the venue exposes them:**

All schedules from official docs (confirmed 2026-06-14):

| Venue | Fee structure | What we can do |
|---|---|---|
| Hyperliquid | 14d-volume ladder (4.5→2.4 bps taker) | **real per-account** via public `userFees` (cached), or the ladder at a fund's `--volume` |
| Pacifica | 14d-volume ladder (4.0→2.8 bps taker) | ladder at a fund's `--volume`; no per-account read (no taker id), so base tier otherwise |
| Lighter | **standard = 0%**, opt-in Premium = flat 2.8 bps taker (1.96 at max LIT stake), for lower latency | standard (0) shown; account type isn't on the feed |

The headline this surfaces: **fees dominate and flip the ranking.** Hyperliquid
is cheapest on raw slippage (~0.08 bps at the touch) but far pricier on *net*
cost once its real ~1.4–4.5 bps taker fee (volume-tier dependent) is included —
30–60× the slippage. "Cheapest to quote" and "cheapest to actually trade" are
different answers. Funding (the third leg) is **Phase 2**.

**Clip reconstruction is venue-aware, by what each feed exposes (PRD §5.2):**

| Venue | Method | Confidence | Clip key |
|---|---|---|---|
| Lighter | exact | `exact` | **taker order id** (`bid_id`/`ask_id`) — one market order = one id across all its fills; window-free. Verified live: 100% coverage, fills tens of µs apart, orders seconds apart. |
| Hyperliquid | identity | `identity` | taker address (`users[]`) + direction within a time window (no public order id; prints share one ms timestamp, so the 150ms window is insensitive) |
| Pacifica | heuristic | `heuristic` | sweep of consecutive same-direction prints (no taker id at all) |

`taker_position_size_before` (Lighter) chains per-fill as a running position —
useful for §5.3 hold-length/funding work, but it does **not** delimit orders
(it never resets); the order id does. Every league-table cell carries its
confidence label and sample count; sparse cells (n below `--min-samples`) are
shown but de-ranked so a quiet rung can't claim a misleading #1.

## Decisions made during the build (spec §8 open items)

- **ZEC listing:** all five assets (BTC, ETH, SOL, HYPE, ZEC) are listed and
  active on all three venues (verified 2026-06-12). Nothing dropped.
- **Storage:** SQLite, WAL mode. Single small-VPS writer, append-heavy,
  time-range reads; DuckDB can attach SQLite later if analysis wants columnar.
- **Clip windows:** defaults — HL/Lighter 200ms taker-identity grouping,
  Pacifica 200ms sweep heuristic. `--clip-window-ms` flag exists for the
  empirical calibration the spec calls for.
- **Lighter book emission:** the book channel is snapshot+delta; we maintain
  state locally and emit a top-50 snapshot row at most every 500ms per market.
  Nonce gaps trigger an integrity `gap` event + fresh resubscribe.
- **Storage rate (measured live):** uncapped, books alone ran ~10GB/day
  across 3 venues x 5 assets — far past the PRD's disk assumption. Fixes:
  all JSON columns are zlib-compressed (read back via
  `collector.models.unjson`), book storage is throttled to the methodology's
  0.5s resolution floor on every venue, and book retention is tiered
  (full 21 days -> 1/minute to 90 days -> summaries). Measured after fixes:
  ~2.5-3GB/day during active hours; steady-state disk at full retention
  ~75-100GB. Trades keep full 90-day raw per the spec decision.
- **Pacifica REST backfill:** REST trade rows have no trade id, so backfilled
  rows get synthetic ids and the WS/backfill boundary is partitioned strictly
  by timestamp. If REST history doesn't reach back to the disconnect point,
  the hole is logged as a `gap` (window gets excluded at publish time).

## Honest seams (carried into the methodology section later)

- **HL liquidations:** the public trades feed doesn't flag liquidations
  (zero-hash also covers TWAP/internal fills), so `is_liquidation` is always
  false for HL. Lighter and Pacifica flag them natively.
- **HL book depth:** the `l2Book` WS feed exposes top 20 levels per side, not
  the spec's N=50 target. Clips deeper than visible depth are counted as
  "exceeds visible depth", never extrapolated.
- **Lighter book rows** are reconstructed from deltas; `raw` on those rows
  stores the trigger message type + offset/nonce cursor rather than a full
  venue-sent snapshot.
- **Clip confidence** is tagged per venue: Lighter `exact`
  (`taker_position_size_before`), Hyperliquid `identity` (taker address),
  Pacifica `heuristic` (sweep grouping, no taker id).

## Spike result (spec §7 gate — passed 2026-06-12)

~12 minutes of HL BTC: 2,064 prints → 930 clips (260 multi-print), 914
matched to a book within 1s, 16 unmatched (counted, not dropped). Largest
clip $1.26M / 93 prints: advertised 1.18bps, realized 2.11bps, gap +0.94bps
at `book_age` 270ms — larger clips show wider gaps, small clips sit at ~0, as
intuition requires. Lighter (`exact`) and Pacifica (`heuristic`) paths
verified on live captures of all five assets.

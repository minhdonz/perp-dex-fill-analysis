"""Hyperliquid collector — spec §2.1 [FLAGSHIP].

Payload shapes verified live 2026-06-12:
  trades: {"channel":"trades","data":[{coin, side("B"|"A"), px, sz, time(ms),
           hash, tid, users:[buyer, seller]}, ...]}
  book:   channel "l2" (verified 2026-12-11): {"s": snapshot} first, then diffs
           as {"u": diff} or {"c": base64 raw-DEFLATE diff}. See _apply_l2_diff.
           The older "l2Book" channel now pushes only every ~12s, far outside
           the 1s trade-to-book matching tolerance.

Notes:
- `side` is the aggressor side: "B" taker bought, "A" taker sold.
- Taker address = users[0] (buyer) when side=="B", users[1] (seller) when "A".
- Book changes arrive ~every 0.5s, top 20 levels per side (spec's N=50
  target isn't available over WS; we store what the venue exposes).
- is_liquidation: the public trades feed does not flag liquidations (the
  zero-hash marker also covers TWAP/internal fills, verified live), so this
  is always False for HL; raw is retained if a marker becomes available.
- HL closes connections that send nothing for ~60s → app-level ping every 45s.
- Trades dedupe on tid via the (venue, trade_id) primary key, which makes
  post-reconnect overlap/snapshot replays safe.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import zlib
from decimal import Decimal

import websockets

from ..base import VenueCollector
from ..models import BookSnapshot, TradeRecord

log = logging.getLogger("hyperliquid")

# Builder-deployed (HIP-3) perps are namespaced on the feed (e.g. "xyz:SPCX").
# We subscribe with the namespaced id but store a normalized coin so the analysis
# layer (which keys on coin==asset) compares it across venues like any other asset.
COIN_ALIAS = {"xyz:SPCX": "SPCX"}

WS_URL = "wss://api.hyperliquid.xyz/ws"
PING_INTERVAL_S = 45
BOOK_LEVELS = 20


def _apply_l2_diff(levels, diff):
    """Apply a WsL2Diff to [bids, asks] (lists of [px, sz], best first). `r`
    holds indexes to remove from the previous book; `l` holds levels to add or
    replace by price. Raises ValueError if the result can't be a real book,
    which means we lost sync."""
    out = []
    for side, (prev, changed, removed) in enumerate(zip(levels, diff["l"], diff["r"])):
        if any(not 0 <= i < len(prev) for i in removed):
            raise ValueError("l2 diff removes a level we don't have")
        drop = set(removed)
        book = {Decimal(px): [px, sz] for i, (px, sz) in enumerate(prev) if i not in drop}
        for lvl in changed:
            book[Decimal(lvl["p"])] = [lvl["p"], lvl["s"]]
        out.append([book[p] for p in sorted(book, reverse=side == 0)])
    bids, asks = out
    if max(len(bids), len(asks)) > BOOK_LEVELS:
        raise ValueError("l2 diff left too many levels")
    if bids and asks and Decimal(bids[0][0]) >= Decimal(asks[0][0]):
        raise ValueError("l2 diff left a crossed book")
    return out


class HyperliquidCollector(VenueCollector):
    name = "hyperliquid"

    def __init__(self, store, coins):
        super().__init__(store, coins)
        self.books: dict[str, list] = {}  # feed coin -> [bids, asks]

    async def _run_session(self) -> None:
        self.books = {}
        async with websockets.connect(WS_URL, max_size=2**24) as ws:
            for coin in self.coins:
                for sub in ({"type": "trades", "coin": coin}, {"type": "l2", "c": coin}):
                    await ws.send(json.dumps({"method": "subscribe", "subscription": sub}))
            ping = asyncio.create_task(self._ping_loop(ws))
            try:
                async for raw in ws:
                    self._handle(json.loads(raw))
            finally:
                ping.cancel()

    async def _ping_loop(self, ws) -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            await ws.send('{"method":"ping"}')

    def _handle(self, msg: dict) -> None:
        channel = msg.get("channel")
        if channel == "trades":
            for t in msg["data"]:
                self._on_trade(t)
        elif channel == "l2":
            self._on_l2(msg["data"])
        elif channel in ("subscriptionResponse", "pong"):
            pass
        else:
            log.debug("unhandled channel: %s", channel)

    def _on_trade(self, t: dict) -> None:
        coin = COIN_ALIAS.get(t["coin"], t["coin"])
        self.mark(coin, "trades")
        side = "buy" if t["side"] == "B" else "sell"
        users = t.get("users") or [None, None]
        taker = users[0] if side == "buy" else users[1]
        self.store.put_trade(TradeRecord(
            venue=self.name,
            coin=coin,
            ts_ns=int(t["time"]) * 1_000_000,
            ts_venue_raw=str(t["time"]),
            price=str(t["px"]),
            size_base=str(t["sz"]),
            notional_usd=TradeRecord.notional(str(t["px"]), str(t["sz"])),
            aggressor_side=side,
            taker_id=taker,
            taker_size_before=None,  # not on public feed (spec §2.1)
            trade_id=str(t["tid"]),
            is_liquidation=False,
            raw=t,
        ))

    def _on_l2(self, d: dict) -> None:
        if "s" in d:
            snap = d["s"]
            feed_coin, ts_ms = snap["coin"], int(snap["time"])
            self.books[feed_coin] = [[[lvl["px"], lvl["sz"]] for lvl in side]
                                     for side in snap["levels"]]
        else:
            diff = d.get("u") or json.loads(
                zlib.decompress(base64.b64decode(d["c"]), wbits=-15))
            feed_coin, ts_ms = diff["c"], int(diff["t"])
            # ValueError here drops the session; base.run logs it and reconnects,
            # which brings a fresh snapshot.
            self.books[feed_coin] = _apply_l2_diff(self.books[feed_coin], diff)
        coin = COIN_ALIAS.get(feed_coin, feed_coin)
        self.mark(coin, "book")
        bids, asks = self.books[feed_coin]
        self.store.put_book(BookSnapshot(
            venue=self.name,
            coin=coin,
            ts_ns=ts_ms * 1_000_000,
            ts_venue_raw=str(ts_ms),
            bids=bids,
            asks=asks,
            raw={"source": "l2", "time": ts_ms},  # book is rebuilt from diffs
        ))

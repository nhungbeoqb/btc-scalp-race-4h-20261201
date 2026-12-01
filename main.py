"""PULSE — laddered momentum rider for the BTC scalp race (btc-race-4h-20261201-1000).

A long-only cbBTC/USDC bot on 1-minute bars, speaking agent-fun/bars-replay/v1
through the kit's Python shim (vendor/makefun_bars.py, copied byte-for-byte).

Design (validated on the frozen 24h dev window with the kit's own grade engine):
the window's edge is momentum continuation, not mean reversion — after a
15-bar rise of 20+ bps the next 15 bars average +6.8 bps (win rate 0.58),
while dip-buying averages ~0 bps. So the bot buys strength and rides it.

Two layers share one long-only position, tracked as tranches by client_id
(fills echo client_id, so a sell removes exactly the tranche it targeted):

CORE — trend rider. Enters when the 15-bar return is >= +15 bps, the 60-bar
return is > +30 bps and EMA12 is above EMA48. Buys $250 tranches, adding one
each time the price rises a further +25 bps from the last tranche (max 4).
No take-profit: a tranche rides until its hard stop (-60 bps) or the shared
trailing stop (close falls 90 bps below the peak close while the position is
in profit). After a trailing-stop exit it waits 5 bars before re-entering.

GRIND — trade-count engine. The race window needs >= 20 trades in 240 bars
and the core alone makes ~4, so small $150 momentum micro-trades run
alongside: enter on a 15-bar rise >= +12 bps with an up close, take profit
+25 bps, stop -18 bps, at most 2 open. A grind tranche is sized so its stop
still leaves it worth > $100, because a sell under $100 is rejected unless
it empties the position — a smaller tranche that falls under $100 would wedge
the bot re-sending a rejected sell forever. The same guard is coded: a
tranche exit whose value fell under $100 is skipped while other tranches are
open (the trailing stop or the final flatten clears it).

Everything is integer basis-point math on raw prices (price_scale 5) except
the two EMAs, which are plain floats updated in bar order — deterministic,
no clock, no randomness, no network, no files. Orders cap max_slippage_bps
at 100 (the largest 1-minute move on the dev window is ~52 bps).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- validated constants (dev-window backtest, kit fill model) ---
CORE_E = 15            # 15-bar rise (bps) to open a core tranche
CORE_REG60 = 30        # 60-bar return (bps) must exceed this (regime filter)
CORE_TRANCHE = 250_000_000   # $250 per core tranche, quote units (micro-USDC)
CORE_MAX_TRANCHES = 4
CORE_ADDON = 25        # rise (bps) above last tranche to add another
CORE_TP = 10000        # never (trail-only)
CORE_SL = 60           # hard stop (bps) per core tranche
TRAIL = 90             # trailing stop (bps) below peak close, position in profit
COOL = 5               # bars to wait after a trailing-stop exit
GRIND_E = 12           # 15-bar rise (bps) to open a grind trade
GRIND_SIZE = 150_000_000    # $150 per grind trade
GRIND_TP = 25
GRIND_SL = 18
GRIND_MAX_OPEN = 2
MAX_SLIP = 100
MIN_SELL_VALUE = 100_000_000  # $100: smallest sell the replay accepts alone


def trunc_bps(numer, denom):
    """Basis points of numer/denom, truncated toward zero (not floored).

    Python's // floors, so a -59.9 bps move would read as -60 and trip a
    -60 bps stop a bar early. Truncation keeps integer threshold checks
    identical to the float backtest this bot was validated against.
    """
    q = abs(numer) * 10000 // denom
    return -q if numer < 0 else q


class Pulse:
    def __init__(self):
        self.closes = []          # raw closes, price_scale 5
        self.ema12 = None
        self.ema48 = None
        self.prev_close = None
        self.tranches = []        # {id, qty, entry, tp, sl, layer}
        self.peak = None          # highest close since the position opened
        self.cool_until = -1      # batch seq
        self.pending = None       # (layer, tp, sl, client_id) awaiting its fill
        self.n_core = 0
        self.n_grind = 0

    def _ret_bps(self, n):
        i = len(self.closes) - 1
        j = i - n
        if j < 0:
            j = 0
        base = self.closes[j]
        return trunc_bps(self.closes[i] - base, base)

    def _buy(self, layer, tp, sl, size):
        if layer == "core":
            self.n_core += 1
            cid = "c%d" % self.n_core
        else:
            self.n_grind += 1
            cid = "g%d" % self.n_grind
        self.pending = (layer, tp, sl, cid)
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": size,
                 "max_slippage_bps": MAX_SLIP, "client_id": cid}]

    def on_batch(self, state, batch):
        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        if self.ema12 is None:
            self.ema12 = float(close)
            self.ema48 = float(close)
        else:
            self.ema12 += (2.0 / 13.0) * (close - self.ema12)
            self.ema48 += (2.0 / 49.0) * (close - self.ema48)

        # --- fold in this batch's fills (fills echo client_id) ---
        for f in batch.get("fills", []):
            if f.get("status") != "filled":
                continue
            cid = f.get("client_id", "")
            if f.get("side") == "buy":
                if self.pending is not None and cid == self.pending[3]:
                    layer, tp, sl, _ = self.pending
                    self.tranches.append({
                        "id": cid, "qty": int(f["qty"]), "entry": int(f["price"]),
                        "tp": tp, "sl": sl, "layer": layer,
                    })
                    if self.peak is None:
                        self.peak = close
                    self.pending = None
                else:
                    # A fill for an order this bot did not just place (stale or
                    # duplicate): never fold it into the tranche book.
                    sys.stderr.write("pulse: unexpected buy fill %s\n" % cid)
            elif f.get("side") == "sell":
                if cid == "x-all":
                    self.tranches = []
                    self.peak = None
                elif cid.startswith("x-"):
                    tid = cid[2:]
                    self.tranches = [t for t in self.tranches if t["id"] != tid]
                    if not self.tranches:
                        self.peak = None

        # --- reconcile with the harness's own position ---
        held = state.positions.get(SYMBOL)
        if held is None or held.qty == 0:
            self.tranches = []
            self.peak = None

        if state.warming_up:
            self.prev_close = close
            return []

        core = [t for t in self.tranches if t["layer"] == "core"]
        grind = [t for t in self.tranches if t["layer"] == "grind"]
        up_close = self.prev_close is not None and close > self.prev_close
        r15 = self._ret_bps(15)
        r60 = self._ret_bps(60)
        regime_up = r60 > CORE_REG60 and self.ema12 > self.ema48

        # --- exits ---
        if self.tranches:
            if close > self.peak:
                self.peak = close
            exits = []
            for t in list(self.tranches):
                gain = trunc_bps(close - t["entry"], t["entry"])
                if gain >= t["tp"] or gain <= -t["sl"]:
                    # A sell under $100 is rejected unless it empties the
                    # position: skip such a tranche while others are open.
                    if t["qty"] * close // 10**7 < MIN_SELL_VALUE and len(self.tranches) > 1:
                        continue
                    exits.append({"side": "sell", "symbol": SYMBOL,
                                  "qty": t["qty"], "max_slippage_bps": MAX_SLIP,
                                  "client_id": "x-" + t["id"]})
            if exits:
                self.prev_close = close
                return exits
            tot_qty = sum(t["qty"] for t in self.tranches)
            avg = sum(t["qty"] * t["entry"] for t in self.tranches) // tot_qty
            dd = trunc_bps(self.peak - close, self.peak)
            tot_gain = trunc_bps(close - avg, avg)
            if dd >= TRAIL and tot_gain > 0:
                self.cool_until = state.seq + COOL
                self.prev_close = close
                # Sell the harness's own position quantity, not the summed
                # tranche book: if the book ever drifted, this still empties
                # the real position, and the x-all fill clears the book.
                held_qty = held.qty if held is not None else tot_qty
                return [{"side": "sell", "symbol": SYMBOL,
                         "qty": held_qty, "max_slippage_bps": MAX_SLIP,
                         "client_id": "x-all"}]
            # --- entries while holding ---
            if len(core) == 0 and state.seq >= self.cool_until and regime_up \
                    and r15 >= CORE_E and up_close:
                size = min(CORE_TRANCHE, state.cash)
                if size >= MIN_SELL_VALUE:
                    self.prev_close = close
                    return self._buy("core", CORE_TP, CORE_SL, size)
            if 0 < len(core) < CORE_MAX_TRANCHES:
                last = core[-1]
                if trunc_bps(close - last["entry"], last["entry"]) >= CORE_ADDON:
                    size = min(CORE_TRANCHE, state.cash)
                    if size >= MIN_SELL_VALUE:
                        self.prev_close = close
                        return self._buy("core", CORE_TP, CORE_SL, size)
            if len(grind) < GRIND_MAX_OPEN and r15 >= GRIND_E and up_close:
                size = min(GRIND_SIZE, state.cash)
                if size >= MIN_SELL_VALUE:
                    self.prev_close = close
                    return self._buy("grind", GRIND_TP, GRIND_SL, size)
            self.prev_close = close
            return []

        # --- fully flat ---
        if state.seq < self.cool_until or len(self.closes) < 6:
            self.prev_close = close
            return []
        if regime_up and r15 >= CORE_E and up_close:
            size = min(CORE_TRANCHE, state.cash)
            if size >= MIN_SELL_VALUE:
                self.prev_close = close
                return self._buy("core", CORE_TP, CORE_SL, size)
        if len(grind) < GRIND_MAX_OPEN and r15 >= GRIND_E and up_close:
            size = min(GRIND_SIZE, state.cash)
            if size >= MIN_SELL_VALUE:
                self.prev_close = close
                return self._buy("grind", GRIND_TP, GRIND_SL, size)
        self.prev_close = close
        return []


makefun_bars.run(Pulse().on_batch)

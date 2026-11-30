"""Selat Empat — a pullback bot for the 4-hour cbBTC scalp race.

Why this design
---------------
The race window is only four hours, so the bot must earn fast and still
clear the 20-trade guardrail. The frozen dev window is honest about one
thing: no per-trade edge is big enough to pay the ~15 bp round-trip cost
of a $100 clip. The money therefore has to come from two places.

1. A small long core that rides the window's drift. The first $100 lot
   opens on a pullback of at least 8 bp from the 30-bar high; further
   $100 rungs are added each time the price falls another 5 bp below the
   last lot, up to nine lots ($900), but never while the 60-minute trend
   is falling more than 20 bp. Once the position is over a $200 floor,
   the newest lot is cycled out at +18 bp. Deep dips on this window do
   mean-revert, and the cycling is what banks the move.

2. A pace-keeping sleeve: one $100 lot, bought only when the last 120
   bars are behind 10 trades, on a 5 bp five-minute dip, and only while
   the 60-minute trend is not negative. It is sold at +6 bp, or at
   breakeven (+1 bp) once it is 60 bars old, so it never sits in the
   slot for long. The sleeve exists only to keep the trade count near
   the guardrail in a quiet window, at the cheapest cycle the data
   supports.

Whole-position exits: a 15-minute drop of 60 bp, a position loss of
100 bp, or an 80 bp trailing stop from the peak while in profit. After
a full exit, a two-bar cooldown. Long only, $100 clips, deterministic,
standard library only.
"""

# ---------------------------------------------------------------------------
# Imports and harness wiring
# ---------------------------------------------------------------------------

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

# ---------------------------------------------------------------------------
# Market and order constants
# ---------------------------------------------------------------------------

SYMBOL = "CBBTC"
CLIP = 100_000_000          # $100 in micro-USDC
MIN_NOTIONAL = 100_000_000   # $100: the harness minimum for a buy or a partial sell
MAX_SLIPPAGE_BPS = 200

# ---------------------------------------------------------------------------
# Strategy parameters — tuned on the frozen 24h dev window (1,440 1-min bars)
# ---------------------------------------------------------------------------

PULLBACK_BP = 8          # bp below the 30-bar high to open the core
RUNG_STEP_BP = 5         # bp below the last lot to add a rung
CORE_CYCLE_BP = 18       # bp to cycle a core lot
CYCLE_FLOOR_USD = 200    # $: position above this may be cycled
POSITION_CAP_USD = 900   # $: position cap
TRAIL_STOP_BP = 80       # bp trailing stop from the peak, only while in profit
MAX_LOSS_BP = 100        # bp position loss that flattens everything
CRASH_DROP_BP = 60       # bp 15-min drop that flattens everything
MAX_LOTS = 9
MAX_DOWN_TREND_BP = 80   # bp: 60-min trend gate for opening the core
COOLDOWN_BARS = 2        # bars after a full exit before re-entering
SLEEVE_TARGET_BP = 6     # bp to sell a sleeve lot
PACE_MIN_TRADES = 10     # trades in the last 120 bars below which the sleeve may buy
SLEEVE_MAX_AGE = 60      # bars after which a sleeve lot exits at breakeven
SLEEVE_DIP_BP = 5        # bp 5-min dip to buy a sleeve lot
SLEEVE_TREND_MIN_BP = 0  # bp: sleeve buys only while the 60-min trend is not negative
LADDER_TREND_MIN_BP = -20  # bp: ladder rungs only while the 60-min trend is above this
MIN_BUY_GAP_BARS = 2     # bars between buys


def log_return_bps(closes, lookback):
    """Log return of the latest close vs `lookback` bars ago, in basis points."""
    i = len(closes) - 1
    if i < lookback or closes[i - lookback] <= 0:
        return 0.0
    return math.log(closes[i] / closes[i - lookback]) * 10000.0


class Bot:
    """State and decisions for the Selat Empat pullback strategy."""

    def __init__(self):
        self.closes = []        # closes seen, ints (price_scale 5)
        self.lots = []          # (qty, fill_price) in buy order
        self.is_core = []       # parallel to lots; True = core, False = sleeve
        self.cid = 0            # running order counter, for client ids
        self.peak = None        # highest close seen while holding
        self.entry_bar = None   # bar the current position opened on
        self.cool_until = -1    # earliest bar a new entry is allowed
        self.last_buy_bar = -10 ** 9
        self.sleeve_bar = -10 ** 9
        self.trades_120 = []    # seqs of filled orders in the last 120 bars
        self._sell_plan = []    # lot indexes to remove per filled sell, in order

    def apply_fills(self, fills, seq):
        """Fold this batch's fills into the lot book and the pace window."""
        for f in fills:
            if f.get("status") != "filled":
                continue
            self.trades_120.append(seq)
            if f["side"] == "buy":
                self.lots.append((int(f["qty"]), int(f["price"])))
                self.is_core.append(str(f.get("client_id", "")).endswith("C"))
            else:
                q = int(f["qty"])
                idx = self._sell_plan.pop(0) if self._sell_plan else 0
                if idx >= len(self.lots):
                    idx = 0
                while q > 0 and self.lots:
                    lq, lp = self.lots[idx]
                    if lq <= q:
                        q -= lq
                        self.lots.pop(idx)
                        self.is_core.pop(idx)
                        if idx >= len(self.lots) and self.lots:
                            idx = len(self.lots) - 1
                    else:
                        self.lots[idx] = (lq - q, lp)
                        q = 0
        self.trades_120 = [s for s in self.trades_120 if s > seq - 120]

    def place_buy(self, state, core):
        """One $100 buy order, or None if cash/weight room is too small."""
        size = min(CLIP, state.cash)
        if size < MIN_NOTIONAL:
            return None
        if state.weight_room(SYMBOL) < size:
            return None
        self.cid += 1
        tag = "C" if core else "Y"
        return {"side": "buy", "symbol": SYMBOL,
                "client_id": "b%d%s" % (self.cid, tag),
                "notional_quote_units": size,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def place_sell_all(self, state):
        """Sell the whole position, or None when flat."""
        held = state.positions.get(SYMBOL)
        if held is None or held.qty <= 0:
            return None
        self.cid += 1
        self._sell_plan.append(0)
        return {"side": "sell", "symbol": SYMBOL,
                "client_id": "s%d" % self.cid, "qty": held.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def place_sell_qty(self, state, qty, lot_idx):
        """Sell `qty` from one lot, or None when too small to bother."""
        c = state.close(SYMBOL)
        if qty <= 0 or c is None:
            return None
        if state.value(SYMBOL, qty, c) < MIN_NOTIONAL:
            return None
        self.cid += 1
        self._sell_plan.append(lot_idx)
        return {"side": "sell", "symbol": SYMBOL,
                "client_id": "s%d" % self.cid, "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def on_batch(self, state, batch):
        """Decide this bar's orders from the latest close and the fills."""
        seq = state.seq
        c = state.close(SYMBOL)
        if c is None:
            return []
        self.closes.append(c)
        self.apply_fills(batch.get("fills", []), seq)
        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        cost = held.cost if held is not None else 0
        if len(self.closes) < 60 or state.warming_up:
            return []
        i = seq
        # 30-bar high EXCLUDING the current bar (matches the lab's C[i-30:i]).
        high_30 = max(self.closes[-31:-1])
        ret_5m = log_return_bps(self.closes, 5)
        trend_60m = log_return_bps(self.closes, 60)
        ret_15m = log_return_bps(self.closes, 15)
        orders = []
        if qty:
            val = state.value(SYMBOL, qty, c)
            pnl = (val - cost) / cost * 10000.0 if cost else 0.0
            if self.peak is None or c > self.peak:
                self.peak = c
            trail_hit = self.peak is not None and math.log(self.peak / c) * 10000.0 >= TRAIL_STOP_BP
            if ret_15m <= -CRASH_DROP_BP or pnl <= -MAX_LOSS_BP or (trail_hit and pnl > 0):
                o = self.place_sell_all(state)
                if o:
                    orders.append(o)
                    self.peak = None
                    self.entry_bar = None
                    self.lots = []
                    self.is_core = []
                    self.cool_until = i + COOLDOWN_BARS
                    self.sleeve_bar = -10 ** 9
                return orders
            # Unified cycle scan, newest lot first, each at its own target.
            sleeve_idx = next((k for k, f in enumerate(self.is_core) if not f), None)
            for k in range(len(self.lots) - 1, -1, -1):
                is_sleeve = not self.is_core[k]
                target = SLEEVE_TARGET_BP if is_sleeve else CORE_CYCLE_BP
                if is_sleeve and i - self.sleeve_bar >= SLEEVE_MAX_AGE:
                    target = 1
                ok = True if is_sleeve else (val > CYCLE_FLOOR_USD * 1_000_000)
                if ok and math.log(c / self.lots[k][1]) * 10000.0 >= target:
                    o = self.place_sell_qty(state, self.lots[k][0], k)
                    if o:
                        orders.append(o)
                    return orders
            # Base ladder rung: price a further step below the last lot.
            last_px = self.lots[-1][1] if self.lots else None
            if (last_px is not None and math.log(last_px / c) * 10000.0 >= RUNG_STEP_BP
                    and len(self.lots) < MAX_LOTS
                    and val < POSITION_CAP_USD * 1_000_000
                    and trend_60m > LADDER_TREND_MIN_BP and i >= self.cool_until):
                o = self.place_buy(state, core=True)
                if o:
                    orders.append(o)
                    self.last_buy_bar = i
                return orders
            # Sleeve: one $100 lot, only when the pace is behind.
            if (sleeve_idx is None and len(self.trades_120) < PACE_MIN_TRADES
                    and ret_5m <= -SLEEVE_DIP_BP and val < POSITION_CAP_USD * 1_000_000
                    and trend_60m > SLEEVE_TREND_MIN_BP
                    and i - self.last_buy_bar >= MIN_BUY_GAP_BARS and i >= self.cool_until):
                o = self.place_buy(state, core=False)
                if o:
                    orders.append(o)
                    self.last_buy_bar = i
                    self.sleeve_bar = i
                return orders
            return orders
        if i < self.cool_until:
            return []
        if math.log(high_30 / c) * 10000.0 >= PULLBACK_BP and trend_60m > -MAX_DOWN_TREND_BP:
            o = self.place_buy(state, core=True)
            if o:
                orders.append(o)
                self.peak = c
                self.entry_bar = i
                self.last_buy_bar = i
        return orders


BOT = Bot()
makefun_bars.run(BOT.on_batch)

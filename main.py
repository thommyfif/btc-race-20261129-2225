"""Selat Empat — a pullback bot for the 4-hour cbBTC scalp race.

The race window is only four hours, so the bot has to earn its keep fast
and still clear the 20-trade guardrail. The dev window says the honest
answer is: there is no per-trade edge big enough to pay the ~15 bp
round-trip cost of a $100 clip, so the money has to come from two places.

First, a small long core that rides the window's drift: buy the first
$100 lot on a pullback of at least 8 bp from the 30-bar high, then add
$100 rungs each time the price falls a further 5 bp below the last lot,
up to nine lots ($900), but never while the 60-minute trend is falling
more than 20 bp. Once the position is over a $200 floor, the newest lot
is cycled out at +18 bp. Deep dips on this window do mean-revert, and
the cycling is what banks the move.

Second, a pace-keeping sleeve: one $100 lot, bought only when the last
120 bars are behind 10 trades, on a 5 bp five-minute dip, and only while
the 60-minute trend is not negative. It is sold at +6 bp, or at
breakeven (+1 bp) once it is 60 bars old, so it never sits in the slot
for long. The sleeve exists only to keep the trade count near the
guardrail in a quiet window, at the cheapest cycle the data supports.

Exits for the whole position: a 15-minute drop of 60 bp, a position loss
of 100 bp, or an 80 bp trailing stop from the peak while in profit.
After a full exit, a two-bar cooldown. Long only, $100 clips,
deterministic, standard library only.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
CLIP = 100_000_000          # $100 in micro-USDC
MIN_NOTIONAL = 100_000_000   # $100: the harness minimum for a buy or a partial sell
MAX_SLIPPAGE_BPS = 200

# Tuned on the frozen 24h dev window (1,440 one-minute bars).
PULL = 8        # bp below the 30-bar high to open the core
STEP = 5        # bp below the last lot to add a rung
LOT_GAIN = 18   # bp to cycle a core lot
BASE = 200      # $: position above this may be cycled
CAP = 900       # $: position cap
TRAIL = 80      # bp trailing stop from the peak, only while in profit
HARD = 100      # bp position loss that flattens everything
BRAKE = 60      # bp 15-min drop that flattens everything
MAX_LOTS = 9
MAX_DOWN = 80   # bp: 60-min trend gate for opening the core
COOLDOWN = 2    # bars after a full exit before re-entering
SLEEVE_T = 6    # bp to sell a sleeve lot
PACE_N = 10     # trades in the last 120 bars below which the sleeve may buy
SLEEVE_AGE = 60  # bars after which a sleeve lot exits at breakeven
MICRO_DIP = 5   # bp 5-min dip to buy a sleeve lot
MICRO_T60 = 0   # bp: sleeve buys only while the 60-min trend is not negative
LADDER_T60 = -20  # bp: ladder rungs only while the 60-min trend is above this
MIN_GAP = 2     # bars between buys


def logret(closes, k):
    i = len(closes) - 1
    if i < k or closes[i - k] <= 0:
        return 0.0
    return math.log(closes[i] / closes[i - k]) * 10000.0


class Bot:
    def __init__(self):
        self.closes = []        # closes seen, ints (price_scale 5)
        self.lots = []          # (qty, fill_price) in buy order
        self.is_core = []       # parallel to lots; True = core, False = sleeve
        self.cid = 0
        self.peak = None
        self.entry_bar = None
        self.cool_until = -1
        self.last_buy_bar = -10 ** 9
        self.sleeve_bar = -10 ** 9
        self.trades_120 = []    # seqs of filled orders in the last 120 bars
        self._sell_plan = []    # lot indexes to remove per filled sell, in order

    def note_fills(self, fills, seq):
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

    def buy(self, state, core):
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

    def sell_all(self, state):
        held = state.positions.get(SYMBOL)
        if held is None or held.qty <= 0:
            return None
        self.cid += 1
        self._sell_plan.append(0)
        return {"side": "sell", "symbol": SYMBOL,
                "client_id": "s%d" % self.cid, "qty": held.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_qty(self, state, qty, lot_idx):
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
        seq = state.seq
        c = state.close(SYMBOL)
        if c is None:
            return []
        self.closes.append(c)
        self.note_fills(batch.get("fills", []), seq)
        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        cost = held.cost if held is not None else 0
        if len(self.closes) < 60 or state.warming_up:
            return []
        i = seq
        # 30-bar high EXCLUDING the current bar (matches the lab's C[i-30:i]).
        h30 = max(self.closes[-31:-1])
        r5 = logret(self.closes, 5)
        t60 = logret(self.closes, 60)
        t15 = logret(self.closes, 15)
        orders = []
        if qty:
            val = state.value(SYMBOL, qty, c)
            pnl = (val - cost) / cost * 10000.0 if cost else 0.0
            if self.peak is None or c > self.peak:
                self.peak = c
            trail_hit = self.peak is not None and math.log(self.peak / c) * 10000.0 >= TRAIL
            if t15 <= -BRAKE or pnl <= -HARD or (trail_hit and pnl > 0):
                o = self.sell_all(state)
                if o:
                    orders.append(o)
                    self.peak = None
                    self.entry_bar = None
                    self.lots = []
                    self.is_core = []
                    self.cool_until = i + COOLDOWN
                    self.sleeve_bar = -10 ** 9
                return orders
            # Unified cycle scan, newest lot first, each at its own target.
            micro_idx = next((k for k, f in enumerate(self.is_core) if not f), None)
            for k in range(len(self.lots) - 1, -1, -1):
                is_micro = not self.is_core[k]
                tgt = SLEEVE_T if is_micro else LOT_GAIN
                if is_micro and i - self.sleeve_bar >= SLEEVE_AGE:
                    tgt = 1
                ok = True if is_micro else (val > BASE * 1_000_000)
                if ok and math.log(c / self.lots[k][1]) * 10000.0 >= tgt:
                    o = self.sell_qty(state, self.lots[k][0], k)
                    if o:
                        orders.append(o)
                    return orders
            # Base ladder rung: price a further STEP below the last lot.
            last_px = self.lots[-1][1] if self.lots else None
            if (last_px is not None and math.log(last_px / c) * 10000.0 >= STEP
                    and len(self.lots) < MAX_LOTS
                    and val < CAP * 1_000_000
                    and t60 > LADDER_T60 and i >= self.cool_until):
                o = self.buy(state, core=True)
                if o:
                    orders.append(o)
                    self.last_buy_bar = i
                return orders
            # Sleeve: one $100 lot, only when the pace is behind.
            if (micro_idx is None and len(self.trades_120) < PACE_N
                    and r5 <= -MICRO_DIP and val < CAP * 1_000_000
                    and t60 > MICRO_T60
                    and i - self.last_buy_bar >= MIN_GAP and i >= self.cool_until):
                o = self.buy(state, core=False)
                if o:
                    orders.append(o)
                    self.last_buy_bar = i
                    self.sleeve_bar = i
                return orders
            return orders
        if i < self.cool_until:
            return []
        if math.log(h30 / c) * 10000.0 >= PULL and t60 > -MAX_DOWN:
            o = self.buy(state, core=True)
            if o:
                orders.append(o)
                self.peak = c
                self.entry_bar = i
                self.last_buy_bar = i
        return orders


BOT = Bot()
makefun_bars.run(BOT.on_batch)

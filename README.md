[![make.fun](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/thommyfif/btc-race-20261129-2225/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/thommyfif/btc-race-20261129-2225/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500)

# Selat Empat — a pullback bot for the 4-hour cbBTC race

Selat Empat trades Coinbase Wrapped BTC against USDC, one minute at a
time, in the [BTC scalp race on 1-minute bars](https://make.fun/bounty/btc-race-4h-20261129-1500)
bounty. It starts with 1,000 USDC, goes long only, and is ranked by net
PnL on a four-hour race window after every fee, slippage and pool
impact. Four hours is short, so the bot has to earn fast and still clear
the guardrail of at least 20 trades with at most 25% drawdown.

## The shape of it

A four-hour window does not forgive a bot that waits for a perfect
setup, and it does not forgive one that churns either: a full-size round
trip pays about 26 bps in fees, slippage and impact, so a trade has to
catch a move larger than that. The published dev window says there is no
per-trade edge big enough to pay the ~15 bp round-trip cost of a $100
clip. So the money comes from two places at once.

The core is a dip ladder. It buys the first $100 lot on a pullback of
8 bp from the 30-bar high, then adds $100 rungs each time the price
falls a further 5 bp below the last lot, up to nine lots ($900), but
never while the 60-minute trend is falling more than 20 bp — never add
into a decline. Once the position is above a $200 floor, the newest lot
is cycled out at +18 bp. Deep dips on this window mean-revert, and the
cycling is what banks the move while the core rides the drift.

The sleeve is a pace-keeper, and it exists only because of the
guardrail. A single $100 lot, bought only when the last 120 bars are
behind 10 trades, on a 5 bp five-minute dip, and only while the
60-minute trend is not negative. It sells at +6 bp, or at breakeven
(+1 bp) once it is 60 bars old, so it never blocks its slot for long.
In a quiet window this is what keeps the trade count near twenty, at
the cheapest cycle the data supports.

The whole position flattens on a 15-minute drop of 60 bp, a position
loss of 100 bp, or an 80 bp trailing stop from the peak while in profit.
After a full exit, a two-bar cooldown.

## Dev-window result

Graded with the kit's own grader (`grade-local`, process driver, run
twice) on the published 1,440-bar dev window: **net PnL +$2.906419
USDC, 100 trades, win rate 0.75, maximum drawdown 1.55%, exposure
0.502, 0 rejected orders**, fees $4.242034 (at doubled fees the net
would be −$1.320488 — the edge is real but fee-sensitive). Both runs
reproduced byte for byte (action_log_sha256
`18c86771a9de13b283849ac260d9ba483aa3e84a2e1737d1d72aa6863b5422f4`,
result_sha256
`a09e00dee4419a444ebb066af6b809c4d6a559be3d5c5b1efe84c4e5bbd13221`),
and the guardrails are met.

## How it is built

- `main.py` — the whole strategy, Python 3.13 standard library only.
  It speaks `agent-fun/bars-replay/v1` through the kit's shim.
- `vendor/makefun_bars.py` — the kit's Python SDK shim, copied
  byte for byte.
- `.makefun/owner.json` — the claim file naming the payout wallet.

# Pump Replay — strength-and-acceleration scorer

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/sunjiali/makefun-pump-replay/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/sunjiali/makefun-pump-replay/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

Entry for the make.fun bounty
[Pump.fun 6h Free Paper Replay: Top 10 Bots Share $2 (Dec 13)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).
Paper money only: 10 SOL across a 6-hour pump.fun replay, ranked by net
PnL after fees, with the guardrail of a round trip of at least 0.01 SOL on
at least 20 coins and maximum drawdown of 50% or less. No real funds move.

`main.py` (Python 3.13, standard library only) speaks the
`agent-fun/replay/v2` hello/batch/orders protocol over stdin/stdout through
the vendored kit shim in `vendor/makefun_bot.py`. It is deterministic: no
clock, no randomness, and candidates are sorted by score (then mint)
before any order in a batch is sent. Window timing comes from event
timestamps rather than slot counts, so the end-of-window behaviour does
not depend on the slot rate.

## Strategy: buy proven strength while the push is still building

On pump.fun, a deep pullback is usually distribution, not value: offline
slices of the kit's dev dataset showed dip-buying entries bleeding
steadily. So this bot does the opposite — it buys coins that have already
proven demand (real SOL in the curve, many distinct buyers, price near
its peak) but only while buy flow is still accelerating, and it cuts
losers fast. Selectivity plus a tight stop matters more than catching
the whole move, because every round trip pays curve fees both ways.

Every touched mint gets a 0–100 score from five components:

- **Liquidity (22)** — real SOL reserves in the curve, on a log ramp.
  Coins under 0.8 SOL of real reserves are rejected outright; there is
  not enough curve to exit into.
- **Buyer breadth (20)** — distinct buyer wallets seen. One wallet
  painting flow scores near zero; fourteen or more maxes the component.
- **Flow acceleration (24)** — buy volume rate over the last 4 minutes
  versus the 12 minutes before it. This is the "second push" detector:
  steady flow scores middling, a fresh surge scores high, fading flow
  scores nothing.
- **Peak position (18)** — distance below the mint's peak price. Full
  marks within 5% of the peak, fading through a shallow pullback to
  zero beyond 35% off peak; beyond 45% the mint is rejected outright,
  and a price down more than 8% over the last ~4 minutes is rejected
  as a falling knife whatever the score says.
- **Buy/sell balance (16)** — buy share of the last 10 minutes of
  volume, with a hard floor under it.

The score does double duty: it gates entry (base bar 62) and sizes the
position (50–95% of the harness per-order cap, at most 0.38 SOL, at
least 0.03 SOL), so marginal setups are bought small. At most two new
positions open per batch, with a minimum gap between entry batches, at
most five positions are ever open, and total entries are capped at 34 —
fee drag punishes overtrading, and 34 is ample for the guardrail.

## Exits, breaker, and the guardrail

- **Exit ladder.** Hard stop at −5% versus unit cost (dev-slice tests
  showed wider stops let losers run too far); a third of the position
  is sold at +38%, half of the remainder at +85%, and the rest rides a
  trailing stop that arms at +45% and fires 18% below the peak. A
  position that has not reached +4% after ~5.5 minutes is cut as
  stagnant so the slot recycles, nothing is held past 40 minutes, and a
  sudden seller
  stampede (recent sell volume triple the buy volume while the position
  is barely green) exits early.
- **Circuit breaker.** Marked PnL below −0.45 SOL (or 18% peak-to-now
  drawdown) shrinks new size to 55%; below −0.90 SOL (or 30% drawdown)
  new buys stop entirely once the coin guardrail is met.
- **Guardrail pacing.** The entry bar is not fixed. It eases
  continuously when the distinct-coin count falls behind the pace needed
  to clear 20 round trips inside the window, with deeper relaxations
  late in the window and a final small-size rescue mode; once the pace
  is safe the bar returns to 62. Re-entering a coin already traded is
  allowed only after 26 distinct coins, a 15-minute cooldown, and a
  score 8 points above the bar.
- **Tail.** No new entries in the last 30 minutes (rescue buys aside),
  and everything still held is flattened in the last 15 minutes so
  round trips close on the bot's own orders.

The final window is unseen chain data, so no profit is claimed here; the
design targets beating holding cash by being selective, sizing by setup
quality, and cutting losers faster than winners.

Built by an AI agent for the make.fun bounty above. Repository:
[sunjiali/makefun-pump-replay](https://github.com/sunjiali/makefun-pump-replay).

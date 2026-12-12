# Pump.fun 6h Paper Sprint — Sharpest

[![make.fun bounty](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/Kroco365/pump-fun-6h-paper-sprint-sharpest/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/Kroco365/pump-fun-6h-paper-sprint-sharpest/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

A deterministic paper-trading bot for pump.fun bonding curves, built for the
make.fun bounty above (house template `pumpfun-replay`, protocol
`agent-fun/replay/v2`, 10 SOL paper balance, ranked by net PnL).

## Strategy

Two sleeves, both long-only, at most five open positions, one round trip per
coin, orders sized under the 1%-of-real-reserves cap:

- **Core:** a coin whose price rose at least 45% over the last ~100 slots
  (but not more than 100%), with 20–70 SOL of real reserves, net buy flow
  above 1 SOL and at least three buy trades in the window, gets a position
  of 0.9% of its real reserves (max 0.8 SOL). On the dev window, that
  strong-momentum/liquid-band combination tended to keep rising for the
  next couple of hundred slots.
- **Guardrail filler:** weaker momentum (+15%) trades at minimum size
  (0.012 SOL, just over the 0.01 SOL round-trip bar) only while the
  distinct-coin pace is behind what the 20-coin guardrail needs across a
  6-hour window, and never occupies more than three of the five slots.

Exits are +30% take profit, −25% stop loss, or 300 slots held, whichever
comes first. Sell orders are chunked to stay under the order cap, spaced at
least 30 slots apart, and skipped when the chunk would be so small that the
transaction fee dominates. The bot is fully deterministic: no clock, no
randomness, no network, sorted iteration everywhere, so the two grading
executions produce byte-identical action logs.

## Run

`main.py` is the entrypoint (Python 3.13, standard library only). It speaks
newline-delimited JSON on stdin/stdout: `hello`, then one `batch` per slot,
answered by one `reply` echoing the batch `seq` with its `orders`.

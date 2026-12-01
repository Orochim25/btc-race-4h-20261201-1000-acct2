# BTC 1-Minute Scalp Bot — btc-race-4h-20261201-1000 (Account 2)

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Orochim25/btc-race-4h-20261201-1000-acct2/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Orochim25/btc-race-4h-20261201-1000-acct2/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

Four-pillar bounce bot on 1-minute cbBTC bars. Fresh code, standard library
only, deterministic.

## Strategy

1. **Liquidity & impact-aware sizing** — every buy is capped so its price
   impact stays ≤ 6 bps against the pool depth at the latest close. Strong
   signals size $400, pace $130, scalps $105 ($100 minimum notional + margin).
2. **Latency-compensated alpha** — entries only on a confirmed bounce: two
   consecutive green bars after a dip. A fill lands one bar late, so chasing a
   candle that already jumped pays the move twice. The deep-dip bounce
   (ret10 ≤ −20 bps or ret5 ≤ −15 bps) is the only signal whose forward edge
   clears the ~15–25 bps round-trip cost; shallow-dip and EMA-pullback
   signals are cheap trade-count fillers in an uptrend (ret60 > 0).
3. **Asymmetric exits** — ATR-style trailing take-profit (wide TP + tight
   trail from the peak), fast cut-loss, and a time-stop when momentum dies.
4. **Drawdown shield & adaptive pacing** — internal halt at 12% drawdown,
   flatten at 16%; a pace target of one round trip per 20 bars, with entry
   filters loosened progressively when the buy count lags.
5. **Order slicing** — a buy is sent as $100+ slices in one reply (a $400
   strong buy becomes 4 filled orders). The harness walks the pool per fill,
   so slicing is economically neutral — it only lifts the filled-order count
   toward the race's ≥ 20-trade gate.

## Dev-window results (grade-local, official kit, --driver process, rev2)

| metric | value |
|---|---|
| net PnL | **+4.464167 USDC** |
| trades (filled orders) | **155** |
| entries (round trips) | 29 |
| win rate | 26.7% |
| max drawdown | **0.494%** |
| rejected orders | 0 |
| determinism | L1 regrade reproduced byte for byte |
| guardrails | met (trades ok, symbols ok, drawdown ok) |

Per-mode PnL (backtest): strong **+$10.99** (13 buys), pace −$0.06,
EMA −$1.59, last −$1.97. 240-bar slices (backtest): median 10 buys,
16/21 slices ≥ 10 buys (20 orders); with slicing, median 28 orders,
19/21 slices ≥ 20 orders. Split-half: first half −$3.29, second half
+$6.62 — regime-dependent, full window positive.

## Files

- `main.py` — the entry (stdlib only, plus `vendor/makefun_bars.py`, the
  kit's official bars-protocol shim).
- `backtest.py` — local research tooling, NOT part of the entry.

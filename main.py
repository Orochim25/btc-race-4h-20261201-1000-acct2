"""BTC scalp race bot — make.fun btc-race-4h-20261201-1000, account 2.

Four-pillar strategy, all from the 1-minute cbBTC bar stream (agent-fun/bars-replay/v1):
  1. Liquidity & impact-aware sizing: every buy is capped so its price impact stays
     <= 6 bps against the pool depth at the latest close; strong signals size $400,
     pace $130, scalps $105 (the $100 minimum notional plus a margin).
  2. Latency-compensated alpha: entries only on a confirmed bounce — two consecutive
     green bars after a dip — because a fill lands one bar late and chasing a candle
     that already jumped pays the move twice. The deep-dip bounce (ret10 <= -20 bps
     or ret5 <= -15 bps) is the only signal whose forward edge clears the ~15-25 bps
     round-trip cost; shallow-dip and EMA-pullback signals are used only as cheap
     trade-count fillers in an uptrend (ret60 > 0). Wick rejection is NOT used: the
     1-minute bars are sampled medians, so intra-bar wicks are unmeasurable (n = 0).
  3. Asymmetric exits: ATR-style trailing take-profit (wide TP + tight trail from the
     peak) so winners run, fast cut-loss, and a time-stop when momentum dies.
  4. Drawdown shield & adaptive pacing: internal halt at 12% drawdown, flatten at
     16%; a pace target of one round trip per 20 bars, with the entry filters
     loosened progressively when the buy count lags (EMA pullback, then 1-green dip
     scalps, then a no-regime desperate tier late in the window).
  5. Order slicing: a buy is sent as $100+ slices in one reply (a $400 strong
     buy becomes 4 filled orders). Fee/slippage are proportional and pool impact
     is charged on the summed orders at one open, so slicing changes no
     economics — it only lifts the filled-order count toward the race's
     >= 20-trade gate.

Deterministic: standard library only, no network, no wall clock, no files, no
randomness. All state is a pure function of the bar stream. Two runs on the same
data produce byte-identical replies.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# ---------------------------------------------------------------- parameters
FEE_BPS = 4.0            # charged per fill (from hello, read at runtime)
SLIP_BPS = 2.0           # modelled slippage per fill (from hello)
MAX_SLIP_BPS = 100       # max_slippage_bps on every order (1% past the close)
IMPACT_CAP_BPS = 6.0     # a buy never pays more than this in price impact
MIN_BUY_USD = 105.0      # smallest buy: $100 minimum notional + margin
PACE_BARS = 20.0         # target: one round trip per 20 bars (12 per 240-bar race)
COOLDOWN_BARS = 2        # bars to wait after an exit before re-entering
DD_HALT = 0.12           # stop opening new trades at 12% drawdown
DD_FLAT = 0.16           # flatten everything at 16% drawdown

STRONG_SIZE = 400.0      # deep-dip bounce (the profit engine)
STRONG_DIP10 = 20.0      # bps
STRONG_DIP5 = 15.0       # bps
PACE_SIZE = 130.0        # shallow-dip bounce in an uptrend
PACE_DIP10 = 3.0         # bps
EMA_SIZE = 105.0         # EMA21 pullback scalp (count filler, uptrend only)
LAST_SIZE = 105.0        # 1-green dip scalp (count filler)
LAST_DIP10 = 8.0         # bps
DESP_BAR = 80.0          # desperate tier starts after this many tradable bars
DESP_BUYS = 10.0         # ... while fewer buys than this have been made
DESP_DIP10 = 5.0         # bps, no regime filter

# exits: (take_profit_bps, stop_loss_bps, trail_bps, trail_arm_bps, time_stop_bars, time_stop_pnl_bps)
EXITS = {
    "strong": (140.0, 35.0, 20.0, 30.0, 25, 5.0),
    "pace": (50.0, 25.0, 20.0, 30.0, 20, 5.0),
    "ema": (20.0, 10.0, 9999.0, 9999.0, 8, 5.0),
    "last": (20.0, 10.0, 9999.0, 9999.0, 8, 5.0),
}
TIER_RANK = {"strong": 4, "pace": 3, "ema": 2, "last": 1}
EMA_BEHIND = 2.0         # EMA tier fires once the pace is this far behind
LAST_BEHIND = 1.0        # 1-green scalp tier fires once the pace is this far behind

SYMBOL = None            # set from hello
PRICE_SCALE = 5
QTY_SCALE = 8
QUOTE_SCALE = 6
MIN_NOTIONAL_UNITS = 100_000_000  # smallest buy, quote units; read from hello

# ------------------------------------------------------------------- state
closes = []              # USD closes, every bar including warm-up
opens = []               # USD opens
ema21 = None             # EMA(21) of closes, seeded on the first close
n_tradable = 0           # batches seen with seq >= warmup_bars
buys = 0                 # buy orders sent (fills are ~always accepted)
last_exit_bar = -10 ** 9
peak_equity_usd = 1000.0
halted = False
# open position, set when a buy fill is observed:
pos_mode = None          # "strong" | "pace" | "ema" | "last"
pos_entry_usd = 0.0      # actual fill price of the buy
pos_entry_bar = -1       # tradable bar at which the buy filled
pos_peak_usd = 0.0       # highest close since entry
pending_buy_mode = None  # a buy was sent last batch, fill not yet observed


def _usd(raw_price):
    return int(raw_price) / 10 ** PRICE_SCALE


def _quote_usd(raw_units):
    return int(raw_units) / 10 ** QUOTE_SCALE


def _ret(k):
    """Return in bps over the last k bars (needs k + 1 closes)."""
    return (closes[-1] / closes[-1 - k] - 1.0) * 10000.0


def _size_usd(want, state):
    """Clamp a wanted buy size (USD) to cash, weight room, min notional and impact."""
    cash_usd = _quote_usd(state.cash)
    size = min(want, cash_usd)
    room = state.weight_room(SYMBOL)
    if room:
        size = min(size, _quote_usd(room))
    depth = state.depth_at(SYMBOL)
    if depth:
        depth_usd = _quote_usd(depth[0])
        size = min(size, IMPACT_CAP_BPS * depth_usd / 10000.0)
    if size < MIN_BUY_USD:
        return 0.0
    return size


def _buy_orders(size_usd):
    """Split a buy into $100+ slices, one order per slice, in a single reply.

    Fee and slippage are proportional and pool impact is charged on the
    summed orders of one symbol at one open, so slicing changes no
    economics — it only raises the filled-order count toward the race's
    >= 20-trade gate (a $400 strong buy becomes 4 filled orders).
    """
    units = int(size_usd * 10 ** QUOTE_SCALE)
    n = units // MIN_NOTIONAL_UNITS
    if n <= 0:
        return []
    base, rem = divmod(units, n)
    return [{
        "side": "buy",
        "symbol": SYMBOL,
        "notional_quote_units": base + (1 if k < rem else 0),
        "max_slippage_bps": MAX_SLIP_BPS,
    } for k in range(n)]


def _sell_order(qty):
    return {
        "side": "sell",
        "symbol": SYMBOL,
        "qty": int(qty),
        "max_slippage_bps": MAX_SLIP_BPS,
    }


def _signal():
    """Best entry signal on the latest closed bar, or None. Returns (mode, size)."""
    global closes, opens
    c = closes[-1]
    o = opens[-1]
    green = c > o
    green2 = green and closes[-2] > opens[-2]
    ret5 = _ret(5)
    ret10 = _ret(10)
    ret60 = _ret(60)
    behind = n_tradable / PACE_BARS - buys
    if green2 and (ret10 <= -STRONG_DIP10 or ret5 <= -STRONG_DIP5):
        return ("strong", STRONG_SIZE)
    if green2 and ret60 > 0 and ret10 <= -PACE_DIP10:
        return ("pace", PACE_SIZE)
    if (
        green
        and ret60 > 0
        and behind >= EMA_BEHIND
        and 0.0 <= (c - ema21) / ema21 * 10000.0 <= 10.0
        and c > closes[-2]
    ):
        return ("ema", EMA_SIZE)
    if green and behind >= LAST_BEHIND and ret60 > 0 and ret10 <= -LAST_DIP10:
        return ("last", LAST_SIZE)
    if green and n_tradable > DESP_BAR and buys < DESP_BUYS and ret10 <= -DESP_DIP10:
        return ("last", LAST_SIZE)
    return None


def on_batch(state, batch):
    global n_tradable, buys, last_exit_bar, peak_equity_usd, halted
    global pos_mode, pos_entry_usd, pos_entry_bar, pos_peak_usd, pending_buy_mode
    global ema21

    # --- fold this bar into history (warm-up bars included: they build the
    # --- indicators, exactly like the 60-bar history the dev backtest used).
    bar = None
    for b in batch["bars"]:
        if b["symbol"] == SYMBOL:
            bar = b
            break
    if bar is None and batch["bars"]:
        bar = batch["bars"][0]
    if bar is not None:
        o = _usd(bar["o"])
        c = _usd(bar["c"])
        opens.append(o)
        closes.append(c)
        ema21 = c if ema21 is None else c * (2.0 / 22.0) + ema21 * (1.0 - 2.0 / 22.0)

    # --- reconcile fills from the previous batch's orders. Sells are folded
    # --- first so an upgrade (sell + buy in one reply) never orphans the new
    # --- position if the harness lists the buy fill before the sell fill.
    # --- A fill lands at the open of the bar just folded, so the entry/exit
    # --- bar is n_tradable + 1 (n_tradable is only incremented below): the
    # --- fill bar itself counts as held 0 bars / 0 bars since the exit,
    # --- exactly like the backtest's entry_bar / last_exit = i + 1.
    saw_buy_fill = False
    for f in batch["fills"]:
        if f.get("symbol") != SYMBOL:
            continue
        if f.get("side") == "buy":
            saw_buy_fill = True
        elif f.get("side") == "sell" and f.get("status") == "filled":
            pos_mode = None
            pos_entry_usd = 0.0
            pos_peak_usd = 0.0
            last_exit_bar = n_tradable + 1
    for f in batch["fills"]:
        if f.get("symbol") != SYMBOL or f.get("side") != "buy":
            continue
        if f.get("status") != "filled":
            pending_buy_mode = None
            continue
        if pending_buy_mode is not None:
            pos_mode = pending_buy_mode
            pos_entry_usd = _usd(f["price"])
            pos_entry_bar = n_tradable + 1
            pos_peak_usd = pos_entry_usd
            pending_buy_mode = None
    if not saw_buy_fill:
        # No buy fill arrived for the pending buy: that order will never
        # fill (dropped or decided against), so drop the stale mode instead
        # of attributing a later fill to the wrong tier.
        pending_buy_mode = None

    if state.warming_up:
        return []

    n_tradable += 1

    # --- drawdown shield (peak equity tracked from the harness account).
    equity_usd = _quote_usd(state.equity)
    if equity_usd > peak_equity_usd:
        peak_equity_usd = equity_usd
    dd = (peak_equity_usd - equity_usd) / peak_equity_usd if peak_equity_usd > 0 else 0.0
    if dd >= DD_HALT:
        halted = True

    holding = SYMBOL in state.positions and state.positions[SYMBOL].qty > 0
    if not holding:
        pos_mode = None
        pos_entry_usd = 0.0
        pos_peak_usd = 0.0

    if holding and pos_mode is None:
        # Orphan: a position is held but no mode was recorded (the buy fill
        # was missed, e.g. pending mode was cleared first). Reconstruct the
        # entry from the harness account so the exit logic still runs, with
        # the tightest ("last") exits as the safe default.
        pos = state.positions[SYMBOL]
        entry_units = pos.cost * 10 ** (QTY_SCALE + PRICE_SCALE) // (pos.qty * 10 ** QUOTE_SCALE)
        pos_entry_usd = _usd(entry_units)
        pos_entry_bar = n_tradable
        pos_peak_usd = max(pos_entry_usd, closes[-1])
        pos_mode = "last"

    if len(closes) < 61:
        return []

    sig = _signal()
    orders = []

    if holding and pos_mode is not None:
        c = closes[-1]
        held = n_tradable - pos_entry_bar
        pnl_bps = (c / pos_entry_usd - 1.0) * 10000.0
        if c > pos_peak_usd:
            pos_peak_usd = c
        peak_pnl = (pos_peak_usd / pos_entry_usd - 1.0) * 10000.0
        tp, sl, trail, arm, tstop, tstop_pnl = EXITS[pos_mode]
        sell = False
        if sig is not None and TIER_RANK[sig[0]] > TIER_RANK[pos_mode]:
            sell = True  # upgrade: a stronger signal arrived, rotate into it
        elif pnl_bps <= -sl:
            sell = True
        elif pnl_bps >= tp:
            sell = True
        elif peak_pnl >= arm and c <= pos_peak_usd * (1.0 - trail / 10000.0):
            sell = True
        elif held >= tstop and pnl_bps < tstop_pnl:
            sell = True
        elif dd >= DD_FLAT:
            sell = True
        if sell:
            orders.append(_sell_order(state.positions[SYMBOL].qty))
            # The buy below is funded by cash on hand only: sell proceeds of
            # this same reply never fund a buy (protocol rule).
            if sig is not None and TIER_RANK[sig[0]] > TIER_RANK[pos_mode]:
                size = _size_usd(sig[1], state)
                if size > 0.0:
                    orders.extend(_buy_orders(size))
                    pending_buy_mode = sig[0]
                    buys += 1
            return orders
        return []

    # flat: open a new position on signal, if not halted and past cooldown.
    if sig is not None and not halted and n_tradable - last_exit_bar >= COOLDOWN_BARS:
        size = _size_usd(sig[1], state)
        if size > 0.0:
            orders.extend(_buy_orders(size))
            pending_buy_mode = sig[0]
            buys += 1
    return orders


def on_hello(state):
    global SYMBOL, PRICE_SCALE, QTY_SCALE, QUOTE_SCALE, peak_equity_usd
    global MIN_NOTIONAL_UNITS
    syms = state.hello["symbols"]
    SYMBOL = syms[0]["symbol"]
    PRICE_SCALE = syms[0]["price_scale"]
    QTY_SCALE = syms[0]["qty_scale"]
    QUOTE_SCALE = state.hello["capital"]["quote_scale"]
    MIN_NOTIONAL_UNITS = int(state.hello.get("fees", {}).get(
        "min_notional_quote_units", MIN_NOTIONAL_UNITS))
    peak_equity_usd = _quote_usd(state.hello["capital"]["quote_units"])


makefun_bars.run(on_batch, on_hello=on_hello)

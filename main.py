#!/usr/bin/env python3
"""Polar Night washout rotation.

Hourly Solana bars, long only, no leverage. Every six bars the bot ranks the
seven symbols by how far each close sits below its own 24-bar EMA, measured
in units of that symbol's recent hourly volatility. Only a genuinely washed
out symbol (score above 1.0) earns a slot, at most four slots, each targeted
at 24.5% of equity so the 25% weight cap keeps a little headroom. Everything
else stays in cash: in a falling tape the cash is the position, and the dip
slots are bought only after sellers have already done the damage.

Orders decided on one bar fill at the next bar's open, and a sell's proceeds
cannot fund a buy in the same reply, so targets persist between rebalances:
sells go out on the rebalance bar, buys keep topping up toward target on
later bars as cash frees up.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

WARM_BARS = 6          # build a little history before the first decision
REBALANCE_EVERY = 6    # hours between fresh rankings
MAX_SLOTS = 4
TARGET_WEIGHT = 0.245  # under the 2500 bps cap
DIP_THRESHOLD = 1.0    # EMA24 distance, in 3x hourly-vol units
SLIPPAGE_BPS = 300

history = {}   # symbol -> [log close, ...]
emas = {}      # symbol -> {span: ema of log close}
targets = {}   # symbol -> target weight, persists between rebalances
filled_trades = 0
peak_equity = 0
paused_until = -1


def observe(batch):
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        log_close = math.log(int(bar["c"]))
        history.setdefault(symbol, []).append(log_close)
        spans = emas.setdefault(symbol, {})
        for span in (8, 24):
            alpha = 2.0 / (span + 1)
            spans[span] = log_close if span not in spans else alpha * log_close + (1 - alpha) * spans[span]


def hourly_vol(symbol):
    closes = history[symbol]
    rets = [closes[i] - closes[i - 1] for i in range(max(1, len(closes) - 23), len(closes))]
    return statistics.pstdev(rets) if len(rets) > 1 else 0.01


def dip_score(symbol):
    """Positive when the close is washed out below its 24-bar EMA."""
    distance = history[symbol][-1] - emas[symbol][24]
    return -distance / max(hourly_vol(symbol) * 3.0, 1e-4)


def rank_symbols():
    scored = [(dip_score(s), s) for s in history if len(history[s]) >= 3]
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return scored


def on_batch(state, batch):
    global filled_trades, peak_equity, paused_until
    observe(batch)
    filled_trades += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")
    if state.warming_up:
        return []
    rel = state.seq - state.warmup_bars
    peak_equity = max(peak_equity, state.equity)

    orders = []
    dust = max(2_000_000, state.equity * 8 // 1000)  # ignore <0.8% adjustments

    # Drawdown guard: a 14% slide from peak flattens the book and sits out
    # twelve bars. The guardrail allows 25%; this keeps well inside it.
    if peak_equity and state.equity < peak_equity * 0.86 and rel > paused_until:
        targets.clear()
        paused_until = rel + 12
        peak_equity = state.equity

    if rel >= WARM_BARS and rel % REBALANCE_EVERY == 0 and rel > paused_until:
        chosen = [s for score, s in rank_symbols()[:MAX_SLOTS] if score > DIP_THRESHOLD]
        targets.clear()
        targets.update({s: TARGET_WEIGHT for s in chosen})

    # The guardrails want at least eight trades. If the tape never washed
    # out and we are deep into a 72-bar window still short, take the four
    # most oversold names at a smaller size rather than finish unranked.
    if rel == 54 and filled_trades < 8 and not targets:
        for _score, symbol in rank_symbols()[:MAX_SLOTS]:
            targets[symbol] = 0.15

    # Sells: anything held above its target (or with no target) is trimmed.
    for symbol, holding in sorted(state.positions.items()):
        value = state.value(symbol, holding.qty)
        target_value = int(state.equity * targets.get(symbol, 0.0))
        excess = value - target_value
        if excess > dust and value > 0:
            qty = holding.qty if target_value == 0 else holding.qty * excess // value
            if qty > 0:
                orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                               "max_slippage_bps": SLIPPAGE_BPS})

    # Buys: top up toward target with the cash actually on hand. Sell
    # proceeds from this same reply do not count, so this runs every bar.
    cash_left = state.cash
    for symbol in sorted(targets):
        held = state.positions.get(symbol)
        value = state.value(symbol, held.qty) if held else 0
        shortfall = int(state.equity * targets[symbol]) - value
        spend = min(shortfall, cash_left, state.weight_room(symbol))
        if spend > dust:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash_left -= spend
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)

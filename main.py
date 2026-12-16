"""Quiet Dip-and-Trend: a low-turnover hourly bot for Solana bars.

Two sleeves share one target-weight book, rebalanced every 12 bars:
  * Trend sleeve - volatility-adjusted 6h/12h momentum picks, sized by
    market breadth (how many symbols rose over 12h). Cash is the default
    when breadth is hostile.
  * Dip sleeve - symbols sitting far below their 24h high whose selling
    pressure is easing (3h and 1h returns no longer deeply negative)
    get a fixed probe weight; hourly bars on these assets mean-revert
    far more often than they trend at 6-24h horizons.

Between rebalances only exits run, checked hourly: a hard stop, a
take-profit, and a trailing stop once a position has run. A wide
no-trade band keeps turnover (and therefore fee + pool-impact cost)
low: round trips here cost roughly 0.5-1% once impact is counted, so
the bot only trades when the target really changed. Buys are also
scaled down when the pool is thin enough that impact alone would
exceed ~25 bps.

The final window is the 72 hours after entries close; when the bars
fall in that window the bot stops opening positions in the last
8 hours and is flat for the last 2, rather than paying impact to
enter a position it cannot hold.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- parameters (fractions of equity unless noted) -------------------------
REBALANCE_EVERY = 12        # bars between target-weight reviews
BAND = 0.06                 # ignore target changes smaller than this
TOP_K = 4                   # trend picks
DEPLOY_UP = 0.70            # trend deployment, breadth healthy
DEPLOY_MID = 0.50           # breadth mixed
DEPLOY_DOWN = 0.08          # breadth hostile: mostly cash
M6_MIN = -0.005             # a trend pick may not be falling faster than this (6h)
PROBE = 0.04                # opening probe per major, before any history exists
PROBE_SYMBOLS = ("SOL", "WETH", "JITOSOL")
DIP_DEPTH = 0.045           # below 24h high by at least this
DIP_WEIGHT = 0.18
DIP_MAX = 3
MAX_TOTAL = 0.90
MAX_WEIGHT = 0.24           # under the 25% cap, with room for drift
STOP = 0.045
TAKE_PROFIT = 0.035
TRAIL_ARM = 0.03
TRAIL = 0.02
MAX_IMPACT_BPS = 25
MAX_SLIPPAGE_BPS = 180
MIN_TRADE_USD = 300
# Final window: 72h from the 2026-12-17T00:00Z entry deadline.
FINAL_START_MS = 1797465600000
FINAL_END_MS = FINAL_START_MS + 72 * 3600 * 1000

closes = {}   # symbol -> [close, ...] in arrival order
highs = {}
lows = {}
peak_value = {}   # symbol -> highest position value seen (quote units)
orders_sent = 0


def _ret(sym, k):
    hist = closes.get(sym, [])
    if len(hist) < 2:
        return 0.0
    j = max(0, len(hist) - 1 - k)
    if hist[j] <= 0:
        return 0.0
    return hist[-1] / hist[j] - 1.0


def _vol(sym):
    hist = closes.get(sym, [])[-25:]
    if len(hist) < 4:
        return 0.006
    rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist)) if hist[i - 1] > 0]
    if len(rets) < 3:
        return 0.006
    return max(statistics.pstdev(rets), 0.0015)


def _ema(sym, span=18):
    hist = closes.get(sym, [])
    if not hist:
        return 0.0
    alpha = 2.0 / (span + 1)
    value = float(hist[0])
    for price in hist[1:]:
        value = alpha * price + (1 - alpha) * value
    return value


def _features(sym):
    hist = closes.get(sym, [])
    if not hist:
        return None
    window_h = highs.get(sym, hist)[-24:]
    window_l = lows.get(sym, hist)[-24:]
    hi, lo = max(window_h), min(window_l)
    ema = _ema(sym)
    return {
        "m3": _ret(sym, 3),
        "m6": _ret(sym, 6),
        "m12": _ret(sym, 12),
        "vol": _vol(sym),
        "dip": hist[-1] / hi - 1.0 if hi > 0 else 0.0,
        "range_pos": (hist[-1] - lo) / (hi - lo) if hi > lo else 0.5,
        "trend": hist[-1] / ema - 1.0 if ema > 0 else 0.0,
    }


def target_weights(step, symbols):
    """Desired weight per symbol at a rebalance bar."""
    feats = {s: _features(s) for s in symbols}
    feats = {s: f for s, f in feats.items() if f is not None}
    if not feats:
        return {}
    tgt = {}
    if step < 6:
        for sym in PROBE_SYMBOLS:
            if sym in feats:
                tgt[sym] = PROBE
    else:
        breadth = sum(1 for f in feats.values() if f["m12"] > 0) / len(feats)
        med6 = statistics.median(f["m6"] for f in feats.values())
        if breadth >= 0.57 and med6 > 0:
            deploy = DEPLOY_UP
        elif breadth >= 0.43:
            deploy = DEPLOY_MID
        else:
            deploy = DEPLOY_DOWN
        ranked = sorted(
            feats,
            key=lambda s: -(0.5 * feats[s]["m6"] + 0.5 * feats[s]["m12"]) / (feats[s]["vol"] * 3.5),
        )
        picks = [s for s in ranked
                 if feats[s]["m6"] > M6_MIN and feats[s]["trend"] > -0.01][:TOP_K]
        if picks and deploy > 0:
            # Equal weight across picks: score gaps at this horizon are
            # mostly noise, and equal sizing keeps impact per name low.
            for sym in picks:
                tgt[sym] = min(deploy / len(picks), MAX_WEIGHT)
    # Dip sleeve: deep below the 24h high, pressure easing, low in range.
    cands = []
    for sym, f in feats.items():
        if (f["dip"] < -DIP_DEPTH and _ret(sym, 3) > -0.005
                and _ret(sym, 1) > -0.0025 and f["range_pos"] < 0.45):
            cands.append((f["dip"] / max(f["vol"], 0.003), sym))
    for _, sym in sorted(cands)[:DIP_MAX]:
        # Deeper dislocation, larger probe (capped): the bounce edge
        # grows with depth, but so does the falling-knife risk.
        extra = min(0.08, max(0.0, (-feats[sym]["dip"] - DIP_DEPTH) * 1.2))
        tgt[sym] = max(tgt.get(sym, 0.0), DIP_WEIGHT - 0.04 + extra)
    total = sum(tgt.values())
    if total > MAX_TOTAL:
        tgt = {s: w * MAX_TOTAL / total for s, w in tgt.items()}
    return tgt


def _position_value(state, sym):
    held = state.positions.get(sym)
    if held is None or held.qty <= 0:
        return 0
    return state.value(sym, held.qty)


def _orders_for_targets(state, tgt, allow_buys=True):
    """Translate target weights into sell-then-buy orders within caps."""
    global orders_sent
    equity = state.equity
    if equity <= 0:
        return []
    unit = 10 ** state.hello["capital"]["quote_scale"]
    min_trade = MIN_TRADE_USD * unit
    band = BAND * equity
    orders = []
    # Sells first: their proceeds do not fund same-reply buys, but exiting
    # early is what the risk rules want.
    for sym in sorted(state.positions):
        cur = _position_value(state, sym)
        want = tgt.get(sym, 0.0) * equity
        if cur - want > max(min_trade, band) or (want == 0 and cur > min_trade // 10):
            held = state.positions[sym]
            frac = min(1.0, (cur - want) / cur) if cur > 0 else 1.0
            qty = int(held.qty * frac)
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
    if allow_buys:
        cash = state.cash
        for sym in sorted(tgt):
            cur = _position_value(state, sym)
            want = tgt[sym] * equity
            if want - cur > max(min_trade, band) or (cur == 0 and want > min_trade):
                spend = int(min(want - cur, cash * 0.995, MAX_WEIGHT * equity - cur,
                                state.weight_room(sym)))
                if spend < min_trade:
                    continue
                impact = state.impact_bps(sym, spend)
                if impact is not None and impact > MAX_IMPACT_BPS:
                    spend = int(spend * MAX_IMPACT_BPS / impact)
                    if spend < min_trade:
                        continue
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": spend,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                cash -= spend
    orders = orders[: state.hello["caps"]["max_orders_per_bar"]]
    orders_sent += len(orders)
    return orders


def _exit_targets(state):
    """Symbols whose hourly exit rule fired, or None."""
    exits = []
    for sym in sorted(state.positions):
        held = state.positions[sym]
        value = _position_value(state, sym)
        if value <= 0 or held.cost <= 0:
            continue
        peak_value[sym] = max(peak_value.get(sym, value), value)
        pnl = value / held.cost - 1.0
        if pnl < -STOP or pnl > TAKE_PROFIT:
            exits.append(sym)
        elif (peak_value[sym] > held.cost * (1 + TRAIL_ARM)
              and value < peak_value[sym] * (1 - TRAIL)):
            exits.append(sym)
    for sym in list(peak_value):
        if sym not in state.positions:
            del peak_value[sym]
    return exits


def on_batch(state, batch):
    for bar in batch["bars"]:
        sym = bar["symbol"]
        closes.setdefault(sym, []).append(int(bar["c"]))
        highs.setdefault(sym, []).append(int(bar["h"]))
        lows.setdefault(sym, []).append(int(bar["l"]))
    if state.warming_up:
        return []
    step = state.seq - state.warmup_bars
    symbols = sorted(state.symbols)
    # Late-window handling, only inside the known final window.
    if FINAL_START_MS <= state.t < FINAL_END_MS:
        hours_left = (FINAL_END_MS - state.t) / 3600000.0
        if hours_left <= 2:
            return _orders_for_targets(state, {}, allow_buys=False)
        allow_buys = hours_left > 8
    else:
        allow_buys = True
    exits = _exit_targets(state)
    if exits:
        equity = state.equity or 1
        tgt = {s: _position_value(state, s) / equity
               for s in state.positions if s not in exits}
        return _orders_for_targets(state, tgt, allow_buys=False)
    if step % REBALANCE_EVERY == 0:
        tgt = target_weights(step, symbols)
        # Guardrail insurance: at least 8 trades must happen. If the book
        # has barely traded by bar 48, open a modest equal-weight basket.
        if step == 48 and orders_sent < 6:
            for sym in symbols[:4]:
                tgt[sym] = max(tgt.get(sym, 0.0), 0.10)
        return _orders_for_targets(state, tgt, allow_buys=allow_buys)
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)

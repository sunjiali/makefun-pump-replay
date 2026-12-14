"""Dip-and-acceleration scorer for the agent-fun/replay/v2 hello/batch/orders protocol.

This bot buys proven strength, but only when the push is still building:
a coin must already hold real SOL in its curve with a broad set of buyers,
sit near its peak rather than in a deep pullback (deep dips on pump.fun
are usually distribution, not value), and show recent buy flow running
faster than the flow before it. Every candidate gets a 0-100 score from
five independent components (liquidity, buyer breadth, flow acceleration,
peak position, buy/sell balance); the score both gates entry and sizes
the position, so a marginal coin is bought small and a textbook setup is
bought near the harness size cap.

Risk is handled in layers: a hard stop, two partial take-profit rungs, a
trailing stop once a position has run, a stagnation exit, and a flow exit
when sellers suddenly dominate. A marked-PnL circuit breaker shrinks then
stops new buys. The entry threshold is not fixed: it eases continuously
when the distinct-coin pace falls behind what the 20-coin round-trip
guardrail needs, and hardens again once the pace is safe. Re-entries into
a coin already traded are allowed only after the guardrail is comfortably
met, a long cooldown, and a higher score bar.

Timing uses event timestamps (seconds), not slot counts, so the 6-hour
window logic holds whatever the slot rate is. Deterministic throughout:
no clock, no randomness, candidates sorted by score then mint before any
orders are sent for a batch.
"""

import math
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- window (seconds of event time; the replay window is 6 hours) ---
WINDOW_SEC = 21_600
NO_BUY_AFTER = 19_800       # last 30 min: no fresh entries
EMERGENCY_BUY_UNTIL = 20_400  # ... except tiny guardrail-rescue buys
FLATTEN_AT = 20_700         # last 15 min: sell everything we still hold
PACE_TARGET = 30.0          # distinct coins we aim for by NO_BUY_AFTER
GUARDRAIL_COINS = 20

# --- scoring / entry ---
BASE_THRESHOLD = 62.0
RQ_FLOOR = 0.8              # SOL of real reserves, normal hard floor
RQ_CEIL = 85.0              # above this the curve is late-stage; skip
BUYERS_FLOOR = 4
SHARE_FLOOR = 0.42          # recent buy share of volume
DIP_MAX = 0.45              # deeper than 45% off peak: distribution, skip
FALLING_KNIFE = 0.92       # price down >8% over ~4 min: do not catch it
AGE_MIN_SEC = 45            # let a mint print some history first
AGE_MAX_SEC = 10_800        # stale mints rarely restart cleanly
SIZE_CAP_SOL = 0.38
SIZE_MIN = int(0.030 * SOL)
RESCUE_MIN = int(0.015 * SOL)   # still above the 0.01 SOL round-trip bar
BUY_SLIPPAGE_BPS = 650
SELL_SLIPPAGE_BPS = 900
MAX_BUYS = 34               # fee drag punishes overtrading; 34 is plenty
                            # for the 20-coin guardrail with buffer
MAX_NEW_PER_BATCH = 2
BUY_GAP_SEC = 35            # rhythm control between entry batches
REJECT_COOLDOWN_SEC = 240
REENTRY_COOLDOWN_SEC = 900
REENTRY_SCORE_BONUS = 8.0

# --- exits ---
STOP_RATIO = 0.95           # hard stop, -5% versus unit cost (dev-slice
                            # tests: wider stops let losers run too far)
RUNG1_RATIO = 1.38          # sell a third here
RUNG2_RATIO = 1.85          # sell half of what is left here
TRAIL_ARM = 1.45            # trailing stop arms once up 45%
TRAIL_KEEP = 0.82           # ... and fires 18% below the peak ratio
STAGNANT_SEC = 330          # ~5.5 min to show life, then recycle the slot
STAGNANT_RATIO = 1.04
MAX_HOLD_SEC = 2_400        # 40 min absolute cap
FLOW_EXIT_MIN_HOLD = 180

# --- drawdown circuit breaker (marked PnL, SOL) ---
DD_SHRINK = -0.45
DD_HALT = -0.90
EQUITY_DD_SHRINK = 0.18     # peak-to-now marked drawdown fractions
EQUITY_DD_HALT = 0.30


class MintFlow:
    """Rolling per-mint flow: who traded, which way, how fast lately."""

    __slots__ = ("first_ts", "trades", "buyers", "peak_price", "recent",
                 "price_hist")

    def __init__(self, ts):
        self.first_ts = ts
        self.trades = 0
        self.buyers = set()
        self.peak_price = 0.0
        # (ts, is_buy, quote_lamports) for the last ~16 minutes
        self.recent = deque()
        # (ts, price) samples for the last ~16 minutes
        self.price_hist = deque()


class HoldingMeta:
    __slots__ = ("entry_ts", "peak_ratio", "rung")

    def __init__(self, ts):
        self.entry_ts = ts
        self.peak_ratio = 1.0
        self.rung = 0           # take-profit rungs already sold


flows = {}
metas = {}
bought_once = set()         # distinct mints we have sent a buy for
entries_per_mint = {}
last_exit_ts = {}
rejected_at = {}
window_start_ts = None
last_event_ts = None
last_buy_batch_ts = -10**9
buys_sent = 0
peak_marked_value = 0


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def event_ts(event, slot):
    raw = event.get("timestamp")
    try:
        ts = int(raw)
    except (TypeError, ValueError):
        return None
    return ts if ts > 0 else None


def absorb_events(state, batch):
    """Fold the batch's events into flow stats; return (now_ts, touched)."""
    global window_start_ts, last_event_ts
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        ts = event_ts(e, slot)
        if ts is not None:
            if window_start_ts is None:
                window_start_ts = ts
            if last_event_ts is None or ts > last_event_ts:
                last_event_ts = ts
        mint = e["mint"]
        flow = flows.get(mint)
        if flow is None:
            flow = flows[mint] = MintFlow(ts if ts is not None else 0)
        if e["event"] == "TradeEvent":
            flow.trades += 1
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            is_buy = bool(e.get("is_buy"))
            if is_buy and e.get("user") and len(flow.buyers) < 400:
                flow.buyers.add(e["user"])
            if ts is not None:
                flow.recent.append((ts, is_buy, amount))
                while flow.recent and ts - flow.recent[0][0] > 960:
                    flow.recent.popleft()
            touched.append(mint)
        price = curve_price(state.curves.get(mint))
        if price > flow.peak_price:
            flow.peak_price = price
        if price > 0 and ts is not None:
            if not flow.price_hist or ts - flow.price_hist[-1][0] >= 15:
                flow.price_hist.append((ts, price))
            while flow.price_hist and ts - flow.price_hist[0][0] > 960:
                flow.price_hist.popleft()
    if last_event_ts is None:
        # No timestamps seen yet: fall back to a nominal 2.5 slots/second.
        now = slot / 2.5
        if window_start_ts is None:
            window_start_ts = now
        return now, touched
    return float(last_event_ts), touched


def flow_windows(flow, now):
    """Buy/sell lamports over (last 240s, prior 720s, last 600s)."""
    buy_fast = sell_fast = buy_prior = buy_mid = sell_mid = 0
    for ts, is_buy, amount in flow.recent:
        age = now - ts
        if age <= 240:
            if is_buy:
                buy_fast += amount
            else:
                sell_fast += amount
        elif age <= 960 and is_buy:
            buy_prior += amount
        if age <= 600:
            if is_buy:
                buy_mid += amount
            else:
                sell_mid += amount
    return buy_fast, sell_fast, buy_prior, buy_mid, sell_mid


def clamp01(x):
    return 0.0 if x < 0.0 else 1.0 if x > 1.0 else x


def score_mint(flow, curve, now, relaxed):
    """0-100 setup score, or None when a hard floor rejects the mint."""
    rq = curve.real_quote_reserves / SOL
    rq_floor = 0.45 if relaxed else RQ_FLOOR
    if rq < rq_floor or rq > RQ_CEIL:
        return None
    buyers_floor = 2 if relaxed else BUYERS_FLOOR
    if len(flow.buyers) < buyers_floor or flow.trades < 5:
        return None
    price = curve_price(curve)
    if price <= 0 or flow.peak_price <= 0:
        return None
    dip = 1.0 - price / flow.peak_price
    if dip > (0.60 if relaxed else DIP_MAX):
        return None
    # Falling-knife filter: price versus ~4 minutes ago.
    old_price = None
    for ts0, p0 in flow.price_hist:
        if ts0 <= now - 240:
            old_price = p0
        else:
            break
    if old_price and price / old_price < (0.85 if relaxed else FALLING_KNIFE):
        return None
    buy_fast, sell_fast, buy_prior, buy_mid, sell_mid = flow_windows(flow, now)
    mid_total = buy_mid + sell_mid
    if mid_total <= 0:
        return None
    share = buy_mid / mid_total
    if share < (0.38 if relaxed else SHARE_FLOOR):
        return None

    # Liquidity (22): log ramp from the floor to a deep, proven curve.
    liquidity = 22.0 * clamp01(math.log(rq / rq_floor) / math.log(35.0 / rq_floor))
    # Breadth (20): many distinct buyers, not one wallet painting flow.
    breadth = 20.0 * clamp01(len(flow.buyers) / 14.0)
    # Acceleration (24): buy rate in the last 4 min vs the 12 min before.
    fast_rate = buy_fast / 240.0
    prior_rate = buy_prior / 720.0
    if prior_rate > 0:
        accel = fast_rate / prior_rate
        acceleration = 24.0 * clamp01((accel - 0.7) / 1.6)
    else:
        # Young mint with no prior window: judge absolute recent buying.
        acceleration = 24.0 * clamp01((buy_fast / SOL) / 6.0)
    if buy_fast <= 0:
        acceleration = 0.0
    # Peak position (18): full marks near the peak where strength is
    # proven, fading through a shallow pullback to zero in a deep one.
    # (Offline slices of the dev dataset showed deep-dip entries bleed:
    # on pump.fun a 30%+ pullback is usually the move ending.)
    if dip < 0.05:
        dip_score = 18.0
    elif dip < 0.12:
        dip_score = 15.0
    elif dip < 0.22:
        dip_score = 9.0
    elif dip < 0.35:
        dip_score = 4.0
    else:
        dip_score = 0.0
    # Balance (16): buy share of the last 10 minutes of volume.
    balance = 16.0 * clamp01((share - 0.45) / 0.35)
    return liquidity + breadth + acceleration + dip_score + balance


def marked_value(state):
    value = state.cash
    for mint, holding in state.positions.items():
        price = curve_price(state.curves.get(mint))
        value += int(holding.token_amount * price * 0.97)
    return value


def entry_threshold(elapsed):
    """Ease the bar only as far as the distinct-coin pace requires."""
    expected = PACE_TARGET * min(elapsed, NO_BUY_AFTER) / NO_BUY_AFTER
    deficit = expected - len(bought_once)
    threshold = BASE_THRESHOLD - min(20.0, max(0.0, deficit * 2.2))
    if elapsed > 15_000 and len(bought_once) < GUARDRAIL_COINS:
        threshold = min(threshold, 48.0)
    if elapsed > 18_000 and len(bought_once) < GUARDRAIL_COINS:
        threshold = min(threshold, 38.0)
    return threshold


def exit_orders(state, now, elapsed, pending_mints):
    orders = []
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        meta = metas.get(mint)
        if meta is None:
            meta = metas[mint] = HoldingMeta(now)
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending_mints:
            continue
        unit_cost = holding.cost_lamports / holding.token_amount
        ratio = curve_price(curve) / unit_cost if unit_cost > 0 else 1.0
        if ratio > meta.peak_ratio:
            meta.peak_ratio = ratio
        hold = now - meta.entry_ts
        flow = flows.get(mint)
        flow_exit = False
        if flow is not None and hold >= FLOW_EXIT_MIN_HOLD and ratio < 1.08:
            buy_fast, sell_fast, _bp, _bm, _sm = flow_windows(flow, now)
            flow_exit = sell_fast > 3 * max(buy_fast, 1) and sell_fast > SOL // 2
        sell_all = (
            ratio <= STOP_RATIO
            or (meta.peak_ratio >= TRAIL_ARM and ratio <= meta.peak_ratio * TRAIL_KEEP)
            or (hold >= STAGNANT_SEC and ratio < STAGNANT_RATIO)
            or hold >= MAX_HOLD_SEC
            or flow_exit
            or elapsed >= FLATTEN_AT
        )
        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pending_mints.add(mint)
            last_exit_ts[mint] = now
        elif meta.rung == 0 and ratio >= RUNG1_RATIO:
            third = holding.token_amount // 3
            if third > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": third,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                pending_mints.add(mint)
                meta.rung = 1
        elif meta.rung == 1 and ratio >= RUNG2_RATIO:
            half = holding.token_amount // 2
            if half > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": half,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                pending_mints.add(mint)
                meta.rung = 2
    for mint in list(metas):
        if mint not in state.positions and mint not in pending_mints:
            del metas[mint]
    return orders


def entry_orders(state, now, elapsed, touched, pending_mints, room):
    global buys_sent, last_buy_batch_ts, peak_marked_value
    rescue = elapsed >= NO_BUY_AFTER and len(bought_once) < GUARDRAIL_COINS
    if elapsed >= EMERGENCY_BUY_UNTIL or buys_sent >= MAX_BUYS or room <= 0:
        return []
    if elapsed >= NO_BUY_AFTER and not rescue:
        return []
    if now - last_buy_batch_ts < BUY_GAP_SEC and not rescue:
        return []

    capital = int(state.hello["capital"]["lamports"])
    value = marked_value(state)
    if value > peak_marked_value:
        peak_marked_value = value
    pnl_sol = (value - capital) / SOL
    equity_dd = 0.0
    if peak_marked_value > 0:
        equity_dd = (peak_marked_value - value) / peak_marked_value
    halted = pnl_sol <= DD_HALT or equity_dd >= EQUITY_DD_HALT
    if halted and len(bought_once) >= GUARDRAIL_COINS:
        return []                       # breaker: guardrail met, protect cash
    size_scale = 1.0
    if pnl_sol <= DD_SHRINK or equity_dd >= EQUITY_DD_SHRINK or halted:
        size_scale = 0.55

    relaxed = rescue or (elapsed > 18_000 and len(bought_once) < GUARDRAIL_COINS)
    threshold = entry_threshold(elapsed)
    if rescue:
        threshold = min(threshold, 32.0)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    scored = []
    for mint in dict.fromkeys(touched):
        if mint in state.positions or mint in pending_mints:
            continue
        if now - rejected_at.get(mint, -10**9) < REJECT_COOLDOWN_SEC:
            continue
        seen = entries_per_mint.get(mint, 0)
        bar = threshold
        if seen:
            # Re-entry: only once the guardrail is safe, after a cooldown,
            # and on a clearly better setup than a first entry needs.
            if len(bought_once) < GUARDRAIL_COINS + 6 or seen >= 2:
                continue
            if now - last_exit_ts.get(mint, -10**9) < REENTRY_COOLDOWN_SEC:
                continue
            bar = threshold + REENTRY_SCORE_BONUS
        flow = flows[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        age = now - flow.first_ts if flow.first_ts else 0
        if flow.first_ts and (age < AGE_MIN_SEC or age > AGE_MAX_SEC):
            continue
        score = score_mint(flow, curve, now, relaxed)
        if score is None or score < bar:
            continue
        scored.append((-score, mint))
    scored.sort()

    orders = []
    for neg_score, mint in scored:
        if len(orders) >= min(room, MAX_NEW_PER_BATCH):
            break
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        score = -neg_score
        cap = state.max_buy_lamports(mint)
        frac = min(0.95, max(0.50, 0.55 + 0.004 * (score - 60.0)))
        amount = int(min(cap * frac, SIZE_CAP_SOL * SOL) * size_scale)
        floor = RESCUE_MIN if rescue else SIZE_MIN
        if amount < floor or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx
        bought_once.add(mint)
        entries_per_mint[mint] = entries_per_mint.get(mint, 0) + 1
        buys_sent += 1
    if orders:
        last_buy_batch_ts = now
    return orders


def on_batch(state, batch):
    now, touched = absorb_events(state, batch)
    elapsed = now - window_start_ts
    for f in batch["fills"]:
        if f["status"] == "filled":
            continue
        if f["side"] == "buy":
            # A refused buy earns no guardrail credit; cool the mint down.
            if entries_per_mint.get(f["mint"], 0) <= 1:
                bought_once.discard(f["mint"])
            entries_per_mint[f["mint"]] = max(0, entries_per_mint.get(f["mint"], 0) - 1)
            rejected_at[f["mint"]] = now
        elif f["mint"] in metas and metas[f["mint"]].rung > 0:
            metas[f["mint"]].rung -= 1
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = exit_orders(state, now, elapsed, pending_mints)
    room = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    # Exits decided this batch free their slots only once filled, so entry
    # room stays conservative; the cap check below is the hard limit.
    orders += entry_orders(state, now, elapsed, touched, pending_mints, room)
    return orders[: state.hello["caps"]["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)

"""Paper sprint bot: follow fresh buy flow, cut losers fast, bank quick pops.

Reads the hello caps, answers every batch with orders decided from that
batch's slot and the flow seen in the slots before it. No clock, no network,
no random: the same batches always produce the same orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# entry
MIN_REAL_SOL = 4.0          # real_quote_reserves floor, so the 1% cap clears 0.01 SOL
MAX_REAL_SOL = 30.0         # past this the easy part of the curve is gone
MIN_AGE_SLOTS = 25          # let the first bundle of buys settle
MAX_AGE_SLOTS = 700        # stale coins rarely wake up inside 6 hours
FLOW_SLOTS = 150            # look-back window for buy pressure
MIN_BUY_SOL = 0.8
MIN_BUYS = 6
MIN_BUYERS = 5
BUY_SELL_RATIO = 1.8
MAX_SINGLE_SHARE = 0.60     # one wallet doing all the buying is not flow
MIN_MOMENTUM = 0.03         # price up at least this much over the window
MAX_MOMENTUM = 0.35         # already vertical: we would be the exit liquidity
STAKE_SOL = 0.30
MIN_STAKE_SOL = 0.02

# exit
TAKE_PROFIT = 0.18
STOP_LOSS = -0.06
TRAIL_ARM = 0.09            # once up this much, protect it
TRAIL_DROP = 0.045           # sell if it falls this far off the peak
MAX_HOLD_SLOTS = 450
DEAD_SLOTS = 0              # no fresh buy for this long: the pop is over (0 = off)
FLIP_SLOTS = 0              # recent window where sells swamping buys ends it (0 = off)
ACCEL_MIN = 0.0             # buy SOL in the last third vs the rest of the window
NEAR_PEAK = 0.94            # entry price must be at least this share of window peak
ADDON_MAX_COST_SOL = 0.0    # top up a winning position up to this cost (0 = off)

BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 1000


class Coin:
    __slots__ = ("created_slot", "creator", "trades", "prices", "bought", "creator_sold")

    def __init__(self, slot, creator):
        self.created_slot = slot
        self.creator = creator
        self.trades = deque()   # (slot, is_buy, sol, user)
        self.prices = deque()   # (slot, price)
        self.bought = False
        self.creator_sold = False


coins = {}
entry_slot = {}
peak_price = {}
first_slot = None
bought_count = 0
relax = 0  # 0 strict, 1/2 looser late in the window if distinct coins lag


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(e.get("slot", slot), e.get("creator"))
        elif e["event"] == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = coins[mint] = Coin(None, e.get("creator"))
            if not e["is_buy"] and coin.creator is not None and e.get("user") == coin.creator:
                coin.creator_sold = True
            coin.trades.append(
                (e.get("slot", slot), bool(e["is_buy"]),
                 int(e["sol_amount"]) / SOL, e.get("user"))
            )
            vt = int(e["virtual_token_reserves"])
            if vt > 0:
                coin.prices.append(
                    (e.get("slot", slot), int(e["virtual_quote_reserves"]) / vt)
                )
            while coin.trades and coin.trades[0][0] < slot - FLOW_SLOTS:
                coin.trades.popleft()
            while coin.prices and coin.prices[0][0] < slot - FLOW_SLOTS:
                coin.prices.popleft()


def flow_ok(coin, slot):
    if coin.creator_sold:
        return False
    buy_sol = sell_sol = biggest = 0.0
    buys = 0
    buyers = set()
    for t_slot, is_buy, sol, user in coin.trades:
        if t_slot < slot - FLOW_SLOTS:
            continue
        if is_buy:
            buy_sol += sol
            buys += 1
            buyers.add(user)
            biggest = max(biggest, sol)
        else:
            sell_sol += sol
            if user is not None and user == coin.creator:
                return False
    if buy_sol < MIN_BUY_SOL or buys < MIN_BUYS - relax or len(buyers) < MIN_BUYERS - relax:
        return False
    if buy_sol < (BUY_SELL_RATIO - 0.4 * relax) * max(sell_sol, 0.01):
        return False
    if biggest > MAX_SINGLE_SHARE * buy_sol:
        return False
    if len(coin.prices) < 2:
        return False
    old_price = coin.prices[0][1]
    now_price = coin.prices[-1][1]
    if old_price <= 0:
        return False
    momentum = now_price / old_price - 1.0
    if not MIN_MOMENTUM <= momentum <= MAX_MOMENTUM:
        return False
    if NEAR_PEAK > 0:
        peak = max(p for _, p in coin.prices)
        if now_price < (NEAR_PEAK - 0.03 * relax) * peak:
            return False
    if ACCEL_MIN > 0:
        cut = slot - FLOW_SLOTS // 3
        recent = sum(s for t, b, s, _ in coin.trades if b and t >= cut)
        earlier = sum(s for t, b, s, _ in coin.trades if b and t < cut)
        if recent < ACCEL_MIN * max(earlier, 0.01):
            return False
    return True


def sell_orders(state, slot, budget):
    orders = []
    for mint, holding in list(state.positions.items()):
        if len(orders) >= budget:
            break
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price <= 0 or holding.token_amount <= 0:
            continue
        if mint not in entry_slot:
            entry_slot[mint] = slot
            peak_price[mint] = price
        peak_price[mint] = max(peak_price.get(mint, price), price)
        entry_price = holding.cost_lamports / holding.token_amount
        if entry_price <= 0:
            continue
        gain = price / entry_price - 1.0
        peak_gain = peak_price[mint] / entry_price - 1.0
        held = slot - entry_slot[mint]
        coin = coins.get(mint)
        dead = flip = False
        if coin is not None and held >= 30:
            last_buy = max((t for t, b, _, _ in coin.trades if b), default=None)
            dead = DEAD_SLOTS > 0 and (last_buy is None or slot - last_buy >= DEAD_SLOTS)
            if FLIP_SLOTS > 0:
                rb = sum(s for t, b, s, _ in coin.trades if b and t >= slot - FLIP_SLOTS)
                rs = sum(s for t, b, s, _ in coin.trades if not b and t >= slot - FLIP_SLOTS)
                flip = rs > 0.3 and rs > 2.0 * rb
        if (
            gain >= TAKE_PROFIT
            or gain <= STOP_LOSS
            or (peak_gain >= TRAIL_ARM and price <= peak_price[mint] * (1 - TRAIL_DROP))
            or held >= MAX_HOLD_SLOTS
            or dead
            or flip
            or (curve is not None and curve.complete)
        ):
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            entry_slot.pop(mint, None)
            peak_price.pop(mint, None)
    return orders


def buy_orders(state, batch, budget):
    global bought_count, relax
    slot = batch["slot"]
    # the guardrail wants 20+ distinct coins: loosen up late if we are short
    elapsed = slot - first_slot if first_slot is not None else 0
    relax = 2 if elapsed > 60000 and bought_count < 20 else \
        1 if elapsed > 40000 and bought_count < 13 else 0
    caps = state.hello["caps"]
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if budget <= 0:
        return []
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    # only look at coins that traded in this batch, best flow first
    touched = []
    seen = set()
    for e in batch["events"]:
        if e["event"] == "TradeEvent" and e["mint"] not in seen:
            seen.add(e["mint"])
            touched.append(e["mint"])
    scored = []
    for mint in touched:
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.bought:
            continue
        if mint in state.positions:
            continue
        if coin.created_slot is None:
            continue
        age = slot - coin.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS * (1 + relax):
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL * (1 + 0.7 * relax):
            continue
        if not flow_ok(coin, slot):
            continue
        buy_sol = sum(s for _, b, s, _ in coin.trades if b)
        scored.append((buy_sol, mint))
    scored.sort(reverse=True)
    orders = []
    for _, mint in scored:
        if len(orders) >= min(budget, slots_free):
            break
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(STAKE_SOL * SOL))
        if amount < int(MIN_STAKE_SOL * SOL):
            continue
        if free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        coins[mint].bought = True
        bought_count += 1
        free -= amount + tx
    # optional top-up: a position already green with flow still coming in
    if ADDON_MAX_COST_SOL > 0:
        for mint, holding in list(state.positions.items()):
            if len(orders) >= budget:
                break
            curve = state.curves.get(mint)
            coin = coins.get(mint)
            if curve is None or coin is None or curve.complete:
                continue
            if holding.cost_lamports >= int(ADDON_MAX_COST_SOL * SOL):
                continue
            price = price_of(curve)
            if price <= 0 or holding.token_amount <= 0:
                continue
            if price / (holding.cost_lamports / holding.token_amount) - 1.0 < 0.04:
                continue
            if not flow_ok(coin, slot):
                continue
            amount = min(state.max_buy_lamports(mint), int(STAKE_SOL * SOL),
                         int(ADDON_MAX_COST_SOL * SOL) - holding.cost_lamports)
            if amount < int(MIN_STAKE_SOL * SOL) or free < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            free -= amount + tx
    return orders


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = batch["slot"]
    note_events(batch)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = sell_orders(state, batch["slot"], budget)
    orders += buy_orders(state, batch, budget - len(orders))
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

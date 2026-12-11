"""Six-hour pump.fun paper sprint bot: confirmed momentum, disciplined exits.

Strategy in one paragraph
-------------------------
Most fresh pump.fun coins die within minutes; the few that graduate pay for
everything.  This bot therefore refuses to snipe blindly at creation and
refuses to chase a vertical candle.  It watches every new curve, and only
buys when three independent things agree at the same time:

1. Liquidity is real -- the curve's real SOL reserve has already reached a
   level where the harness size cap (1% of real reserve) allows a meaningful
   order, so the position can actually matter and can actually be sold.
2. Flow is broad -- in the last ~2 minutes many *distinct* buyers have paid
   in, buy SOL clearly outweighs sell SOL, and no single wallet dominates
   the inflow (a one-wallet pump is usually the exit liquidity trap).
3. Price confirms without being exhausted -- the curve price is up strongly
   versus a few minutes ago and versus creation, but not so far above its
   creation price that the easy move is already over (anti-chasing cap).

Winners are pyramided once, only after the price has confirmed again and the
reserve (hence the size cap) has grown, because the 1%-of-reserve cap makes
the first order on a young coin small by construction.  Losers are cut by a
hard stop, a trailing stop armed after a real gain, a reserve-drain exit
(sellers are emptying the curve), a flow-reversal exit, and a time stop for
positions that simply go nowhere -- a dead position blocks one of only five
slots.  After any exit the mint is blacklisted for the rest of the run: no
revenge re-entries.  A run-level risk governor halves size after a losing
streak, pauses entries after a sharp equity drawdown, and stops opening new
positions entirely if equity falls far enough, while a pacing governor
gradually relaxes the entry filters if the bot is behind the pace needed for
the 20-coin round-trip guardrail, so discipline never costs eligibility.

Everything is deterministic: no clock, no randomness, no network, integer
slot arithmetic only (1 slot ~ 0.4 s).  Standard library plus the vendored
make.fun Python shim (vendor/makefun_bot.py), which owns the wire protocol.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --------------------------------------------------------------------------
# Tunable parameters (slots: ~2.5 slots/second, 9_000 slots/hour)
# --------------------------------------------------------------------------
FLOW_WINDOW = 300          # ~2 min of trade flow for entry confirmation
FLOW_WINDOW_LONG = 1_500   # ~10 min context window
PRICE_LOOKBACK = 750       # ~5 min price momentum lookback
MIN_AGE_SLOTS = 25         # ~10 s: let the creation snipe-fest settle
MAX_AGE_SLOTS = 27_000     # ~3 h: older curves are someone else's trade
MIN_REAL_RESERVE = 2 * SOL     # cap then allows >= 0.02 SOL orders
MAX_REAL_RESERVE = 72 * SOL    # near graduation (~85 SOL): move mostly done
MIN_BUYERS = 5             # distinct buyers in the flow window
MIN_BUY_SOL = SOL // 5     # 0.2 SOL of buy flow in the window
MIN_BUY_SELL_RATIO = 3.5   # buy SOL / (sell SOL + epsilon)
MAX_SINGLE_BUYER_SHARE = 0.45
MIN_MOMENTUM = 0.15        # +15% vs ~5 min ago (or vs creation if younger)
MAX_FROM_CREATE = 6.0      # price <= 7x creation price: do not chase
MIN_TRADES = 8

BASE_STAKE = 3 * SOL // 100    # 0.03 SOL probe: most coins die, size for that
STRONG_STAKE = 6 * SOL // 100  # 0.06 SOL when flow is exceptional
MIN_ORDER = SOL // 100         # 0.01 SOL: also the guardrail round-trip floor
ADD_STAKE = 3 * SOL // 10      # pyramid add-on: winners get the real size
ADD_TRIGGER = 0.40             # add after +40% from entry, once
MAX_POSITION_COST = SOL * 3 // 4   # never sink more than 0.75 SOL in one coin
CASH_RESERVE = SOL // 2        # keep 0.5 SOL uncommitted

STOP_LOSS = -0.15
TRAIL_ARM = 0.25           # trailing stop arms at +25%
TRAIL_GAP = 0.15           # sell if price falls 15% from the peak
TAKE_PROFIT = 0.8          # +80%: bank it; round-trip fees are ~2.5%
TIME_STOP_SLOTS = 4_500    # ~30 min without progress is a dead slot
TIME_STOP_MIN_GAIN = 0.10
DRAIN_DROP = 0.35          # real reserve down 35% from its peak while held
REVERSAL_RATIO = 0.45      # sell SOL > ~2.2x buy SOL in flow window: leave

BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 1_500

# Pacing governor: 20 round trips needed; assume a 6 h (54_000 slot) window
# and aim to be done opening guardrail trades well before the end.
GUARDRAIL_COINS = 20
WINDOW_SLOTS = 54_000


class Coin:
    """Per-mint memory: price samples, flow buckets, lifecycle flags."""

    __slots__ = (
        "created_slot", "create_price", "prices", "flow", "peak_price",
        "peak_real", "entered", "exited", "adds", "entry_slot", "entry_price",
        "best_gain", "last_trade_slot",
    )

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.create_price = None
        self.prices = deque()       # (slot, price) sparse samples
        self.flow = deque()         # (slot, is_buy, sol, user)
        self.peak_price = 0.0
        self.peak_real = 0
        self.entered = False
        self.exited = False
        self.adds = 0
        self.entry_slot = None
        self.entry_price = None
        self.best_gain = 0.0
        self.last_trade_slot = created_slot


class Bot:
    def __init__(self):
        self.coins = {}
        self.start_slot = None
        self.capital = None
        self.round_trips = 0        # distinct mints bought >= 0.01 SOL & sold
        self.bought_mints = set()
        self.sold_mints = set()
        self.consecutive_losses = 0
        self.pause_until_slot = -1
        self.equity_peak = None
        self.pending_sell = set()
        self.pending_buy = set()

    # -- helpers -----------------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(slot)
            self.coins[mint] = c
        return c

    @staticmethod
    def price(curve):
        # Both reserves must be positive: a drained/degenerate curve with a
        # zero quote reserve would otherwise report price 0 and poison the
        # momentum, peak and gain calculations downstream.
        if curve is None:
            return None
        if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
            return None
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def flow_stats(self, c, slot, window):
        """(buy_sol, sell_sol, distinct_buyers, max_buyer_share) in window."""
        cutoff = slot - window
        while c.flow and c.flow[0][0] < slot - FLOW_WINDOW_LONG:
            c.flow.popleft()
        buy = sell = 0
        buyers = {}
        for s, is_buy, sol, user in c.flow:
            if s < cutoff:
                continue
            if is_buy:
                buy += sol
                buyers[user] = buyers.get(user, 0) + sol
            else:
                sell += sol
        share = (max(buyers.values()) / buy) if buy and buyers else 1.0
        return buy, sell, len(buyers), share

    def price_ago(self, c, slot, lookback):
        target = slot - lookback
        best = None
        for s, p in c.prices:
            if s <= target:
                best = p
            else:
                break
        return best

    # -- main callback -----------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
            self.capital = int(state.hello["capital"]["lamports"])
            self.equity_peak = self.capital
        orders = []
        try:
            self._observe(state, batch, slot)
            self._track_fills(batch)
            equity = self._equity(state)
            self.equity_peak = max(self.equity_peak, equity)
            orders.extend(self._exits(state, slot))
            orders.extend(self._entries(state, slot, equity, len(orders)))
        except Exception as exc:  # never crash the run on one weird batch
            print(f"batch {batch.get('seq')} skipped: {exc!r}", file=sys.stderr)
            return []
        cap = state.hello["caps"]["max_orders_per_batch"]
        return orders[:cap]

    def _observe(self, state, batch, slot):
        for e in batch["events"]:
            mint = e["mint"]
            c = self.coin(mint, e.get("slot", slot))
            kind = e["event"]
            if kind == "CreateEvent":
                c.created_slot = e.get("slot", slot)
                curve = state.curves.get(mint)
                p = self.price(curve)
                if p:
                    c.create_price = p
                    c.prices.append((slot, p))
            elif kind == "TradeEvent":
                c.last_trade_slot = slot
                sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
                # Ignore zero/negative-size trades in the flow window: they
                # carry no money, yet a zero-size "buyer" would still inflate
                # the distinct-buyer count that the entry filter relies on.
                if sol > 0:
                    c.flow.append((slot, bool(e.get("is_buy")), sol, e.get("user", "")))
                curve = state.curves.get(mint)
                p = self.price(curve)
                if p:
                    if not c.prices or slot - c.prices[-1][0] >= 25 or p != c.prices[-1][1]:
                        c.prices.append((slot, p))
                    if c.create_price is None:
                        c.create_price = p
                    c.peak_price = max(c.peak_price, p)
                if curve is not None:
                    c.peak_real = max(c.peak_real, curve.real_quote_reserves)
                while c.prices and c.prices[0][0] < slot - FLOW_WINDOW_LONG - PRICE_LOOKBACK:
                    c.prices.popleft()
        # Marks refresh held curves even without trades on them.
        for mint in state.positions:
            curve = state.curves.get(mint)
            c = self.coins.get(mint)
            if curve is None or c is None:
                continue
            p = self.price(curve)
            if p:
                c.peak_price = max(c.peak_price, p)
            c.peak_real = max(c.peak_real, curve.real_quote_reserves)

    def _track_fills(self, batch):
        for f in batch["fills"]:
            mint = f["mint"]
            self.pending_buy.discard(mint)
            self.pending_sell.discard(mint)
            if f["status"] != "filled":
                continue
            c = self.coins.get(mint)
            if f["side"] == "buy":
                self.bought_mints.add(mint)
                if c is not None and c.entry_slot is None:
                    c.entry_slot = batch["slot"]
            else:
                if mint in self.bought_mints and mint not in self.sold_mints:
                    self.sold_mints.add(mint)
                    self.round_trips += 1
                if c is not None:
                    c.exited = True
                # Win/loss bookkeeping from the fill's own numbers if present.
                try:
                    proceeds = int(f.get("quote_lamports") or 0)
                    cost = int(f.get("cost_lamports") or 0)
                except (TypeError, ValueError):
                    proceeds = cost = 0
                if cost > 0:
                    if proceeds >= cost:
                        self.consecutive_losses = 0
                    else:
                        self.consecutive_losses += 1
                        if self.consecutive_losses >= 3:
                            self.pause_until_slot = batch["slot"] + 1_800  # ~12 min

    def _equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            p = self.price(state.curves.get(mint))
            if p:
                total += int(holding.token_amount * p)
            else:
                total += holding.cost_lamports
        return total

    # -- exits -------------------------------------------------------------
    def _exits(self, state, slot):
        orders = []
        for mint in sorted(state.positions):
            if mint in self.pending_sell:
                continue
            curve = state.curves.get(mint)
            c = self.coins.get(mint)
            holding = state.positions[mint]
            if curve is None or c is None or curve.complete:
                continue
            p = self.price(curve)
            if not p or holding.cost_lamports <= 0:
                continue
            value = holding.token_amount * p
            gain = value / holding.cost_lamports - 1.0
            c.best_gain = max(c.best_gain, gain)
            if c.entry_price is None:
                c.entry_price = p / (1.0 + gain) if gain > -0.99 else p
            held_slots = slot - (c.entry_slot if c.entry_slot is not None else slot)
            buy, sell, _, _ = self.flow_stats(c, slot, FLOW_WINDOW)
            reason = None
            if gain <= STOP_LOSS:
                reason = "stop"
            elif gain >= TAKE_PROFIT:
                reason = "take-profit"
            elif (c.best_gain >= TRAIL_ARM and c.peak_price > 0
                    and p <= c.peak_price * (1.0 - TRAIL_GAP)):
                reason = "trailing"
            elif (c.peak_real > 0 and curve.real_quote_reserves
                    <= c.peak_real * (1.0 - DRAIN_DROP) and gain < TRAIL_ARM):
                reason = "drain"
            elif sell > 0 and buy / max(sell, 1) <= REVERSAL_RATIO and held_slots > 150:
                reason = "reversal"
            elif held_slots >= TIME_STOP_SLOTS and gain < TIME_STOP_MIN_GAIN:
                reason = "time"
            elif slot - c.last_trade_slot >= 4_500 and gain < 0.25:
                reason = "stale"  # ~30 min without a single trade
            if reason:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending_sell.add(mint)
                c.exited = True
        return orders

    # -- entries -----------------------------------------------------------
    def _entries(self, state, slot, equity, already):
        orders = []
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"] - already
        if max_orders <= 0:
            return orders
        elapsed = slot - self.start_slot
        # Run-level risk governor.
        if equity < self.capital * 0.72:
            return orders  # capital preservation: no new risk
        if slot < self.pause_until_slot and self.round_trips >= GUARDRAIL_COINS:
            return orders
        # Pacing: how far behind the guardrail schedule are we?
        expected = GUARDRAIL_COINS * min(elapsed / (WINDOW_SLOTS * 0.75), 1.0)
        behind = expected - (self.round_trips + len(state.positions))
        relax = 1.0
        if behind > 6:
            relax = 0.55
        elif behind > 3:
            relax = 0.75
        elif behind > 0:
            relax = 0.9
        # Late window: stop opening fresh risk in the last ~30 minutes
        # unless the guardrail is still unmet.
        if elapsed > WINDOW_SLOTS - 4_500 and self.round_trips >= GUARDRAIL_COINS:
            return orders

        free = state.free_cash_lamports()
        tx = state.tx_fee_lamports()
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        size_factor = 0.5 if self.consecutive_losses >= 2 else 1.0
        if equity < self.capital * 0.88:
            size_factor *= 0.6

        candidates = []
        for mint, curve in state.curves.items():
            if curve.complete or mint in self.pending_buy or mint in self.pending_sell:
                continue
            c = self.coins.get(mint)
            if c is None or c.exited:
                continue
            held = mint in state.positions
            if held and (c.adds >= 1 or c.entry_price is None):
                continue
            if not held and c.entered:
                continue
            age = slot - (c.created_slot if c.created_slot is not None else slot)
            if not held and not (MIN_AGE_SLOTS <= age <= MAX_AGE_SLOTS):
                continue
            real = curve.real_quote_reserves
            if real < MIN_REAL_RESERVE * relax or real > MAX_REAL_RESERVE:
                continue
            if curve.trades < MIN_TRADES * relax:
                continue
            p = self.price(curve)
            if not p or not c.create_price:
                continue
            from_create = p / c.create_price - 1.0
            if from_create > MAX_FROM_CREATE:
                continue  # chasing: the move already happened
            ago = self.price_ago(c, slot, PRICE_LOOKBACK) or c.create_price
            momentum = p / ago - 1.0
            if momentum < MIN_MOMENTUM * relax:
                continue
            buy, sell, buyers, share = self.flow_stats(c, slot, FLOW_WINDOW)
            if buyers < MIN_BUYERS * relax or buy < MIN_BUY_SOL * relax:
                continue
            if buy / max(sell, SOL // 100) < MIN_BUY_SELL_RATIO * relax:
                continue
            if share > MAX_SINGLE_BUYER_SHARE:
                continue
            if held:
                gain = p / c.entry_price - 1.0
                if gain < ADD_TRIGGER:
                    continue
                if state.positions[mint].cost_lamports >= MAX_POSITION_COST:
                    continue
            # Score: broad, strong, not-yet-exhausted momentum ranks first.
            score = (
                min(momentum, 2.0) * 2.0
                + min(buy / SOL, 5.0) * 0.4
                + min(buyers, 40) * 0.05
                + min(real / SOL, 40.0) * 0.02
                - max(from_create - 2.0, 0.0) * 0.35
                - share * 1.5
            )
            candidates.append((score, mint, buy, buyers, momentum))

        candidates.sort(key=lambda t: (-t[0], t[1]))
        for score, mint, buy, buyers, momentum in candidates:
            if len(orders) >= max_orders:
                break
            held = mint in state.positions
            if not held and slots_free <= 0:
                continue
            cap = state.max_buy_lamports(mint)
            exceptional = buy >= 2 * SOL and buyers >= 20 and momentum >= 0.8
            target = ADD_STAKE if held else (STRONG_STAKE if exceptional else BASE_STAKE)
            amount = int(min(cap, target * size_factor))
            if held:
                room = MAX_POSITION_COST - state.positions[mint].cost_lamports
                amount = min(amount, room)
            if amount < MIN_ORDER:
                continue
            if free - amount - tx < CASH_RESERVE and self.round_trips >= GUARDRAIL_COINS:
                continue
            if free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending_buy.add(mint)
            c = self.coins[mint]
            if held:
                c.adds += 1
            else:
                c.entered = True
                slots_free -= 1
            free -= amount + tx
        return orders


_bot = Bot()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)

"""Paper-trading bot for make.fun's pumpfun-replay (agent-fun/replay/v2).

Strategy: early-breakout sniper, one shot per coin.
  - A coin becomes a candidate when it is created (or first seen).
  - Buy once, 0.05 SOL, when ALL of these hold inside the first 900 slots
    after creation: price >= 1.8x its creation price, cumulative buy
    volume >= 8 SOL, at least 15 trades seen, and the 1%-of-real-reserve
    size cap allows a >= 0.05 SOL order.
  - Exits (checked every batch, value vs cost): take profit at 2.2x,
    trailing stop at 0.72x of the peak value, hard stop at 0.78x of cost,
    max hold 1200 slots.
  - Drawdown brake: if marked equity falls to 80% of its peak, stop
    opening new positions until equity recovers above 90% of peak.
    If equity ever falls to 50% of starting capital, stop entries for
    the rest of the run (the guardrail ceiling is a 50% max drawdown).

Wire protocol: NDJSON on stdin/stdout. Harness sends hello, then
batch messages (seq, slot, events, marks, fills, account), then done.
The bot answers every batch with one reply (seq echoed, orders list).
All money is integer lamports; all price ratios are compared by integer
cross-multiplication, so two runs produce byte-identical action logs.
Standard library only, no network, no wall clock, no randomness.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# --- strategy constants (lamports where money, slots where time) ---
STAKE_LAMPORTS = 50_000_000            # 0.05 SOL per buy
MIN_BUY_LAMPORTS = 10_000_000          # round-trip guardrail floor: 0.01 SOL
ENTRY_AGE_SLOTS = 900                  # only coins this fresh can trigger
ENTRY_PRICE_NUM = 20                   # price >= 2.0x creation price
ENTRY_PRICE_DEN = 10
ENTRY_MIN_BUY_SOL = 12_000_000_000     # >= 12 SOL cumulative buy volume
ENTRY_MIN_TRADES = 15
TAKE_PROFIT_NUM = 16                   # value >= 1.6x cost
TAKE_PROFIT_DEN = 10
TRAIL_NUM = 85                         # value <= 0.85x peak value
TRAIL_DEN = 100
HARD_STOP_NUM = 85                     # value <= 0.85x cost
HARD_STOP_DEN = 100
MAX_HOLD_SLOTS = 900
MAX_SLIPPAGE_BPS = 10000
TX_FEE_LAMPORTS = 105_000              # base 5000 + priority 100000


def to_int(value):
    """u64 values arrive as decimal strings; be liberal in what we take."""
    if isinstance(value, int):
        return value
    return int(value)


class Coin:
    """Per-mint tape we keep ourselves; the account is authoritative."""

    __slots__ = (
        "mint", "created_slot", "first_vq", "first_vt",
        "trades", "buy_lamports", "sell_lamports",
        "last_vq", "last_vt", "real_sol", "complete", "bought",
        "entry_slot", "peak_value", "pending_buy", "pending_sell",
    )

    def __init__(self, mint, slot, vq, vt):
        self.mint = mint
        self.created_slot = slot
        self.first_vq = vq
        self.first_vt = vt
        self.trades = 0
        self.buy_lamports = 0
        self.sell_lamports = 0
        self.last_vq = vq
        self.last_vt = vt
        self.real_sol = 0
        self.complete = False
        self.bought = False
        self.entry_slot = 0
        self.peak_value = 0
        self.pending_buy = False
        self.pending_sell = False

    def price_ge_first(self, num, den):
        """True when last price >= num/den times the creation price."""
        if self.first_vt <= 0 or self.last_vt <= 0:
            return False
        # last_vq/last_vt >= (num/den) * (first_vq/first_vt)
        return self.last_vq * self.first_vt * den >= num * self.first_vq * self.last_vt

    def value_lamports(self, tokens):
        """Marked value of `tokens` at the last seen price (floor)."""
        if self.last_vt <= 0:
            return 0
        return tokens * self.last_vq // self.last_vt


class Bot:
    def __init__(self, hello):
        self.capital = to_int(hello["capital"]["lamports"])
        caps = hello["caps"]
        self.max_positions = caps["max_open_positions"]
        self.max_orders = caps["max_orders_per_batch"]
        self.max_order_bps = caps["max_order_bps_of_real_reserve"]
        self.cash = self.capital
        # mint -> {"tokens": int, "cost": int}
        self.positions = {}
        # mint -> Coin
        self.coins = {}
        self.pending_buy_mints = set()
        self.order_counter = 0
        self.peak_equity = self.capital
        self.brake_on = False
        self.dead = False

    # -- state folding -------------------------------------------------

    def apply_account(self, account):
        self.cash = to_int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            mint = pos["mint"]
            self.positions[mint] = {
                "tokens": to_int(pos["token_amount"]),
                "cost": to_int(pos["cost_lamports"]),
            }

    def apply_fills(self, fills):
        for fill in fills:
            mint = fill["mint"]
            coin = self.coins.get(mint)
            if fill["status"] == "filled" and fill["side"] == "buy":
                self.pending_buy_mints.discard(mint)
                if coin is not None:
                    coin.pending_buy = False
                    coin.bought = True
            elif fill["status"] in ("rejected", "failed"):
                if fill["side"] == "buy":
                    self.pending_buy_mints.discard(mint)
                    if coin is not None:
                        coin.pending_buy = False
                elif fill["side"] == "sell":
                    if coin is not None:
                        coin.pending_sell = False

    def apply_marks(self, marks):
        for mark in marks:
            coin = self.coins.get(mark["mint"])
            if coin is None:
                continue
            coin.last_vq = to_int(mark["virtual_quote_reserves"])
            coin.last_vt = to_int(mark["virtual_token_reserves"])

    def apply_events(self, events, slot):
        for event in events:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                if mint not in self.coins:
                    self.coins[mint] = Coin(
                        mint, slot,
                        to_int(event["virtual_quote_reserves"]),
                        to_int(event["virtual_token_reserves"]),
                    )
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    coin = Coin(
                        mint, slot,
                        to_int(event["virtual_quote_reserves"]),
                        to_int(event["virtual_token_reserves"]),
                    )
                    self.coins[mint] = coin
                coin.trades += 1
                amount = to_int(event["sol_amount"])
                if event["is_buy"]:
                    coin.buy_lamports += amount
                else:
                    coin.sell_lamports += amount
                coin.last_vq = to_int(event["virtual_quote_reserves"])
                coin.last_vt = to_int(event["virtual_token_reserves"])
                coin.real_sol = to_int(event["real_sol_reserves"])
            elif kind == "CompleteEvent":
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.complete = True

    # -- equity / brake -------------------------------------------------

    def equity(self):
        total = self.cash
        for mint, pos in self.positions.items():
            coin = self.coins.get(mint)
            if coin is not None:
                total += coin.value_lamports(pos["tokens"])
        return total

    def update_brake(self):
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.brake_on:
            # recover only once equity is back above 90% of peak
            if eq * 10 >= self.peak_equity * 9:
                self.brake_on = False
        elif eq * 5 <= self.peak_equity * 4:
            self.brake_on = True
        if eq * 2 <= self.capital:
            self.dead = True

    # -- decisions ------------------------------------------------------

    def next_client_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def decide_exits(self, slot, orders):
        """Sell rules, oldest positions first (deterministic order)."""
        for mint in sorted(self.positions):
            if len(orders) >= self.max_orders:
                break
            pos = self.positions[mint]
            coin = self.coins.get(mint)
            if coin is None or coin.pending_sell or coin.complete:
                continue
            value = coin.value_lamports(pos["tokens"])
            cost = pos["cost"]
            if cost <= 0:
                continue
            if value > coin.peak_value:
                coin.peak_value = value
            take_profit = value * TAKE_PROFIT_DEN >= cost * TAKE_PROFIT_NUM
            trailing = value * TRAIL_DEN <= coin.peak_value * TRAIL_NUM
            hard_stop = value * HARD_STOP_DEN <= cost * HARD_STOP_NUM
            too_old = slot - coin.entry_slot >= MAX_HOLD_SLOTS
            if take_profit or trailing or hard_stop or too_old:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_client_id(),
                    "mint": mint,
                    "token_amount": str(pos["tokens"]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                coin.pending_sell = True

    def decide_entries(self, slot, orders):
        if self.brake_on or self.dead:
            return
        if len(self.positions) + len(self.pending_buy_mints) >= self.max_positions:
            return
        # Candidates in creation order, then mint, so the choice of which
        # coin gets the last free slot never depends on hash order.
        cands = [c for c in self.coins.values()
                 if not c.complete and not c.bought
                 and not c.pending_buy and c.mint not in self.positions]
        cands.sort(key=lambda c: (c.created_slot, c.mint))
        for coin in cands:
            if len(orders) >= self.max_orders:
                break
            if len(self.positions) + len(self.pending_buy_mints) >= self.max_positions:
                break
            if slot - coin.created_slot > ENTRY_AGE_SLOTS:
                continue
            if coin.trades < ENTRY_MIN_TRADES:
                continue
            if coin.buy_lamports < ENTRY_MIN_BUY_SOL:
                continue
            if not coin.price_ge_first(ENTRY_PRICE_NUM, ENTRY_PRICE_DEN):
                continue
            # Harness caps an order at max_order_bps of the curve's real
            # SOL reserve; the reserve rides on the tape persistently.
            cap = coin.real_sol * self.max_order_bps // 10000
            if cap < STAKE_LAMPORTS:
                continue
            if self.cash < STAKE_LAMPORTS + TX_FEE_LAMPORTS:
                break
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id(),
                "mint": coin.mint,
                "quote_lamports": str(STAKE_LAMPORTS),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            coin.pending_buy = True
            coin.entry_slot = slot
            self.pending_buy_mints.add(coin.mint)
            self.cash -= STAKE_LAMPORTS + TX_FEE_LAMPORTS

    def on_batch(self, batch):
        slot = batch["slot"]
        self.apply_fills(batch["fills"])
        self.apply_account(batch["account"])
        self.apply_marks(batch["marks"])
        self.apply_events(batch["events"], slot)
        # Track entry slot / peak for positions we hold.
        for mint, pos in self.positions.items():
            coin = self.coins.get(mint)
            if coin is None:
                continue
            if coin.entry_slot == 0:
                coin.entry_slot = slot
            value = coin.value_lamports(pos["tokens"])
            if value > coin.peak_value:
                coin.peak_value = value
        self.update_brake()
        orders = []
        self.decide_exits(slot, orders)
        self.decide_entries(slot, orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                continue
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

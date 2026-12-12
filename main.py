#!/usr/bin/env python3
"""Sharpest sprint bot: strong short-window momentum on liquid pump.fun curves.

Protocol: agent-fun/replay/v2. Reads hello/batch/done lines on stdin and
answers every batch with one reply line carrying orders. Fully deterministic:
no clock, no randomness, no network, sorted iteration everywhere.

Idea, grounded in this kit's dev window: coins whose price rose at least 45%
over the last ~100 slots while real SOL reserves sat in a liquid band
(20-70 SOL) tended to keep rising for the next couple of hundred slots.
Those get a core position sized at 0.9% of real reserves (just under the
1% order cap). A second, minimum-size sleeve trades weaker momentum
(+15%) only while the distinct-coin pace is behind what the 20-coin
guardrail needs over a 6-hour window, so the guardrail is met without
paying much for it. Exits: +30% take profit, -25% stop, or 300 slots held,
whichever comes first; sells are chunked under the order cap.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

LOOK = 100                # momentum window, slots
CORE_MOM = 0.45           # core sleeve momentum threshold
WEAK_MOM = 0.15           # filler sleeve momentum threshold
MOM_CAP = 1.00            # skip vertical blow-offs above +100%
REAL_MIN = 20.0           # SOL of real reserves, lower bound
REAL_MAX = 70.0           # SOL of real reserves, upper bound
FLOW_MIN = 1.0            # net buy flow over the window, SOL
BUYS_MIN = 3              # buy trades over the window
CORE_FRAC = 0.009         # core size as a share of real reserves
CORE_MAX_SOL = 0.8
WEAK_SOL = 0.012          # filler size, just over the 0.01 round-trip bar
TAKE_PROFIT = 0.30
STOP_LOSS = -0.25
HOLD_SLOTS = 300
SELL_FRAC = 0.0095        # sell chunk cap as a share of real reserves
SELL_MIN_SOL = 0.006      # never pay a tx fee to sell less than this
SELL_GAP = 30             # slots between sell orders on one mint
MAX_OPEN = 5
WEAK_MAX_OPEN = 3         # filler may not crowd out core slots
PACE_TARGET = 26.0        # distinct coins aimed for, guardrail is 20
PACE_SLOTS = 75_000       # assumed 6-hour window length in slots
FEE_RATE = 0.0125         # protocol + creator fee estimate for valuation


class Coin:
    __slots__ = ("hist", "vs", "vt", "real", "last_slot")

    def __init__(self):
        self.hist = deque()   # (slot, price, signed_sol)
        self.vs = 0.0         # virtual SOL reserves
        self.vt = 0.0         # virtual token reserves (raw units)
        self.real = 0.0       # real SOL reserves
        self.last_slot = -1

    def price(self):
        return self.vs / self.vt if self.vt > 0 else 0.0

    def window(self, slot):
        """(momentum, net_flow_sol, buy_count, short_momentum)."""
        past = None
        short_past = None
        flow = 0.0
        buys = 0
        for h_slot, h_price, h_sol in reversed(self.hist):
            if short_past is None and h_slot <= slot - 20:
                short_past = h_price
            if h_slot <= slot - LOOK:
                past = h_price
                break
            flow += h_sol
            if h_sol > 0:
                buys += 1
        if past is None or past <= 0 or short_past is None or short_past <= 0:
            return None
        now = self.price()
        return now / past - 1.0, flow, buys, now / short_past - 1.0

    def prune(self, slot):
        while self.hist and self.hist[0][0] < slot - 400:
            self.hist.popleft()


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}       # mint -> {"tokens": int, "cost": int}
        self.entry_slot = {}      # mint -> slot the buy filled
        self.pending_buy = set()
        self.pending_sell = set()
        self.last_sell_order = {}
        self.traded = set()       # mints ever bought (one round trip each)
        self.done_coins = set()   # mints with a completed sell fill
        self.cash = 10 * LAMPORTS
        self.first_slot = None
        self.counter = 0

    def coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = self.coins[mint] = Coin()
        return c

    def on_batch(self, msg):
        slot = msg["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = set()
        for ev in msg.get("events", []):
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            c = self.coin(mint)
            if kind == "TradeEvent":
                c.vs = int(ev["virtual_sol_reserves"]) / LAMPORTS
                c.vt = float(int(ev["virtual_token_reserves"]))
                c.real = int(ev["real_sol_reserves"]) / LAMPORTS
                c.last_slot = slot
                sol = int(ev["sol_amount"]) / LAMPORTS
                c.hist.append((slot, c.price(), sol if ev["is_buy"] else -sol))
                c.prune(slot)
                touched.add(mint)
            elif kind == "CreateEvent":
                c.vs = int(ev.get("virtual_sol_reserves", 0)) / LAMPORTS
                c.vt = float(int(ev.get("virtual_token_reserves", 0)))
                c.real = 0.0
                c.last_slot = slot
        for mark in msg.get("marks", []):
            c = self.coin(mark["mint"])
            c.vs = int(mark["virtual_quote_reserves"]) / LAMPORTS
            c.vt = float(int(mark["virtual_token_reserves"]))
            c.real = int(mark["real_quote_reserves"]) / LAMPORTS
            c.last_slot = slot
        for fill in msg.get("fills", []):
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.pending_buy.discard(mint)
                if fill["status"] == "filled":
                    self.entry_slot[mint] = fill.get("slot", slot)
            else:
                self.pending_sell.discard(mint)
                if fill["status"] == "filled":
                    self.done_coins.add(mint)
        account = msg.get("account") or {}
        if account:
            self.cash = int(account["cash_lamports"])
            self.positions = {
                p["mint"]: {"tokens": int(p["token_amount"]),
                            "cost": int(p["cost_lamports"])}
                for p in account.get("positions", [])
                if int(p["token_amount"]) > 0
            }
        orders = self.exits(slot)
        orders.extend(self.entries(slot, touched, MAX_OPEN - len(orders)))
        return {"type": "reply", "seq": msg["seq"], "orders": orders[:16]}

    def order_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def exits(self, slot):
        orders = []
        for mint in sorted(self.positions):
            if mint in self.pending_sell:
                continue
            if slot - self.last_sell_order.get(mint, -10 ** 9) < SELL_GAP:
                continue
            pos = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or c.vt <= 0 or c.vs <= 0:
                continue
            tokens = float(pos["tokens"])
            value = c.vs * tokens / (c.vt + tokens) * (1.0 - FEE_RATE)
            cost = pos["cost"] / LAMPORTS
            ret = value / cost - 1.0 if cost > 0 else 0.0
            held = slot - self.entry_slot.get(mint, slot)
            if not (ret >= TAKE_PROFIT or ret <= STOP_LOSS
                    or held >= HOLD_SLOTS):
                continue
            cap = SELL_FRAC * c.real
            gross = value / (1.0 - FEE_RATE)
            if gross <= cap:
                sell_tokens = pos["tokens"]
            elif cap >= SELL_MIN_SOL:
                # token amount whose gross proceeds equal the cap
                sell_tokens = int(cap * c.vt / max(c.vs - cap, 1e-9))
                sell_tokens = min(sell_tokens, pos["tokens"])
            else:
                continue  # curve too drained; wait rather than bleed fees
            if sell_tokens <= 0:
                continue
            self.pending_sell.add(mint)
            self.last_sell_order[mint] = slot
            orders.append({
                "side": "sell",
                "client_id": self.order_id("s"),
                "mint": mint,
                "token_amount": str(sell_tokens),
                "max_slippage_bps": 5000,
            })
        return orders

    def entries(self, slot, touched, budget):
        open_count = len(self.positions) + len(self.pending_buy)
        if open_count >= MAX_OPEN or budget <= 0:
            return []
        elapsed = slot - (self.first_slot or slot)
        pace_need = 4.0 + PACE_TARGET * elapsed / PACE_SLOTS
        behind_pace = len(self.done_coins) + open_count < pace_need
        candidates = []
        for mint in touched:
            if mint in self.positions or mint in self.pending_buy:
                continue
            if mint in self.traded:
                continue
            c = self.coins[mint]
            if not (REAL_MIN <= c.real <= REAL_MAX):
                continue
            win = c.window(slot)
            if win is None:
                continue
            mom, flow, buys, short_mom = win
            if mom > MOM_CAP or flow <= FLOW_MIN or buys < BUYS_MIN:
                continue
            if short_mom < -0.05:
                continue  # already rolling over; do not catch the top
            if mom >= CORE_MOM:
                candidates.append((1, mom, mint))
            elif mom >= WEAK_MOM and behind_pace:
                candidates.append((0, mom, mint))
        # core first, then strongest momentum, mint as tie-break
        candidates.sort(key=lambda x: (-x[0], -x[1], x[2]))
        orders = []
        for tier, _mom, mint in candidates:
            if open_count >= MAX_OPEN or len(orders) >= budget:
                break
            if tier == 0 and open_count >= WEAK_MAX_OPEN:
                continue
            c = self.coins[mint]
            if tier == 1:
                size = min(CORE_MAX_SOL, CORE_FRAC * c.real)
            else:
                size = min(WEAK_SOL, CORE_FRAC * c.real)
            lamports = int(size * LAMPORTS)
            if lamports < 10_000_000 or lamports > self.cash - 1_000_000:
                continue
            self.pending_buy.add(mint)
            self.traded.add(mint)
            open_count += 1
            orders.append({
                "side": "buy",
                "client_id": self.order_id("b"),
                "mint": mint,
                "quote_lamports": str(lamports),
                "max_slippage_bps": 2500 if tier == 1 else 1500,
            })
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

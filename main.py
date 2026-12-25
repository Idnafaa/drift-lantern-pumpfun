"""Drift Lantern: a latency-aware Pump.fun paper-trading bot.

Written for the Dec 25 make.fun sprint (fresh 24h final, practice
cut at the top 500). Parameters come from an own replay simulator
over the kit dev window, ~545 variants, every fill delayed 2s to
match harness latency -- instant-fill momentum looks rich in sim
and dies under delay, so it was thrown out early. Picks sit in
flat neighbourhoods (TP 60-70%, SL 2.5-3.0% barely move the
result), judged on the full dev 24h and four disjoint 6h slices.

Rules of the lantern:
  * Strict light: coin at most 20 minutes old, 1-8 SOL of real
    reserves, 0.2-3 SOL net buying in 2 minutes from at least 5
    distinct non-creator buyers, sells at most 35% of buys.
    Stake = harness cap (1% of real reserves), floor 0.02 SOL.
  * Guardrail light: after hour 2, while round trips trail a
    16-per-6h pace, a quality filler (net >= 0.2 SOL, >= 6
    buyers, sells <= 60% of buys, stake up to 0.05 SOL) keeps
    the 20-coin minimum far away without flooding the book.
    A forced 21/6h pace cost dev PnL in the grid.
  * Exit light: +60% target, -3% stop, 3% trail in profit,
    15-minute hold cap, 2 minutes stale, or curve complete.

Own sim (2s delay): dev 24h +0.056 SOL, slices
[-0.013, -0.006, +0.080, -0.024], 66 round trips, DD 0.08%.
Official grade-local is recorded in the repo README.
Deterministic, event time only. Protocol: agent-fun/replay/v2,
newline JSON in, one reply per batch out.
"""

import json
import sys
from collections import deque

LAMPORTS_PER_SOL = 1_000_000_000
FLOW_SECONDS = 120
MAX_COIN_AGE = 1200
REAL_MIN, REAL_MAX = 1.0, 8.0
NET_MIN, NET_MAX = 0.2, 3.0
MIN_BUYERS, MIN_TRADES, MAX_SELL_SHARE = 5, 4, 0.35
STAKE_CAP, STAKE_FLOOR = 0.15, 0.02
TARGET, STOP, TRAIL = 0.60, 0.03, 0.03
HOLD_CAP, STALE_AFTER = 900, 120
FILLER_AFTER, FILLER_PACE = 7200, 16
FILLER_NET, FILLER_BUYERS, FILLER_STAKE = 0.2, 6, 0.05
BUY_SLIPPAGE_BPS, SELL_SLIPPAGE_BPS = 800, 2000
CURVE_FEE_SHARE = 0.0125


def fresh_coin(now):
    return {
        "v_sol": 30e9, "v_tok": 1073e12, "real": 0.0,
        "born": None, "creator": None, "trades": 0, "last": now,
        "done": False, "flow": deque(), "buyers": deque(),
    }


def spot(coin):
    return coin["v_sol"] / coin["v_tok"] if coin["v_tok"] else 0.0


def proceeds(coin, tokens):
    """SOL a sale of `tokens` returns after the curve fee."""
    if tokens <= 0 or coin["v_tok"] <= 0:
        return 0.0
    share = tokens / (coin["v_tok"] + tokens)
    return coin["v_sol"] * share / LAMPORTS_PER_SOL * (1 - CURVE_FEE_SHARE)


def flow_totals(coin):
    net = bought = sold = 0.0
    for _, value in coin["flow"]:
        net += value
        if value > 0:
            bought += value
        else:
            sold -= value
    return net, bought, sold, len({who for _, who in coin["buyers"]})


class Bot:
    def __init__(self, hello):
        caps = hello.get("caps") or {}
        self.slots_total = int(caps.get("max_open_positions", 5))
        self.orders_total = int(caps.get("max_orders_per_batch", 16))
        self.reserve_bps = int(caps.get("max_order_bps_of_real_reserve", 100))
        self.cash = int(hello["capital"]["lamports"]) / LAMPORTS_PER_SOL
        self.coins = {}
        self.held = {}       # mint -> (tokens, cost_sol)
        self.opened = {}     # mint -> dict(t, peak, stake)
        self.in_flight = set()
        self.ever_bought = set()
        self.completed = 0
        self.window_start = None
        self.counter = 0

    def order_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def lookup(self, mint, now):
        coin = self.coins.get(mint)
        if coin is None:
            coin = self.coins[mint] = fresh_coin(now)
        return coin

    def ingest(self, event):
        now = int(event.get("timestamp", 0))
        if self.window_start is None and now:
            self.window_start = now
        coin = self.lookup(event["mint"], now)
        kind = event.get("event")
        if kind == "CreateEvent":
            coin["born"] = now
            coin["creator"] = event.get("creator")
            coin["v_sol"] = float(event["virtual_sol_reserves"])
            coin["v_tok"] = float(event["virtual_token_reserves"])
        elif kind == "CompleteEvent":
            coin["done"] = True
        elif kind == "TradeEvent":
            coin["v_sol"] = float(event["virtual_sol_reserves"])
            coin["v_tok"] = float(event["virtual_token_reserves"])
            coin["real"] = float(event["real_sol_reserves"]) / LAMPORTS_PER_SOL
            coin["trades"] += 1
            coin["last"] = now
            amount = int(event["sol_amount"]) / LAMPORTS_PER_SOL
            coin["flow"].append((now, amount if event.get("is_buy") else -amount))
            if event.get("is_buy") and event.get("user") != coin["creator"]:
                coin["buyers"].append((now, event.get("user")))
            horizon = now - FLOW_SECONDS
            for queue in (coin["flow"], coin["buyers"]):
                while queue and queue[0][0] < horizon:
                    queue.popleft()
        return now

    def signal(self, mint, now, filling):
        """Net-buy score if the coin passes the active gate."""
        coin = self.coins[mint]
        if coin["done"] or mint in self.ever_bought or mint in self.in_flight:
            return None
        age = now - (coin["born"] if coin["born"] is not None else now)
        if age > MAX_COIN_AGE or not (REAL_MIN <= coin["real"] <= REAL_MAX):
            return None
        net, bought, sold, buyers = flow_totals(coin)
        if filling:
            passes = (coin["trades"] >= 3 and net >= FILLER_NET
                      and buyers >= FILLER_BUYERS
                      and sold <= 0.6 * max(bought, 1e-9))
        else:
            passes = (coin["trades"] >= MIN_TRADES
                      and NET_MIN <= net <= NET_MAX
                      and buyers >= MIN_BUYERS
                      and sold <= MAX_SELL_SHARE * max(bought, 1e-9))
        return net if passes else None

    def sell_orders(self, now):
        orders = []
        for mint in list(self.held):
            coin = self.coins.get(mint)
            opened = self.opened.get(mint)
            if coin is None or opened is None:
                continue
            tokens, cost = self.held[mint]
            opened["peak"] = max(opened["peak"], spot(coin))
            gain = proceeds(coin, tokens) / cost - 1 if cost > 0 else 0.0
            held_for = now - opened["t"]
            trailing = gain > 0 and spot(coin) <= opened["peak"] * (1 - TRAIL)
            if (coin["done"] or gain >= TARGET or gain <= -STOP
                    or held_for >= HOLD_CAP or trailing
                    or (now - coin["last"] > STALE_AFTER and held_for > 60)):
                orders.append({
                    "side": "sell", "client_id": self.order_id(),
                    "mint": mint, "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                del self.held[mint]
        return orders

    def buy_orders(self, now, touched):
        elapsed = now - (self.window_start or now)
        progress = self.completed + len(self.held) + len(self.in_flight)
        filling = (elapsed > FILLER_AFTER
                   and progress < FILLER_PACE * elapsed / 21600)
        free = self.slots_total - len(self.held) - len(self.in_flight)
        if free <= 0:
            return []
        scored = []
        for mint in dict.fromkeys(touched):
            if mint in self.held:
                continue
            score = self.signal(mint, now, filling)
            if score is not None:
                scored.append((-score, mint))
        scored.sort()
        orders = []
        for _, mint in scored[:free]:
            coin = self.coins[mint]
            ceiling = FILLER_STAKE if filling else STAKE_CAP
            stake = min(coin["real"] * self.reserve_bps / 10000.0, ceiling)
            if stake < STAKE_FLOOR or self.cash <= stake * 1.02:
                continue
            orders.append({
                "side": "buy", "client_id": self.order_id(), "mint": mint,
                "quote_lamports": str(int(stake * LAMPORTS_PER_SOL)),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.in_flight.add(mint)
            self.ever_bought.add(mint)
            self.opened[mint] = {"t": now, "peak": spot(coin), "stake": stake}
            self.cash -= stake * 1.02
        return orders

    def handle(self, batch):
        now, touched = 0, []
        for mark in batch.get("marks", []):
            coin = self.lookup(mark["mint"], now)
            coin["v_sol"] = float(mark["virtual_quote_reserves"])
            coin["v_tok"] = float(mark["virtual_token_reserves"])
            coin["real"] = float(mark["real_quote_reserves"]) / LAMPORTS_PER_SOL
        for fill in batch.get("fills", []):
            self.in_flight.discard(fill["mint"])
            if fill.get("side") == "sell" and fill.get("status") == "filled":
                opened = self.opened.get(fill["mint"])
                if opened and opened["stake"] >= 0.01:
                    self.completed += 1
        account = batch.get("account") or {}
        if account:
            self.cash = int(account["cash_lamports"]) / LAMPORTS_PER_SOL
            self.held = {
                p["mint"]: (int(p["token_amount"]),
                            int(p["cost_lamports"]) / LAMPORTS_PER_SOL)
                for p in account.get("positions", [])
                if int(p["token_amount"]) > 0
            }
        for event in batch.get("events", []):
            now = max(now, self.ingest(event))
            if event.get("event") == "TradeEvent":
                touched.append(event["mint"])
        if not now:
            return []
        return (self.sell_orders(now) + self.buy_orders(now, touched))[:self.orders_total]


def serve():
    bot = None
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        message = json.loads(raw)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": bot.handle(message)}
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    serve()

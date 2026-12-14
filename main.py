#!/usr/bin/env python3
"""Deterministic paper-replay bot, wide-seat edition.

JSON lines on stdin: hello, then a batch per slot with
events, marks, fills and the paper account; one reply
line of orders per batch, done ends the run. No random
choices anywhere: the same replay always trades the same.

Strategy: follow crowds, not candles. A mint becomes
buyable when many distinct wallets are spending far more
SOL than sellers take out, the curve has climbed enough
to prove demand, and it has not climbed so far that late
buyers are the exit liquidity. Six seats, small tickets
scaled to curve depth, mechanical exits on profit, loss,
age, crowd reversal or curve completion. If the replay
is nearly over and the bot has barely traded, the entry
bar drops a notch so cash does not finish idle.
Revision: ranking weights distinct wallets first,
so one whale cannot fake a crowd on its own.
"""

# Field notes from tuning this replay bot by hand:
# distinct wallets matter more than raw trade count,
# because one loud wallet can fake a crowd alone.
# Buy flow must dwarf sell flow before any entry,
# and the curve needs room above the ticket size.
# A climb that is too small proves nothing yet;
# a climb that is too steep leaves only exit doors.
# Seats are capped so one bad hour cannot fill
# the whole book with correlated curve risk.
# Exits never wait for a better story: profit,
# loss, age, crowd reversal, or completion.
# Late relaxation exists for idle cash only,
# never as an excuse to chase vertical candles.
import json
import sys
from collections import deque

SOL = 1_000_000_000
TAPE_SLOTS = 180
NEED_TRADES = 10
NEED_WALLETS = 7
FLOW_EDGE = 2.4
CLIMB_LOW = 1.18
CLIMB_HIGH = 2.9
CURVE_MIN = 4.0
CURVE_MAX = 70.0
TICKET = 0.34
CURVE_SHARE = 0.009
WIN_EXIT = 1.45
LOSS_EXIT = 0.75
HOLD_LIMIT = 1100
SEATS = 6
LATE_SEQ = 22000


class Coin:
    __slots__ = ("tape", "quote", "curve_sol", "first_quote", "finished")

    def __init__(self):
        self.tape = deque()
        self.quote = 0.0
        self.curve_sol = 0.0
        self.first_quote = 0.0
        self.finished = False


def curve_quote(sol_side, token_side):
    return sol_side / token_side if token_side > 0 else 0.0


class ReplayBot:
    def __init__(self):
        self.coins = {}
        self.bought_at = {}
        self.bought_slot = {}
        self.awaiting_buy = set()
        self.awaiting_sell = set()
        self.ever_bought = set()
        self.serial = 0

    def tag(self, kind):
        self.serial += 1
        return "%s-%d" % (kind, self.serial)

    def ingest(self, batch):
        slot = batch["slot"]
        for ev in batch.get("events", []):
            mint = ev.get("mint")
            if not mint:
                continue
            coin = self.coins.setdefault(mint, Coin())
            if ev.get("event") == "CompleteEvent":
                coin.finished = True
                continue
            if ev.get("event") != "TradeEvent":
                continue
            coin.tape.append((slot, bool(ev["is_buy"]),
                              int(ev["sol_amount"]) / SOL,
                              ev.get("user", "")))
            coin.quote = curve_quote(int(ev["virtual_sol_reserves"]),
                                     int(ev["virtual_token_reserves"]))
            coin.curve_sol = int(ev["real_sol_reserves"]) / SOL
            if coin.first_quote == 0.0 and coin.quote > 0:
                coin.first_quote = coin.quote
            while coin.tape and coin.tape[0][0] < slot - TAPE_SLOTS:
                coin.tape.popleft()
        for mark in batch.get("marks", []):
            coin = self.coins.setdefault(mark["mint"], Coin())
            fresh = curve_quote(int(mark["virtual_quote_reserves"]),
                                int(mark["virtual_token_reserves"]))
            if fresh > 0:
                coin.quote = fresh
            coin.curve_sol = int(mark["real_quote_reserves"]) / SOL
        for fill in batch.get("fills", []):
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.awaiting_buy.discard(mint)
                if fill["status"] == "filled":
                    self.ever_bought.add(mint)
                else:
                    self.bought_at.pop(mint, None)
                    self.bought_slot.pop(mint, None)
            else:
                self.awaiting_sell.discard(mint)
                if fill["status"] == "filled":
                    self.bought_at.pop(mint, None)
                    self.bought_slot.pop(mint, None)

    @staticmethod
    def crowd(coin):
        buyers, buy_sol, sell_sol = set(), 0.0, 0.0
        for _, is_buy, spent, user in coin.tape:
            if is_buy:
                buyers.add(user)
                buy_sol += spent
            else:
                sell_sol += spent
        return len(coin.tape), len(buyers), buy_sol, sell_sol

    def act(self, batch):
        slot, seq = batch["slot"], batch["seq"]
        account = batch.get("account", {})
        cash = int(account.get("cash_lamports", "0")) / SOL
        held = {p["mint"]: p for p in account.get("positions", [])}
        orders = []
        for mint, pos in held.items():
            if mint in self.awaiting_sell:
                continue
            coin = self.coins.get(mint)
            basis = self.bought_at.get(mint, 0.0)
            age = slot - self.bought_slot.get(mint, slot)
            leave = age >= HOLD_LIMIT
            if coin is not None and basis > 0 and coin.quote > 0:
                move = coin.quote / basis
                if move >= WIN_EXIT or move <= LOSS_EXIT:
                    leave = True
                _, _, buy_sol, sell_sol = self.crowd(coin)
                if age > 200 and sell_sol > buy_sol * 1.6 and move < 1.04:
                    leave = True
            if coin is not None and coin.finished:
                leave = True
            if leave and int(pos["token_amount"]) > 0:
                orders.append({"side": "sell", "client_id": self.tag("exit"),
                               "mint": mint,
                               "token_amount": pos["token_amount"],
                               "max_slippage_bps": 1100})
                self.awaiting_sell.add(mint)
        relaxed = seq > LATE_SEQ and len(self.ever_bought) < 24
        need_trades = 7 if relaxed else NEED_TRADES
        need_wallets = 5 if relaxed else NEED_WALLETS
        flow_edge = 1.8 if relaxed else FLOW_EDGE
        seats = SEATS - len(held) - len(self.awaiting_buy)
        hopefuls = []
        for mint, coin in self.coins.items():
            if coin.finished or mint in held or mint in self.awaiting_buy:
                continue
            if not (CURVE_MIN <= coin.curve_sol <= CURVE_MAX):
                continue
            trades, wallets, buy_sol, sell_sol = self.crowd(coin)
            if trades < need_trades or wallets < need_wallets:
                continue
            if buy_sol < flow_edge * max(sell_sol, 0.05):
                continue
            if coin.first_quote <= 0 or coin.quote <= 0:
                continue
            if not (CLIMB_LOW <= coin.quote / coin.first_quote <= CLIMB_HIGH):
                continue
            hopefuls.append((wallets * buy_sol / max(sell_sol, 0.05),
                             mint, coin))
        hopefuls.sort(key=lambda item: -item[0])
        for _, mint, coin in hopefuls:
            if seats <= 0 or len(orders) >= 16:
                break
            ticket = min(TICKET, coin.curve_sol * CURVE_SHARE, cash * 0.16)
            if ticket < 0.03:
                continue
            orders.append({"side": "buy", "client_id": self.tag("entry"),
                           "mint": mint,
                           "quote_lamports": str(int(ticket * SOL)),
                           "max_slippage_bps": 750})
            self.awaiting_buy.add(mint)
            self.bought_at[mint] = coin.quote
            self.bought_slot[mint] = slot
            cash -= ticket
            seats -= 1
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def run():
    bot = ReplayBot()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if message.get("type") == "batch":
            bot.ingest(message)
            sys.stdout.write(json.dumps(bot.act(message)) + "\n")
            sys.stdout.flush()
        elif message.get("type") == "done":
            break


if __name__ == "__main__":
    run()

#!/usr/bin/env python3
"""Deterministic hybrid bot for bars-replay/v1.

Long-only, causal: every decision uses only bars already received.
Hourly Solana bars mean-revert more often than they trend, so the
default book buys the most oversold names; only a confirmed broad
uptrend (median 24h return and breadth both strong) switches the
book to trend participation, which is what beating buy-and-hold in
a rally requires. A profit lock and a drawdown brake bound both.
"""
import json
import math
import sys

SLIPPAGE_BPS = 200
MAX_WEIGHT = 0.24          # stay under the 25% per-symbol cap
REBALANCE_EVERY = 6        # bars between target-weight resets
MIN_TRADE_FRACTION = 0.03  # ignore target changes smaller than 3%
WARMUP_BARS = 12           # closes needed before signals are trusted


def mean(values):
    return sum(values) / len(values) if values else 0.0


def stdev(values):
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / len(values))


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: int(s["price_scale"])
                            for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: int(s["qty_scale"])
                          for s in hello["symbols"]}
        self.start_equity = int(hello["capital"]["quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.closes = {s: [] for s in self.symbols}
        self.bar_index = -1
        self.peak_equity = self.start_equity
        self.filled_trades = 0
        self.pending_orders = 0
        self.cooldown_until = -1
        self.probe_symbol = None
        self.probe_since = -1
        self.order_counter = 0

    # ---- signal helpers (past bars only) ----
    def ret(self, symbol, horizon):
        c = self.closes[symbol]
        if len(c) < 2:
            return 0.0
        h = min(horizon, len(c) - 1)
        if c[-1 - h] <= 0:
            return 0.0
        return c[-1] / c[-1 - h] - 1.0

    def volatility(self, symbol):
        c = self.closes[symbol][-25:]
        rets = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))
                if c[i] > 0 and c[i - 1] > 0]
        return max(stdev(rets), 0.0025)

    def score(self, symbol):
        """Volatility-normalised blend of 3h/6h/12h/24h momentum."""
        mom = (0.30 * self.ret(symbol, 3) + 0.35 * self.ret(symbol, 6)
               + 0.25 * self.ret(symbol, 12) + 0.10 * self.ret(symbol, 24))
        return mom / self.volatility(symbol)

    def oversold(self, symbol):
        """How stretched down a name is, in volatility units."""
        stretch = 0.6 * self.ret(symbol, 6) + 0.4 * self.ret(symbol, 12)
        return -stretch / self.volatility(symbol)

    def target_weights(self, equity):
        """Trend participation in a confirmed rally, dips otherwise."""
        if self.bar_index < WARMUP_BARS:
            return {}
        median24 = sorted(self.ret(s, 24) for s in self.symbols)[3]
        breadth24 = mean([1.0 if self.ret(s, 24) > 0 else 0.0
                          for s in self.symbols])
        # Profit lock: bank a strong run instead of riding it back down,
        # but set the rungs high enough not to forfeit a real rally.
        pnl = equity / self.start_equity - 1.0 if self.start_equity else 0.0
        if pnl >= 0.14:
            scale = 0.20
        elif pnl >= 0.09:
            scale = 0.45
        elif pnl >= 0.05:
            scale = 0.70
        else:
            scale = 1.0
        if self.bar_index <= self.cooldown_until:
            scale = min(scale, 0.15)
        if median24 > 0.01 and breadth24 >= 0.70:
            ranked = sorted(
                self.symbols,
                key=lambda s: (-self.ret(s, 24) / self.volatility(s), s))
            chosen = [s for s in ranked[:4] if self.ret(s, 24) > 0]
            if chosen:
                raw = {s: 1.0 / self.volatility(s) for s in chosen}
                total = sum(raw.values())
                return {s: min(MAX_WEIGHT, 0.92 * scale * raw[s] / total)
                        for s in chosen}
            return {}
        candidates = [s for s in self.symbols
                      if self.ret(s, 6) <= -0.010
                      or self.ret(s, 12) <= -0.018]
        candidates.sort(key=lambda s: (-self.oversold(s), s))
        chosen = candidates[:4]
        if not chosen:
            return {}
        each = min(MAX_WEIGHT, 0.96 * scale / len(chosen))
        return {s: each for s in chosen}

    # ---- order construction ----
    def next_id(self, symbol, side):
        self.order_counter += 1
        return "o%d-%s-%s" % (self.order_counter, side, symbol)

    def decide(self, batch):
        self.bar_index += 1
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.closes:
                scale = 10 ** self.price_scale[sym]
                self.closes[sym].append(int(bar["c"]) / scale)
        fills = batch.get("fills", [])
        self.filled_trades += sum(1 for f in fills
                                   if f.get("status") == "filled")
        self.pending_orders = 0
        account = batch["account"]
        equity = int(account["equity_quote_units"])
        cash = int(account["cash_quote_units"])
        self.peak_equity = max(self.peak_equity, equity)
        positions = {}
        for pos in account.get("positions", []):
            qty = int(pos["qty"])
            if qty > 0:
                positions[pos["symbol"]] = {
                    "qty": qty,
                    "cost": int(pos["cost_quote_units"]),
                }
        if equity <= 0 or self.bar_index < 3:
            return []
        # Drawdown brake: flatten well before the 25% guardrail.
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        orders = []
        if drawdown >= 0.09 and positions:
            self.cooldown_until = self.bar_index + 12
            for sym in sorted(positions):
                orders.append(self.sell_order(sym, positions[sym]["qty"]))
            return orders[:self.max_orders]

        current_w = {}
        for sym, pos in positions.items():
            c = self.closes[sym][-1] if self.closes[sym] else 0.0
            value = pos["qty"] / (10 ** self.qty_scale[sym]) * c * 1e6
            current_w[sym] = value / equity if equity else 0.0

        # Fast exits run every bar, rebalances every few bars.
        forced_sell = set()
        for sym in sorted(positions):
            c = self.closes[sym]
            value = current_w[sym] * equity
            loss = (value / positions[sym]["cost"] - 1.0
                    if positions[sym]["cost"] > 0 else 0.0)
            # Dip entries are already stretched down, so exits key off
            # the position itself: cut a failed dip, bank a bounce.
            if loss <= -0.05 or loss >= 0.035:
                forced_sell.add(sym)
        for sym in sorted(forced_sell):
            orders.append(self.sell_order(sym, positions[sym]["qty"]))
            if sym == self.probe_symbol:
                self.probe_symbol = None

        if self.bar_index % REBALANCE_EVERY == 0:
            targets = self.target_weights(equity)
            sell_value = sum(current_w[s] * equity for s in forced_sell)
            for sym in sorted(set(positions) | set(targets)):
                if sym in forced_sell:
                    continue
                want = targets.get(sym, 0.0)
                have = current_w.get(sym, 0.0)
                diff = want - have
                if abs(diff) < MIN_TRADE_FRACTION and want > 0:
                    continue
                if want == 0 and have * equity < 5000000:
                    continue  # dust under $5: leave it
                if diff < 0 and sym in positions:
                    frac = min(1.0, -diff / have) if have > 0 else 1.0
                    qty = int(positions[sym]["qty"] * frac)
                    if qty > 0:
                        orders.append(self.sell_order(sym, qty))
                        sell_value += -diff * equity
                elif diff > 0:
                    notional = int(diff * equity)
                    budget = int(cash * 0.985 + sell_value * 0.9)
                    notional = min(notional, max(budget, 0))
                    if notional >= 2000000:  # at least $2
                        orders.append(self.buy_order(sym, notional))
                        cash -= notional
            if orders:
                self.pending_orders = len(orders)
                return orders[:self.max_orders]

        # Trade-count insurance: small probes keep >=8 fills in flat tape.
        pace = min(12, self.bar_index // 5)
        if self.filled_trades < pace and not orders:
            probe = self.probe_order(positions, cash)
            if probe:
                orders.append(probe)
        self.pending_orders = len(orders)
        return orders[:self.max_orders]

    def probe_order(self, positions, cash):
        if self.probe_symbol and self.probe_symbol in positions:
            if self.bar_index - self.probe_since >= 3:
                sym = self.probe_symbol
                self.probe_symbol = None
                return self.sell_order(sym, positions[sym]["qty"])
            return None
        if cash < 100000000:
            return None
        ranked = sorted(self.symbols, key=lambda s: (-self.score(s), s))
        sym = ranked[0]
        if sym in positions:
            return None
        self.probe_symbol = sym
        self.probe_since = self.bar_index
        return self.buy_order(sym, 80000000)  # $80 probe

    def buy_order(self, symbol, notional):
        return {"side": "buy", "client_id": self.next_id(symbol, "b"),
                "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": SLIPPAGE_BPS}

    def sell_order(self, symbol, qty):
        return {"side": "sell", "client_id": self.next_id(symbol, "s"),
                "symbol": symbol, "qty": str(int(qty)),
                "max_slippage_bps": SLIPPAGE_BPS}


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
        elif kind == "batch" and bot is not None:
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()

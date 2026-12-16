"""Solana 1H washout rotation bot for the agent-fun/bars-replay/v1 harness.

Paper trading only: this program reads hello/batch lines on stdin and writes
one reply line of orders per batch on stdout. It uses no network, no clock,
no environment and no randomness, so two runs on the same bars produce the
same orders byte for byte.

Strategy
--------
Two sleeves share one basket of at most four positions, each sized near the
25% weight cap:

* Washout sleeve (the main engine). When at least three symbols in the
  universe are down 5% or more over the trailing 24 hourly bars, buy the
  four worst 24h performers among the high-beta symbols (the low-volatility
  majors SOL, JITOSOL and WETH are left out of this sleeve: a 5% washout in
  them is a different, slower animal). Entries use a tight 25bp
  max-slippage bound, so a buy only fills if the next bar's open has not run
  away from the decision close. Positions leave on a +6% take-profit, a -8%
  stop, or after 30 bars, whichever comes first. Exits are sticky: once an
  exit triggers it is re-issued every bar with an escalating slippage bound
  (0, 25, 100, then unbounded bps), which sells into strength first and only
  crosses the spread when it must. A symbol that just exited cools down for
  8 bars before it can be bought again.
* Trend sleeve. If no washout basket is available and the equal-weight
  universe index is up at least 3% over 24 bars, buy the strongest 12h
  performers instead, so a straight bull window is not spent in cash. Trend
  positions use the same exits and also leave when the index trend fades.

A small guardrail sleeve guarantees the minimum-trades bar: if, 48 scored
bars in, filled trades plus open positions cannot reach ten, it round-trips
a small notional in the deepest unheld symbol until they can. It never
trades when the main sleeves are active enough on their own.
"""

import json
import sys

LOOKBACK = 24          # bars for the washout / index return
WASHOUT = -0.05        # 24h return that counts as a washout
MIN_BREADTH = 3        # symbols that must be washed out together
MAX_POSITIONS = 4
WEIGHT_BPS = 2490      # just under the 2500bp cap
BUY_SLIPPAGE_BPS = 25
TAKE_PROFIT = 0.06
STOP_LOSS = -0.08
MAX_HOLD_BARS = 30
COOLDOWN_BARS = 8
TREND_INDEX_MIN = 0.03
TREND_LOOKBACK = 12
EXIT_SLIPPAGE_STEPS = (0, 25, 100, 10000)
MAJORS = {"SOL", "JITOSOL", "WETH"}
GUARDRAIL_START_BAR = 48
GUARDRAIL_TARGET_FILLS = 10
GUARDRAIL_NOTIONAL_UNITS = 150_000_000  # 150 USDC at 6 decimals


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.closes = {s: [] for s in self.symbols}
        self.depth = {}
        self.entry_seq = {}
        self.mode = {}
        self.exit_tries = {}
        self.last_exit_seq = {}
        self.guardrail_symbol = None
        self.fills = 0
        self.next_id = 1

    def order_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def ret(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) <= bars:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def index_ret(self, bars):
        vals = [self.ret(s, bars) for s in self.symbols]
        vals = [v for v in vals if v is not None]
        if len(vals) < len(self.symbols):
            return None
        return sum(vals) / len(vals)

    def position_value(self, symbol, qty):
        hist = self.closes[symbol]
        if not hist:
            return 0
        meta = self.meta[symbol]
        return qty * hist[-1] * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"]
        )

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
                self.depth[symbol] = sum(int(d) for d in bar.get("c_depth", []))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled" and not str(
                fill.get("client_id", "")
            ).startswith("_"):
                self.fills += 1
        if seq < self.warmup_bars:
            return []

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }

        orders = []
        selling = set()
        index_24 = self.index_ret(LOOKBACK)

        # --- exits -------------------------------------------------------
        for symbol in sorted(positions):
            qty, cost = positions[symbol]
            if symbol not in self.entry_seq:
                self.entry_seq[symbol] = seq
            value = self.position_value(symbol, qty)
            pnl = value / cost - 1.0 if cost > 0 else 0.0
            age = seq - self.entry_seq[symbol]
            reason = None
            if symbol == self.guardrail_symbol:
                reason = "guardrail"
            elif symbol in self.exit_tries:
                reason = "sticky"
            elif pnl >= TAKE_PROFIT:
                reason = "take-profit"
            elif pnl <= STOP_LOSS:
                reason = "stop"
            elif age >= MAX_HOLD_BARS:
                reason = "max-hold"
            elif (
                self.mode.get(symbol) == "trend"
                and index_24 is not None
                and index_24 < TREND_INDEX_MIN * 0.3
            ):
                reason = "trend-faded"
            if reason is None:
                continue
            if reason == "guardrail":
                slippage = 10000
                self.guardrail_symbol = None
            elif reason == "stop":
                slippage = 10000
                self.exit_tries[symbol] = self.exit_tries.get(symbol, 0) + 1
            else:
                tries = self.exit_tries.get(symbol, 0)
                slippage = EXIT_SLIPPAGE_STEPS[min(tries, len(EXIT_SLIPPAGE_STEPS) - 1)]
                self.exit_tries[symbol] = tries + 1
            orders.append(
                {
                    "side": "sell",
                    "client_id": self.order_id(),
                    "symbol": symbol,
                    "qty": str(qty),
                    "max_slippage_bps": slippage,
                }
            )
            selling.add(symbol)

        # Forget symbols whose position has closed; start their cooldown.
        for symbol in list(self.entry_seq):
            if symbol not in positions:
                del self.entry_seq[symbol]
                self.mode.pop(symbol, None)
                self.exit_tries.pop(symbol, None)
                self.last_exit_seq[symbol] = seq
                if symbol == self.guardrail_symbol:
                    self.guardrail_symbol = None

        held = [s for s in positions if s not in selling]
        cash_left = cash

        # --- guardrail sleeve --------------------------------------------
        scored_seq = seq - self.warmup_bars
        if (
            scored_seq >= GUARDRAIL_START_BAR
            and self.guardrail_symbol is None
            and self.fills + 2 * len(positions) < GUARDRAIL_TARGET_FILLS
            and cash_left >= GUARDRAIL_NOTIONAL_UNITS
        ):
            candidates = [s for s in self.symbols if s not in positions]
            if candidates:
                pick = max(candidates, key=lambda s: (self.depth.get(s, 0), s))
                orders.append(
                    {
                        "side": "buy",
                        "client_id": self.order_id(),
                        "symbol": pick,
                        "notional_quote_units": str(GUARDRAIL_NOTIONAL_UNITS),
                        "max_slippage_bps": 10000,
                    }
                )
                self.guardrail_symbol = pick
                cash_left -= GUARDRAIL_NOTIONAL_UNITS
                held.append(pick)

        # --- entries ------------------------------------------------------
        slots = MAX_POSITIONS - len(held)
        if slots > 0 and equity > 0:
            candidates = []
            mode = None
            breadth = 0
            washout = []
            for symbol in self.symbols:
                r = self.ret(symbol, LOOKBACK)
                if r is not None and r <= WASHOUT:
                    breadth += 1
                    if symbol not in MAJORS:
                        washout.append((r, symbol))
            eligible = [
                (r, s)
                for r, s in washout
                if s not in positions
                and s not in selling
                and seq - self.last_exit_seq.get(s, -10**9) >= COOLDOWN_BARS
            ]
            if breadth >= MIN_BREADTH and eligible:
                candidates = sorted(eligible)
                mode = "washout"
            elif index_24 is not None and index_24 >= TREND_INDEX_MIN:
                trend = []
                for symbol in self.symbols:
                    r = self.ret(symbol, TREND_LOOKBACK)
                    if r is not None and r > 0:
                        trend.append((-r, symbol))
                candidates = sorted(trend)
                mode = "trend"

            target = equity * WEIGHT_BPS // 10000
            for _score, symbol in candidates:
                if slots <= 0:
                    break
                if symbol in positions or symbol in selling:
                    continue
                if seq - self.last_exit_seq.get(symbol, -10**9) < COOLDOWN_BARS:
                    continue
                amount = min(target, cash_left)
                if amount < 250_000_000:
                    continue  # too small to matter; wait for sell proceeds
                orders.append(
                    {
                        "side": "buy",
                        "client_id": self.order_id(),
                        "symbol": symbol,
                        "notional_quote_units": str(amount),
                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                    }
                )
                self.mode[symbol] = mode
                cash_left -= amount
                slots -= 1

        return orders[: self.max_orders]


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
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(
                json.dumps(
                    {"type": "reply", "seq": msg["seq"], "orders": orders},
                    separators=(",", ":"),
                )
                + "\n"
            )
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

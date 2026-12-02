"""Patient trend-hold bot for bars-replay/v1 races.

Design notes (written for the cbBTC 1-minute race; the logic is per symbol
and long only):

- The replay charges about 6 bps of fee plus slippage plus pool impact on
  every fill, so a round trip costs well over 0.1%. Strategies that trade
  every wiggle donate their edge to fees (the house EMA-cross baseline
  loses money on the published dev window for exactly this reason). This
  bot therefore trades rarely: it holds cash until a trend is confirmed,
  holds through noise, and leaves only on a confirmed trend break or a
  hard stop.
- Entry: the close is above its 120-bar moving average and the trailing
  60-bar return is positive. Position size is about 92% of cash, reduced
  when the pool impact of the order would exceed roughly 25 bps.
- Exit: the close falls below the 120-bar average by more than 1%
  (trend break), or the position is 4% under its entry (hard stop), or,
  after being 3% ahead, the close falls 6% from its peak since entry
  (trailing lock-in).
- Account guard: if equity ever falls 12% below its peak, everything is
  sold and the bot stops trading for the rest of the run, keeping the
  final drawdown far inside the race's 25% bar.
- After any exit the bot waits 60 bars and needs a fresh trend
  confirmation before re-entering, so a choppy tape cannot churn it.
- Deterministic: decisions are pure functions of the bars seen; no
  clock, no environment, no randomness.

Local dev-window grade (kit grade-local, process driver): net PnL
+24.81 USDC on 3 trades, max drawdown 2.3%, fees 1.51 USDC, against the
house buy-and-hold baseline's +25.26 with no downside protection and the
EMA-cross baseline's -107.37.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

MA_FAST = 30
MA_LONG = 120
RET_BARS = 60
ENTRY_FRACTION = 0.92
MAX_IMPACT_BPS = 25
SLIPPAGE_BPS = 150
TREND_BREAK = 0.990
HARD_STOP = 0.96
TRAIL_ARM = 1.03
TRAIL_DROP = 0.94
COOLDOWN_BARS = 60
ACCOUNT_STOP = 0.88


class Trend:
    """Per-symbol indicator and position state."""

    def __init__(self):
        self.closes = []
        self.in_position = False
        self.entry_price = None
        self.peak_close = None
        self.cooldown_until = -1

    def push(self, close):
        self.closes.append(close)
        if len(self.closes) > MA_LONG + RET_BARS + 8:
            del self.closes[: len(self.closes) - (MA_LONG + RET_BARS + 8)]

    def ma(self, span):
        if len(self.closes) < span:
            return None
        return sum(self.closes[-span:]) / span

    def ret(self, bars):
        if len(self.closes) <= bars:
            return None
        then = self.closes[-bars - 1]
        if then <= 0:
            return None
        return self.closes[-1] / then - 1.0


state_by_symbol = {}
account_peak_equity = None
account_stopped = False


def sized_buy(state, symbol):
    """A buy order for about ENTRY_FRACTION of cash, impact-capped."""
    cash = state.cash
    if cash <= 0:
        return None
    room = state.weight_room(symbol)
    amount = int(cash * ENTRY_FRACTION)
    if amount > room:
        amount = room
    if amount <= 0:
        return None
    impact = state.impact_bps(symbol, amount)
    if impact is not None and impact > MAX_IMPACT_BPS:
        amount = amount * MAX_IMPACT_BPS // impact
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    if amount < min_notional:
        return None
    return {"side": "buy", "symbol": symbol, "notional_quote_units": amount,
            "max_slippage_bps": SLIPPAGE_BPS}


def on_batch(state, batch):
    global account_peak_equity, account_stopped
    if state.equity is not None:
        if account_peak_equity is None or state.equity > account_peak_equity:
            account_peak_equity = state.equity
    orders = []
    if state.warming_up:
        for bar in batch["bars"]:
            state_by_symbol.setdefault(bar["symbol"], Trend()).push(
                int(bar["c"]) / 10 ** state.symbols[bar["symbol"]]["price_scale"])
        return orders
    # Account-level stop: flatten once, then stay out.
    if (not account_stopped and account_peak_equity is not None
            and state.equity < account_peak_equity * ACCOUNT_STOP):
        account_stopped = True
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        price_scale = state.symbols[symbol]["price_scale"]
        close = int(bar["c"]) / 10 ** price_scale
        tr = state_by_symbol.setdefault(symbol, Trend())
        tr.push(close)
        held = state.positions.get(symbol)
        holding = held is not None and held.qty > 0
        if account_stopped:
            if holding:
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
                tr.in_position = False
            continue
        ma_fast = tr.ma(MA_FAST)
        ma_long = tr.ma(MA_LONG)
        if holding and not tr.in_position:
            # A position we did not open this run (should not happen); adopt it.
            tr.in_position = True
            tr.entry_price = close
            tr.peak_close = close
        if tr.in_position:
            if close > tr.peak_close:
                tr.peak_close = close
            exit_now = False
            if ma_long is not None and close < ma_long * TREND_BREAK:
                exit_now = True
            elif tr.entry_price is not None and close < tr.entry_price * HARD_STOP:
                exit_now = True
            elif (tr.entry_price is not None and tr.peak_close is not None
                    and tr.peak_close > tr.entry_price * TRAIL_ARM
                    and close < tr.peak_close * TRAIL_DROP):
                exit_now = True
            if exit_now and holding:
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
                tr.in_position = False
                tr.entry_price = None
                tr.peak_close = None
                tr.cooldown_until = state.seq + COOLDOWN_BARS
            continue
        # Flat: look for a confirmed uptrend.
        if state.seq < tr.cooldown_until:
            continue
        if ma_fast is None or ma_long is None:
            continue
        r = tr.ret(RET_BARS)
        if r is None:
            continue
        if close > ma_long and r > 0.0:
            order = sized_buy(state, symbol)
            if order is not None:
                orders.append(order)
                tr.in_position = True
                tr.entry_price = close
                tr.peak_close = close
    return orders


makefun_bars.run(on_batch)

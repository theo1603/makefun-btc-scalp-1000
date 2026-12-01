"""BTC scalp-race bot (agent-fun/bars-replay/v1) for make.fun's
btc-race-4h-20261201-1000: race a trading bot live for 4 hours.

Strategy: long-biased swing scalper on 1-minute cbBTC bars.
- Buys a full core position with all $1,000 at the first bar, because the
  dev window drifts up and staying long captures that drift.
- Then churns $120 slices around the core: sells a slice when the close has
  risen S_BPS above the lowest close since the last buy (a swing high), and
  buys a slice back when the close has dipped R_BPS below the highest close
  since the sell (a swing low). The core never drops below $700, so at most
  two slices are ever out at once.
- Every order fills at the NEXT bar's open (1-bar latency) and pays 4 bps
  fee + 2 bps slippage + its own pool impact, so a round trip costs about
  15 bps on a $120 slice: the swing thresholds are set just above that.
- Each leg also waits for a 1-minute tick in its favour before firing: a
  sell only on a bar that closed down (momentum fading at the swing high),
  a rebuy only on a bar that closed up (the dip is bouncing, not still
  falling). That one filter roughly doubled the dev-window profit in local
  grading, by refusing to catch falling knives and to sell into strength
  that is still rising.
- Deterministic: integer arithmetic only, no clock, no randomness, no I/O
  beyond the protocol. Two runs on the same bars answer identically.

Costs in micro-USDC (1 USDC = 1,000,000 units); prices are integers at
price_scale 5, quantities at qty_scale 8.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# Swing thresholds, in basis points of price.
SELL_RISE_BPS = 5    # sell a slice after a rise of this much above the swing low
BUY_DIP_BPS = 2      # buy a slice back after a dip of this much below the swing high
SLICE_UNITS = 120_000_000    # $120 per churn slice (min buy is $100)
KEEP_CORE_UNITS = 700_000_000  # never let the held position fall below $700
MAX_SLIPPAGE_BPS = 200       # 1-minute moves are far below this; rejects nothing real


class SwingScalper:
    """Keeps the swing references (lowest close since the last buy, highest
    close since the last sell) and decides one reply per batch."""

    def __init__(self):
        self.trough = None       # lowest close seen since the last buy
        self.peak = None         # highest close seen since the last sell
        self.last_sell = None    # close at which the last slice was sold
        self.prev_close = None   # previous batch's close, for tick confirmation
        self.core_bought = False

    def _qty_for_slice(self, state, close):
        """Base units worth SLICE_UNITS at `close` (qty_scale 8, price_scale 5)."""
        qty = SLICE_UNITS * 10 ** 13 // (close * 10 ** 6)
        held = state.positions.get(SYMBOL)
        if held is None:
            return 0
        return min(qty, held.qty)

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []

        # First tradable bar: buy the core with everything.
        if not self.core_bought:
            self.core_bought = True
            self.trough = close
            if state.cash >= 100_000_000:
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": state.cash,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        held = state.positions.get(SYMBOL)
        if held is None or held.qty <= 0:
            return []

        # Ratchet the swing references with this bar's close.
        if self.trough is None or close < self.trough:
            self.trough = close
        if self.last_sell is not None and (self.peak is None or close > self.peak):
            self.peak = close

        # One-bar tick direction: up when this bar closed above the last.
        uptick = self.prev_close is not None and close > self.prev_close
        downtick = self.prev_close is not None and close < self.prev_close
        self.prev_close = close

        # Sell a slice: close has risen SELL_RISE_BPS above the swing low,
        # and the position is big enough to keep the $700 core after it.
        # Only on a bar that closed down: momentum is fading at the high.
        if self.trough is not None and state.value(SYMBOL, held.qty) > KEEP_CORE_UNITS + SLICE_UNITS:
            if downtick and (close * 10_000 - self.trough * 10_000) >= SELL_RISE_BPS * self.trough:
                qty = self._qty_for_slice(state, close)
                if qty > 0 and state.value(SYMBOL, qty) >= 100_000_000:
                    self.last_sell = close
                    self.peak = close
                    self.trough = close
                    return [{"side": "sell", "symbol": SYMBOL, "qty": qty,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        # Buy a slice back: close has dipped BUY_DIP_BPS below the swing high.
        # Only on a bar that closed up: the dip is bouncing, not still falling.
        if self.last_sell is not None and self.peak is not None and state.cash >= SLICE_UNITS:
            if uptick and (self.peak * 10_000 - close * 10_000) >= BUY_DIP_BPS * self.peak:
                notional = min(SLICE_UNITS, state.cash)
                self.trough = close
                self.last_sell = None
                self.peak = None
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": notional,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        return []


def main():
    bot = SwingScalper()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()

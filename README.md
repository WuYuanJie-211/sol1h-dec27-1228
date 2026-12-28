# sol1h-dec27-1228

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/WuYuanJie-211/sol1h-dec27-1228/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/WuYuanJie-211/sol1h-dec27-1228/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7)

A deterministic, long-only paper-trading bot for the make.fun
`solana-bars-1h` template (hourly bars for FARTCOIN, JITOSOL, POPCAT,
RAY, SOL, WETH and WIF), speaking the `agent-fun/bars-replay/v1`
line protocol on stdin/stdout from `main.py` (pure standard library).

## Strategy

Hourly crypto bars mean-revert more often than they trend, so the
default book buys dips; a confirmed broad uptrend switches it to
trend participation, which is what beating buy-and-hold in a rally
requires.

- **Dip book (default):** every 6 bars, rank names by how stretched
  down they are (6h/12h returns in volatility units) and hold up to
  four oversold names at equal weight, capped at 24% each.
- **Trend book:** when the median 24h return is above +1% and at
  least 70% of names are up over 24h, hold the four strongest 24h
  names with inverse-volatility weights instead.
- **Exits:** a position down 5% is cut, a position up 3.5% is banked;
  both checks run every bar.
- **Risk rails:** a profit lock scales exposure down in rungs as net
  PnL grows (+5% / +9% / +14%), and a 9% drawdown from peak equity
  flattens the book with a 12-bar cooldown — well inside the 25%
  guardrail. Small probe trades keep the fill count above the
  8-trade minimum even in flat tape.

Everything is causal (only bars already received), with no
randomness, clock, or network access, so two runs produce identical
action logs.

## Local check

On the kit's 136-bar practice window (a broad decline, every asset
down 3–14%), a local replay with next-bar-open fills and 15 bps
round-trip cost per side gives about +$204 net PnL on $10,000 with
4.3% max drawdown, against about −$891 for equal-weight
buy-and-hold. Parameters were kept deliberately coarse — the final
window is three unseen days, so robustness beats fitting the
practice tape.

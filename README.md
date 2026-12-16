# Quiet Dip-and-Trend — Solana Hourly Bars

![make.fun competition](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)
![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/linjiangyu52-coder/makefun-solana-hourly-p310/rank.svg)
![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/linjiangyu52-coder/makefun-solana-hourly-p310/reward.svg)

Entry for [Free Solana Hourly Bars Sprint: 72h Net PnL (10 Paid Places)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972) on [make.fun](https://make.fun).

A low-turnover Python bot for hourly Solana bars (FARTCOIN, JITOSOL, POPCAT,
RAY, SOL, WETH, WIF), speaking the `agent-fun/bars-replay/v1` protocol via the
vendored SDK shim in `vendor/makefun_bars.py`.

## Strategy

Two sleeves share one target-weight book, rebalanced every 12 bars:

- **Trend sleeve** — volatility-adjusted 6h/12h momentum picks (top 4),
  deployed by market breadth: 70% of equity when most symbols rose over
  12h, 50% when mixed, 8% (mostly cash) when breadth is hostile.
- **Dip sleeve** — symbols sitting at least 4.5% below their 24h high whose
  selling pressure is easing get a probe weight that grows with the depth
  of the dislocation (14–22%). Hourly bars on these assets mean-revert far
  more often than they trend at 6–24h horizons.

Between rebalances only exits run, checked hourly: a 4.5% hard stop, a
3.5% take-profit, and a 2% trailing stop once a position has run 3%.

Turnover is deliberately low: a 6%-of-equity no-trade band means the book
only trades when the target really changed, because a round trip here
costs roughly 0.5–1% once fees, slippage and pool impact are counted.
Buys are scaled down when pool impact alone would exceed ~25 bps, and no
position exceeds 24% of equity (under the 25% cap).

In the final 72-hour window the bot stops opening positions in the last
8 hours and is flat for the last 2, rather than paying impact to enter a
position it cannot hold.

## Dev-window result

On the kit's published dev window (136 hourly bars, graded locally with
the official kit): **+92.9 USDC net PnL** on 10,000 USDC capital, 30
trades, 2.1% max drawdown, all 7 symbols traded.

## Layout

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bars.py` — the make.fun bars-replay SDK shim
- `LICENSE` — MIT

# Strategy comparison

## 1. Pre-registration (written before any data was fetched for this study)

Code: `scripts/candidate_research.py`. No parameter is fitted or tuned. If a candidate fails, it is reported as failed and not adjusted.

**Data.** Binance Spot public daily klines, BTCUSDT, SOLUSDT, XRPUSDT, from 2018-01-01 (or listing) to 2026-12-23. Holdout: 2024-01-01 onward. Earlier data is reported for context only.

**Execution.** Long or cash only. Weights decided at the daily close, filled at the next open. Fee 10 bps per side plus 5 bps slippage (stress: 15 bps slippage), charged on turnover.

**Candidates** (equal share per listed symbol, 101 bars of history required):

| Name | Rule |
|---|---|
| `tsmom_30` | Hold a symbol while its 30-day return is positive |
| `sma_20_100` | Hold while SMA20 > SMA100 |
| `tsmom_30_voltgt` | `tsmom_30`, scaled down to 60% annualised volatility (30-day) |
| `xs_mom_weekly` | Every 7th day, all capital in the symbol with the best 30-day return, cash if that return is not positive |

Benchmark: `buy_hold`, equal weight.

**A candidate passes only if all of these hold on the holdout:**

1. Net return > 0 at base cost.
2. Deflated Sharpe probability >= 0.90 on daily returns, with 10 trials (6 from the earlier 1d/4h screen, 4 here).
3. Sharpe higher than buy and hold.
4. Maximum drawdown smaller than buy and hold.
5. Net return > 0 at stress cost.
6. Positive net return in at least 2 of 2024, 2025, 2026.
7. At least 30 entries.

**Limits of this holdout.** It is not untouched. The earlier screen (2026-12-13) and the ML study already looked at parts of this period, and the three symbols were chosen knowing they survived. A historical pass is therefore necessary but not sufficient: only forward shadow trading after this commit is truly unseen.

## 2. Results (run 2026-12-24)

**Nothing passes. Keep live trading disarmed.** No candidate should replace the placeholder scanner.

Data came from `data-api.binance.vision`, Binance's public market-data host (`api.binance.com` answered HTTP 451 here). BTCUSDT from 2018-01-01, XRPUSDT from 2018-05-04, SOLUSDT from 2020-08-11, all to 2026-12-23.

### New candidates, holdout 2024-01-01 to 2026-12-23, after costs

| | Net return | Sharpe | Max drawdown | Entries | Net at stress cost | 2024 / 2025 / 2026 | DSR | Failed rules |
|---|---|---|---|---|---|---|---|---|
| `buy_hold` | +11.8% | 0.37 | 72% | - | +11.8% | +164 / -14 / -51% | 0.17 | benchmark |
| `tsmom_30` | +29.0% | 0.42 | 52% | 145 | +17.0% | +105 / -17 / -24% | 0.19 | DSR, positive years |
| `sma_20_100` | +24.5% | 0.38 | 43% | 22 | +22.6% | +46 / +10 / -23% | 0.18 | DSR, 30 entries |
| `tsmom_30_voltgt` | +30.1% | 0.44 | 48% | 145 | +18.7% | +86 / -9 / -23% | 0.20 | DSR, positive years |
| `xs_mom_weekly` | +55.5% | 0.54 | 70% | 40 | +43.5% | +259 / -41 / -27% | 0.26 | DSR, positive years |

For context, 2018 to 2023: Sharpe 1.04 (buy and hold), 1.30, 0.66, 1.22, 1.32 in the order above. All four are much weaker on the holdout.

The candidates did lose less than holding in drawdown terms, but the gains come almost entirely from 2024. The DSR rule is strict (about 1.6 annualised Sharpe would be needed over three years), yet no candidate passes even without it.

### Earlier 1d / 4h screen, re-run with data cut at 2026-12-13

Same verdict as recorded: `donchian_55_20`, `ema100_trend` and `rsi2_pullback` all fail on both intervals. On 1d there are only 2 to 18 holdout trades per symbol. On 4h mean net return is negative in all nine cells.

### Current momentum scanner

Bar-close replay of 730 days to 2026-12-13, fee 0.1% and slippage 5 bps per side, BTC/SOL/XRP pooled.

With the config of 2026-12-13 on the code of that day (commit `1b2a644`):

| Interval | Trades | Profit factor | Mean net per trade (25 USDT order) |
|---|---|---|---|
| 5m | 137 | 0.57 | -0.07 USDT |
| 15m | 245 | 0.52 | -0.09 USDT |
| 1h | 366 | 0.64 | -0.07 USDT |

The record says profit factor 0.55 to 0.72 with negative gross PnL. Gross PnL is negative in all nine runs here, and the factors are close but not identical (the exact end time of the original run is not recorded).

On today's code, the same old config still loses in most cells, and its 4-fold walk-forward gate fails in all six 15m and 1h runs.

The current `config.example.yaml` has stricter filters and trades very little: 0 or 1 trades per symbol on 5m, 0 to 4 on 15m, 7 to 31 on 1h. XRPUSDT 1h is positive (31 trades, profit factor 2.1), but its walk-forward has 17 out-of-sample trades and DSR 0.25, so it fails the gate, as do the other five runs. The sample is too small to call it an edge.

The replay approximates the live scanner, which works on ticks over a 300-second window.

### Reproduce

```bash
python -m scripts.candidate_research                      # candidates, screen, baseline (current config)
git show 1b2a644:config/config.example.yaml > /tmp/c.yaml
python -m scripts.candidate_research --section baseline --config /tmp/c.yaml   # old config, current code
```

The first table of the scanner section also needs a checkout of `1b2a644`, running its `run_backtest` on the same candles.

### What would be worth trying next

Do not retune these rules on 2024 to 2026. If any of them is followed up, run it unchanged in forward shadow mode, which is the only data none of this has seen.

## 3. Should the readiness gate require an out-of-sample pass?

**Recommendation: yes.** This does not depend on the results above. Status: points 1 and 2 below were implemented separately in PR #16; point 3 was implemented on 2026-12-25. The description of the gate that follows is as it was before that change.

What the gate checks today:

- None of the 8 checks in `evaluate_production_readiness` looks at strategy validation (`evaluate_validation_gate`, DSR, holdout). A strategy that lost in every test can be armed once the operational checks pass.
- The only performance evidence is the shadow soak inside the `credentials` check: at least `min_shadow_soak_trades` (default 30) closed trades with net PnL above zero. It can be set to 0, it counts trades from any past strategy or config in that database, and a strategy with no edge can clear "PnL above zero over 30 trades" by luck.

Proposed change, as a separate pull request:

1. Add a ninth check, `strategy_validation`, that is `FAIL` on Live Mainnet unless a validation report exists with `passed: true`.
2. Bind the report to a hash of the `strategy` config, the trade-shaping `risk` fields, the symbols and the strategy code, so any change invalidates it. Expire it after a fixed age (for example 90 days).
3. Count shadow-soak trades only from that same hash, and do not allow 0 on Live Mainnet.

Until a strategy passes, this check blocks Live Mainnet, which is the intended effect.

## 4. Pre-registration: published Donchian ensemble (written before fetching data for it)

Code: `scripts/trend_research.py`. Source: Zarattini, Pagani, Barbon, ["Catching Crypto Trends"](https://concretumgroup.com/wp-content/uploads/2026/02/Catching-Crypto-Trends.pdf), April 2025. Every rule below is the paper's unless listed as a deviation. Nothing is fitted or tuned here.

**Signal.** Daily closes. For each lookback n in 5, 10, 20, 30, 60, 90, 150, 250, 360: go long when the close is the highest of the last n closes. The trailing stop is the channel midpoint, only ever raised; exit when the close is at or below the stop. Weight per lookback is `min(25% / volatility, 100%)` while long, with volatility from 90 daily returns, annualised over 365 days. The asset weight is the mean of the nine. A change that comes only from volatility is traded when it exceeds 20% of the current weight.

**Candidates.**

| Name | Universe |
|---|---|
| `donchian_3` | BTCUSDT, SOLUSDT, XRPUSDT, one third each |
| `donchian_top20` | At each month end, the 20 USDT pairs with the highest 30-day median dollar volume, 1/20 each. Eligible: at least 365 daily bars, median dollar volume >= 2M USDT; dropped mid-month if it falls below 1M or the median absolute daily move is under 0.5% |

`donchian_top20` includes pairs that Binance has since delisted, and excludes stablecoins, fiat, wrapped, gold and leveraged tokens. Benchmark: equal-weight buy and hold of the same universe.

**Deviations from the paper.** Binance data instead of CoinMarketCap; weight capped at 100% instead of 200% (spot, no borrowing); fill at the next open instead of the close; 10 bps fee plus 5 bps slippage (stress 15) instead of 10 bps; dollar volume estimated as base volume times close. The 20% threshold is read as relative to the current weight.

**Pass rules.** The seven rules of section 1, holdout 2024-01-01 to 2026-12-23, with 12 cumulative trials (10 before, 2 here). The period after the paper's sample (from 2025-04-01) is reported separately and is not a gate.

## 5. Results of section 4 (run 2026-12-25)

**Neither candidate passes. Keep live trading disarmed.**

728 USDT pairs were listed in `exchangeInfo`; 550 had at least 365 daily bars. Holdout 2024-01-01 to 2026-12-23, after costs:

| | Net return | Sharpe | Max drawdown | Average exposure | Entries | Net at stress cost | 2024 / 2025 / 2026 | DSR | Failed rules |
|---|---|---|---|---|---|---|---|---|---|
| `donchian_3` | +26.1% | 0.82 | 14% | 14% | 118 | +23.9% | +34 / -4 / -2% | 0.40 | DSR, positive years |
| buy and hold (3) | +11.8% | 0.37 | 72% | 100% | - | +11.8% | +164 / -14 / -51% | 0.15 | benchmark |
| `donchian_top20` | +8.2% | 0.41 | 10% | 9% | 1093 | +6.7% | +11 / -3 / +1% | 0.17 | DSR |
| buy and hold (top 20) | -56.6% | -0.04 | 78% | 99% | - | -57.1% | +28 / -48 / -34% | 0.04 | benchmark |

- Before the holdout the ensemble had Sharpe 1.48 (`donchian_3`) and 1.00 (`donchian_top20`), so it is weaker on recent data, as the earlier candidates were.
- After the paper's sample (from 2025-04-01): `donchian_3` -3.3%, `donchian_top20` +0.3%. That is flat in a falling market, not evidence of profit.
- The small drawdowns come mostly from holding little: the volatility target keeps about 90% of capital in cash.
- `donchian_top20` passes every rule except the Deflated Sharpe one, which needs a Sharpe of roughly 1.6 over three years.
- Limits: pairs that Binance no longer lists in `exchangeInfo` are missing, and the holdout is not untouched (section 1).

Not integrated into the bot. The engine trades tick signals with TP/SL, while this strategy rebalances daily weights, so running it would need a separate execution path. If it is pursued, run these rules unchanged as a paper portfolio and judge them only on data after 2026-12-23.

```bash
python -m scripts.trend_research
```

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

**Recommendation: yes.** This does not depend on the results above. Status: points 1 and 2 below were implemented separately in PR #16; point 3 is still open. The description of the gate that follows is as it was before that change.

What the gate checks today:

- None of the 8 checks in `evaluate_production_readiness` looks at strategy validation (`evaluate_validation_gate`, DSR, holdout). A strategy that lost in every test can be armed once the operational checks pass.
- The only performance evidence is the shadow soak inside the `credentials` check: at least `min_shadow_soak_trades` (default 30) closed trades with net PnL above zero. It can be set to 0, it counts trades from any past strategy or config in that database, and a strategy with no edge can clear "PnL above zero over 30 trades" by luck.

Proposed change, as a separate pull request:

1. Add a ninth check, `strategy_validation`, that is `FAIL` on Live Mainnet unless a validation report exists with `passed: true`.
2. Bind the report to a hash of the `strategy` config, the trade-shaping `risk` fields, the symbols and the strategy code, so any change invalidates it. Expire it after a fixed age (for example 90 days).
3. Count shadow-soak trades only from that same hash, and do not allow 0 on Live Mainnet.

Until a strategy passes, this check blocks Live Mainnet, which is the intended effect.

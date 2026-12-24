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

## 2. Results

Not run yet.

## 3. Should the readiness gate require an out-of-sample pass?

**Recommendation: yes.** This does not depend on the results above. `core/readiness.py` is not changed here.

What the gate checks today:

- None of the 8 checks in `evaluate_production_readiness` looks at strategy validation (`evaluate_validation_gate`, DSR, holdout). A strategy that lost in every test can be armed once the operational checks pass.
- The only performance evidence is the shadow soak inside the `credentials` check: at least `min_shadow_soak_trades` (default 30) closed trades with net PnL above zero. It can be set to 0, it counts trades from any past strategy or config in that database, and a strategy with no edge can clear "PnL above zero over 30 trades" by luck.

Proposed change, as a separate pull request:

1. Add a ninth check, `strategy_validation`, that is `FAIL` on Live Mainnet unless a validation report exists with `passed: true`.
2. Bind the report to a hash of the `strategy` config, the trade-shaping `risk` fields, the symbols and the strategy code, so any change invalidates it. Expire it after a fixed age (for example 90 days).
3. Count shadow-soak trades only from that same hash, and do not allow 0 on Live Mainnet.

Until a strategy passes, this check blocks Live Mainnet, which is the intended effect.

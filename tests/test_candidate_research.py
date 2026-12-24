from scripts import candidate_research as cr
from scripts import strategy_research as sr


def _rows(prices):
    return [{"open_time": i * cr.DAY_MS, "open": p, "close": p} for i, p in enumerate(prices)]


def test_no_lookahead_and_costs_charged_on_turnover():
    prices = [100.0] * 150 + [100.0 + i for i in range(1, 101)]
    data = {s: _rows(prices) for s in sr.SYMBOLS}
    full = cr.simulate("tsmom_30", data, 0.0)
    # Changing future bars must not change earlier returns.
    crashed = {s: _rows(prices[:200] + [1.0] * 50) for s in sr.SYMBOLS}
    cut = 190 * cr.DAY_MS
    assert [r for r in cr.simulate("tsmom_30", crashed, 0.0) if r["t"] <= cut] == [r for r in full if r["t"] <= cut]
    # First close above 100 is bar 150; the fill is the next open (bar 151).
    assert next(r["t"] for r in full if r["exposure"] > 0) == 151 * cr.DAY_MS
    costly = cr.simulate("tsmom_30", data, 0.01)
    assert abs((sum(r["ret"] for r in full) - sum(r["ret"] for r in costly)) - 0.01) < 1e-9


def test_flat_market_passes_nothing():
    data = {s: _rows([100.0] * 500) for s in sr.SYMBOLS}
    report = cr.evaluate_candidates(data, holdout_start=300 * cr.DAY_MS)
    assert not any(report[name]["passed"] for name in cr.CANDIDATES)

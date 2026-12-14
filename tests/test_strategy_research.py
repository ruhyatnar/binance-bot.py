from scripts import strategy_research as sr


def _candles(prices):
    return [
        {"open_time": i * 86_400_000, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p}
        for i, p in enumerate(prices)
    ]


def test_donchian_captures_uptrend_and_no_lookahead():
    prices = [100.0] * 250 + [100.0 + 3 * i for i in range(1, 101)] + [300.0] * 50
    got = sr.trades("donchian_55_20", _candles(prices))
    assert got and got[0][1] > 0
    assert got[0][0] > 250 * 86_400_000  # entered after breakout bar, filled next open


def test_evaluate_requires_enough_holdout_trades():
    data = {s: _candles([100.0] * 400) for s in sr.SYMBOLS}
    report = sr.evaluate(data)
    assert all(not v["passed"] for v in report["strategies"].values())

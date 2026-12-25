from scripts import trend_research as tr

DAY = 86_400_000


def _rows(prices, volume=1e6):
    return [
        {"open_time": i * DAY, "open": p, "close": p, "volume": volume} for i, p in enumerate(prices)
    ]


def test_breakout_enters_and_midpoint_stop_exits():
    a = tr.Asset()
    for p in range(100, 500):
        a.step(float(p))
    assert len(a.stops) == len(tr.LOOKBACKS)
    a.step(1.0)
    assert not a.stops


def test_flat_prices_never_enter():
    a = tr.Asset()
    for _ in range(400):
        a.step(100.0)
    assert a.weight() == 0.0


def test_no_lookahead_and_next_open_fill():
    prices = [100.0 + (i % 3) for i in range(150)] + [110.0 + i for i in range(100)]
    full = tr.simulate({"AAA": _rows(prices)}, 0.0)
    crashed = tr.simulate({"AAA": _rows(prices[:200] + [1.0] * 50)}, 0.0)
    cut = 190 * DAY
    assert [r for r in crashed if r["t"] <= cut] == [r for r in full if r["t"] <= cut]
    # Bar 150 is the first breakout the ensemble may trade after warm-up; the fill is bar 151 at the earliest.
    assert next(r["t"] for r in full if r["exposure"] > 0 and r["t"] > 150 * DAY) == 151 * DAY


def test_delisted_pair_exits_at_last_close():
    base = [100.0 + i for i in range(200)]
    rows = _rows(base)
    rows[-1] = {**rows[-1], "open": 300.0, "close": 30.0}
    longer = _rows(base + [300.0 + i for i in range(5)])
    out = tr.simulate({"DEAD": rows, "LIVE": longer}, 0.0)
    final = next(r for r in out if r["t"] == 199 * DAY)
    assert final["ret"] < 0  # the crash on the last bar is charged, not skipped


def test_top_n_leaves_thin_pairs_out():
    prices = [100.0 * 1.01**i for i in range(500)]
    out = tr.simulate({"THIN": _rows(prices, volume=1.0)}, 0.0, top_n=20)
    assert all(r["exposure"] == 0.0 for r in out)

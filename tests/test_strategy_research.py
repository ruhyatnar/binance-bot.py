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


def test_w4_4_multi_regime_friction_stress_embargoed_wfo_and_cache_cli(tmp_path):
    import json
    from core.history_store import HistoricalKlineStore

    # 1. classify_regimes: empty, short, multi-regime, and strict causality (zero look-ahead)
    assert sr.classify_regimes([]) == {}
    short_c = _candles([100.0] * 10)
    assert all(v == "chop" for v in sr.classify_regimes(short_c, window=50).values())

    # 60 chop -> 60 strong bull (+80%) -> 60 strong bear (-50%) -> 60 chop
    multi_prices = (
        [100.0] * 60
        + [100.0 + 1.5 * i for i in range(1, 61)]
        + [190.0 - 1.5 * i for i in range(1, 61)]
        + [100.0] * 60
    )
    multi_c = _candles(multi_prices)
    regimes = sr.classify_regimes(multi_c, window=50)
    assert regimes[multi_c[55]["open_time"]] == "chop"
    assert regimes[multi_c[119]["open_time"]] == "bull"
    assert regimes[multi_c[179]["open_time"]] == "bear"
    assert regimes[multi_c[239]["open_time"]] == "chop"

    # Mutating future bars after idx 119 must NOT alter classifications for indices <= 119
    mutated = _candles(multi_prices[:120] + [1.0] * 120)
    mutated_regimes = sr.classify_regimes(mutated, window=50)
    for idx in range(120):
        ts = multi_c[idx]["open_time"]
        assert mutated_regimes[ts] == regimes[ts]

    # 2. evaluate_wfo_folds: empty/short safety and exact post-boundary embargo
    assert sr.evaluate_wfo_folds([], [], cost=0.003) == []
    assert sr.evaluate_wfo_folds([], multi_c[:1], cost=0.003) == []
    day_ms = 86_400_000
    fold_c = _candles([100.0] * 40)  # 4 folds of 10 bars: starts at 0, 10, 20, 30 days
    boundary_ts = 10 * day_ms  # exact fold 2 start
    post_embargo_ts = 15 * day_ms  # fold 2 start + 5 bars
    synth_trades = [(boundary_ts, 0.05), (post_embargo_ts, 0.04)]

    folds_emb = sr.evaluate_wfo_folds(synth_trades, fold_c, cost=0.003, n_folds=4, embargo_bars=5)
    folds_no_emb = sr.evaluate_wfo_folds(synth_trades, fold_c, cost=0.003, n_folds=4, embargo_bars=0)
    assert len(folds_emb) == 4
    assert folds_emb[0]["embargo_ms"] == 0
    assert folds_emb[1]["embargo_ms"] == 5 * day_ms
    assert folds_emb[1]["trades"] == 1  # boundary_ts excluded, post_embargo_ts included
    assert folds_no_emb[1]["trades"] == 2  # both included when embargo_bars=0

    # 3. evaluate(): global trial count, regimes, wfo_folds, dsr, monte_carlo, friction_stress
    # Oscillating uptrend that produces holdout trades across strategies
    wave_prices = [100.0] * 210
    p = 100.0
    for step in range(250):
        p = p * (1.03 if (step % 14) < 9 else 0.97)
        wave_prices.append(round(p, 4))
    data = {s: _candles(wave_prices) for s in sr.SYMBOLS}
    report = sr.evaluate(data, slippage_bps=5.0, slippage_bps_grid=(5.0, 10.0, 15.0), n_folds=4, embargo_bars=3)
    assert report["num_trials"] == len(sr.STRATEGIES) * 3 == 9
    for strat in sr.STRATEGIES:
        s_block = report["strategies"][strat]
        stress = s_block["friction_stress"]
        assert [row["slippage_bps"] for row in stress] == [5.0, 10.0, 15.0]
        if stress[0]["holdout_trades"] > 0:
            assert stress[0]["mean_net"] >= stress[1]["mean_net"] >= stress[2]["mean_net"]
        for sym in sr.SYMBOLS:
            sym_row = s_block["symbols"][sym]
            assert set(sym_row["regimes"].keys()) == {"bull", "bear", "chop"}
            assert len(sym_row["wfo_folds"]) == 4
            assert sym_row["dsr"]["num_trials"] == 9
            assert "risk_of_ruin_pct" in sym_row["monte_carlo"]

    # 4. CLI --use-cache loads from local SQLite HistoricalKlineStore without network calls
    cache_db = tmp_path / "hist.db"
    out_json = tmp_path / "out" / "research.json"
    with HistoricalKlineStore(str(cache_db)) as store:
        for sym in sr.SYMBOLS:
            rows = [
                {
                    "open_time": c["open_time"],
                    "close_time": c["open_time"] + day_ms - 1,
                    "open": str(c["open"]),
                    "high": str(c["high"]),
                    "low": str(c["low"]),
                    "close": str(c["close"]),
                    "volume": "100.0",
                }
                for c in _candles(wave_prices)
            ]
            store.upsert_klines(sym, "1d", rows)

    rc = sr.main(
        [
            "--use-cache",
            "--cache-db",
            str(cache_db),
            "--interval",
            "1d",
            "--days",
            "1000",
            "--folds",
            "4",
            "--embargo-bars",
            "3",
            "--output",
            str(out_json),
        ]
    )
    assert rc == 0
    written = json.loads(out_json.read_text(encoding="utf-8"))
    assert written["use_cache"] is True
    assert written["num_trials"] == 9
    assert written["candles"]["BTCUSDT"] == len(wave_prices)

from scripts import cvd_archive_study as cvd


def test_evaluate_flags_positive_filter_and_never_claims_phase3():
    # filtered events (imbalance>0) earn +60 bps gross, others -60: filter must pass.
    events = {
        s: [(i * 900_000, 1.0 if i % 2 else -1.0, 60.0 if i % 2 else -60.0) for i in range(2000)]
        for s in ("BTCUSDT", "SOLUSDT", "XRPUSDT")
    }
    report = cvd.evaluate(events, 5.0)
    assert report["gate_like_passed"] is True
    assert "does not satisfy" in report["note"]


def test_evaluate_rejects_noise():
    events = {s: [(i * 900_000, 1.0, -5.0) for i in range(2000)] for s in ("BTCUSDT", "SOLUSDT", "XRPUSDT")}
    assert cvd.evaluate(events, 5.0)["gate_like_passed"] is False

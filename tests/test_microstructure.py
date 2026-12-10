from strategy.microstructure import RollingCVD, calculate_orderbook_features


def _trade(trade_id, price="100", quantity="2", trade_time_ms=1_000, buyer_is_maker=False):
    return {
        "a": trade_id,
        "p": price,
        "q": quantity,
        "T": trade_time_ms,
        "m": buyer_is_maker,
    }


def test_orderbook_features_calculate_weighted_obi_and_microprice():
    features = calculate_orderbook_features(
        [(100, 2), (99, 2)],
        [(102, 1), (103, 1)],
    )
    expected_bid = 100 * 2 + 99 * 2 * 0.5
    expected_ask = 102 * 1 + 103 * 1 * 0.5
    assert features.valid
    assert features.obi == (expected_bid - expected_ask) / (expected_bid + expected_ask)
    assert features.microprice == (102 * 2 + 100 * 1) / 3
    assert features.microprice_delta_bps > 0


def test_orderbook_features_reject_empty_crossed_or_non_finite_book():
    assert not calculate_orderbook_features([], [(101, 1)]).valid
    assert not calculate_orderbook_features([(102, 1)], [(101, 1)]).valid
    assert not calculate_orderbook_features([(100, float("nan"))], [(101, 1)]).valid


def test_cvd_uses_aggressor_side_and_rejects_duplicate_ids():
    tracker = RollingCVD()
    assert tracker.add_trade(_trade(10, buyer_is_maker=True), received_monotonic=0)
    assert tracker.add_trade(_trade(11, trade_time_ms=2_000), received_monotonic=1)
    assert not tracker.add_trade(_trade(11, trade_time_ms=2_000), received_monotonic=1)
    for offset in range(2, 61):
        assert tracker.add_trade(
            _trade(10 + offset, trade_time_ms=(offset + 1) * 1_000),
            received_monotonic=offset,
        )
    features = tracker.snapshot(now_monotonic=60, now_epoch_ms=61_000)
    assert features.window_60s.valid
    assert features.window_60s.cvd_quote == 12_000
    assert features.window_60s.cvd_imbalance > 0
    assert not features.window_300s.valid


def test_cvd_gap_requires_a_full_window_of_contiguous_events():
    tracker = RollingCVD()
    assert tracker.add_trade(_trade(1), received_monotonic=0)
    assert tracker.add_trade(_trade(2, trade_time_ms=2_000), received_monotonic=1)
    assert tracker.add_trade(_trade(4, trade_time_ms=3_000), received_monotonic=2)
    assert not tracker.snapshot(now_monotonic=3, now_epoch_ms=4_000).window_60s.valid
    for offset in range(1, 61):
        assert tracker.add_trade(
            _trade(4 + offset, trade_time_ms=(offset + 3) * 1_000),
            received_monotonic=offset + 2,
        )
    assert tracker.snapshot(now_monotonic=62, now_epoch_ms=63_000).window_60s.valid


def test_cvd_rejects_malformed_and_reports_stale_stream():
    tracker = RollingCVD()
    assert not tracker.add_trade(_trade(1, price="nan"), received_monotonic=0)
    assert tracker.add_trade(_trade(1), received_monotonic=0)
    assert not tracker.snapshot(now_monotonic=6, now_epoch_ms=61_000).window_60s.valid


def test_cvd_bucket_and_trade_id_buffers_remain_bounded():
    tracker = RollingCVD()
    for offset in range(305):
        assert tracker.add_trade(
            _trade(offset, trade_time_ms=(offset + 1) * 1_000),
            received_monotonic=offset,
        )
    assert len(tracker._buckets) == 300

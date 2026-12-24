from datetime import datetime, timedelta, timezone
import json

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ScreenerConfig,
    ServerConfig,
    StrategyConfig,
)
from core.history_store import HistoricalKlineStore
from core.readiness import evaluate_production_readiness
from core.validation_report import check_validation_report, strategy_fingerprint
from scripts.validate_strategy import build_report


def _cfg(**risk):
    return AppConfig(
        exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(paper_trading=False, **risk),
        server=ServerConfig(),
        database=DatabaseConfig(),
    )


def _write(path, config, **changes):
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "fingerprint": strategy_fingerprint(config),
        "days": 365,
        "passed": True,
        "symbols": {"BTCUSDT": {"gate": {"passed": True}}},
    }
    path.write_text(json.dumps(report | changes))
    return path


def _gate(config, path):
    result = evaluate_production_readiness(config=config, validation_report=path)
    return next(c for c in result["checks"] if c["id"] == "strategy_validation")


def test_live_mainnet_needs_a_current_passing_report(tmp_path):
    cfg = _cfg()
    path = tmp_path / "r.json"
    assert _gate(cfg, path)["status"] == "FAIL"  # no report
    assert _gate(cfg, _write(path, cfg))["status"] == "PASS"

    old = (datetime.now(timezone.utc) - timedelta(days=91)).isoformat()
    for bad in (
        {"passed": False},
        {"symbols": {"BTCUSDT": {"gate": {"passed": False}}}},
        {"symbols": {}},
        {"generated_at": old},
        {"days": 30},
    ):
        assert not check_validation_report(cfg, _write(path, cfg, **bad))[0], bad

    _write(path, cfg)
    assert not check_validation_report(_cfg(stop_loss_pct=9.0), path)[0]  # exits changed
    assert check_validation_report(_cfg(order_quote_usdt=40.0), path)[0]  # size only
    screened = _cfg()
    screened.screener = ScreenerConfig(enabled=True)
    assert not check_validation_report(screened, path)[0]
    path.write_text("not json")
    assert not check_validation_report(cfg, path)[0]


def test_paper_mode_is_not_blocked(tmp_path):
    cfg = _cfg()
    cfg.risk.paper_trading = True
    assert _gate(cfg, tmp_path / "missing.json")["status"] == "PASS"


def test_report_from_flat_market_fails(tmp_path):
    day = 86_400_000
    end = 400 * day
    cfg = _cfg()
    cfg.strategy.kline_interval = "1d"
    cfg.strategy.enable_mtf_regime = False
    candles = [
        {"open_time": i * day, "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1}
        for i in range(400)
    ]
    with HistoricalKlineStore(str(tmp_path / "h.db")) as store:
        store.upsert_klines("BTCUSDT", "1d", candles)
        store.sync_from_binance = lambda *a, **k: None  # offline
        report = build_report(cfg, store, 365, end_ms=end)
    assert report["passed"] is False
    assert report["symbols"]["BTCUSDT"]["gate"]["passed"] is False
    assert report["fingerprint"] == strategy_fingerprint(cfg)

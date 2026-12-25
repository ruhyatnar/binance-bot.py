"""Shadow-soak trades only count for the strategy that produced them."""

from types import SimpleNamespace

from core.config import (
    AppConfig,
    DatabaseConfig,
    ExchangeConfig,
    RiskConfig,
    ServerConfig,
    StrategyConfig,
)
from core.database import DatabaseManager
from core.readiness import evaluate_production_readiness
from core.state import SystemState
from core.validation_report import strategy_fingerprint


def _cfg(tmp_path, *, min_soak=1):
    return AppConfig(
        exchange=ExchangeConfig(testnet=False, symbols=["BTCUSDT"]),
        strategy=StrategyConfig(),
        risk=RiskConfig(
            paper_trading=False,
            enable_exchange_stop_loss=True,
            min_shadow_soak_trades=min_soak,
            shadow_db_path=str(tmp_path / "shadow.db"),
        ),
        server=ServerConfig(),
        database=DatabaseConfig(path=str(tmp_path / "main.db")),
        bot_admin_token="A" * 40,
        binance_api_key="real-key",
        binance_api_secret="real-secret",
    )


def _credentials(cfg, tmp_path):
    db = DatabaseManager(str(tmp_path / "main.db"))
    try:
        res = evaluate_production_readiness(
            config=cfg, state=SystemState(), db=db, executor=SimpleNamespace(filters=None)
        )
    finally:
        db.close()
    return next(c for c in res["checks"] if c["id"] == "credentials")


def _seed(tmp_path, strategy_hash):
    db = DatabaseManager(str(tmp_path / "shadow.db"))
    try:
        pid = db.create_position(
            "BTCUSDT", 100.0, 2.0, 100.0, 95.0, 110.0, trade_group_id="g", strategy_hash=strategy_hash
        )
        db.record_grid_partial_leg(
            position_id=pid, symbol="BTCUSDT", entry_price=100.0, sold_qty=1.0, remaining_qty=1.0,
            remaining_entry_fee_usdt=0.0, realized_pnl=3.0, fee_usdt=0.0, exit_reason="grid_1",
            trade_group_id="g", executed_grid_steps_json="[0]", high_water_mark=101.0,
            stop_loss_price=95.0, take_profit_price=110.0,
        )
        db.close_position(pid, realized_pnl=2.0, status="CLOSED", exit_reason="TP")
    finally:
        db.close()


def test_soak_from_the_current_strategy_counts_including_partial_legs(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(tmp_path, strategy_fingerprint(cfg))
    check = _credentials(cfg, tmp_path)
    assert check["status"] == "PASS"
    assert "+5.00 USDT" in check["detail"]


def test_soak_from_another_strategy_is_ignored(tmp_path):
    cfg = _cfg(tmp_path)
    _seed(tmp_path, strategy_fingerprint(cfg))
    cfg.risk.stop_loss_pct += 0.5
    check = _credentials(cfg, tmp_path)
    assert check["status"] == "FAIL"
    assert "0/1" in check["detail"]


def test_zero_soak_requirement_cannot_arm_mainnet(tmp_path):
    assert _credentials(_cfg(tmp_path, min_soak=0), tmp_path)["status"] == "FAIL"

"""Out-of-sample validation report that the readiness gate requires before Live Mainnet.

Written by ``scripts/validate_strategy.py``. This is a guardrail against arming an
unvalidated or since-changed strategy, not protection against a hand-edited file.
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPORT_PATH = Path("data/reports/strategy_validation.json")
MAX_AGE_DAYS = 90
MIN_DAYS = 180

# Code and risk settings that change which trades the strategy takes or how they exit.
STRATEGY_FILES = (
    "strategy/scanner.py",
    "strategy/filters.py",
    "strategy/indicators.py",
    "strategy/trade_policy.py",
)
RISK_FIELDS = (
    "atr_sl_multiplier",
    "atr_tp_multiplier",
    "breakeven_fee_buffer_pct",
    "breakeven_trigger_pct",
    "enable_exchange_stop_loss",
    "entry_order_type",
    "estimated_fee_rate_pct",
    "grid_tp_enabled",
    "grid_tp_steps",
    "limit_entry_offset_bps",
    "limit_order_max_chase_pct",
    "limit_order_max_reprices",
    "limit_order_timeout_action",
    "limit_order_timeout_seconds",
    "pending_max_bars_ttl",
    "pending_max_runaway_atr",
    "pending_smart_cancel_enabled",
    "sl_mode",
    "stop_loss_pct",
    "symbol_cooldown_seconds",
    "take_profit_pct",
    "time_stop_seconds",
    "trailing_activation_pct",
    "trailing_amend_step_pct",
    "trailing_rsi_exhaustion_threshold",
    "trailing_rsi_tighten_factor",
    "trailing_stop_pct",
)


def _symbols(config: Any) -> list[str]:
    return sorted({str(s).upper() for s in getattr(config.exchange, "symbols", []) or []})


def strategy_fingerprint(config: Any) -> str:
    """Hash of strategy settings, trade-shaping risk settings, symbols and strategy code."""
    strategy = config.strategy
    payload = {
        "strategy": asdict(strategy) if is_dataclass(strategy) else dict(vars(strategy)),
        "risk": {name: getattr(config.risk, name, None) for name in RISK_FIELDS},
        "symbols": _symbols(config),
        "code": {
            # read_text normalises line endings, so a CRLF checkout hashes the same
            f: hashlib.sha256((_ROOT / f).read_text(encoding="utf-8").encode()).hexdigest()
            for f in STRATEGY_FILES
        },
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def check_validation_report(config: Any, path: str | Path | None = None) -> tuple[bool, str]:
    """Return (ok, detail). Anything missing, unreadable or mismatched is not ok."""
    if bool(getattr(getattr(config, "screener", None), "enabled", False)):
        return False, "screener.enabled=true trades symbols that were never validated"
    report_path = Path(path) if path is not None else DEFAULT_REPORT_PATH
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
        generated = datetime.fromisoformat(report["generated_at"])
        age_days = (datetime.now(timezone.utc) - generated).total_seconds() / 86400.0
        if report["fingerprint"] != strategy_fingerprint(config):
            return False, "strategy, symbols or exit settings changed since validation"
        if not 0.0 <= age_days <= MAX_AGE_DAYS:
            return False, f"report is {age_days:.0f} days old (max {MAX_AGE_DAYS})"
        if int(report["days"]) < MIN_DAYS:
            return False, f"report covers {report['days']} days (min {MIN_DAYS})"
        failed = [s for s in _symbols(config) if report["symbols"][s]["gate"]["passed"] is not True]
        if failed or report["passed"] is not True:
            return False, f"out-of-sample gate failed for {', '.join(failed) or 'the strategy'}"
    except FileNotFoundError:
        return False, "no report; run python -m scripts.validate_strategy"
    except Exception as exc:  # fail closed on any malformed report
        return False, f"report unreadable ({type(exc).__name__})"
    return True, f"passed {age_days:.0f}d ago on {report['days']} days"

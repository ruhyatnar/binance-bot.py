from __future__ import annotations

import pytest

from scripts.run_microstructure_collector import _configured_symbols


def test_collector_reads_only_symbols_from_exchange_config(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "exchange:\n  symbols: [BTCUSDT, SOLUSDT]\n"
        "risk:\n  paper_trading: false\n  api_key: should-not-be-read\n",
        encoding="utf-8",
    )
    assert _configured_symbols(config) == ["BTCUSDT", "SOLUSDT"]


@pytest.mark.parametrize(
    "contents",
    ["[]", "risk: {}\n", "exchange:\n  symbols: not-a-list\n"],
)
def test_collector_rejects_malformed_exchange_config(tmp_path, contents):
    config = tmp_path / "invalid.yaml"
    config.write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError):
        _configured_symbols(config)

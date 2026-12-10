import os
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = ROOT / "install.sh"


def test_install_script_passes_bash_syntax_check():
    assert INSTALL_SH.exists(), "install.sh must exist"
    result = subprocess.run(
        ["bash", "-n", str(INSTALL_SH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"bash -n failed: {result.stderr}"


def test_install_script_is_executable_and_supports_flags():
    assert os.access(INSTALL_SH, os.X_OK), "install.sh must be executable (+x)"

    help_res = subprocess.run(
        [str(INSTALL_SH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_res.returncode == 0, f"--help failed: {help_res.stderr}"
    for flag in ("--non-interactive", "--no-systemd", "--dir", "--help"):
        assert flag in help_res.stdout, f"Expected flag {flag} in --help output"


def test_fresh_install_seeds_only_a_safe_config_template():
    content = INSTALL_SH.read_text(encoding="utf-8")
    assert 'if [[ ! -f "config/config.yaml" ]]' in content
    assert 'cp "config/config.example.yaml" "config/config.yaml"' in content

    template = yaml.safe_load((ROOT / "config/config.example.yaml").read_text(encoding="utf-8"))
    assert template["exchange"]["testnet"] is True
    assert template["risk"]["paper_trading"] is True
    assert template["risk"]["armed_for_live_orders"] is False

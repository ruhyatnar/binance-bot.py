from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_SECRET_KEY_RE = re.compile(r"(SECRET|TOKEN|KEY|PASSWORD|WEBHOOK)", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(
    r"^(|your_.*|changeme|placeholder|example.*|<.*>|xxx+|replace_me.*)$",
    re.IGNORECASE,
)


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from an env file, ignoring comments and blank lines."""
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        clean_key = key.strip()
        if clean_key:
            data[clean_key] = value.strip().strip('"').strip("'")
    return data


_parse_env_file = parse_env_file


def check_env_drift(env_path: Path | str, example_path: Path | str) -> tuple[bool, list[str]]:
    """Compare .env against .env.example for missing keys or leaked secret values."""
    env_p = Path(env_path)
    example_p = Path(example_path)
    issues: list[str] = []

    if not example_p.exists():
        issues.append(f"Missing example file: {example_p}")
        return False, issues
    if not env_p.exists():
        issues.append(f"Missing env file: {env_p}")
        return False, issues

    env_vars = _parse_env_file(env_p)
    example_vars = _parse_env_file(example_p)

    for key in sorted(example_vars):
        if key not in env_vars:
            issues.append(f"Missing key in {env_p.name}: {key}")

    for key, val in sorted(example_vars.items()):
        if _SECRET_KEY_RE.search(key) and val and not _PLACEHOLDER_RE.match(val):
            issues.append(f"Potential leaked secret in {example_p.name} for key: {key}")

    return len(issues) == 0, issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check .env vs .env.example for drift or leaked secrets.")
    parser.add_argument("--env", default=".env", help="Path to .env file")
    parser.add_argument("--example", default=".env.example", help="Path to .env.example file")
    args = parser.parse_args(argv)

    ok, issues = check_env_drift(args.env, args.example)
    if ok:
        print("ENV_DRIFT_OK: no missing keys or leaked secrets detected.")
        return 0

    for issue in issues:
        print(f"ENV_DRIFT_ISSUE: {issue}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

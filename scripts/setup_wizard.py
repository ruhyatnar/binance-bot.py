from __future__ import annotations

import argparse
import errno
import getpass
import os
import re
import secrets
import shlex
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

try:
    import grp
except ImportError:  # pragma: no cover - non-POSIX fallback
    grp = None  # type: ignore[assignment]

try:
    import pwd
except ImportError:  # pragma: no cover - non-POSIX fallback
    pwd = None  # type: ignore[assignment]

import yaml

from scripts.check_env_drift import _PLACEHOLDER_RE, check_env_drift, parse_env_file
from scripts.keygen import generate_ed25519_keypair

_ENV_LINE_RE = re.compile(r"^\s*(?:#\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN_LINE_CHARS = frozenset({"\u0085", "\u2028", "\u2029"})


def validate_env_key(key: str) -> str:
    """Validate that an env variable name matches POSIX/systemd shell identifier rules."""
    cleaned = str(key or "").strip()
    if not _ENV_KEY_RE.match(cleaned):
        raise ValueError(f"Invalid environment variable key: {key!r}")
    return cleaned


def validate_env_value(key: str, value: str) -> str:
    """Reject ASCII/C1 control characters and Unicode line breaks to prevent env-file injection."""
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or (0x80 <= code <= 0x9F) or ch in _FORBIDDEN_LINE_CHARS:
            raise ValueError(f"Invalid control/line-break character in env value for {key}")
    return value


def _split_ascii_lines(raw: str) -> list[str]:
    """Split strictly on ASCII newlines (never Unicode line separators like U+2028)."""
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.endswith("\n"):
        normalized = normalized[:-1]
    return normalized.split("\n") if normalized else []


def write_env_atomic(
    env_path: Path,
    updates: dict[str, str],
    example_path: Path = Path(".env.example"),
) -> None:
    """Atomically write/update an env file with 0600 permissions."""
    clean_updates = {
        validate_env_key(k): validate_env_value(k, str(v))
        for k, v in updates.items()
    }

    env_path = Path(env_path)
    example_path = Path(example_path)
    env_path.parent.mkdir(parents=True, exist_ok=True)

    if env_path.is_file():
        base_lines = _split_ascii_lines(env_path.read_text(encoding="utf-8"))
    elif example_path.is_file():
        base_lines = _split_ascii_lines(example_path.read_text(encoding="utf-8"))
    else:
        base_lines = []

    required_keys = set(parse_env_file(example_path).keys()) if example_path.is_file() else set()
    active_keys_in_base: set[str] = set()
    for line in base_lines:
        if line.lstrip().startswith("#"):
            continue
        m = _ENV_LINE_RE.match(line)
        if m:
            active_keys_in_base.add(m.group(1))

    seen_active: set[str] = set()
    out_lines: list[str] = []

    for line in base_lines:
        match = _ENV_LINE_RE.match(line)
        if not match:
            out_lines.append(line)
            continue

        key = match.group(1)
        is_commented = line.lstrip().startswith("#")

        if key in clean_updates:
            # Skip commented example line if an active key already exists or was already emitted
            if is_commented and (key in active_keys_in_base or key in seen_active):
                out_lines.append(line)
                continue
            if key not in seen_active:
                out_lines.append(f"{key}={clean_updates[key]}")
                seen_active.add(key)
        elif not is_commented:
            if key not in seen_active:
                out_lines.append(line)
                seen_active.add(key)
        else:
            out_lines.append(line)

    for key, val in clean_updates.items():
        if key not in seen_active:
            out_lines.append(f"{key}={val}")
            seen_active.add(key)

    for key in sorted(required_keys):
        if key not in seen_active:
            out_lines.append(f"{key}=")
            seen_active.add(key)

    content = "\n".join(out_lines) + "\n"
    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=env_path.parent,
            prefix=f".{env_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, env_path)
    except (PermissionError, OSError) as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        # Under systemd ProtectSystem=strict with ReadWritePaths=-/opt/binance_bot/.env,
        # creating sibling temp files in a read-only parent directory is forbidden.
        if (
            isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM, errno.EROFS)
        ) and env_path.exists():
            fd = os.open(env_path, os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    fd = -1
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(env_path, 0o600)
            except Exception:
                if fd >= 0:
                    os.close(fd)
                raise
        else:
            raise
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def save_setup_config_atomic(
    config_path: Path,
    *,
    testnet: bool,
    paper_trading: bool,
    armed_for_live_orders: bool = False,
    host: str | None = None,
    port: int | None = None,
) -> None:
    """Atomically update setup fields in config.yaml while keeping live orders disarmed."""
    del armed_for_live_orders  # Safety rail: setup wizard never arms live orders.
    config_path = Path(config_path)
    config_path.parent.mkdir(parents=True, exist_ok=True)

    data: dict = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded

    exchange = data.get("exchange")
    if not isinstance(exchange, dict):
        exchange = {}
        data["exchange"] = exchange
    exchange["testnet"] = bool(testnet)

    risk = data.get("risk")
    if not isinstance(risk, dict):
        risk = {}
        data["risk"] = risk
    risk["paper_trading"] = bool(paper_trading)
    risk["armed_for_live_orders"] = False

    if host is not None or port is not None:
        server = data.get("server")
        if not isinstance(server, dict):
            server = {}
            data["server"] = server
        if host is not None:
            server["host"] = host
        if port is not None:
            server["port"] = int(port)

    rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    tmp_path: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=config_path.parent,
            prefix=f".{config_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(rendered)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, config_path)
    except (PermissionError, OSError) as exc:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        # Under systemd ProtectSystem=strict with ReadWritePaths=-/opt/binance_bot/.env,
        # creating sibling temp files in a read-only parent directory is forbidden.
        if (
            isinstance(exc, PermissionError) or getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM, errno.EROFS)
        ) and config_path.exists():
            fd = os.open(config_path, os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    fd = -1
                    f.write(rendered)
                    f.flush()
                    os.fsync(f.fileno())
                os.chmod(config_path, 0o600)
            except Exception:
                if fd >= 0:
                    os.close(fd)
                raise
        else:
            raise
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def ensure_admin_token(
    env_path: Path,
    example_path: Path = Path(".env.example"),
) -> tuple[str, bool]:
    """Return existing valid BOT_ADMIN_TOKEN or generate and persist a new 64-hex token."""
    env_path = Path(env_path)
    existing = parse_env_file(env_path).get("BOT_ADMIN_TOKEN", "").strip()
    if existing and not _PLACEHOLDER_RE.match(existing):
        return existing, False

    token = secrets.token_hex(32)
    write_env_atomic(env_path, {"BOT_ADMIN_TOKEN": token}, example_path=example_path)
    return token, True


def render_systemd_service(
    template_path: Path,
    *,
    user: str,
    group: str,
    workdir: Path,
) -> str:
    """Render systemd unit template with target user, group, and working directory."""
    raw = Path(template_path).read_text(encoding="utf-8")
    rendered = raw.replace("User=<LINUX_USER>", f"User={user}")
    rendered = rendered.replace("Group=<LINUX_USER>", f"Group={group}")
    rendered = rendered.replace("<LINUX_USER>", user)
    rendered = rendered.replace("/opt/binance_bot", str(workdir))
    return rendered


def _ensure_runtime_dirs(base_dir: Path = Path(".")) -> None:
    for name in ("data", "keys", "logs"):
        (base_dir / name).mkdir(parents=True, exist_ok=True)


def _install_systemd_service(workdir: Path) -> int:
    if grp is None or not hasattr(os, "getgid") or not hasattr(os, "geteuid"):
        print("Systemd service installation requires a POSIX environment.", file=sys.stderr)
        return 1

    template_path = workdir / "deploy" / "binance-bot.service"
    if not template_path.is_file():
        template_path = Path("deploy/binance-bot.service")
    user = getpass.getuser()
    group = grp.getgrgid(os.getgid()).gr_name
    sudo_user = (os.environ.get("SUDO_USER") or "").strip()
    if os.geteuid() == 0 and sudo_user and sudo_user != "root" and pwd is not None:
        try:
            pw = pwd.getpwnam(sudo_user)
            user = pw.pw_name
            group = grp.getgrgid(pw.pw_gid).gr_name
        except KeyError:
            pass
    rendered = render_systemd_service(template_path, user=user, group=group, workdir=workdir.resolve())
    target = Path("/etc/systemd/system/binance-bot.service")
    try:
        target.write_text(rendered, encoding="utf-8")
    except PermissionError:
        print(
            "Permission denied writing /etc/systemd/system/binance-bot.service.\n"
            f"Run with sudo, e.g.:\n  sudo PYTHONPATH=. {shlex.quote(sys.executable)} -m scripts.setup_wizard --install-service"
        )
        return 1
    print(f"Installed systemd service to {target} (User={user}, Group={group})")
    return 0


def _run_terminal_wizard(env_path: Path, config_path: Path, example_path: Path) -> int:
    print("\n=== Mode Trading ===")
    print("1) Testnet Paper [Default]")
    print("2) Mainnet Paper")
    print("3) Live Disarmed (mainnet, paper_trading=false, armed_for_live_orders=false)")
    mode_choice = input("Pilih mode [1/2/3] (default 1): ").strip() or "1"
    if mode_choice == "2":
        testnet, paper_trading = False, True
    elif mode_choice == "3":
        testnet, paper_trading = False, False
    else:
        testnet, paper_trading = True, True

    print("\n=== Autentikasi Binance ===")
    print("1) HMAC (API Key + API Secret) [Default]")
    print("2) Ed25519 (API Key + auto-generate keypair)")
    auth_choice = input("Pilih metode [1/2] (default 1): ").strip() or "1"
    api_key = input("BINANCE_API_KEY (kosongkan jika nanti): ").strip()
    updates: dict[str, str] = {"BINANCE_API_KEY": api_key}
    updates["BINANCE_KEY_ENVIRONMENT"] = ("testnet" if testnet else "mainnet") if api_key else ""

    if auth_choice == "2":
        try:
            priv_path, pub_path, fingerprint = generate_ed25519_keypair(out_dir="keys", force=False)
            print(f"Ed25519 public key: {pub_path} (sha256: {fingerprint})")
        except FileExistsError:
            overwrite = input("Ed25519 key sudah ada di keys/. Timpa key lama? [y/N]: ").strip().lower()
            if overwrite in {"y", "yes"}:
                priv_path, pub_path, fingerprint = generate_ed25519_keypair(out_dir="keys", force=True)
                print(f"Ed25519 public key: {pub_path} (sha256: {fingerprint})")
            else:
                priv_path = Path("keys") / "binance_ed25519.pem"
                if not priv_path.is_file():
                    print(f"Error: {priv_path} tidak ditemukan. Pilih 'y' untuk membuat ulang.", file=sys.stderr)
                    return 1
                print(f"Menggunakan Ed25519 key yang sudah ada: {priv_path}")
        updates["BINANCE_API_SECRET"] = ""
        updates["BINANCE_PRIVATE_KEY_PATH"] = str(priv_path)
    else:
        api_secret = getpass.getpass("BINANCE_API_SECRET (kosongkan jika nanti): ").strip()
        updates["BINANCE_API_SECRET"] = api_secret

    prompt_tg = "TELEGRAM_BOT_TOKEN (opsional, enter untuk lewati): "
    tg_token = (getpass.getpass(prompt_tg) if sys.stdin.isatty() else input(prompt_tg)).strip()
    tg_chat = input("TELEGRAM_CHAT_ID (opsional, enter untuk lewati): ").strip()
    discord_url = input("DISCORD_WEBHOOK_URL (opsional, enter untuk lewati): ").strip()
    if tg_token:
        updates["TELEGRAM_BOT_TOKEN"] = tg_token
    if tg_chat:
        updates["TELEGRAM_CHAT_ID"] = tg_chat
    if discord_url:
        updates["DISCORD_WEBHOOK_URL"] = discord_url

    write_env_atomic(env_path, updates, example_path=example_path)
    save_setup_config_atomic(config_path, testnet=testnet, paper_trading=paper_trading)
    print("Setup terminal selesai.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Binance Bot Setup Wizard")
    parser.add_argument("--non-interactive", action="store_true", help="Run without interactive prompts")
    parser.add_argument("--webui-only", action="store_true", help="Prepare environment for WebUI onboarding")
    parser.add_argument("--install-service", action="store_true", help="Install systemd unit file")
    parser.add_argument("--env", default=".env", help="Path to .env file")
    parser.add_argument("--config", default="config/config.yaml", help="Path to config.yaml")
    args = parser.parse_args(argv)

    env_path = Path(args.env)
    config_path = Path(args.config)
    example_path = env_path.parent / ".env.example"
    if not example_path.is_file():
        example_path = Path(".env.example")

    _ensure_runtime_dirs()

    if args.install_service:
        return _install_systemd_service(Path.cwd())

    _token, generated = ensure_admin_token(env_path, example_path=example_path)
    if args.webui_only or args.non_interactive:
        ok, issues = check_env_drift(env_path, example_path)
        if not ok:
            print(f"ENV_DRIFT_ERROR: {issues}", file=sys.stderr)
            return 1
        status = "generated" if generated else "preserved"
        print(f"Setup WebUI ready (BOT_ADMIN_TOKEN {status} in {env_path}).")
        return 0

    print("=== Binance Bot Setup Wizard ===")
    print("1) Setup cepat lewat Browser WebUI [Default]")
    print("2) Setup lengkap di Terminal")
    choice = input("Pilih metode [1/2] (default 1): ").strip() or "1"
    if choice == "2":
        return _run_terminal_wizard(env_path, config_path, example_path)

    print(f"Setup WebUI siap. BOT_ADMIN_TOKEN tersimpan di {env_path}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Threat model

Scope: one operator running the bot on their own host, with a Binance Spot API key. Out of scope: a compromised host or operator account, and Binance itself.

## Assets

- Binance API key and secret or Ed25519 private key (`.env`, `keys/`).
- `BOT_ADMIN_TOKEN`: whoever holds it can trade, panic-exit and change config.
- Funds in the Spot account.
- Audit and shadow databases (`data/`): position state and the evidence the readiness gate reads.

## Threats and controls

| Threat | Control | What is left |
|---|---|---|
| API key leaks | `.gitignore`; log redaction; `doctor` fails a key with withdrawal enabled | Use an IP allowlist on the key; `doctor` does not check it |
| Testnet key used against Mainnet or the reverse | `BINANCE_KEY_ENVIRONMENT` blanks a mismatched key | Unset marker means no check |
| Admin API reached from the network | Loopback bind by default; non-loopback needs a 32+ character token; 10 failures per IP per 300 s gives 429 | Plain HTTP: use an SSH tunnel or TLS proxy |
| Token stolen through the WebUI | Strict CSP, no external assets, `X-Frame-Options: DENY` | The browser keeps the token; use a trusted machine |
| Telegram used to control the bot | Chat allowlist; groups also need `TELEGRAM_ALLOWED_USER_IDS` | Whoever holds the bot token can read what the bot sends |
| Webhook used for SSRF | HTTPS and public addresses only | DNS can change after the check |
| Arming a strategy with no evidence | Validation report and shadow soak, both bound to the strategy hash | Neither detects hand-edited files or databases |
| Duplicate buy after a lost order response | Symbol blocked until the exchange confirms the outcome; state survives restart | Exits and post-submit local errors are not covered |
| Loss beyond what the operator intended | Notional, exposure, open-risk, daily-loss and drawdown caps | Stops can gap or slip; exposure caps default to off |
| Corrupted or newer database | WAL, `quick_check`, backups, schema version check | Restore is manual |
| Vulnerable dependency | Pinned versions; `pip-audit` and `npm audit` in CI | Accepted risk below |

## Accepted risk

**CVE-2026-92786, `lightgbm` 4.7.0** (accepted 2026-12-25). A crafted model file causes an out-of-bounds write during SHAP prediction. No fixed release is on PyPI. LightGBM is only used by offline research in `ml/`; the running bot does not import it. Do not load model files from anyone else. Remove the `--ignore-vuln` entry in CI when a fix is released.

# VSM21 paper-trading platform

This repository now contains a single-process web service and independent background workers for a **paper-only** BTCUSD/XAUTUSD analysis dashboard. It does not submit exchange orders, contains no exchange trading credentials, and has no real-money order code. The old five-minute GitHub Actions scanner has been removed; GitHub Actions is not used as the continuous engine.

## What is implemented

- Public read-only dashboard, live-data status, markets, signals, paper ledger, performance and learning summary; password-protected settings, restricted worker controls, editor, logs and audit history.
- Delta Exchange India public market API adapter. The engine verifies active product symbols before reading ticker, candles and order book. Unsupported or unavailable data is shown as missing and never fabricated. It collects 1m/5m/15m/1h/4h candles, mark price, reported volume/open interest/funding when supplied, and order-book snapshots.
- Candle-derived EMA20/50, RSI, VWAP, volume ratio, recent support/resistance and clearly labeled candidate structure/sweep/FVG/rejection observations. These observations are heuristics, not confirmed order blocks, chart patterns, liquidation heatmaps or sentiment feeds.
- Optional Gemini analysis of the verified market snapshot. Invalid, stale, low-confidence or risk/reward-invalid setups cannot open paper positions. One signal per symbol/timeframe/candle is allowed.
- SQLite persistence, paper entry/exit monitoring, fees/slippage estimates, daily loss guard, performance and ten-trade summaries. Daily SQLite snapshots are retained on the persistent disk (seven copies). User-edited strategy source is syntax checked and versioned, but **never executed or activated** by the service.
- The previous `demo_trades.json` file is archived into SQLite and supported wallet/account-style trade records are imported on first database initialization.
- Telegram notifications and allowlisted chat commands when Telegram environment variables are configured.

Market/news sentiment feeds, true heatmaps, robust historical/out-of-sample backtesting, user-code sandbox execution, off-site backups and production monitoring integrations are not enabled. The site labels these limitations rather than inventing results. SQLite on the included persistent disk is for a single Render instance; for multi-instance production use a managed PostgreSQL database and scheduled encrypted off-site backups.

## Run locally

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
export GEMINI_API_KEY='your-Gemini-key'
export TELEGRAM_BOT_TOKEN='your-Telegram-bot-token'
export TELEGRAM_CHAT_ID='your-allowlisted-chat-id'
export DATA_DIR='./data'
python app.py
```

Open `http://localhost:8000`. Read-only market, signal, trade and performance pages do not require a password. Admin settings, worker controls, editor, logs and audit APIs require `ADMIN_PASSWORD`. If it is unset, the public read-only site still starts and all admin endpoints remain locked. `/health` is a public liveness check. Use HTTPS in any hosted environment.

If Gemini is not configured, the data workers can still collect market data but will only record `NO_TRADE`. Telegram is optional; the bot only responds to the configured chat ID. Configure a dedicated Telegram bot and private chat.

## Deploy continuously on Render

1. Connect this GitHub repository to Render and create a Blueprint from `render.yaml`.
2. Set `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` as private environment variables. Optionally set a strong `ADMIN_PASSWORD` to enable private admin controls; without it, only the read-only dashboard is available. Do not put credentials in the repository or frontend.
3. Keep the persistent disk mounted at `/var/data`. SQLite requires a single service instance. Do not scale this service horizontally.
4. Confirm Render's health check at `/health`, then sign in and review `/api/health-check`. The service starts market workers automatically.
5. Check Delta product state from the deployed worker before relying on a symbol. Product IDs/symbol availability can change; an unverified symbol stays disabled.

Render's web service is always-on only on a paid always-on plan. A free service can sleep and is unsuitable for a continuous engine. GitHub is used for source control and automatic deployment, not as the worker host.

## Configuration and security notes

- Public Delta market data calls use read-only endpoints. No API key for trading is supported or required. There is deliberately no order-submission route.
- `AUTO_START_ENGINE=true` by default. `PORT`, `DATA_DIR`, `DATABASE_PATH`, `GEMINI_MODEL` and `LOG_LEVEL` can be set via environment.
- Admin session cookies are HttpOnly and SameSite; hosted deployments must use HTTPS. Use a strong unique admin password and restrict access at the hosting/network layer where possible.
- The strategy editor accepts a limited Python AST and records versions. Validation is not a security sandbox; execution remains disabled.
- Daily loss limit and risk settings are bounded by server-side validation. Risk cannot be configured above 1%, simulated leverage above 100x, or daily drawdown above 2%.

## Test

```bash
python -m unittest discover -s tests -v
```

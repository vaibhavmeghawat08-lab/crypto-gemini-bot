#!/usr/bin/env python3
"""Authenticated, paper-only Delta market dashboard and background engine."""

from __future__ import annotations

import ast
import hmac
import json
import logging
import math
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests


ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(ROOT / "data")))
DB_PATH = Path(os.environ.get("DATABASE_PATH", str(DATA_DIR / "trading.sqlite3")))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
DELTA_BASE = "https://api.india.delta.exchange"
SYMBOLS = ("BTCUSD", "XAUTUSD")
TIMEFRAMES = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400}
SESSION_COOKIE = "vsm21_admin"
SESSION_TTL = 12 * 60 * 60
LOG = logging.getLogger("vsm21")

DEFAULT_SETTINGS: dict[str, Any] = {
    "virtual_capital_inr": 2000.0,
    "leverage": 100,
    "risk_pct": 0.75,
    "daily_loss_limit_pct": 2.0,
    "entry_timeframe": "5m",
    "monitor_interval_seconds": 60,
    "min_confidence": 80,
    "min_risk_reward": 1.8,
    "max_open_positions": 2,
    "enabled_indicators": ["VWAP", "EMA20", "EMA50", "RSI", "Volume"],
    "strategies": ["EMA_VWAP_TREND", "RSI_MACD_MOMENTUM", "BREAKOUT_VOLUME"],
    "telegram_alerts": True,
    "news_analysis": False,
}

SAFE_EDITOR_SOURCE = '''"""Paper-only strategy contract. Dynamic Python execution is disabled."""

def analyze(market: dict, indicators: dict, settings: dict) -> dict:
    """Return a review proposal; live strategy activation is not supported."""
    return {"decision": "NO_TRADE", "confidence": 0, "reason": "Implement in reviewed engine code"}
'''


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _initialize(self) -> None:
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    value TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS markets (
                    symbol TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    candle_time INTEGER NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (symbol, timeframe, candle_time)
                );
                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_key TEXT NOT NULL UNIQUE,
                    symbol TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    value TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_key TEXT NOT NULL UNIQUE,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry REAL NOT NULL,
                    stop REAL NOT NULL,
                    target REAL NOT NULL,
                    quantity REAL NOT NULL,
                    notional_inr REAL NOT NULL,
                    margin_inr REAL NOT NULL,
                    fee_rate REAL NOT NULL,
                    status TEXT NOT NULL,
                    exit REAL,
                    pnl_inr REAL,
                    fees_inr REAL NOT NULL DEFAULT 0,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS app_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    component TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runtime (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strategy_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    validation TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    details TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS legacy_state (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    value TEXT NOT NULL,
                    imported_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS daily_equity (
                    date_utc TEXT PRIMARY KEY,
                    start_equity REAL NOT NULL,
                    captured_at TEXT NOT NULL
                );
                """
            )
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO settings(id,value,updated_at) VALUES(1,?,?)",
                    (json_dumps(DEFAULT_SETTINGS), utc_now()),
                )
                db.execute(
                    "INSERT INTO settings_history(value,actor,created_at) VALUES(?,?,?)",
                    (json_dumps(DEFAULT_SETTINGS), "system", utc_now()),
                )
            for key, value in {
                "desired_running": False,
                "paused": False,
                "heartbeat": None,
                "last_error": None,
            }.items():
                db.execute(
                    "INSERT OR IGNORE INTO runtime(key,value,updated_at) VALUES(?,?,?)",
                    (key, json_dumps(value), utc_now()),
                )
            legacy = ROOT / "demo_trades.json"
            if legacy.exists() and not db.execute("SELECT 1 FROM legacy_state LIMIT 1").fetchone():
                try:
                    old_data = json.loads(legacy.read_text(encoding="utf-8"))
                    db.execute(
                        "INSERT INTO legacy_state(source,value,imported_at) VALUES(?,?,?)",
                        (str(legacy.name), json_dumps(old_data), utc_now()),
                    )
                    self._migrate_legacy_trades(db, old_data)
                except (OSError, ValueError):
                    pass

    @staticmethod
    def _migrate_legacy_trades(db: sqlite3.Connection, data: dict[str, Any]) -> None:
        accounts = data.get("accounts", {})
        wallet = data.get("wallet", {})
        if accounts:
            starting_capital = sum(float(account.get("start", 0)) for account in accounts.values())
        else:
            starting_capital = float(wallet.get("start", 0))
        if 100 <= starting_capital <= 1_000_000:
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
            settings = json.loads(row["value"])
            settings["virtual_capital_inr"] = starting_capital
            db.execute(
                "UPDATE settings SET value=?,updated_at=? WHERE id=1",
                (json_dumps(settings), utc_now()),
            )
        for index, old in enumerate(data.get("trades", []), 1):
            try:
                symbol = old.get("market") or old.get("coin")
                side = old.get("signal") or old.get("direction")
                entry = float(old.get("entry") or old.get("entry_price"))
                stop = float(old["stop_loss"])
                target = float(old.get("target_2") or old.get("target_1"))
                notional = float(old["notional_inr"])
                margin = float(old.get("margin_inr", 0))
                if symbol not in SYMBOLS or side not in {"LONG", "SHORT"} or min(entry, stop, target, notional) <= 0:
                    continue
                old_status = str(old.get("status", "OPEN")).upper()
                status = "OPEN" if old_status == "OPEN" else "STOP" if "LOSS" in old_status else "TARGET"
                pnl = old.get("net_pnl")
                if pnl is None and old.get("gross_pnl") is not None:
                    pnl = float(old["gross_pnl"]) - float(old.get("fees_inr", 0))
                fee_rate = 0.00118 if symbol == "BTCUSD" else 0.000236
                value = {"legacy_trade": old, "analysis": {"strategy": old.get("strategy", "legacy")}}
                db.execute(
                    """INSERT OR IGNORE INTO trades(signal_key,symbol,side,entry,stop,target,quantity,
                       notional_inr,margin_inr,fee_rate,status,exit,pnl_inr,fees_inr,opened_at,closed_at,value)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        f"legacy:{old.get('id', index)}", symbol, side, entry, stop, target,
                        notional / (86 * entry), notional, margin, fee_rate, status,
                        old.get("exit_price") or old.get("exit"), pnl, old.get("fees_inr", 0),
                        old.get("opened_at") or utc_now(),
                        None if status == "OPEN" else old.get("closed_at") or utc_now(),
                        json_dumps(value),
                    ),
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

    def settings(self) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE id=1").fetchone()
        return json.loads(row["value"])

    def set_runtime(self, key: str, value: Any) -> None:
        with self.connect() as db:
            db.execute(
                """INSERT INTO runtime(key,value,updated_at) VALUES(?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (key, json_dumps(value), utc_now()),
            )

    def get_runtime(self) -> dict[str, Any]:
        with self.connect() as db:
            rows = db.execute("SELECT key,value FROM runtime").fetchall()
        return {row["key"]: json.loads(row["value"]) for row in rows}

    def log(self, level: str, component: str, message: str) -> None:
        safe_message = str(message)[:2000]
        with self.connect() as db:
            db.execute(
                "INSERT INTO app_logs(level,component,message,created_at) VALUES(?,?,?,?)",
                (level.upper(), component[:80], safe_message, utc_now()),
            )
            db.execute(
                "DELETE FROM app_logs WHERE id NOT IN (SELECT id FROM app_logs ORDER BY id DESC LIMIT 3000)"
            )
        getattr(LOG, level.lower(), LOG.info)("[%s] %s", component, safe_message)

    def audit(self, actor: str, action: str, details: Any) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO audit_log(actor,action,details,created_at) VALUES(?,?,?,?)",
                (actor[:120], action[:120], json_dumps(details), utc_now()),
            )

    def backup(self) -> Path:
        backup_dir = self.path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        destination = backup_dir / f"trading-{datetime.now(timezone.utc).date().isoformat()}.sqlite3"
        with self.connect() as source, sqlite3.connect(destination) as target:
            source.backup(target)
        backups = sorted(backup_dir.glob("trading-*.sqlite3"), key=lambda item: item.name, reverse=True)
        for old_backup in backups[7:]:
            old_backup.unlink()
        return destination

    def append_signal(self, key: str, symbol: str, decision: str, value: dict[str, Any]) -> bool:
        try:
            with self.connect() as db:
                db.execute(
                    "INSERT INTO signals(signal_key,symbol,decision,value,created_at) VALUES(?,?,?,?,?)",
                    (key, symbol, decision, json_dumps(value), utc_now()),
                )
            return True
        except sqlite3.IntegrityError:
            return False


class DeltaClient:
    def __init__(self):
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": "VSM21-Paper-Engine/1.0"})
        self.products: dict[str, dict[str, Any]] = {}

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        response = self.http.get(f"{DELTA_BASE}{path}", params=params, timeout=12)
        response.raise_for_status()
        payload = response.json()
        if not payload.get("success", True):
            raise RuntimeError(f"Delta API returned unsuccessful response for {path}")
        return payload.get("result")

    @staticmethod
    def rows(value: Any) -> list[dict[str, Any]]:
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            return [value]
        return []

    def verify_products(self) -> dict[str, dict[str, Any]]:
        raw = self.get_json("/v2/products")
        rows = self.rows(raw)
        verified: dict[str, dict[str, Any]] = {}
        for product in rows:
            symbol = product.get("symbol")
            state = str(product.get("state") or product.get("trading_status") or "").lower()
            if symbol in SYMBOLS and state in {"live", "active", "operational", "open"}:
                verified[symbol] = product
        self.products = verified
        return verified

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        raw = self.get_json(f"/v2/tickers/{symbol}")
        rows = self.rows(raw)
        if not rows:
            raise RuntimeError(f"Ticker unavailable for {symbol}")
        return rows[0]

    def fetch_candles(self, symbol: str, timeframe: str, limit: int = 240) -> list[dict[str, Any]]:
        if timeframe not in TIMEFRAMES:
            raise ValueError(f"Unsupported timeframe: {timeframe}")
        end = int(time.time())
        raw = self.get_json(
            "/v2/history/candles",
            {
                "resolution": timeframe,
                "symbol": symbol,
                "start": str(end - limit * TIMEFRAMES[timeframe]),
                "end": str(end),
            },
        )
        rows = self.rows(raw)
        candles = []
        for row in rows:
            try:
                candles.append(
                    {
                        "time": int(row["time"]),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": float(row.get("volume") or 0),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
            ohlc = (
                candles[-1]["open"], candles[-1]["high"], candles[-1]["low"], candles[-1]["close"],
            )
            values = ohlc + (candles[-1]["volume"],)
            if (
                not all(math.isfinite(value) for value in values)
                or not all(price > 0 for price in ohlc)
                or candles[-1]["high"] < max(candles[-1]["open"], candles[-1]["close"])
                or candles[-1]["low"] > min(candles[-1]["open"], candles[-1]["close"])
                or candles[-1]["volume"] < 0
            ):
                candles.pop()
        return sorted(candles, key=lambda candle: candle["time"])

    def fetch_orderbook(self, symbol: str) -> dict[str, Any]:
        return self.get_json(f"/v2/l2orderbook/{symbol}")


def derive_indicators(candles: list[dict[str, Any]]) -> dict[str, Any]:
    if len(candles) < 30:
        raise ValueError("Insufficient candles to calculate indicators")
    closes = [c["close"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    volumes = [c["volume"] for c in candles]

    def ema(period: int) -> float:
        alpha = 2 / (period + 1)
        result = closes[0]
        for close in closes[1:]:
            result = alpha * close + (1 - alpha) * result
        return result

    changes = [closes[index] - closes[index - 1] for index in range(1, len(closes))]
    gains = [max(change, 0) for change in changes[-14:]]
    losses = [max(-change, 0) for change in changes[-14:]]
    avg_gain = sum(gains) / max(len(gains), 1)
    avg_loss = sum(losses) / max(len(losses), 1)
    rsi = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)
    typical = [(c["high"] + c["low"] + c["close"]) / 3 for c in candles[-48:]]
    volume_sum = sum(volumes[-48:])
    vwap = sum(p * v for p, v in zip(typical, volumes[-48:])) / volume_sum if volume_sum else closes[-1]
    last = candles[-1]
    prev = candles[-2]
    swing_high = max(highs[-21:-1])
    swing_low = min(lows[-21:-1])
    observations: list[str] = []
    if last["high"] > swing_high and last["close"] < swing_high:
        observations.append("Potential buy-side liquidity sweep")
    if last["low"] < swing_low and last["close"] > swing_low:
        observations.append("Potential sell-side liquidity sweep")
    if last["close"] > swing_high:
        observations.append("Bullish structure break candidate")
    elif last["close"] < swing_low:
        observations.append("Bearish structure break candidate")
    if last["low"] > prev["high"]:
        observations.append("Bullish fair-value-gap candidate")
    elif last["high"] < prev["low"]:
        observations.append("Bearish fair-value-gap candidate")
    body = abs(last["close"] - last["open"])
    wick_up = last["high"] - max(last["open"], last["close"])
    wick_down = min(last["open"], last["close"]) - last["low"]
    if wick_down > body * 2 and last["close"] > last["open"]:
        observations.append("Bullish rejection candle candidate")
    if wick_up > body * 2 and last["close"] < last["open"]:
        observations.append("Bearish rejection candle candidate")
    baseline_volume = sum(volumes[-21:-1]) / 20
    volume_ratio = volumes[-1] / baseline_volume if baseline_volume > 0 else 0
    trend = "BULLISH" if ema(20) > ema(50) else "BEARISH"
    return {
        "ema20": round(ema(20), 8),
        "ema50": round(ema(50), 8),
        "rsi14": round(rsi, 2),
        "vwap": round(vwap, 8),
        "volume_ratio": round(volume_ratio, 3),
        "support": round(swing_low, 8),
        "resistance": round(swing_high, 8),
        "trend": trend,
        "observations": observations,
    }


class Engine:
    def __init__(self, store: Store):
        self.store = store
        self.delta = DeltaClient()
        self.stop_event = threading.Event()
        self.lifecycle_lock = threading.Lock()
        self.threads: list[threading.Thread] = []
        self._started = False

    def start(self) -> None:
        with self.lifecycle_lock:
            if self._started:
                return
            for thread in self.threads:
                thread.join(timeout=35)
                if thread.is_alive():
                    raise RuntimeError(f"Worker {thread.name} has not stopped; restart refused")
            self.threads.clear()
            self.stop_event = threading.Event()
            stop_event = self.stop_event
            self._started = True
            for symbol in SYMBOLS:
                thread = threading.Thread(
                    target=self._market_worker, args=(symbol, stop_event), daemon=True, name=f"market-{symbol}"
                )
                self.threads.append(thread)
                thread.start()
            telegram = threading.Thread(
                target=self._telegram_worker, args=(stop_event,), daemon=True, name="telegram-poller"
            )
            self.threads.append(telegram)
            telegram.start()
            reporter = threading.Thread(
                target=self._report_worker, args=(stop_event,), daemon=True, name="daily-reporter"
            )
            self.threads.append(reporter)
            reporter.start()
        self.store.set_runtime("desired_running", True)
        self.store.log("INFO", "engine", "Background workers started")

    def stop(self) -> None:
        self.store.set_runtime("desired_running", False)
        self.stop_event.set()
        self._started = False
        self.store.log("WARNING", "engine", "Stop requested; workers are shutting down")

    def restart(self) -> None:
        self.stop()
        self.start()

    def pause(self, value: bool) -> None:
        self.store.set_runtime("paused", value)
        self.store.audit("system", "engine_pause" if value else "engine_resume", {})

    def _market_worker(self, symbol: str, stop_event: threading.Event) -> None:
        name = f"market-{symbol}"
        backoff = 2
        while not stop_event.is_set():
            try:
                runtime = self.store.get_runtime()
                if runtime.get("paused"):
                    self._heartbeat(name, "paused")
                    stop_event.wait(2)
                    continue
                settings = self.store.settings()
                self._scan_symbol(symbol, settings)
                self._send_daily_report_if_due(settings)
                self._heartbeat(name, "healthy")
                backoff = 2
                stop_event.wait(max(15, int(settings["monitor_interval_seconds"])))
            except Exception as exc:
                self.store.set_runtime("last_error", f"{name}: {exc}")
                self.store.log("ERROR", name, f"{type(exc).__name__}: {exc}")
                self._heartbeat(name, "error")
                runtime = self.store.get_runtime()
                last_alert = runtime.get("critical_alert_at")
                try:
                    alert_recent = last_alert and time.time() - float(last_alert) < 300
                except (TypeError, ValueError):
                    alert_recent = False
                if not alert_recent and os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
                    send_telegram(f"⚠️ Critical paper-engine error in {name}: {type(exc).__name__}: {exc}")
                    self.store.set_runtime("critical_alert_at", time.time())
                stop_event.wait(backoff)
                backoff = min(backoff * 2, 60)

    def _heartbeat(self, name: str, state: str) -> None:
        runtime = self.store.get_runtime()
        workers = runtime.get("workers", {})
        workers[name] = {"state": state, "heartbeat": utc_now()}
        self.store.set_runtime("workers", workers)
        self.store.set_runtime("heartbeat", utc_now())

    def _scan_symbol(self, symbol: str, settings: dict[str, Any]) -> None:
        if symbol not in self.delta.products:
            self.delta.verify_products()
        product = self.delta.products.get(symbol)
        if not product:
            self.store.log("ERROR", f"market-{symbol}", "Product is not verified active on Delta India; trading disabled")
            return

        ticker = self.delta.fetch_ticker(symbol)
        mark = self._positive(ticker.get("mark_price") or ticker.get("close") or ticker.get("spot_price"))
        if mark is None:
            raise RuntimeError(f"Delta returned no valid mark price for {symbol}")
        snapshot: dict[str, Any] = {
            "symbol": symbol,
            "product_id": product.get("id") or product.get("product_id"),
            "price": mark,
            "mark_price": mark,
            "volume": ticker.get("volume"),
            "open_interest": ticker.get("oi") or ticker.get("open_interest"),
            "funding_rate": ticker.get("funding_rate"),
            "ticker_at": utc_now(),
            "source": "Delta Exchange India",
            "verified_active": True,
        }
        try:
            orderbook = self.delta.fetch_orderbook(symbol)
            snapshot["orderbook"] = self._orderbook_summary(orderbook)
        except Exception as exc:
            snapshot["orderbook"] = {"available": False, "reason": str(exc)[:180]}
        timeframe_data: dict[str, list[dict[str, Any]]] = {}
        for timeframe in TIMEFRAMES:
            candles = self.delta.fetch_candles(symbol, timeframe)
            if not candles:
                raise RuntimeError(f"No {timeframe} candles returned for {symbol}")
            timeframe_data[timeframe] = candles
            with self.store.connect() as db:
                db.executemany(
                    """INSERT OR REPLACE INTO candles(symbol,timeframe,candle_time,value)
                       VALUES(?,?,?,?)""",
                    [(symbol, timeframe, c["time"], json_dumps(c)) for c in candles[-300:]],
                )
                cutoff = candles[-1]["time"] - TIMEFRAMES[timeframe] * 3000
                db.execute(
                    "DELETE FROM candles WHERE symbol=? AND timeframe=? AND candle_time<?",
                    (symbol, timeframe, cutoff),
                )
        candle_age = int(time.time()) - timeframe_data["1m"][-1]["time"]
        if candle_age < -60 or candle_age > 180:
            raise RuntimeError(f"Delta 1m candles are stale for {symbol}; no analysis generated")
        indicators = derive_indicators(timeframe_data[settings["entry_timeframe"]])
        snapshot["indicators"] = indicators
        snapshot["timeframes"] = {
            key: {"count": len(value), "latest": value[-1]} for key, value in timeframe_data.items()
        }
        snapshot["sentiment"] = {
            "value": indicators["trend"],
            "basis": "technical trend proxy; no external sentiment feed configured",
            "is_news_sentiment": False,
        }
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO markets(symbol,value,updated_at) VALUES(?,?,?)
                   ON CONFLICT(symbol) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (symbol, json_dumps(snapshot), utc_now()),
            )
        self._capture_daily_baseline()
        self._manage_open_trades(symbol, snapshot, timeframe_data[settings["entry_timeframe"]])
        self._analyze(symbol, settings, snapshot, timeframe_data[settings["entry_timeframe"]])

    def _capture_daily_baseline(self) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        with self.store.connect() as db:
            if db.execute("SELECT 1 FROM daily_equity WHERE date_utc=?", (today,)).fetchone():
                return
            realized = db.execute(
                "SELECT COALESCE(SUM(CASE WHEN status!='OPEN' THEN pnl_inr ELSE 0 END),0) AS pnl FROM trades"
            ).fetchone()["pnl"]
            positions = db.execute("SELECT symbol,side,entry,quantity FROM trades WHERE status='OPEN'").fetchall()
            market_rows = db.execute("SELECT symbol,value FROM markets").fetchall()
        markets = {row["symbol"]: json.loads(row["value"]) for row in market_rows}
        equity = float(self.store.settings()["virtual_capital_inr"]) + float(realized)
        for position in positions:
            mark = markets.get(position["symbol"], {}).get("mark_price")
            if mark:
                direction = 1 if position["side"] == "LONG" else -1
                equity += (float(mark) - position["entry"]) * position["quantity"] * direction * 86
        with self.store.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO daily_equity(date_utc,start_equity,captured_at) VALUES(?,?,?)",
                (today, max(100.0, equity), utc_now()),
            )

    @staticmethod
    def _positive(value: Any) -> float | None:
        try:
            n = float(value)
            return n if n > 0 else None
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _orderbook_summary(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {"available": False, "reason": "Unexpected Delta order book response"}
        result = raw.get("result", raw)
        if not isinstance(result, dict):
            return {"available": False, "reason": "Order book unavailable"}
        bids, asks = result.get("buy", result.get("bids", [])), result.get("sell", result.get("asks", []))
        best_bid = bids[0] if bids else None
        best_ask = asks[0] if asks else None
        return {
            "available": bool(bids and asks),
            "best_bid": best_bid,
            "best_ask": best_ask,
            "bid_levels": len(bids),
            "ask_levels": len(asks),
        }

    def _analyze(self, symbol: str, settings: dict[str, Any], snapshot: dict[str, Any], candles: list[dict[str, Any]]) -> None:
        candle_time = candles[-1]["time"]
        signal_key = f"{symbol}:{settings['entry_timeframe']}:{candle_time}"
        with self.store.connect() as db:
            if db.execute("SELECT 1 FROM signals WHERE signal_key=?", (signal_key,)).fetchone():
                return
        if not os.environ.get("GEMINI_API_KEY"):
            result = {"decision": "NO_TRADE", "reason": "GEMINI_API_KEY is not configured", "market": snapshot}
            self.store.append_signal(signal_key, symbol, "NO_TRADE", result)
            return
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
            system = (
                "You are a paper-trading analysis assistant. Never claim certainty, fabricate data, or place real orders. "
                "Return JSON fields decision (LONG, SHORT, NO_TRADE), confidence (0-100), entry, stop, target, "
                "strategy, reason. Only use the provided market data. Require valid risk/reward and explain uncertainty."
            )
            response = client.models.generate_content(
                model=os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"),
                contents=json_dumps({"market": snapshot, "candles": candles[-80:], "settings": settings}),
                config=types.GenerateContentConfig(
                    system_instruction=system,
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            result = json.loads(response.text or "{}")
            decision = str(result.get("decision", "NO_TRADE")).upper()
            if decision not in {"LONG", "SHORT", "NO_TRADE"}:
                decision = "NO_TRADE"
            confidence = float(result.get("confidence", 0))
            entry = float(result.get("entry") or snapshot["mark_price"])
            stop = float(result.get("stop") or 0)
            target = float(result.get("target") or 0)
            if decision != "NO_TRADE":
                valid, reason = self._validate_setup(
                    decision, entry, stop, target, snapshot["mark_price"], confidence, settings
                )
                if not valid:
                    decision = "NO_TRADE"
                    result["reason"] = f"Risk checks rejected setup: {reason}"
            result.update({"decision": decision, "symbol": symbol, "analyzed_at": utc_now()})
            saved = self.store.append_signal(signal_key, symbol, decision, result)
            if saved:
                self.store.log("INFO", f"analysis-{symbol}", f"{decision} confidence={confidence:.0f}")
            if saved and decision in {"LONG", "SHORT"}:
                if settings["telegram_alerts"]:
                    send_telegram(
                        f"🔔 New paper signal: {symbol} {decision} · confidence {confidence:.0f}%\n"
                        f"Entry {entry:.4f} | SL {stop:.4f} | Target {target:.4f}. No live order."
                    )
                self._open_paper_trade(signal_key, symbol, decision, entry, stop, target, snapshot, settings, result)
        except Exception as exc:
            self.store.log("ERROR", f"analysis-{symbol}", f"AI analysis failed: {type(exc).__name__}: {exc}")

    @staticmethod
    def _validate_setup(
        side: str, entry: float, stop: float, target: float, mark: float, confidence: float, settings: dict[str, Any]
    ) -> tuple[bool, str]:
        if not all(math.isfinite(value) and value > 0 for value in (entry, stop, target, mark)):
            return False, "Prices must be positive"
        if confidence < settings["min_confidence"]:
            return False, "Confidence below configured threshold"
        if abs(entry - mark) / mark > 0.01:
            return False, "Entry is more than 1% away from verified mark price"
        risk = entry - stop if side == "LONG" else stop - entry
        reward = target - entry if side == "LONG" else entry - target
        if risk <= 0 or reward <= 0:
            return False, "Stop/target direction is invalid"
        if reward / risk < settings["min_risk_reward"]:
            return False, "Risk/reward below configured minimum"
        if risk / entry > 0.008:
            return False, "Stop distance exceeds 0.8%"
        return True, "ok"

    def _open_paper_trade(
        self,
        key: str,
        symbol: str,
        side: str,
        entry: float,
        stop: float,
        target: float,
        market: dict[str, Any],
        settings: dict[str, Any],
        analysis: dict[str, Any],
    ) -> None:
        if self.store.get_runtime().get("paused"):
            return
        starting_capital = float(settings["virtual_capital_inr"])
        today = datetime.now(timezone.utc).date().isoformat()
        with self.store.connect() as db:
            totals = db.execute(
                "SELECT COALESCE(SUM(CASE WHEN status!='OPEN' THEN pnl_inr ELSE 0 END),0) AS realized FROM trades"
            ).fetchone()
            open_rows = db.execute("SELECT symbol,side,entry,quantity FROM trades WHERE status='OPEN'").fetchall()
            market_rows = db.execute("SELECT symbol,value FROM markets").fetchall()
        current_markets = {row["symbol"]: json.loads(row["value"]) for row in market_rows}
        unrealized = 0.0
        for position in open_rows:
            mark = current_markets.get(position["symbol"], {}).get("mark_price")
            if mark:
                direction = 1 if position["side"] == "LONG" else -1
                unrealized += (float(mark) - position["entry"]) * position["quantity"] * direction * 86
        capital = max(100.0, starting_capital + float(totals["realized"]) + unrealized)
        with self.store.connect() as db:
            baseline = db.execute("SELECT start_equity FROM daily_equity WHERE date_utc=?", (today,)).fetchone()
            if baseline is None:
                db.execute(
                    "INSERT INTO daily_equity(date_utc,start_equity,captured_at) VALUES(?,?,?)",
                    (today, capital, utc_now()),
                )
                daily_start = capital
            else:
                daily_start = float(baseline["start_equity"])
        daily_pnl = capital - daily_start
        if daily_pnl <= -(daily_start * float(settings["daily_loss_limit_pct"]) / 100):
            self.store.log("WARNING", "risk", f"Daily loss cap reached; rejecting {symbol} paper trade")
            return
        risk_inr = capital * float(settings["risk_pct"]) / 100
        risk_pct_price = abs(entry - stop) / entry
        fee_rate = 0.00118 if symbol == "BTCUSD" else 0.000236
        slippage = 0.0003
        notional = risk_inr / (risk_pct_price + fee_rate + slippage)
        margin = notional / float(settings["leverage"])
        max_margin = capital / len(SYMBOLS) * 0.8
        notional = min(notional, max_margin * float(settings["leverage"]))
        margin = notional / float(settings["leverage"])
        # Notional is tracked in INR; contract quantity is denominated in USD.
        quantity = notional / (86 * entry)
        candle_time = int(market["timeframes"][settings["entry_timeframe"]]["latest"]["time"])
        with self.store.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS n FROM trades WHERE status='OPEN'"
            ).fetchone()
            if row["n"] >= int(settings["max_open_positions"]):
                return
            if db.execute(
                "SELECT 1 FROM trades WHERE symbol=? AND status='OPEN'", (symbol,)
            ).fetchone():
                return
            try:
                db.execute(
                    """INSERT INTO trades(signal_key,symbol,side,entry,stop,target,quantity,notional_inr,
                       margin_inr,fee_rate,status,opened_at,value)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        key, symbol, side, entry, stop, target, quantity, notional, margin,
                        fee_rate, "OPEN", utc_now(), json_dumps({"analysis": analysis, "candle_time": candle_time}),
                    ),
                )
            except sqlite3.IntegrityError:
                return
        self.store.log("INFO", "paper", f"Opened {side} {symbol} paper position only")
        if settings["telegram_alerts"]:
            send_telegram(
                f"📊 PAPER {symbol} {side}\nEntry {entry:.4f} | SL {stop:.4f} | TP {target:.4f}\n"
                f"Margin ₹{margin:.2f} | Max risk ~₹{risk_inr:.2f}\nNo real orders were placed."
            )

    def _manage_open_trades(self, symbol: str, market: dict[str, Any], candles: list[dict[str, Any]]) -> None:
        with self.store.connect() as db:
            rows = db.execute("SELECT * FROM trades WHERE symbol=? AND status='OPEN'", (symbol,)).fetchall()
        for row in rows:
            side = row["side"]
            trade_value = json.loads(row["value"])
            opened_candle = int(trade_value.get("candle_time", 0))
            exit_price, status = None, None
            for candle in candles:
                # Do not let price movement from before entry close a new position.
                if candle["time"] <= opened_candle:
                    continue
                stop_hit = candle["low"] <= row["stop"] if side == "LONG" else candle["high"] >= row["stop"]
                target_hit = candle["high"] >= row["target"] if side == "LONG" else candle["low"] <= row["target"]
                # Conservative when one OHLC candle crosses both levels: assume stop first.
                if stop_hit:
                    exit_price, status = row["stop"], "STOP"
                    break
                if target_hit:
                    exit_price, status = row["target"], "TARGET"
                    break
            if status is None or exit_price is None:
                continue
            direction = 1 if side == "LONG" else -1
            gross = (exit_price - row["entry"]) * row["quantity"] * direction * 86
            fee = row["notional_inr"] * row["fee_rate"]
            slippage_cost = row["notional_inr"] * 0.0003
            net = round(gross - fee - slippage_cost, 2)
            with self.store.connect() as db:
                db.execute(
                    """UPDATE trades SET status=?,exit=?,pnl_inr=?,fees_inr=?,closed_at=?
                       WHERE id=? AND status='OPEN'""",
                    (status, exit_price, net, fee + slippage_cost, utc_now(), row["id"]),
                )
            self.store.log("INFO", "paper", f"Closed {symbol} paper position at {status}; net ₹{net:.2f}")
            settings = self.store.settings()
            if settings["telegram_alerts"]:
                send_telegram(f"📣 PAPER {symbol} {status} at {exit_price:.4f}; net P&L ₹{net:.2f}")
            self._maybe_daily_report()
            self._review_every_ten_trades(settings)

    def _review_every_ten_trades(self, settings: dict[str, Any]) -> None:
        with self.store.connect() as db:
            count = db.execute("SELECT COUNT(*) AS n FROM trades WHERE status!='OPEN'").fetchone()["n"]
            if count == 0 or count % 10:
                return
            latest = db.execute(
                "SELECT value FROM audit_log WHERE action='ten_trade_review' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if latest:
                prior = json.loads(latest["value"])
                if prior.get("trade_count") == count:
                    return
            trades = [dict(row) for row in db.execute("SELECT * FROM trades WHERE status!='OPEN' ORDER BY id")]
        wins = [trade for trade in trades if float(trade["pnl_inr"] or 0) > 0]
        losses = [trade for trade in trades if float(trade["pnl_inr"] or 0) < 0]
        gross_win = sum(float(trade["pnl_inr"] or 0) for trade in wins)
        gross_loss = abs(sum(float(trade["pnl_inr"] or 0) for trade in losses))
        groups: dict[str, dict[str, float]] = {}
        running_equity = float(settings["virtual_capital_inr"])
        peak_equity = running_equity
        max_drawdown_pct = 0.0
        for trade in trades:
            try:
                value = json.loads(trade["value"])
                strategy = str(value.get("analysis", {}).get("strategy", "unspecified"))
            except (TypeError, ValueError):
                strategy = "unspecified"
            group = groups.setdefault(strategy, {"trades": 0, "net_pnl_inr": 0.0})
            group["trades"] += 1
            group["net_pnl_inr"] += float(trade["pnl_inr"] or 0)
            running_equity += float(trade["pnl_inr"] or 0)
            peak_equity = max(peak_equity, running_equity)
            if peak_equity:
                max_drawdown_pct = max(max_drawdown_pct, (peak_equity - running_equity) / peak_equity * 100)
        report = {
            "trade_count": count,
            "win_rate_pct": round(len(wins) / count * 100, 2),
            "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else None,
            "max_drawdown_pct": round(max_drawdown_pct, 3),
            "strategy_results": groups,
            "risk_change": "none; automatic risk increases are disabled",
            "out_of_sample_test": "not available",
        }
        self.store.audit("system", "ten_trade_review", report)
        self.store.log("INFO", "learning", f"Completed paper-trade review at {count} closed trades")
        if settings["telegram_alerts"]:
            send_telegram(
                f"📊 {count}-trade review\nWin rate {report['win_rate_pct']}% | "
                f"Profit factor {report['profit_factor'] or '—'}\nRisk changes: none."
            )

    def _maybe_daily_report(self) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        with self.store.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(pnl_inr),0) AS pnl FROM trades WHERE status!='OPEN' AND closed_at LIKE ?",
                (today + "%",),
            ).fetchone()
        self.store.set_runtime("daily_summary", {"date": today, "closed_trades": row["n"], "pnl_inr": row["pnl"]})

    def _send_daily_report_if_due(self, settings: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)
        if now.hour != 23 or now.minute < 55:
            return
        today = now.date().isoformat()
        runtime = self.store.get_runtime()
        if runtime.get("daily_report_sent") == today:
            return
        with self.store.connect() as db:
            result = db.execute(
                """SELECT COUNT(*) AS trades,
                          COALESCE(SUM(CASE WHEN pnl_inr>0 THEN 1 ELSE 0 END),0) AS wins,
                          COALESCE(SUM(pnl_inr),0) AS pnl
                   FROM trades WHERE status!='OPEN' AND closed_at LIKE ?""",
                (today + "%",),
            ).fetchone()
        summary = {
            "date_utc": today,
            "closed_trades": result["trades"],
            "wins": result["wins"],
            "net_pnl_inr": round(float(result["pnl"]), 2),
        }
        self.store.set_runtime("daily_report_sent", today)
        self.store.set_runtime("daily_summary", summary)
        self.store.log("INFO", "report", f"Daily paper P&L report: {summary}")
        try:
            backup = self.store.backup()
            self.store.set_runtime("last_backup", {"path": backup.name, "created_at": utc_now()})
            self.store.log("INFO", "backup", f"Created local SQLite snapshot {backup.name}")
        except Exception as exc:
            self.store.set_runtime("backup_error", str(exc))
            self.store.log("ERROR", "backup", f"SQLite snapshot failed: {exc}")
        if settings["telegram_alerts"]:
            send_telegram(
                f"📈 Daily paper report ({today} UTC)\nClosed {summary['closed_trades']} "
                f"({summary['wins']} wins) | Net P&L ₹{summary['net_pnl_inr']:.2f}"
            )

    def _report_worker(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                self._send_daily_report_if_due(self.store.settings())
                self._heartbeat("daily-reporter", "healthy")
            except Exception as exc:
                self.store.log("ERROR", "daily-reporter", f"Report generation failed: {exc}")
            stop_event.wait(30)

    def _telegram_worker(self, stop_event: threading.Event) -> None:
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        allowed_chat = os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not allowed_chat:
            self._heartbeat("telegram", "not_configured")
            return
        offset = 0
        while not stop_event.is_set():
            try:
                response = requests.get(
                    f"https://api.telegram.org/bot{token}/getUpdates",
                    params={"timeout": 25, "offset": offset},
                    timeout=30,
                )
                response.raise_for_status()
                for update in response.json().get("result", []):
                    offset = max(offset, int(update.get("update_id", 0)) + 1)
                    message = update.get("message", {})
                    chat_id = str(message.get("chat", {}).get("id", ""))
                    text = str(message.get("text", "")).strip()
                    if chat_id == allowed_chat and text.startswith("/"):
                        self._telegram_command(chat_id, text.split()[0].lower())
                self._heartbeat("telegram", "healthy")
            except Exception as exc:
                self.store.log("ERROR", "telegram", f"Polling failed: {type(exc).__name__}")
                stop_event.wait(5)

    def _telegram_command(self, chat_id: str, command: str) -> None:
        runtime = self.store.get_runtime()
        with self.store.connect() as db:
            trades = [dict(row) for row in db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 10")]
            signals = [json.loads(row["value"]) for row in db.execute("SELECT value FROM signals ORDER BY id DESC LIMIT 8")]
            totals = db.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(pnl_inr),0) AS pnl FROM trades WHERE status!='OPEN'"
            ).fetchone()
        if command in {"/start", "/help"}:
            text = "VSM21 paper-only bot. Commands: /status /signals /balance /performance /settings /pause /resume /report"
        elif command == "/status":
            text = f"Engine: {'paused' if runtime.get('paused') else 'running'} | Heartbeat: {runtime.get('heartbeat')}"
        elif command == "/signals":
            text = "\n".join(f"{s.get('symbol')} {s.get('decision')}" for s in signals) or "No signals recorded"
        elif command == "/balance":
            text = f"Virtual capital: ₹{self.store.settings()['virtual_capital_inr']:.2f}; real orders disabled."
        elif command == "/performance":
            text = f"Closed paper trades: {totals['n']} | Net P&L: ₹{totals['pnl']:.2f}"
        elif command == "/settings":
            settings = self.store.settings()
            text = f"Risk {settings['risk_pct']}% | Leverage {settings['leverage']}x | Confidence {settings['min_confidence']}%"
        elif command == "/pause":
            self.pause(True)
            text = "Paper signal engine paused."
        elif command == "/resume":
            self.pause(False)
            text = "Paper signal engine resumed."
        elif command == "/report":
            text = f"Trades: {totals['n']} | Net P&L: ₹{totals['pnl']:.2f} | Open: {sum(t['status']=='OPEN' for t in trades)}"
        else:
            text = "Unknown command. Try /status."
        try:
            requests.post(
                f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                timeout=10,
            ).raise_for_status()
        except Exception as exc:
            self.store.log("ERROR", "telegram", f"Command response failed: {type(exc).__name__}")


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        LOG.error("Telegram notification failed: %s", type(exc).__name__)


def validate_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Settings must be a JSON object")
    unknown = set(value) - set(DEFAULT_SETTINGS)
    if unknown:
        raise ValueError(f"Unknown settings: {', '.join(sorted(unknown))}")
    merged = {**DEFAULT_SETTINGS, **value}
    checks = {
        "virtual_capital_inr": (100, 1_000_000),
        "leverage": (1, 100),
        "risk_pct": (0.5, 1.0),
        "daily_loss_limit_pct": (0.5, 2.0),
        "monitor_interval_seconds": (15, 3600),
        "min_confidence": (50, 100),
        "min_risk_reward": (1.0, 10.0),
        "max_open_positions": (1, 2),
    }
    for key, (minimum, maximum) in checks.items():
        try:
            number = float(merged[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be numeric") from exc
        if not minimum <= number <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum}")
        if key in {"leverage", "monitor_interval_seconds", "min_confidence", "max_open_positions"} and not number.is_integer():
            raise ValueError(f"{key} must be a whole number")
        merged[key] = int(number) if key in {"leverage", "monitor_interval_seconds", "min_confidence", "max_open_positions"} else number
    if merged["entry_timeframe"] not in TIMEFRAMES:
        raise ValueError("entry_timeframe is not supported")
    if not isinstance(merged["enabled_indicators"], list) or not isinstance(merged["strategies"], list):
        raise ValueError("indicators and strategies must be lists")
    if any(not isinstance(item, str) or len(item) > 40 for item in merged["enabled_indicators"] + merged["strategies"]):
        raise ValueError("Invalid indicator or strategy entry")
    if not isinstance(merged["telegram_alerts"], bool) or not isinstance(merged["news_analysis"], bool):
        raise ValueError("Alert and news switches must be boolean")
    return merged


def validate_strategy_source(source: str) -> dict[str, Any]:
    if len(source) > 30_000:
        raise ValueError("Strategy source exceeds the 30 KB limit")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {"valid": False, "error": f"Line {exc.lineno}: {exc.msg}"}
    forbidden = {
        "Import", "ImportFrom", "Global", "Nonlocal", "ClassDef", "With", "AsyncWith",
        "Try", "Raise", "Delete", "Lambda", "Await", "Yield", "YieldFrom",
    }
    for node in ast.walk(tree):
        if type(node).__name__ in forbidden:
            return {"valid": False, "error": f"Unsupported construct: {type(node).__name__}"}
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {
            "exec", "eval", "compile", "open", "__import__", "input",
        }:
            return {"valid": False, "error": f"Forbidden call: {node.func.id}"}
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return {"valid": False, "error": "Dunder attribute access is forbidden"}
    return {
        "valid": True,
        "note": "Syntax and restricted AST checks passed. User code is stored only; it is not executed or activated.",
    }


STORE = Store(DB_PATH)
ENGINE = Engine(STORE)
SESSIONS: dict[str, float] = {}
SESSIONS_LOCK = threading.Lock()
LOGIN_FAILURES: dict[str, list[float]] = {}
LOGIN_LOCK = threading.Lock()


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "VSM21/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("http %s - %s", self.address_string(), fmt % args)

    def _json(self, status: int, value: Any, headers: dict[str, str] | None = None) -> None:
        payload = json_dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'self'")
        if headers:
            for key, val in headers.items():
                self.send_header(key, val)
        self.end_headers()
        self.wfile.write(payload)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 50_000:
            raise ValueError("Request body is too large")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object")
        return data

    def _session(self) -> str | None:
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        morsel = cookie.get(SESSION_COOKIE)
        if not morsel:
            return None
        token = morsel.value
        with SESSIONS_LOCK:
            expires = SESSIONS.get(token)
            if expires is None or expires < time.time():
                SESSIONS.pop(token, None)
                return None
            SESSIONS[token] = time.time() + SESSION_TTL
        return token

    def _require_admin(self) -> bool:
        if self._session():
            return True
        self._json(HTTPStatus.UNAUTHORIZED, {"error": "Admin authentication required"})
        return False

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in {"/", "/index.html"}:
            self._serve_index()
            return
        if path == "/health":
            self._json(200, {"ok": True, "time": utc_now(), "paper_only": True})
            return
        if path == "/api/auth/status":
            self._json(200, {"authenticated": bool(self._session())})
            return
        if path == "/api/auth/logout":
            token = self._session()
            if token:
                with SESSIONS_LOCK:
                    SESSIONS.pop(token, None)
            self._json(200, {"ok": True}, {"Set-Cookie": f"{SESSION_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0"})
            return
        public_paths = {"/api/dashboard", "/api/markets", "/api/candles", "/api/signals", "/api/trades", "/api/status"}
        is_admin = bool(self._session())
        if not is_admin and path not in public_paths:
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Admin authentication required"})
            return
        try:
            if path == "/api/status":
                status = self._status()
                if not is_admin:
                    status = {
                        "ok": status["ok"],
                        "paper_only": True,
                        "real_orders_enabled": False,
                        "database": status["database"],
                        "engine_running": status["desired_running"],
                        "paused": status["paused"],
                        "delta_verified_symbols": status["delta_verified_symbols"],
                    }
                self._json(200, status)
            elif path == "/api/dashboard":
                dashboard = self._dashboard()
                if not is_admin:
                    dashboard.pop("status", None)
                self._json(200, dashboard)
            elif path == "/api/settings":
                self._json(200, STORE.settings())
            elif path == "/api/markets":
                self._json(200, self._markets())
            elif path == "/api/candles":
                self._json(200, self._candles())
            elif path == "/api/signals":
                rows = self._rows_json("signals", 100)
                self._json(200, rows if is_admin else [self._public_signal(row) for row in rows])
            elif path == "/api/trades":
                rows = self._trades()
                self._json(200, rows if is_admin else [self._public_trade(row) for row in rows])
            elif path == "/api/logs":
                self._json(200, self._logs())
            elif path == "/api/audit":
                self._json(200, self._audit())
            elif path == "/api/strategy":
                self._json(200, self._strategy())
            elif path == "/api/health-check":
                self._json(200, self._health_check())
            else:
                self._json(404, {"error": "Not found"})
        except Exception as exc:
            STORE.log("ERROR", "http", f"GET {path}: {type(exc).__name__}: {exc}")
            if isinstance(exc, ValueError):
                self._json(400, {"error": str(exc)})
            else:
                self._json(500, {"error": "Internal server error"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(400, {"error": str(exc)})
            return
        if path == "/api/auth/login":
            self._login(body)
            return
        if not self._require_admin():
            return
        actor = "admin"
        try:
            if path == "/api/settings":
                self._save_settings(body, actor)
            elif path == "/api/settings/rollback":
                self._rollback_settings(actor)
            elif path == "/api/engine":
                self._engine_action(body, actor)
            elif path == "/api/logs/clear":
                with STORE.connect() as db:
                    db.execute("DELETE FROM app_logs")
                STORE.audit(actor, "clear_logs", {})
                self._json(200, {"ok": True})
            elif path == "/api/strategy":
                self._save_strategy(body, actor)
            elif path == "/api/strategy/rollback":
                self._rollback_strategy(body, actor)
            elif path == "/api/strategy/backtest":
                self._backtest(actor)
            elif path == "/api/strategy/activate":
                self._json(409, {"error": "Dynamic code execution is disabled; deploy reviewed engine code instead"})
            else:
                self._json(404, {"error": "Not found"})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            STORE.log("ERROR", "http", f"POST {path}: {type(exc).__name__}: {exc}")
            self._json(500, {"error": "Internal server error"})

    def _serve_index(self) -> None:
        try:
            content = (ROOT / "index.html").read_bytes()
        except OSError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'")
        self.end_headers()
        self.wfile.write(content)

    def _login(self, body: dict[str, Any]) -> None:
        expected = os.environ.get("ADMIN_PASSWORD", "")
        password = body.get("password", "")
        address = self.client_address[0]
        now = time.time()
        with LOGIN_LOCK:
            recent = [stamp for stamp in LOGIN_FAILURES.get(address, []) if now - stamp < 60]
            LOGIN_FAILURES[address] = recent
            blocked = len(recent) >= 6
        if blocked:
            self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Too many login attempts; try again in one minute"})
            return
        if not expected or not isinstance(password, str) or not hmac.compare_digest(password, expected):
            with LOGIN_LOCK:
                LOGIN_FAILURES[address].append(now)
            STORE.audit("anonymous", "login_failed", {})
            time.sleep(0.25)
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid credentials"})
            return
        with LOGIN_LOCK:
            LOGIN_FAILURES.pop(address, None)
        token = secrets.token_urlsafe(32)
        with SESSIONS_LOCK:
            SESSIONS[token] = time.time() + SESSION_TTL
        STORE.audit("admin", "login", {})
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "https") == "https" else ""
        self._json(200, {"ok": True}, {"Set-Cookie": f"{SESSION_COOKIE}={token}; Path=/; HttpOnly{secure}; SameSite=Strict; Max-Age={SESSION_TTL}"})

    def _save_settings(self, body: dict[str, Any], actor: str) -> None:
        proposed = validate_settings(body)
        current = STORE.settings()
        with STORE.connect() as db:
            db.execute("INSERT INTO settings_history(value,actor,created_at) VALUES(?,?,?)", (json_dumps(current), actor, utc_now()))
            db.execute("UPDATE settings SET value=?,updated_at=? WHERE id=1", (json_dumps(proposed), utc_now()))
            db.execute("INSERT INTO settings_history(value,actor,created_at) VALUES(?,?,?)", (json_dumps(proposed), actor, utc_now()))
        STORE.audit(actor, "settings_update", {"keys": sorted(proposed)})
        STORE.log("INFO", "settings", "Validated settings activated")
        self._json(200, {"ok": True, "settings": proposed})

    def _rollback_settings(self, actor: str) -> None:
        with STORE.connect() as db:
            rows = db.execute("SELECT value FROM settings_history ORDER BY id DESC LIMIT 2").fetchall()
            if len(rows) < 2:
                raise ValueError("No previous settings version is available")
            previous = validate_settings(json.loads(rows[1]["value"]))
            db.execute("UPDATE settings SET value=?,updated_at=? WHERE id=1", (json_dumps(previous), utc_now()))
            db.execute("INSERT INTO settings_history(value,actor,created_at) VALUES(?,?,?)", (json_dumps(previous), actor, utc_now()))
        STORE.audit(actor, "settings_rollback", {})
        self._json(200, {"ok": True, "settings": previous})

    def _engine_action(self, body: dict[str, Any], actor: str) -> None:
        action = body.get("action")
        if action == "start":
            ENGINE.start()
        elif action == "stop":
            ENGINE.stop()
        elif action == "restart":
            ENGINE.restart()
        elif action == "pause":
            ENGINE.pause(True)
        elif action == "resume":
            ENGINE.pause(False)
        else:
            raise ValueError("Unsupported engine action")
        STORE.audit(actor, f"engine_{action}", {})
        self._json(200, {"ok": True, "status": self._status()})

    def _save_strategy(self, body: dict[str, Any], actor: str) -> None:
        source = body.get("source")
        if not isinstance(source, str):
            raise ValueError("source must be a string")
        result = validate_strategy_source(source)
        with STORE.connect() as db:
            cursor = db.execute(
                "INSERT INTO strategy_versions(source,status,validation,actor,created_at) VALUES(?,?,?,?,?)",
                (source, "validated" if result["valid"] else "rejected", json_dumps(result), actor, utc_now()),
            )
            version = cursor.lastrowid
        STORE.audit(actor, "strategy_save", {"version": version, "valid": result["valid"]})
        self._json(200 if result["valid"] else 400, {"version": version, **result})

    def _rollback_strategy(self, body: dict[str, Any], actor: str) -> None:
        try:
            version_id = int(body.get("version_id", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("version_id must be an integer") from exc
        with STORE.connect() as db:
            row = db.execute("SELECT source FROM strategy_versions WHERE id=?", (version_id,)).fetchone()
            if not row:
                raise ValueError("Strategy version not found")
            source = row["source"]
        validation = validate_strategy_source(source)
        if not validation["valid"]:
            raise ValueError("Stored strategy version failed current validation")
        with STORE.connect() as db:
            cursor = db.execute(
                "INSERT INTO strategy_versions(source,status,validation,actor,created_at) VALUES(?,?,?,?,?)",
                (source, "rollback-copy", json_dumps(validation), actor, utc_now()),
            )
            restored_id = cursor.lastrowid
        STORE.audit(actor, "strategy_rollback", {"source_version": version_id, "restored_version": restored_id})
        self._json(200, {"ok": True, "version": restored_id, **validation})

    def _backtest(self, actor: str) -> None:
        with STORE.connect() as db:
            trades = [dict(row) for row in db.execute("SELECT * FROM trades WHERE status!='OPEN' ORDER BY id")]
        wins = [trade for trade in trades if (trade["pnl_inr"] or 0) > 0]
        losses = [trade for trade in trades if (trade["pnl_inr"] or 0) < 0]
        gross_win = sum(trade["pnl_inr"] for trade in wins)
        gross_loss = abs(sum(trade["pnl_inr"] for trade in losses))
        report = {
            "source": "historical paper-trade ledger; not a market backtest",
            "closed_trades": len(trades),
            "win_rate_pct": round(len(wins) / len(trades) * 100, 2) if trades else 0,
            "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else None,
            "net_pnl_inr": round(sum((trade["pnl_inr"] or 0) for trade in trades), 2),
            "activation_allowed": False,
        }
        STORE.audit(actor, "strategy_preview_report", report)
        self._json(200, report)

    def _status(self) -> dict[str, Any]:
        runtime = STORE.get_runtime()
        with STORE.connect() as db:
            db.execute("SELECT 1").fetchone()
        return {
            "ok": True,
            "paper_only": True,
            "real_orders_enabled": False,
            "database": "healthy",
            "engine_threads_alive": [t.name for t in ENGINE.threads if t.is_alive()],
            "workers": runtime.get("workers", {}),
            "heartbeat": runtime.get("heartbeat"),
            "paused": runtime.get("paused", False),
            "desired_running": runtime.get("desired_running", False),
            "last_error": runtime.get("last_error"),
            "telegram_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")),
            "ai_configured": bool(os.environ.get("GEMINI_API_KEY")),
            "delta_verified_symbols": sorted(ENGINE.delta.products),
        }

    def _health_check(self) -> dict[str, Any]:
        result = self._status()
        result["delta"] = {"configured": True, "verified_symbols": sorted(ENGINE.delta.products)}
        result["telegram"] = {"configured": result["telegram_configured"]}
        result["backup"] = {
            "last_local_snapshot": STORE.get_runtime().get("last_backup"),
            "error": STORE.get_runtime().get("backup_error"),
            "note": "Daily local snapshots retained on the persistent disk; configure off-site managed backups for disaster recovery.",
        }
        return result

    def _dashboard(self) -> dict[str, Any]:
        settings = STORE.settings()
        markets = self._markets()
        trades = self._trades()
        closed = [t for t in trades if t["status"] != "OPEN"]
        pnl = round(sum(float(t["pnl_inr"] or 0) for t in closed), 2)
        equity = settings["virtual_capital_inr"] + pnl
        peak, max_dd = settings["virtual_capital_inr"], 0.0
        running = settings["virtual_capital_inr"]
        for trade in sorted(closed, key=lambda t: t["closed_at"] or ""):
            running += float(trade["pnl_inr"] or 0)
            peak = max(peak, running)
            max_dd = max(max_dd, (peak - running) / peak * 100 if peak else 0)
        wins = sum(1 for t in closed if float(t["pnl_inr"] or 0) > 0)
        return {
            "virtual_capital_inr": settings["virtual_capital_inr"],
            "equity_inr": round(equity, 2),
            "net_pnl_inr": pnl,
            "open_positions": [
                self._public_trade(t) for t in trades if t["status"] == "OPEN"
            ],
            "closed_trades": len(closed),
            "profit_factor": self._profit_factor(closed),
            "win_rate_pct": round(wins / len(closed) * 100, 2) if closed else 0,
            "max_drawdown_pct": round(max_dd, 2),
            "markets": markets,
            "status": self._status(),
        }

    @staticmethod
    def _profit_factor(closed: list[dict[str, Any]]) -> float | None:
        gross_profit = sum(float(t["pnl_inr"] or 0) for t in closed if float(t["pnl_inr"] or 0) > 0)
        gross_loss = abs(sum(float(t["pnl_inr"] or 0) for t in closed if float(t["pnl_inr"] or 0) < 0))
        return round(gross_profit / gross_loss, 3) if gross_loss else None

    def _markets(self) -> dict[str, Any]:
        with STORE.connect() as db:
            rows = db.execute("SELECT symbol,value FROM markets").fetchall()
        return {row["symbol"]: json.loads(row["value"]) for row in rows}

    @staticmethod
    def _public_signal(row: dict[str, Any]) -> dict[str, Any]:
        value = row.get("value", {})
        safe_value = {
            key: value[key] for key in ("confidence", "strategy", "reason", "entry", "stop", "target")
            if key in value
        }
        return {key: row[key] for key in ("id", "symbol", "decision", "created_at")} | {"value": safe_value}

    @staticmethod
    def _public_trade(trade: dict[str, Any]) -> dict[str, Any]:
        fields = (
            "id", "symbol", "side", "entry", "stop", "target", "quantity", "notional_inr",
            "margin_inr", "status", "exit", "pnl_inr", "fees_inr", "opened_at", "closed_at",
            "unrealized_pnl_inr",
        )
        return {key: trade[key] for key in fields}

    def _candles(self) -> list[dict[str, Any]]:
        query = parse_qs(urlparse(self.path).query)
        symbol = query.get("symbol", [""])[0]
        timeframe = query.get("timeframe", [""])[0]
        if symbol not in SYMBOLS or timeframe not in TIMEFRAMES:
            raise ValueError("A supported market and timeframe are required")
        with STORE.connect() as db:
            rows = db.execute(
                """SELECT value FROM candles WHERE symbol=? AND timeframe=?
                   ORDER BY candle_time DESC LIMIT 240""",
                (symbol, timeframe),
            ).fetchall()
        return [json.loads(row["value"]) for row in reversed(rows)]

    def _trades(self) -> list[dict[str, Any]]:
        with STORE.connect() as db:
            rows = db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 500").fetchall()
        result = []
        for row in rows:
            trade = dict(row)
            mark = self._markets().get(trade["symbol"], {}).get("mark_price", trade["entry"])
            direction = 1 if trade["side"] == "LONG" else -1
            trade["unrealized_pnl_inr"] = (
                round((mark - trade["entry"]) * trade["quantity"] * direction * 86, 2)
                if trade["status"] == "OPEN" else 0
            )
            trade["value"] = json.loads(trade["value"])
            result.append(trade)
        return result

    def _rows_json(self, table: str, limit: int) -> list[dict[str, Any]]:
        if table != "signals":
            raise ValueError("Unsupported table")
        with STORE.connect() as db:
            rows = db.execute("SELECT * FROM signals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "value": json.loads(row["value"])} for row in rows]

    def _logs(self) -> list[dict[str, Any]]:
        query = parse_qs(urlparse(self.path).query)
        limit = min(500, max(1, int(query.get("limit", ["200"])[0])))
        with STORE.connect() as db:
            rows = db.execute("SELECT * FROM app_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(row) for row in rows]

    def _audit(self) -> list[dict[str, Any]]:
        with STORE.connect() as db:
            rows = db.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 300").fetchall()
        return [dict(row) for row in rows]

    def _strategy(self) -> dict[str, Any]:
        with STORE.connect() as db:
            rows = db.execute("SELECT * FROM strategy_versions ORDER BY id DESC LIMIT 100").fetchall()
        latest = dict(rows[0]) if rows else None
        return {
            "source": latest["source"] if latest else SAFE_EDITOR_SOURCE,
            "versions": [{**dict(row), "validation": json.loads(row["validation"])} for row in rows],
            "execution_enabled": False,
        }


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    server = ThreadingHTTPServer((HOST, PORT), RequestHandler)
    server.daemon_threads = True
    STORE.log("INFO", "application", f"Web service listening on {HOST}:{PORT}")
    if os.environ.get("AUTO_START_ENGINE", "true").lower() == "true":
        ENGINE.start()
    else:
        STORE.set_runtime("desired_running", False)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        ENGINE.stop()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()

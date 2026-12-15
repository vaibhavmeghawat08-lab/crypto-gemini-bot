import os
import tempfile
import threading
import unittest
from pathlib import Path
from http.server import ThreadingHTTPServer
from unittest.mock import patch

TEST_DATA = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = TEST_DATA.name
os.environ["DATABASE_PATH"] = str(Path(TEST_DATA.name) / "import.sqlite3")

import app


class SettingsAndEditorTests(unittest.TestCase):
    def test_settings_validate_risk_limits_and_timeframe(self):
        settings = app.validate_settings({"risk_pct": 1.0, "entry_timeframe": "15m"})
        self.assertEqual(settings["risk_pct"], 1.0)
        self.assertEqual(settings["entry_timeframe"], "15m")
        with self.assertRaises(ValueError):
            app.validate_settings({"risk_pct": 1.5})
        with self.assertRaises(ValueError):
            app.validate_settings({"entry_timeframe": "30m"})
        with self.assertRaises(ValueError):
            app.validate_settings({"leverage": 2.5})
        with self.assertRaises(ValueError):
            app.validate_settings({"unrecognized_setting": True})

    def test_strategy_source_validation_never_executes_code(self):
        self.assertTrue(app.validate_strategy_source("def analyze(market):\n    return {'decision': 'NO_TRADE'}")["valid"])
        self.assertFalse(app.validate_strategy_source("import os")["valid"])
        self.assertFalse(app.validate_strategy_source("exec('print(1)')")["valid"])
        self.assertFalse(app.validate_strategy_source("def invalid(:")["valid"])


class MarketDataTests(unittest.TestCase):
    def test_active_delta_products_are_explicitly_verified(self):
        client = app.DeltaClient()
        client.get_json = lambda path, params=None: [
            {"symbol": "BTCUSD", "state": "live", "id": 1},
            {"symbol": "XAUTUSD", "state": "expired", "id": 2},
            {"symbol": "ETHUSD", "state": "live", "id": 3},
        ]
        products = client.verify_products()
        self.assertEqual(set(products), {"BTCUSD"})

    def test_indicators_derive_from_supplied_candles(self):
        candles = [
            {"time": i, "open": 100 + i, "high": 102 + i, "low": 99 + i, "close": 101 + i, "volume": 10}
            for i in range(60)
        ]
        result = app.derive_indicators(candles)
        self.assertGreater(result["ema20"], result["ema50"])
        self.assertEqual(result["volume_ratio"], 1.0)
        self.assertEqual(result["trend"], "BULLISH")


class PaperTradeTests(unittest.TestCase):
    def setUp(self):
        self.store = app.Store(Path(TEST_DATA.name) / f"{self._testMethodName}.sqlite3")
        self.engine = app.Engine(self.store)

    def test_open_and_close_trade_uses_inr_usd_conversion(self):
        market = {"timeframes": {"5m": {"latest": {"time": 100}}}}
        settings = app.DEFAULT_SETTINGS.copy()
        with patch("app.send_telegram"):
            self.engine._open_paper_trade(
                "BTCUSD:5m:100", "BTCUSD", "LONG", 1000, 995, 1010,
                market, settings, {"strategy": "test"},
            )
            with self.store.connect() as db:
                trade = db.execute("SELECT * FROM trades").fetchone()
            self.assertIsNotNone(trade)
            self.assertAlmostEqual(trade["quantity"] * trade["entry"] * 86, trade["notional_inr"], places=5)

            self.engine._manage_open_trades(
                "BTCUSD", {}, [
                    {"time": 100, "open": 1000, "high": 1020, "low": 990, "close": 1010, "volume": 1},
                    {"time": 400, "open": 1000, "high": 1011, "low": 999, "close": 1010, "volume": 1},
                ],
            )
        with self.store.connect() as db:
            closed = db.execute("SELECT status,exit,pnl_inr FROM trades").fetchone()
        self.assertEqual(closed["status"], "TARGET")
        self.assertEqual(closed["exit"], 1010)
        self.assertGreater(closed["pnl_inr"], 0)

    def test_paper_trade_is_blocked_after_daily_loss_cap(self):
        today = app.datetime.now(app.timezone.utc).date().isoformat()
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO daily_equity(date_utc,start_equity,captured_at) VALUES(?,?,?)",
                (today, 2000, app.utc_now()),
            )
            db.execute(
                """INSERT INTO trades(signal_key,symbol,side,entry,stop,target,quantity,notional_inr,
                   margin_inr,fee_rate,status,pnl_inr,opened_at,closed_at,value)
                   VALUES('loss','BTCUSD','LONG',100,99,102,1,1000,10,0.001,'STOP',-100,?,?, '{}')""",
                (app.utc_now(), app.utc_now()),
            )
        market = {"timeframes": {"5m": {"latest": {"time": 100}}}}
        settings = app.DEFAULT_SETTINGS.copy()
        with patch("app.send_telegram"):
            self.engine._open_paper_trade(
                "BTCUSD:5m:200", "BTCUSD", "LONG", 1000, 995, 1010,
                market, settings, {"strategy": "test"},
            )
        with self.store.connect() as db:
            count = db.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
        self.assertEqual(count, 1)

    def test_persistent_store_recovers_settings_after_reopen(self):
        path = Path(TEST_DATA.name) / "restart.sqlite3"
        store = app.Store(path)
        settings = store.settings()
        settings["risk_pct"] = 0.9
        with store.connect() as db:
            db.execute("UPDATE settings SET value=?", (app.json_dumps(settings),))
        recovered = app.Store(path)
        self.assertEqual(recovered.settings()["risk_pct"], 0.9)

    def test_legacy_wallet_records_migrate_and_database_backup_runs(self):
        store = app.Store(Path(TEST_DATA.name) / "legacy.sqlite3")
        legacy = {
            "wallet": {"start": 2500},
            "trades": [{
                "id": 8, "coin": "BTCUSD", "direction": "LONG", "entry_price": 100,
                "stop_loss": 99, "target_2": 102, "notional_inr": 5000,
                "margin_inr": 100, "status": "WIN_TP2", "net_pnl": 12,
            }],
        }
        with store.connect() as db:
            store._migrate_legacy_trades(db, legacy)
            trade = db.execute("SELECT status,pnl_inr FROM trades WHERE signal_key='legacy:8'").fetchone()
        self.assertEqual(store.settings()["virtual_capital_inr"], 2500)
        self.assertEqual(trade["status"], "TARGET")
        self.assertEqual(trade["pnl_inr"], 12)
        self.assertTrue(store.backup().exists())

    def test_engine_can_restart_workers_after_stop(self):
        engine = app.Engine(self.store)
        worker_ready = threading.Event()

        def fake_worker(*args):
            worker_ready.set()
            args[-1].wait()

        engine._market_worker = fake_worker
        engine._telegram_worker = fake_worker
        engine._report_worker = fake_worker
        engine.start()
        self.assertTrue(worker_ready.wait(1))
        engine.stop()
        engine.start()
        self.assertEqual(len(engine.threads), 4)
        self.assertTrue(all(thread.is_alive() for thread in engine.threads))
        engine.stop()
        for thread in engine.threads:
            thread.join(timeout=1)


class TelegramTests(unittest.TestCase):
    def test_notification_uses_private_configured_destination(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "test-chat"}):
            with patch("app.requests.post") as post:
                post.return_value.raise_for_status.return_value = None
                app.send_telegram("paper test")
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["json"]["chat_id"], "test-chat")
        self.assertIn("test-token", post.call_args.args[0])


class PublicDashboardAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original_store = app.STORE
        cls.original_engine = app.ENGINE
        cls.store = app.Store(Path(TEST_DATA.name) / "http-access.sqlite3")
        app.STORE = cls.store
        app.ENGINE = app.Engine(cls.store)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.RequestHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)
        app.STORE = cls.original_store
        app.ENGINE = cls.original_engine

    def test_public_dashboard_is_read_only_without_admin_password(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADMIN_PASSWORD", None)
            dashboard = app.requests.get(f"{self.base_url}/api/dashboard")
            private = app.requests.get(f"{self.base_url}/api/settings")
            login = app.requests.post(f"{self.base_url}/api/auth/login", json={"password": "anything"})
        self.assertEqual(dashboard.status_code, 200)
        self.assertNotIn("status", dashboard.json())
        self.assertEqual(private.status_code, 401)
        self.assertEqual(login.status_code, 401)

    def test_admin_controls_require_configured_password(self):
        with patch.dict(os.environ, {"ADMIN_PASSWORD": "test-admin-pass"}):
            client = app.requests.Session()
            login = client.post(
                f"{self.base_url}/api/auth/login",
                json={"password": "test-admin-pass"},
                headers={"X-Forwarded-Proto": "http"},
            )
            settings = client.get(f"{self.base_url}/api/settings")
        self.assertEqual(login.status_code, 200)
        self.assertEqual(settings.status_code, 200)


if __name__ == "__main__":
    unittest.main()

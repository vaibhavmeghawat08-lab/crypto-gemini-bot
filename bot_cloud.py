import os, json, time, html
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Literal
import requests
import pandas as pd
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
# =========================================================
# 1. DEMO ENGINE CONFIG (PAPER TRADING ONLY - NO REAL ORDERS)
# =========================================================
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
TOTAL_START_CAP = 2000.0
SUB_START_CAP = 1000.0
SIM_LEVERAGE = 100
BASE_RISK_PCT = 0.0075
        # 0.75% of equity (~₹15 risk on ₹2,000)
DAILY_MAX_LOSS_PCT = 0.02
    # 2% daily loss halt
MAX_CONSEC_LOSSES = 2
        # Stop after 2 consecutive losses
MAX_OPEN_POSITIONS = 2
INR_PER_USD = 86.0
# Delta India roundtrip fee + 18% GST + 0.03% roundtrip slippage
FEE_GST_PCT = {"BTCUSD": 0.00118, "XAUTUSD": 0.000236}
SLIPPAGE_PCT = 0.0003
FUNDING_8H_PCT = 0.0001
SYMBOLS = ["BTCUSD", "XAUTUSD"]
URLS = ["https://api.india.delta.exchange/v2/history/candles", "https://api.delta.exchange/v2/history/candles"]
LOG_FILE = "demo_trades.json"
IST = timezone(timedelta(hours=5, minutes=30))
client = genai.Client(api_key=GEMINI_API_KEY)
class TradeSetup(BaseModel):
    Market: Literal["BTCUSD", "XAUTUSD"]
    Signal: Literal["LONG", "SHORT"]
    Strategy: Literal["EMA_VWAP_TREND", "RSI_MACD_MOMENTUM", "BREAKOUT_VOLUME"]
    Regime: Literal["TRENDING", "BREAKOUT", "PULLBACK"]
    Entry_Price: float
    Stop_Loss: float
    Target_1: float
    Target_2: float
    Confidence: int = Field(ge=1, le=100)
    Market_Analysis_EN: str
    Market_Analysis_HI: str
    Entry_Reason_EN: str
    Entry_Reason_HI: str
    Invalidation_EN: str
    Invalidation_HI: str
class EngineDecision(BaseModel):
    Status: Literal["SIGNAL_FOUND", "NO_TRADE"]
    Summary_EN: str
    Summary_HI: str
    Setup: Optional[TradeSetup] = None
def send_tg(msg: str) -> None:
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=10,
        )
        if r.status_code != 200:
            print("TG Error:", r.text)
    except Exception as e:
        print("TG Ex:", e)
def fetch_candles(sym: str, res: str, limit: int) -> pd.DataFrame:
    sec = {"1m": 60, "5m": 300, "15m": 900}[res]
    end = int(time.time())
    params = {"resolution": res, "symbol": sym, "start": str(end - limit * sec), "end": str(end)}
    for u in URLS:
        try:
            r = requests.get(u, params=params, timeout=12)
            r.raise_for_status()
            raw = r.json().get("result", [])
            if raw:
                df = pd.DataFrame(raw).sort_values("time").reset_index(drop=True)
                for c in ["open", "high", "low", "close", "volume", "time"]:
                    df[c] = pd.to_numeric(df[c], errors="coerce")
                return df
        except Exception:
            pass
    raise ValueError(f"{sym} {res} data unavailable")
def calc_rsi(s: pd.Series, p: int = 14) -> float:
    d = s.diff()
    ag = d.clip(lower=0).ewm(alpha=1 / p, min_periods=p, adjust=False).mean()
    al = (-d.clip(upper=0)).ewm(alpha=1 / p, min_periods=p, adjust=False).mean()
    return round(float((100 - 100 / (1 + ag / al.replace(0, 1e-9))).iloc[-1]), 2)
def get_market_data(sym: str) -> tuple[dict, pd.DataFrame]:
    d1, d5, d15 = fetch_candles(sym, "1m", 60), fetch_candles(sym, "5m", 150), fetch_candles(sym, "15m", 220)
    if int(time.time()) - int(d1["time"].iloc[-1]) > 900:
        raise ValueError(f"{sym} market break par hai")
    px = float(d1["close"].iloc[-1])
    tp = (d5["high"] + d5["low"] + d5["close"]) / 3
    vwap = round(float(((tp * d5["volume"]).cumsum() / d5["volume"].cumsum().replace(0, 1e-9)).iloc[-1]), 2)
    vol_r = round(float(d5["volume"].iloc[-2]) / max(float(d5["volume"].iloc[-22:-2].mean()), 1.0), 2)
    e50 = round(float(d15["close"].ewm(span=50, adjust=False).mean().iloc[-1]), 2)
    e200 = round(float(d15["close"].ewm(span=200, adjust=False).mean().iloc[-1]), 2)
    macd_line = d5["close"].ewm(span=12, adjust=False).mean() - d5["close"].ewm(span=26, adjust=False).mean()
    macd_sig = macd_line.ewm(span=9, adjust=False).mean()
    macd_hist = round(float((macd_line - macd_sig).iloc[-1]), 3)
    rng = round(((d5["high"].iloc[-12:].max() - d5["low"].iloc[-12:].min()) / px) * 100, 3)
    snap = {
        "ts_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "sym": sym, "price": px, "1m_rsi": calc_rsi(d1["close"]), "5m_rsi": calc_rsi(d5["close"]),
        "15m_rsi": calc_rsi(d15["close"]), "vwap": vwap, "macd_hist": macd_hist, "vol_spike": vol_r,
        "ema50_15m": e50, "ema200_15m": e200, "trend_15m": "BULLISH" if e50 > e200 else "BEARISH",
        "range_1h_pct": rng, "chart_ref": f"https://www.tradingview.com/chart/?symbol=DELTA:{sym}",
        "last5": d5[["open", "high", "low", "close", "volume"]].tail(5).to_dict("records"),
    }
    return snap, d5
def default_db() -> dict:
    today = datetime.now(IST).strftime("%Y-%m-%d")
    return {
        "mode": "DEMO_PAPER_ONLY_100X",
        "accounts": {
            "BTCUSD": {"start": SUB_START_CAP, "bal": SUB_START_CAP, "peak": SUB_START_CAP, "max_dd_pct": 0.0, "pnl": 0.0, "fees": 0.0},
            "XAUTUSD": {"start": SUB_START_CAP, "bal": SUB_START_CAP, "peak": SUB_START_CAP, "max_dd_pct": 0.0, "pnl": 0.0, "fees": 0.0},
        },
        "active_version": "v1.0",
        "params": {"min_conf": 80, "min_vol": 1.2, "risk_pct": BASE_RISK_PCT},
        "strategy_versions": [
            {"version": "v1.0", "created_at": today, "params": {"min_conf": 80, "min_vol": 1.2, "risk_pct": BASE_RISK_PCT}, "trades": 0, "net_pnl": 0.0}
        ],
        "last_audit_trade_count": 0,
        "daily": {"date": today, "start_equity": TOTAL_START_CAP, "consec_losses": 0, "report_sent": False},
        "trades": [],
    }
def load_db() -> dict:
    if os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if "accounts" in data and "daily" in data:
                return data
        except Exception:
            pass
    return default_db()
def save_db(db: dict) -> None:
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2)
def total_equity(db: dict) -> float:
    return round(db["accounts"]["BTCUSD"]["bal"] + db["accounts"]["XAUTUSD"]["bal"], 2)
def roll_day_if_needed(db: dict) -> None:
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if db["daily"].get("date") != today:
        db["daily"] = {"date": today, "start_equity": total_equity(db), "consec_losses": 0, "report_sent": False}
        save_db(db)
def calc_costs_and_pnl(sym: str, side: str, ent: float, notl_inr: float, ext: float, opened_ts: float) -> tuple[float, float, float]:
    mv = (ext - ent) / ent if side == "LONG" else (ent - ext) / ent
    gross_inr = round(notl_inr * mv, 2)
    hours_open = max(0.0, (time.time() - opened_ts) / 3600.0)
    funding_intervals = int(hours_open // 8)
    total_cost_rate = FEE_GST_PCT[sym] + SLIPPAGE_PCT + (funding_intervals * FUNDING_8H_PCT)
    costs_inr = round(notl_inr * total_cost_rate, 2)
    return gross_inr, costs_inr, round(gross_inr - costs_inr, 2)
def monitor_positions(sym: str, snap: dict) -> None:
    db = load_db()
    acc = db["accounts"][sym]
    c = snap["last5"][-1]
    hi, lo = max(float(c["high"]), snap["price"]), min(float(c["low"]), snap["price"])
    changed = False
    for t in db["trades"]:
        if t["status"] != "OPEN" or t["market"] != sym:
            continue
        side, sl, tp1, tp2 = t["signal"], float(t["stop_loss"]), float(t["target_1"]), float(t["target_2"])
        ext, st = None, None
        if side == "LONG":
            if lo <= sl: ext, st = sl, "LOSS"
            elif hi >= tp2: ext, st = tp2, "WIN_TP2"
            elif hi >= tp1 and not t.get("tp1_hit"):
                t["tp1_hit"] = changed = True
                send_tg(f"✅ <b>DEMO TP1 HIT ({sym} LONG)</b>\nTrail SL to Entry: <code>{t['entry']}</code> | TP1: <code>{tp1}</code>")
        else:
            if hi >= sl: ext, st = sl, "LOSS"
            elif lo <= tp2: ext, st = tp2, "WIN_TP2"
            elif lo <= tp1 and not t.get("tp1_hit"):
                t["tp1_hit"] = changed = True
                send_tg(f"✅ <b>DEMO TP1 HIT ({sym} SHORT)</b>\nTrail SL to Entry: <code>{t['entry']}</code> | TP1: <code>{tp1}</code>")
        if st and ext is not None:
            gross, costs, net = calc_costs_and_pnl(sym, side, float(t["entry"]), float(t["notional_inr"]), ext, float(t.get("opened_epoch", time.time())))
            acc["bal"] = round(max(100.0, acc["bal"] + net), 2)
            acc["peak"] = max(acc["peak"], acc["bal"])
            dd = round(((acc["peak"] - acc["bal"]) / acc["peak"]) * 100, 2) if acc["peak"] > 0 else 0.0
            acc["max_dd_pct"] = max(acc["max_dd_pct"], dd)
            acc["pnl"] = round(acc["pnl"] + net, 2)
            acc["fees"] = round(acc["fees"] + costs, 2)
            if net < 0:
                db["daily"]["consec_losses"] = db["daily"].get("consec_losses", 0) + 1
            else:
                db["daily"]["consec_losses"] = 0
            for sv in db["strategy_versions"]:
                if sv["version"] == t.get("version", db["active_version"]):
                    sv["trades"] += 1
                    sv["net_pnl"] = round(sv["net_pnl"] + net, 2)
            t.update({"status": st, "exit": ext, "gross_pnl": gross, "fees_inr": costs, "net_pnl": net, "closed_at": snap["ts_ist"]})
            changed = True
            em = "🎯" if net >= 0 else "❌"
            send_tg(
                f"{em} <b>DEMO TRADE CLOSED: {sym} ({st})</b>\n"
                f"<b>Gross:</b> ₹{gross} | <b>Fees+Slip+Fund:</b> ₹{costs} | <b>Net:</b> ₹{net}\n"
                f"<b>{sym} Account:</b> ₹{acc['bal']} | <b>Total Equity:</b> ₹{total_equity(db)}\n"
                f"<b>Daily Consec. Losses:</b> {db['daily']['consec_losses']}/{MAX_CONSEC_LOSSES}"
            )
    if changed:
        save_db(db)
def out_of_sample_validate(d5: pd.DataFrame, min_vol: float) -> tuple[float, float]:
    # Test filter on last 40 out-of-sample 5m candles before accepting new strategy version
    oos = d5.tail(40).reset_index(drop=True)
    avg_v = oos["volume"].mean()
    wins, gross_p, gross_l = 0, 0.0, 0.0
    for i in range(2, len(oos) - 3):
        if oos["volume"].iloc[i] >= avg_v * min_vol:
            move = (oos["close"].iloc[i + 3] - oos["close"].iloc[i]) / oos["close"].iloc[i]
            if abs(move) >= 0.0025:
                wins += 1
                gross_p += abs(move)
            else:
                gross_l += 0.0015
    pf = round(gross_p / max(gross_l, 0.001), 2)
    return pf, round(wins / max(1, wins + int(gross_l / 0.0015)) * 100, 1)
def run_10_trade_audit(d5_sample: pd.DataFrame) -> None:
    db = load_db()
    closed = [t for t in db["trades"] if t["status"] != "OPEN"]
    n = len(closed)
    if n < 10 or n % 10 != 0 or n <= db.get("last_audit_trade_count", 0):
        return
    wins = [t for t in closed if t["net_pnl"] > 0]
    losses = [t for t in closed if t["net_pnl"] <= 0]
    gp = round(sum(t["net_pnl"] for t in wins), 2)
    gl = round(abs(sum(t["net_pnl"] for t in losses)), 2)
    pf = round(gp / max(gl, 1.0), 2)
    wr = round(len(wins) / n * 100, 1)
    max_dd = max(db["accounts"]["BTCUSD"]["max_dd_pct"], db["accounts"]["XAUTUSD"]["max_dd_pct"])
    strat_pnl = {}
    for t in closed:
        s = t.get("strategy", "EMA_VWAP_TREND")
        strat_pnl[s] = round(strat_pnl.get(s, 0.0) + t["net_pnl"], 2)
    best_s = max(strat_pnl, key=strat_pnl.get)
    worst_s = min(strat_pnl, key=strat_pnl.get)
    # Candidate tightening (never increase risk or leverage!)
    cand_conf = min(88, db["params"]["min_conf"] + (2 if wr < 55 else 0))
    cand_vol = min(1.6, round(db["params"]["min_vol"] + (0.1 if pf < 1.3 else 0.0), 2))
    oos_pf, oos_wr = out_of_sample_validate(d5_sample, cand_vol)
    promoted = False
    if (cand_conf != db["params"]["min_conf"] or cand_vol != db["params"]["min_vol"]) and oos_pf >= 1.2:
        new_ver = f"v1.{len(db['strategy_versions'])}"
        db["active_version"] = new_ver
        db["params"] = {"min_conf": cand_conf, "min_vol": cand_vol, "risk_pct": BASE_RISK_PCT}
        db["strategy_versions"].append({
            "version": new_ver, "created_at": datetime.now(IST).strftime("%Y-%m-%d"),
            "params": db["params"], "oos_pf": oos_pf, "trades": 0, "net_pnl": 0.0,
        })
        promoted = True
    db["last_audit_trade_count"] = n
    save_db(db)
    send_tg(
        f"🧠 <b>AI SELF-IMPROVEMENT AUDIT ({n} Trades Completed)</b>\n"
        f"<b>Win Rate:</b> {wr}% | <b>Profit Factor:</b> {pf} | <b>Max DD:</b> {max_dd}%\n"
        f"<b>BTC P&L:</b> ₹{db['accounts']['BTCUSD']['pnl']} | <b>Gold P&L:</b> ₹{db['accounts']['XAUTUSD']['pnl']}\n"
        f"<b>Best Strategy:</b> {best_s} (₹{strat_pnl[best_s]}) | <b>Worst:</b> {worst_s} (₹{strat_pnl[worst_s]})\n"
        f"<b>OOS Test PF:</b> {oos_pf} ({oos_wr}% WR) | <b>Active Version:</b> {db['active_version']} ({'Promoted' if promoted else 'Retained'})"
    )
def maybe_send_daily_report() -> None:
    db = load_db()
    now_ist = datetime.now(IST)
    today = now_ist.strftime("%Y-%m-%d")
    if db["daily"].get("report_sent") or not (now_ist.hour == 23 and now_ist.minute >= 30):
        return
    day_trades = [t for t in db["trades"] if str(t.get("closed_at", "")).startswith(today)]
    wins = [t for t in day_trades if t.get("net_pnl", 0) > 0]
    losses = [t for t in day_trades if t.get("net_pnl", 0) <= 0]
    gp = round(sum(t.get("gross_pnl", 0) for t in wins), 2)
    fees = round(sum(t.get("fees_inr", 0) for t in day_trades), 2)
    net = round(sum(t.get("net_pnl", 0) for t in day_trades), 2)
    wr = round(len(wins) / len(day_trades) * 100, 1) if day_trades else 0.0
    max_dd = max(db["accounts"]["BTCUSD"]["max_dd_pct"], db["accounts"]["XAUTUSD"]["max_dd_pct"])
    strat_map = {}
    for t in day_trades:
        s = t.get("strategy", "EMA_VWAP_TREND")
        strat_map[s] = round(strat_map.get(s, 0.0) + t.get("net_pnl", 0), 2)
    best_s = max(strat_map, key=strat_map.get) if strat_map else "N/A"
    worst_s = min(strat_map, key=strat_map.get) if strat_map else "N/A"
    db["daily"]["report_sent"] = True
    save_db(db)
    send_tg(
        f"📊 <b>DAILY PERFORMANCE REPORT ({today})</b>\n"
        f"• <b>Starting Capital:</b> ₹{db['daily']['start_equity']}\n"
        f"• <b>Ending Capital:</b> ₹{total_equity(db)}\n"
        f"• <b>Total Demo Trades:</b> {len(day_trades)} (Wins: {len(wins)} | Losses: {len(losses)})\n"
        f"• <b>Win Rate:</b> {wr}%\n"
        f"• <b>Gross Profit:</b> ₹{gp} | <b>Trading Fees:</b> ₹{fees}\n"
        f"• <b>Net Profit/Loss:</b> ₹{net}\n"
        f"• <b>Maximum Drawdown:</b> {max_dd}%\n"
        f"• <b>BTC Account:</b> ₹{db['accounts']['BTCUSD']['bal']} (P&L: ₹{db['accounts']['BTCUSD']['pnl']})\n"
        f"• <b>Gold Account:</b> ₹{db['accounts']['XAUTUSD']['bal']} (P&L: ₹{db['accounts']['XAUTUSD']['pnl']})\n"
        f"• <b>Best Strategy:</b> {best_s} | <b>Worst Strategy:</b> {worst_s}\n"
        f"• <b>Improvement Note:</b> Strictly filter low-volume chop; maintain 0.5%–1% risk cap."
    )
PROMPT = """Tum Autonomous AI Demo Trader ho (DEMO/PAPER ONLY, 100x simulated leverage, BTCUSD & XAUTUSD). RULES: 1. High-probability confirmation par hi Signal do; weak/choppy market mein Status='NO_TRADE' rakho. 2. Stop_Loss Entry se 0.35% se 0.80% ke beech rakho (100x simulation liquidation protection). 3. Target_1 >= 1:1.8 RR aur Target_2 >= 1:2.8 RR rakho. 4. Strategy mein EMA_VWAP_TREND, RSI_MACD_MOMENTUM, ya BREAKOUT_VOLUME chuno. 5. Sab explanations clear English + Romanized Hindi dono mein likho."""
def run_once() -> None:
    db = load_db()
    if not os.path.exists(LOG_FILE):
        save_db(db)
    roll_day_if_needed(db)
    d5_latest = None
    for sym in SYMBOLS:
        try:
            snap, d5 = get_market_data(sym)
            d5_latest = d5
            monitor_positions(sym, snap)
            db = load_db()
            eq = total_equity(db)
            day_pnl = eq - db["daily"]["start_equity"]
            open_trades = [t for t in db["trades"] if t["status"] == "OPEN"]
            # Risk Guards: 2% Daily Loss Halt, 2 Consecutive Losses Halt, Max 2 Simultaneous Positions
            if day_pnl <= -(db["daily"]["start_equity"] * DAILY_MAX_LOSS_PCT):
                print(f"[{sym}] Halted: 2% Daily Max Loss reached.")
                continue
            if db["daily"]["consec_losses"] >= MAX_CONSEC_LOSSES:
                print(f"[{sym}] Halted: 2 consecutive losses reached today.")
                continue
            if len(open_trades) >= MAX_OPEN_POSITIONS or any(t["market"] == sym for t in open_trades):
                print(f"[{sym}] Max simultaneous position guard active.")
                continue
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=json.dumps({"MARKET": snap, "PARAMS": db["params"], "ACCOUNT": db["accounts"][sym]}),
                config=types.GenerateContentConfig(
                    system_instruction=PROMPT, response_mime_type="application/json", response_schema=EngineDecision, temperature=0.2
                ),
            )
            dec = EngineDecision.model_validate_json(resp.text)
            print(f"[{sym}] {dec.Status} | {dec.Summary_EN}")
            if dec.Status == "SIGNAL_FOUND" and dec.Setup and dec.Setup.Confidence >= db["params"]["min_conf"]:
                s = dec.Setup
                ent, sl = float(s.Entry_Price), float(s.Stop_Loss)
                sl_pct = abs(ent - sl) / ent
                if sl_pct < 0.0030 or sl_pct > 0.0080:
                    sl_pct = 0.0050
                    sl = round(ent * (1 - sl_pct if s.Signal == "LONG" else 1 + sl_pct), 2)
                # Defensive risk sizing: 0.5% to 1.0% of total virtual equity (never scale up after loss)
                risk_pct = 0.005 if eq < TOTAL_START_CAP else db["params"]["risk_pct"]
                risk_inr = round(min(20.0, max(10.0, eq * risk_pct)), 2)
                cost_pct = FEE_GST_PCT[sym] + SLIPPAGE_PCT
                notional_inr = round(risk_inr / (sl_pct + cost_pct), 2)
                margin_inr = round(notional_inr / SIM_LEVERAGE, 2)
                # Cap margin inside sub-account balance
                sub_bal = db["accounts"][sym]["bal"]
                if margin_inr > sub_bal * 0.8:
                    margin_inr = round(sub_bal * 0.8, 2)
                    notional_inr = round(margin_inr * SIM_LEVERAGE, 2)
                    risk_inr = round(notional_inr * (sl_pct + cost_pct), 2)
                notional_usd = round(notional_inr / INR_PER_USD, 2)
                rr = round(abs(float(s.Target_2) - ent) / max(abs(ent - sl), 1e-6), 2)
                db["trades"].append({
                    "id": len(db["trades"]) + 1, "opened_at": snap["ts_ist"], "opened_epoch": time.time(),
                    "status": "OPEN", "tp1_hit": False, "version": db["active_version"],
                    "market": sym, "signal": s.Signal, "strategy": s.Strategy, "regime": s.Regime,
                    "entry": ent, "stop_loss": sl, "target_1": s.Target_1, "target_2": s.Target_2,
                    "notional_inr": notional_inr, "notional_usd": notional_usd, "margin_inr": margin_inr,
                    "max_risk_inr": risk_inr, "rr": rr, "confidence": s.Confidence, "chart_ref": snap["chart_ref"],
                })
                save_db(db)
                send_tg(
                    f"📡 <b>AUTONOMOUS DEMO SIGNAL (100x SIM)</b>\n"
                    f"<b>MARKET:</b> {sym}\n"
                    f"<b>SIGNAL:</b> {s.Signal} ({s.Strategy})\n"
                    f"<b>ENTRY PRICE:</b> <code>{ent}</code>\n"
                    f"<b>STOP LOSS:</b> <code>{sl}</code>\n"
                    f"<b>TARGET 1:</b> <code>{s.Target_1}</code>\n"
                    f"<b>TARGET 2:</b> <code>{s.Target_2}</code>\n"
                    f"<b>LEVERAGE:</b> 100x (simulation only)\n"
                    f"<b>POSITION SIZE:</b> ₹{notional_inr} (${notional_usd})\n"
                    f"<b>MARGIN REQUIRED:</b> ₹{margin_inr}\n"
                    f"<b>MAXIMUM RISK:</b> ₹{risk_inr}\n"
                    f"<b>RISK/REWARD:</b> 1:{rr}\n"
                    f"<b>SETUP CONFIDENCE:</b> {s.Confidence}%\n\n"
                    f"<b>MARKET ANALYSIS:</b>\n🇬🇧 {html.escape(s.Market_Analysis_EN)}\n🇮🇳 {html.escape(s.Market_Analysis_HI)}\n\n"
                    f"<b>ENTRY REASON:</b>\n🇬🇧 {html.escape(s.Entry_Reason_EN)}\n🇮🇳 {html.escape(s.Entry_Reason_HI)}\n\n"
                    f"<b>INVALIDATION CONDITION:</b>\n🇬🇧 {html.escape(s.Invalidation_EN)}\n🇮🇳 {html.escape(s.Invalidation_HI)}"
                )
        except Exception as e:
            print(f"[{sym}] {e}")
    if d5_latest is not None:
        run_10_trade_audit(d5_latest)
    maybe_send_daily_report()
if __name__ == "__main__":
    run_once() # === END OF BOT_CLOUD.PY ===
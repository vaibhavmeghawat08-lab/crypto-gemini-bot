import os, json, time, html
from datetime import datetime, timezone
from typing import List, Optional, Literal
import requests
import pandas as pd
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

INITIAL_CAP = 2000.0
LEVERAGE = 50
MARGIN_PCT = 0.35
INR_USD = 86.0
FEES = {"BTCUSD": 0.00118, "XAUTUSD": 0.000236}
SYMBOLS = ["BTCUSD", "XAUTUSD"]
URLS = ["https://api.india.delta.exchange/v2/history/candles", "https://api.delta.exchange/v2/history/candles"]
LOG_FILE = "demo_trades.json"
client = genai.Client(api_key=GEMINI_API_KEY)


class TradeDetails(BaseModel):
    Coin: Literal["BTCUSD", "XAUTUSD"]
    Direction: Literal["LONG", "SHORT"]
    Entry_Price: float
    Stop_Loss: float
    Target_1: float
    Target_2: float
    Confidence_Score: int = Field(ge=1, le=100)


class ScalpAnalysis(BaseModel):
    Status: Literal["SIGNAL_FOUND", "NO_TRADE"]
    Market_Analysis: List[str]
    Previous_Data_Insight: str
    Trade_Details: Optional[TradeDetails] = None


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


def get_candles(sym: str, res: str, limit: int) -> pd.DataFrame:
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
    raise ValueError(f"{sym} {res} candles unavailable")


def rsi(s: pd.Series, p: int = 14) -> float:
    d = s.diff()
    ag = d.clip(lower=0).ewm(alpha=1 / p, min_periods=p, adjust=False).mean()
    al = (-d.clip(upper=0)).ewm(alpha=1 / p, min_periods=p, adjust=False).mean()
    return round(float((100 - 100 / (1 + ag / al.replace(0, 1e-9))).iloc[-1]), 2)


def snapshot(sym: str) -> dict:
    d1, d5, d15 = get_candles(sym, "1m", 60), get_candles(sym, "5m", 150), get_candles(sym, "15m", 220)
    if int(time.time()) - int(d1["time"].iloc[-1]) > 900:
        raise ValueError(f"{sym} market break par hai")
    px = float(d1["close"].iloc[-1])
    tp = (d5["high"] + d5["low"] + d5["close"]) / 3
    vwap = round(float(((tp * d5["volume"]).cumsum() / d5["volume"].cumsum().replace(0, 1e-9)).iloc[-1]), 2)
    vol_r = round(float(d5["volume"].iloc[-2]) / max(float(d5["volume"].iloc[-22:-2].mean()), 1.0), 2)
    e50 = round(float(d15["close"].ewm(span=50, adjust=False).mean().iloc[-1]), 2)
    e200 = round(float(d15["close"].ewm(span=200, adjust=False).mean().iloc[-1]), 2)
    rng = round(((d5["high"].iloc[-12:].max() - d5["low"].iloc[-12:].min()) / px) * 100, 3)
    return {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "sym": sym, "price": px, "1m_rsi": rsi(d1["close"]), "5m_rsi": rsi(d5["close"]),
        "15m_rsi": rsi(d15["close"]), "vwap": vwap, "vol_spike": vol_r,
        "trend_15m": "BULLISH" if e50 > e200 else "BEARISH", "range_pct": rng,
        "last5": d5[["open", "high", "low", "close", "volume"]].tail(5).to_dict("records"),
    }


def load_db() -> dict:
    if os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"wallet": {"start": INITIAL_CAP, "bal": INITIAL_CAP, "pnl": 0.0, "fees": 0.0}, "trades": []}


def save_db(db: dict) -> None:
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2)


def pnl_inr(sym: str, side: str, ent: float, notl: float, ext: float) -> tuple[float, float]:
    mv = (ext - ent) / ent if side == "LONG" else (ent - ext) / ent
    fee = round(notl * FEES[sym], 2)
    return round(notl * mv - fee, 2), fee


def check_open(sym: str, snap: dict) -> None:
    db = load_db()
    w, c = db["wallet"], snap["last5"][-1]
    hi, lo, changed = max(float(c["high"]), snap["price"]), min(float(c["low"]), snap["price"]), False
    for t in db["trades"]:
        if t["status"] != "OPEN" or t["coin"] != sym:
            continue
        side, sl, tp1, tp2 = t["direction"], float(t["stop_loss"]), float(t["target_1"]), float(t["target_2"])
        ext, st = None, None
        if side == "LONG":
            if lo <= sl: ext, st = sl, "LOSS"
            elif hi >= tp2: ext, st = tp2, "WIN_TP2"
            elif hi >= tp1 and not t.get("tp1"): t["tp1"] = changed = True; send_tg(f"✅ <b>TP1 HIT {sym} LONG</b> | Trail SL to Entry: <code>{t['entry_price']}</code>")
        else:
            if hi >= sl: ext, st = sl, "LOSS"
            elif lo <= tp2: ext, st = tp2, "WIN_TP2"
            elif lo <= tp1 and not t.get("tp1"): t["tp1"] = changed = True; send_tg(f"✅ <b>TP1 HIT {sym} SHORT</b> | Trail SL to Entry: <code>{t['entry_price']}</code>")
        if st and ext:
            net, fee = pnl_inr(sym, side, float(t["entry_price"]), float(t["notional_inr"]), ext)
            w["bal"] = round(max(100.0, w["bal"] + net), 2)
            w["pnl"] = round(w["pnl"] + net, 2)
            w["fees"] = round(w["fees"] + fee, 2)
            t.update({"status": st, "exit_price": ext, "net_pnl": net, "closed_at": snap["ts"]})
            changed = True
            send_tg(f"{'🎯' if 'WIN' in st else '❌'} <b>50x CLOSED ({sym}): {st}</b>\nNet: ₹{net} (Fee+GST: ₹{fee}) | Wallet: ₹{w['bal']}")
    if changed:
        save_db(db)


PROMPT = """Tum 24/7 Autonomous 50x Crypto & Gold Scalping AI Analyst ho (BTCUSD & XAUTUSD).
₹2,000 capital se 50x compounding (35% margin). SL Entry se 0.35%-0.70% (max 0.75%) rakho. TP1 >= 1:1.8 RR, TP2 >= 1:2.8 RR.
Pichle closed trades ke losses audit karo aur weak/choppy/low-volume setups ko NO_TRADE rakho. Romanized Hindi mein concise points do."""


def run_once() -> None:
    if not os.path.exists(LOG_FILE):
        save_db(load_db())
    for sym in SYMBOLS:
        try:
            snap = snapshot(sym)
            check_open(sym, snap)
            db = load_db()
            if any(t["status"] == "OPEN" and t["coin"] == sym for t in db["trades"]):
                print(f"[{sym}] Open trade active")
                continue
            closed = [t for t in db["trades"] if t["status"] != "OPEN"]
            wins = sum(1 for t in closed if "WIN" in t["status"])
            wr = round(wins / len(closed) * 100, 1) if closed else 0.0
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=json.dumps({"MARKET": snap, "WALLET": db["wallet"], "LAST_10": closed[-10:]}),
                config=types.GenerateContentConfig(system_instruction=PROMPT, response_mime_type="application/json", response_schema=ScalpAnalysis, temperature=0.2),
            )
            dec = ScalpAnalysis.model_validate_json(resp.text)
            print(f"[{sym}] {dec.Status} | {dec.Previous_Data_Insight}")
            if dec.Status == "SIGNAL_FOUND" and dec.Trade_Details and dec.Trade_Details.Confidence_Score >= 80:
                td = dec.Trade_Details
                ent, sl = float(td.Entry_Price), float(td.Stop_Loss)
                if abs(ent - sl) / ent > 0.0075:
                    sl = round(ent * (0.993 if td.Direction == "LONG" else 1.007), 2)
                bal = db["wallet"]["bal"]
                m_inr = round(bal * MARGIN_PCT, 2)
                n_inr = round(m_inr * LEVERAGE, 2)
                sl_p, fee = pnl_inr(sym, td.Direction, ent, n_inr, sl)
                tp1_p, _ = pnl_inr(sym, td.Direction, ent, n_inr, float(td.Target_1))
                tp2_p, _ = pnl_inr(sym, td.Direction, ent, n_inr, float(td.Target_2))
                db["trades"].append({
                    "id": len(db["trades"]) + 1, "opened_at": snap["ts"], "status": "OPEN", "tp1": False,
                    "coin": sym, "direction": td.Direction, "margin_inr": m_inr, "notional_inr": n_inr,
                    "entry_price": ent, "stop_loss": sl, "target_1": td.Target_1, "target_2": td.Target_2,
                    "ctx": {"trend": snap["trend_15m"], "vol": snap["vol_spike"], "rng": snap["range_pct"]},
                })
                save_db(db)
                pts = "\n".join(f"• {html.escape(p)}" for p in dec.Market_Analysis)
                send_tg(
                    f"{'🟢' if td.Direction == 'LONG' else '🔴'} <b>50x ALERT: {sym} ({td.Direction})</b>\n"
                    f"<b>Wallet:</b> ₹{bal} | <b>Margin:</b> ₹{m_inr} (50x = ${round(n_inr / INR_USD, 2)})\n"
                    f"<b>Conf:</b> {td.Confidence_Score}% | <b>WinRate:</b> {wr}%\n\n"
                    f"<b>Entry:</b> <code>{ent}</code>\n<b>SL:</b> <code>{sl}</code> (Est: ₹{sl_p})\n"
                    f"<b>TP1:</b> <code>{td.Target_1}</code> (Est: +₹{tp1_p})\n<b>TP2:</b> <code>{td.Target_2}</code> (Est: +₹{tp2_p})\n"
                    f"<b>Fee+GST:</b> ₹{fee}\n\n{pts}\n\n<i>{html.escape(dec.Previous_Data_Insight)}</i>"
                )
        except Exception as e:
            print(f"[{sym}] {e}")


if __name__ == "__main__":
    run_once()
# === END OF FILE ===

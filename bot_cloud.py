import os
import json
import time
import html
from datetime import datetime, timezone
from typing import List, Optional, Literal

import requests
import pandas as pd
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# ==========================================
# 1. CONFIGURATION & 50x COMPOUNDING SETTINGS
# ==========================================
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

INITIAL_CAPITAL_INR = 2000.0
LEVERAGE = 50
MARGIN_ALLOCATION_PCT = 0.35  # Har trade mein wallet ka 35% margin (₹2,000 par ₹700 = ₹35,000 pos.)
INR_PER_USD = 86.0

# Delta Exchange India Round-Trip Fee + 18% GST Rates
FEE_RATE_ROUNDTRIP = {
    "BTCUSD": 0.00118,   # 0.05% entry + 0.05% exit + 18% GST
    "XAUTUSD": 0.000236, # 0.01% entry + 0.01% exit + 18% GST
}

SYMBOLS = ["BTCUSD", "XAUTUSD"]
DELTA_ENDPOINTS = [
    "https://api.india.delta.exchange/v2/history/candles",
    "https://api.delta.exchange/v2/history/candles",
]
LOG_FILE = "demo_trades.json"
MODEL_ID = "gemini-2.5-flash"

client = genai.Client(api_key=GEMINI_API_KEY)


# ==========================================
# 2. AI OUTPUT SCHEMA
# ==========================================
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
    Previous_Data_Insight: str = Field(
        description="Pichle trades ke statistical analysis se kya sikha aur kya filter lagaya"
    )
    Trade_Details: Optional[TradeDetails] = None


# ==========================================
# 3. TELEGRAM ALERT ENGINE
# ==========================================
def send_telegram(message: str) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        res = requests.post(url, json=payload, timeout=10)
        if res.status_code != 200:
            print(f"[Telegram Error] {res.text}")
    except Exception as e:
        print(f"[Telegram Exception] {e}")


# ==========================================
# 4. LIVE MARKET DATA & INDICATORS
# ==========================================
def fetch_candles(symbol: str, resolution: str, limit: int = 120) -> pd.DataFrame:
    tf_seconds = {"1m": 60, "5m": 300, "15m": 900}[resolution]
    end_ts = int(time.time())
    start_ts = end_ts - (limit * tf_seconds)
    params = {
        "resolution": resolution,
        "symbol": symbol,
        "start": str(start_ts),
        "end": str(end_ts),
    }

    last_err = None
    for base_url in DELTA_ENDPOINTS:
        try:
            res = requests.get(base_url, params=params, timeout=12)
            res.raise_for_status()
            raw = res.json().get("result", [])
            if raw:
                df = pd.DataFrame(raw)
                df["time"] = pd.to_numeric(df["time"])
                df = df.sort_values("time").reset_index(drop=True)
                for col in ["open", "high", "low", "close", "volume"]:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                return df
        except Exception as e:
            last_err = e

    raise ValueError(f"{symbol} {resolution} candles unavailable: {last_err}")


def compute_rsi(series: pd.Series, period: int = 14) -> float:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, 1e-9)
    rsi = 100 - (100 / (1 + rs))
    return round(float(rsi.iloc[-1]), 2)


def get_market_snapshot(symbol: str) -> dict:
    df_1m = fetch_candles(symbol, "1m", limit=60)
    df_5m = fetch_candles(symbol, "5m", limit=150)
    df_15m = fetch_candles(symbol, "15m", limit=220)

    last_candle_age = int(time.time()) - int(df_1m["time"].iloc[-1])
    if last_candle_age > 900:
        raise ValueError(f"{symbol} market abhi closed/break par hai.")

    current_price = float(df_1m["close"].iloc[-1])
    typical_price = (df_5m["high"] + df_5m["low"] + df_5m["close"]) / 3
    vol_cumsum = df_5m["volume"].cumsum().replace(0, 1e-9)
    vwap_5m = round(float(((typical_price * df_5m["volume"]).cumsum() / vol_cumsum).iloc[-1]), 2)

    last_5m_vol = float(df_5m["volume"].iloc[-2])
    avg_5m_vol = float(df_5m["volume"].iloc[-22:-2].mean())
    vol_spike_ratio = round(last_5m_vol / max(avg_5m_vol, 1.0), 2)

    ema50_15m = round(float(df_15m["close"].ewm(span=50, adjust=False).mean().iloc[-1]), 2)
    ema200_15m = round(float(df_15m["close"].ewm(span=200, adjust=False).mean().iloc[-1]), 2)
    support_15m = round(float(df_15m["low"].iloc[-20:].min()), 2)
    resistance_15m = round(float(df_15m["high"].iloc[-20:].max()), 2)
    range_pct = round(
        ((df_5m["high"].iloc[-12:].max() - df_5m["low"].iloc[-12:].min()) / current_price) * 100,
        3,
    )

    return {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "symbol": symbol,
        "current_price": current_price,
        "roundtrip_fee_gst_pct": round(FEE_RATE_ROUNDTRIP[symbol] * 100, 4),
        "1m_rsi": compute_rsi(df_1m["close"]),
        "5m_rsi": compute_rsi(df_5m["close"]),
        "15m_rsi": compute_rsi(df_15m["close"]),
        "5m_vwap": vwap_5m,
        "price_vs_vwap": "ABOVE_VWAP" if current_price > vwap_5m else "BELOW_VWAP",
        "5m_volume_spike_ratio": vol_spike_ratio,
        "15m_ema50": ema50_15m,
        "15m_ema200": ema200_15m,
        "15m_trend": "BULLISH" if ema50_15m > ema200_15m else "BEARISH",
        "15m_nearest_support": support_15m,
        "15m_nearest_resistance": resistance_15m,
        "last_1h_volatility_range_pct": range_pct,
        "last_5_candles_5m": df_5m[["open", "high", "low", "close", "volume"]]
        .tail(5)
        .to_dict(orient="records"),
    }


# ==========================================
# 5. COMPOUNDING WALLET & STATE STORAGE
# ==========================================
def default_state() -> dict:
    return {
        "wallet": {
            "initial_capital_inr": INITIAL_CAPITAL_INR,
            "current_balance_inr": INITIAL_CAPITAL_INR,
            "peak_balance_inr": INITIAL_CAPITAL_INR,
            "leverage": LEVERAGE,
            "margin_allocation_pct": MARGIN_ALLOCATION_PCT,
            "total_net_pnl_inr": 0.0,
            "total_fees_paid_inr": 0.0,
        },
        "trades": [],
    }


def load_state() -> dict:
    if not os.path.exists(LOG_FILE):
        return default_state()
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            st = default_state()
            st["trades"] = data
            return st
        data["wallet"]["leverage"] = LEVERAGE
        data["wallet"]["margin_allocation_pct"] = MARGIN_ALLOCATION_PCT
        return data
    except Exception:
        return default_state()


def save_state(state: dict) -> None:
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def calculate_trade_pnl_inr(trade: dict, exit_price: float) -> tuple[float, float]:
    entry = float(trade["entry_price"])
    notional_inr = float(trade["notional_inr"])
    fee_rate = FEE_RATE_ROUNDTRIP.get(trade["coin"], 0.00118)

    if trade["direction"] == "LONG":
        pct_move = (exit_price - entry) / entry
    else:
        pct_move = (entry - exit_price) / entry

    gross_pnl_inr = notional_inr * pct_move
    fee_inr = notional_inr * fee_rate
    net_pnl_inr = round(gross_pnl_inr - fee_inr, 2)
    return net_pnl_inr, round(fee_inr, 2)


def update_open_demo_trades(symbol: str, snap: dict) -> None:
    state = load_state()
    wallet = state["wallet"]
    trades = state["trades"]

    last_candle = snap["last_5_candles_5m"][-1]
    high_p = max(float(last_candle["high"]), snap["current_price"])
    low_p = min(float(last_candle["low"]), snap["current_price"])
    updated = False

    for trade in trades:
        if trade["status"] != "OPEN" or trade["coin"] != symbol:
            continue

        direction = trade["direction"]
        sl = float(trade["stop_loss"])
        tp1 = float(trade["target_1"])
        tp2 = float(trade["target_2"])

        close_price = None
        new_status = None

        if direction == "LONG":
            if low_p <= sl:
                close_price, new_status = sl, "LOSS"
            elif high_p >= tp2:
                close_price, new_status = tp2, "WIN_TP2"
            elif high_p >= tp1 and not trade.get("tp1_hit", False):
                trade["tp1_hit"] = True
                updated = True
                send_telegram(
                    f"✅ <b>DEMO TP1 HIT: {symbol} LONG (50x)</b>\n"
                    f"Entry: <code>{trade['entry_price']}</code> | TP1: <code>{tp1}</code>\n"
                    f"SL ko Entry par trail karein!"
                )
        elif direction == "SHORT":
            if high_p >= sl:
                close_price, new_status = sl, "LOSS"
            elif low_p <= tp2:
                close_price, new_status = tp2, "WIN_TP2"
            elif low_p <= tp1 and not trade.get("tp1_hit", False):
                trade["tp1_hit"] = True
                updated = True
                send_telegram(
                    f"✅ <b>DEMO TP1 HIT: {symbol} SHORT (50x)</b>\n"
                    f"Entry: <code>{trade['entry_price']}</code> | TP1: <code>{tp1}</code>\n"
                    f"SL ko Entry par trail karein!"
                )

        if new_status and close_price is not None:
            net_pnl_inr, fee_inr = calculate_trade_pnl_inr(trade, close_price)
            wallet["current_balance_inr"] = round(max(100.0, wallet["current_balance_inr"] + net_pnl_inr), 2)
            wallet["peak_balance_inr"] = max(wallet["peak_balance_inr"], wallet["current_balance_inr"])
            wallet["total_net_pnl_inr"] = round(wallet["total_net_pnl_inr"] + net_pnl_inr, 2)
            wallet["total_fees_paid_inr"] = round(wallet["total_fees_paid_inr"] + fee_inr, 2)

            trade["status"] = new_status
            trade["exit_price"] = close_price
            trade["net_pnl_inr"] = net_pnl_inr
            trade["fee_paid_inr"] = fee_inr
            trade["balance_after_inr"] = wallet["current_balance_inr"]
            trade["closed_at"] = snap["timestamp_utc"]
            trade["outcome_reason"] = (
                f"{new_status} @ {close_price} | Net: {'+' if net_pnl_inr >= 0 else ''}₹{net_pnl_inr} "
                f"(Fee+GST: ₹{fee_inr}) | Context: {trade['entry_context']}"
            )
            updated = True

            emoji = "🎯" if "WIN" in new_status else "❌"
            pnl_str = f"+₹{net_pnl_inr}" if net_pnl_inr >= 0 else f"-₹{abs(net_pnl_inr)}"
            send_telegram(
                f"{emoji} <b>50x COMPOUNDING CLOSED ({symbol}): {new_status}</b>\n"
                f"<b>Net P&L:</b> {pnl_str} (Fee+GST: ₹{fee_inr})\n"
                f"<b>New Wallet Balance:</b> ₹{wallet['current_balance_inr']} (Start: ₹{INITIAL_CAPITAL_INR})\n"
                f"<b>Context:</b> {html.escape(str(trade['entry_context']))}"
            )

    if updated:
        save_state(state)


# ==========================================
# 6. DEEP PREVIOUS-DATA STRATEGY ANALYZER
# ==========================================
def analyze_previous_trades(state: dict, symbol: str) -> dict:
    wallet = state["wallet"]
    trades = state["trades"]
    closed = [t for t in trades if t["status"] != "OPEN"]
    open_for_coin = [t for t in trades if t["status"] == "OPEN" and t["coin"] == symbol]

    wins = [t for t in closed if "WIN" in t["status"]]
    losses = [t for t in closed if t["status"] == "LOSS"]
    win_rate = round((len(wins) / len(closed)) * 100, 1) if closed else 0.0

    coin_stats = {}
    for c in SYMBOLS:
        c_trades = [t for t in closed if t["coin"] == c]
        c_wins = [t for t in c_trades if "WIN" in t["status"]]
        coin_stats[c] = {
            "trades": len(c_trades),
            "win_rate_pct": round((len(c_wins) / len(c_trades)) * 100, 1) if c_trades else None,
            "net_pnl_inr": round(sum(float(t.get("net_pnl_inr", 0)) for t in c_trades), 2),
        }

    low_vol_losses = [
        t for t in losses if float(t.get("entry_context", {}).get("vol_spike", 1.5)) < 1.3
    ]
    counter_trend_losses = [
        t for t in losses
        if (t["direction"] == "LONG" and t.get("entry_context", {}).get("15m_trend") == "BEARISH")
        or (t["direction"] == "SHORT" and t.get("entry_context", {}).get("15m_trend") == "BULLISH")
    ]
    choppy_losses = [
        t for t in losses if float(t.get("entry_context", {}).get("range_pct", 0.5)) < 0.35
    ]

    consecutive_losses = 0
    for t in reversed(closed):
        if t["status"] == "LOSS":
            consecutive_losses += 1
        else:
            break

    adaptive_rules = []
    min_conf = 80
    if consecutive_losses >= 2:
        min_conf = 86
        adaptive_rules.append(
            f"ALERT: Lagatar {consecutive_losses} losses hue hain—minimum Confidence {min_conf}% kar diya gaya hai."
        )
    if len(low_vol_losses) >= 2:
        adaptive_rules.append(
            "Previous Data Rule: Low volume (<1.3x) par SL hit hue hain—ab sirf >=1.4x volume spike par entry lo."
        )
    if len(counter_trend_losses) >= 1:
        adaptive_rules.append(
            "Previous Data Rule: 15m trend ke against SL hit hua—ab strictly 15m EMA50/200 trend direction mein hi trade lo."
        )
    if len(choppy_losses) >= 1:
        adaptive_rules.append(
            "Previous Data Rule: Low 1h range (<0.35%) mein false breakout hua—choppy range ko NO_TRADE rakho."
        )
    if not adaptive_rules:
        adaptive_rules.append("Baseline A+ filter active: 15m trend + VWAP alignment + strong volume spike required.")

    next_margin_inr = round(wallet["current_balance_inr"] * MARGIN_ALLOCATION_PCT, 2)
    next_notional_inr = round(next_margin_inr * LEVERAGE, 2)

    return {
        "wallet_summary": {
            "starting_capital_inr": wallet["initial_capital_inr"],
            "compounded_balance_inr": wallet["current_balance_inr"],
            "leverage": LEVERAGE,
            "next_trade_margin_inr": next_margin_inr,
            "next_trade_50x_notional_inr": next_notional_inr,
            "total_net_pnl_inr": wallet["total_net_pnl_inr"],
            "total_fees_paid_inr": wallet["total_fees_paid_inr"],
        },
        "performance_metrics": {
            "total_closed": len(closed),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate_pct": win_rate,
            "consecutive_losses": consecutive_losses,
            "required_min_confidence": min_conf,
            "coin_breakdown": coin_stats,
        },
        "adaptive_strategy_rules": adaptive_rules,
        "open_trades_for_this_coin": len(open_for_coin),
        "last_12_closed_trades": closed[-12:],
    }


# ==========================================
# 7. SELF-EVOLVING 50x SCALPING AI ENGINE
# ==========================================
SYSTEM_PROMPT = """Tum ek 24/7 Autonomous 50x Leverage Crypto & Gold Scalping AI Analyst ho (Delta Exchange India: BTCUSD aur XAUTUSD).

COMPOUNDING & 50x RISK RULES:
1. Hum ₹2,000 capital se 50x leverage compounding kar rahe hain (har trade mein compounded wallet ka 35% margin use hota hai).
2. 50x leverage par ~1.75% move par liquidation hota hai, isliye Stop_Loss hamesha Entry se 0.35% se 0.70% ke beech tight rakho (kabhi 0.75% se door nahi).
3. Target_1 kam se kam 1:1.8 RR aur Target_2 kam se kam 1:2.8 RR par rakho taaki Delta India fees + 18% GST katne ke baad strong net profit bache.

STEP 1: PREVIOUS DATA STRATEGY AUDIT (Mandatory)
- 'adaptive_strategy_rules' aur 'last_12_closed_trades' ko dhyan se padho.
- Jis coin, direction, ya indicator condition (low volume, counter-trend, choppy range) ne pichle trades mein loss diya hai, us setup ko reject karo.

STEP 2: LIVE MARKET CHECK
- 15m trend (EMA 50 vs 200), 5m RSI, VWAP position, aur volume spike verify karo.
- Agar setup 'required_min_confidence' se neeche hai ya market sideways hai, to Status 'NO_TRADE' rakho.

STEP 3: OUTPUT FORMAT
- Status: SIGNAL_FOUND ya NO_TRADE
- Market_Analysis: 3-4 Romanized Hindi points (chart + 50x risk/reward).
- Previous_Data_Insight: 1-2 lines mein batao ki pichle trades ke data se kya analyze karke is decision par pahunche ho.
- Trade_Details: Sirf SIGNAL_FOUND par exact prices do, warna null."""


def run_once() -> None:
    state = load_state()
    if not os.path.exists(LOG_FILE):
        save_state(state)

    for symbol in SYMBOLS:
        try:
            snap = get_market_snapshot(symbol)
            update_open_demo_trades(symbol, snap)
            state = load_state()
            analytics = analyze_previous_trades(state, symbol)

            if analytics["open_trades_for_this_coin"] > 0:
                print(f"[{symbol}] Open 50x demo trade chal raha hai.")
                continue

            payload = json.dumps(
                {
                    "1_LIVE_MARKET_DATA": snap,
                    "2_COMPOUNDING_AND_PREVIOUS_DATA_ANALYTICS": analytics,
                },
                indent=2,
            )

            resp = client.models.generate_content(
                model=MODEL_ID,
                contents=payload,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=ScalpAnalysis,
                    temperature=0.2,
                ),
            )
            decision = ScalpAnalysis.model_validate_json(resp.text)
            min_conf = analytics["performance_metrics"]["required_min_confidence"]
            print(f"[{symbol}] {decision.Status} | Insight: {decision.Previous_Data_Insight}")

            if (
                decision.Status == "SIGNAL_FOUND"
                and decision.Trade_Details is not None
                and decision.Trade_Details.Confidence_Score >= min_conf
            ):
                td = decision.Trade_Details
                entry = float(td.Entry_Price)
                sl = float(td.Stop_Loss)

                # Enforce strict 50x liquidation guard (max 0.75% SL distance)
                sl_dist_pct = abs(entry - sl) / entry
                if sl_dist_pct > 0.0075:
                    sl = round(entry * (0.993 if td.Direction == "LONG" else 1.007), 2)

                wallet_bal = state["wallet"]["current_balance_inr"]
                margin_inr = round(wallet_bal * MARGIN_ALLOCATION_PCT, 2)
                notional_inr = round(margin_inr * LEVERAGE, 2)
                notional_usd = round(notional_inr / INR_PER_USD, 2)

                est_sl_pnl, est_fee = calculate_trade_pnl_inr(
                    {"coin": symbol, "direction": td.Direction, "entry_price": entry, "notional_inr": notional_inr},
                    sl,
                )
                est_tp1_pnl, _ = calculate_trade_pnl_inr(
                    {"coin": symbol, "direction": td.Direction, "entry_price": entry, "notional_inr": notional_inr},
                    float(td.Target_1),
                )
                est_tp2_pnl, _ = calculate_trade_pnl_inr(
                    {"coin": symbol, "direction": td.Direction, "entry_price": entry, "notional_inr": notional_inr},
                    float(td.Target_2),
                )

                                state["trades"].append({
                    "id": len(state["trades"]) + 1,
                    "opened_at": snap["timestamp_utc"],
                    "status": "OPEN",
                    "tp1_hit": False,
                    "coin": symbol,
                    "direction": td.Direction,
                    "leverage": LEVERAGE,
                    "margin_inr": margin_inr,
                    "notional_inr": notional_inr,
                    "entry_price": entry,
                    "stop_loss": sl,
                    "target_1": td.Target_1,
                    "target_2": td.Target_2,
                    "confidence": td.Confidence_Score,
                    "entry_context": {
                        "15m_trend": snap["15m_trend"],
                        "vol_spike": snap["5m_volume_spike_ratio"],
                        "range_pct": snap["last_1h_volatility_range_pct"],
                        "5m_rsi": snap["5m_rsi"],
                    },
                })
                save_state(state)

                tg_bullets = "\n".join([f"• {html.escape(p)}" for p in decision.Market_Analysis])
                emoji = "🟢" if td.Direction == "LONG" else "🔴"
                tag = "BTCUSD" if symbol == "BTCUSD" else "GOLD (XAUTUSD)"

                tg_msg = (
                    f"{emoji} <b>50x COMPOUNDING ALERT: {tag} ({td.Direction})</b>\n"
                    f"<b>Wallet:</b> ₹{wallet_bal} | <b>Margin (35%):</b> ₹{margin_inr} (50x = ${notional_usd})\n"
                    f"<b>Confidence:</b> {td.Confidence_Score}% | <b>Win Rate:</b> {analytics['performance_metrics']['win_rate_pct']}%\n\n"
                    f"<b>Entry:</b> <code>{entry}</code>\n"
                    f"<b>Stop-Loss:</b> <code>{sl}</code> (Est. Net: ₹{est_sl_pnl})\n"
                    f"<b>Target 1:</b> <code>{td.Target_1}</code> (Est. Net: +₹{est_tp1_pnl})\n"
                    f"<b>Target 2:</b> <code>{td.Target_2}</code> (Est. Net: +₹{est_tp2_pnl})\n"
                    f"<b>Est. Fee + 18% GST:</b> ₹{est_fee}\n\n"
                    f"<b>Market Analysis:</b>\n{tg_bullets}\n\n"
                    f"<b>Previous Data Insight:</b> <i>{html.escape(decision.Previous_Data_Insight)}</i>"
                )

                send_telegram(tg_msg)
        except Exception as e:
            print(f"[{symbol}] {e}")


if __name__ == "__main__":
    run_once()
    
    

import os
import json
import hmac
import hashlib

import time
import math
import cloudscraper
import threading
import requests
from curl_cffi import requests as cffi_requests

from datetime import datetime
from flask import Flask, render_template_string, request, redirect

BASE_URL = "https://api.coindcx.com"

scraper = cloudscraper.create_scraper()
API_KEY = os.environ.get("COINDCX_API_KEY", "").strip()
API_SECRET = os.environ.get("COINDCX_SECRET_KEY", "").strip()

KEY_FILE = "keys.json"
if os.path.exists(KEY_FILE):
    try:
        with open(KEY_FILE, "r") as f:
            kd = json.load(f)
            API_KEY = kd.get("ak", API_KEY).strip()
            API_SECRET = kd.get("sk", API_SECRET).strip()
    except Exception:
        pass

app = Flask(__name__)

bot_config = {
    "enabled": True,
    "coins": ["B-BTC_USDT", "B-ETH_USDT", "B-SOL_USDT", "B-XRP_USDT", "B-DOGE_USDT"],
    "margin": 7.0,
    "leverage": 5,
    "tp_percent": 2.0,
    "sl_percent": 1.0,
    "max_daily_loss": 5.0,
    "timeframe": "15"
}

live_market_data = {}
active_positions = {}
instrument_cache = {}
error_logs = []
trade_history = []
wallet_bal = {"USDT": 0.0, "INR": 0.0}
daily_pnl_usdt = 0.0
daily_pnl_inr = 0.0
total_trades = 0
server_ip = "Checking..."
lock = threading.Lock()

def add_log(msg):
    entry = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    with lock:
        error_logs.insert(0, entry)
        if len(error_logs) > 40:
            error_logs.pop()
    print(entry, flush=True)
def check_server_ip():
    global server_ip
    try:
        r = cffi_requests.get("https://amazonaws.com", timeout=8)
        if r.status_code == 200:
            server_ip = r.text.strip()
            add_log(f"SERVER IP: {server_ip}")
    except Exception:
        pass
        
def make_auth_headers(body_dict):
    body_dict["timestamp"] = int(round(time.time() * 1000))
    json_body = json.dumps(body_dict, separators=(',', ':'))
    signature = hmac.new(
        bytes(API_SECRET, encoding='utf-8'),
        json_body.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()
        headers = {
        'Content-Type': 'application/json',
        'X-AUTH-APIKEY': API_KEY,
        'X-AUTH-SIGNATURE': signature
    }
    return json_body, headers

def api_post(endpoint, body_dict=None):
    if body_dict is None:
        body_dict = {}
    body, headers = make_auth_headers(body_dict)
    return cffi_requests.post(BASE_URL + endpoint, data=body, headers=headers, impersonate="chrome", timeout=12)

def api_get(endpoint, body_dict=None):
    if body_dict is None:
        body_dict = {}
    body, headers = make_auth_headers(body_dict)
    return cffi_requests.get(BASE_URL + endpoint, data=body, headers=headers, impersonate="chrome", timeout=12)

def fetch_wallet_balance():
    global wallet_bal
    if not API_KEY or not API_SECRET:
        add_log("API Keys missing in Environment")
        return
    try:
        r = api_get("/exchange/v1/derivatives/futures/wallets", {})
        if r.status_code == 200 and r.text.strip():
            data = r.json()
            if isinstance(data, list) and len(data) > 0:
                for w in data:
                    curr = w.get("currency_short_name", "")
                    bal = float(w.get("balance", 0))
                    if curr in wallet_bal:
                        wallet_bal[curr] = round(bal, 4)
        else:
            add_log(f"FUTURES ({r.status_code}): {r.text[:80]}")

        r2 = api_post("/exchange/v1/users/balances", {})
        if r2.status_code == 200 and r2.text.strip():
            for w in r2.json():
                curr = w.get("currency", "")
                bal = float(w.get("balance", 0))
                if curr in wallet_bal and wallet_bal[curr] == 0:
                    wallet_bal[curr] = round(bal, 4)
        else:
            add_log(f"SPOT ({r2.status_code}): {r2.text[:80]}")
    except Exception as e:
        add_log(f"WALLET EXC: {str(e)[:70]}")
def get_step_size(pair):
    if pair in instrument_cache:
        return instrument_cache[pair]

    try:
        m_curr = "INR" if pair.endswith("_INR") else "USDT"
        r = scraper.get(
            f"{BASE_URL}/exchange/v1/derivatives/futures/data/instrument?pair={pair}&margin_currency_short_name={m_curr}",
            timeout=10
        )
        if r.status_code == 200:
            inst = r.json().get("instrument", r.json())
            step = float(inst.get("quantity_increment") or inst.get("min_quantity") or 0.001)
            instrument_cache[pair] = step
            return step
    except Exception:
        pass
    return 0.001 if "BTC" in pair else (0.01 if "ETH" in pair else 0.1)

def format_quantity(pair, raw_qty):
    step = get_step_size(pair)
    if step <= 0:
        return round(raw_qty, 3)
    prec = max(0, int(round(-math.log10(step))))
    return round(math.floor(raw_qty / step) * step, prec)

def calculate_rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, period + 1)]
    ag, al = sum(gains) / period, sum(losses) / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(diff, 0.0)) / period
        al = (al * (period - 1) + max(-diff, 0.0)) / period
    return 100.0 if al == 0 else round(100.0 - (100.0 / (1.0 + (ag / al))), 2)

def calculate_ema(closes, period):
    if len(closes) < period:
        return None
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    for p in closes[period:]:
        ema = (p * k) + (ema * (1.0 - k))
    return ema

def fetch_candles(pair, res="15"):
    now_s = int(time.time())
    from_s = now_s - (150 * int(res) * 60)
    r = scraper.get(
    f"https://public.coindcx.com/market_data/candlesticks?pair={pair}&from={from_s}&to={now_s}&resolution={res}&pcode=f",

        timeout=10
    )

    if r.status_code != 200:
        raise Exception(f"HTTP {r.status_code}")
    data = r.json()
    candles = data.get("data", data) if isinstance(data, dict) else data
    if not candles or not isinstance(candles, list):
        raise Exception("No candles")
    candles.sort(key=lambda x: x.get("time", 0))
    return [float(c["close"]) for c in candles if "close" in c]

def place_futures_order(pair, side, price):
    global total_trades
    curr = "INR" if pair.endswith("_INR") else "USDT"
    qty = format_quantity(pair, (bot_config["margin"] * bot_config["leverage"]) / price)
    if qty <= 0:
        add_log(f"SKIP {pair}: Margin too low")
        return
        body = {
        "order": {
            "side": side,
            "pair": pair,
            "order_type": "market_order",
            "total_quantity": qty,
            "leverage": bot_config["leverage"],

            "hidden": False,
            "post_only": False,
            "margin_currency_short_name": curr
        }
    }
    try:
        r = api_post("/exchange/v1/derivatives/futures/orders/create", body)
        if r.status_code == 200:
            total_trades += 1
            tp_m = (bot_config["tp_percent"] / 100.0) / bot_config["leverage"]
            sl_m = (bot_config["sl_percent"] / 100.0) / bot_config["leverage"]
            tp = round(price * (1 + tp_m), 5) if side == "buy" else round(price * (1 - tp_m), 5)
            sl = round(price * (1 - sl_m), 5) if side == "buy" else round(price * (1 + sl_m), 5)
            active_positions[pair] = {
                "side": side,
                "entry": price,
                "qty": qty,
                "tp": tp,
                "sl": sl,
                "wallet": curr,
                "trailed": False
            }
            add_log(f"ORDER OK ({curr}): {pair} {side.upper()} Qty:{qty} @ {price}")
            fetch_wallet_balance()
        else:
            add_log(f"REJECTED ({pair}): {r.text[:100]}")
    except Exception as e:
        add_log(f"ORDER ERR ({pair}): {str(e)[:70]}")

def exit_single_position(pair, reason="TP/SL"):
    global daily_pnl_usdt, daily_pnl_inr
    pos = active_positions.get(pair)
    if not pos:
        return
    c_side = "sell" if pos["side"] == "buy" else "buy"
    curr = pos["wallet"]
    body = {
        "order": {
            "side": c_side,
            "pair": pair,
            "order_type": "market_order",
            "total_quantity": pos["qty"],
            "leverage": bot_config["leverage"],
            "margin_currency_short_name": curr
        }
    }
    try:
        r = api_post("/exchange/v1/derivatives/futures/orders/create", body)
        if r.status_code == 200:
            cp = live_market_data.get(pair, {}).get("price", pos["entry"])
            pnl = ((cp - pos["entry"]) if pos["side"] == "buy" else (pos["entry"] - cp)) * pos["qty"]
            if curr == "INR":
                daily_pnl_inr += pnl
            else:
                daily_pnl_usdt += pnl
            trade_history.insert(0, {
                "time": datetime.now().strftime("%H:%M"),
                "pair": pair,
                "side": pos["side"].upper(),
                "pnl": round(pnl, 4),
                "curr": curr
            })
            add_log(f"CLOSED ({pair}) [{reason}] PnL: {pnl:+.3f} {curr}")
            active_positions.pop(pair, None)
            fetch_wallet_balance()
            if daily_pnl_usdt <= -abs(bot_config["max_daily_loss"]):
                bot_config["enabled"] = False
                add_log("AUTO-PAUSED: Daily Max Loss Limit Reached!")
        else:
            add_log(f"EXIT FAIL ({pair}): {r.text[:100]}")
    except Exception as e:
        add_log(f"EXIT ERR ({pair}): {str(e)[:70]}")

def close_all():
    add_log("PANIC: Closing all positions...")
    for pair in list(active_positions.keys()):
        exit_single_position(pair, "PANIC")
    try:
        r = api_post("/exchange/v1/derivatives/futures/positions", {"page": "1", "size": "50", "margin_currency_short_name": ["USDT", "INR"]})
        if r.status_code == 200 and isinstance(r.json(), list):
            for p in r.json():
                if float(p.get("active_pos", 0)) != 0:
                    api_post("/exchange/v1/derivatives/futures/positions/exit", {"id": p.get("id")})
                    add_log(f"EXITED: {p.get('pair')}")
        fetch_wallet_balance()
    except Exception as e:
        add_log(f"PANIC ERR: {str(e)[:70]}")


def trading_engine():
    add_log("Pro Engine Started... Syncing Wallet & Prices.")
    check_server_ip()
    fetch_wallet_balance()
    cycle = 0
    while True:
        cycle += 1
        if cycle % 5 == 0:
            fetch_wallet_balance()
        for pair in list(bot_config["coins"]):
            try:
                closes = fetch_candles(pair, bot_config["timeframe"])
                if len(closes) < 55:
                    continue
                price = closes[-1]
                rsi = calculate_rsi(closes, 14)
                e9, e21, e50 = calculate_ema(closes, 9), calculate_ema(closes, 21), calculate_ema(closes, 50)
                if rsi is None or e50 is None:
                    continue
                trend = "UP" if (e9 > e21 and price > e50) else ("DOWN" if (e9 < e21 and price < e50) else "SIDEWAYS")
                status = f"Scan ({trend})"
                if pair in active_positions:
                    pos = active_positions[pair]
                    half_tp = abs(pos["tp"] - pos["entry"]) * 0.5
                    if not pos["trailed"]:
                        if pos["side"] == "buy" and price >= pos["entry"] + half_tp:
                            pos["sl"] = pos["entry"]
                            pos["trailed"] = True
                            add_log(f"SL MOVED TO BREAKEVEN: {pair}")
                        elif pos["side"] == "sell" and price <= pos["entry"] - half_tp:
                            pos["sl"] = pos["entry"]
                            pos["trailed"] = True
                            add_log(f"SL MOVED TO BREAKEVEN: {pair}")
                    status = f"ACTIVE {pos['side'].upper()} | TP {pos['tp']} SL {pos['sl']}"
                    if (pos["side"] == "buy" and price >= pos["tp"]) or (pos["side"] == "sell" and price <= pos["tp"]):
                        exit_single_position(pair, "TARGET HIT")
                    elif (pos["side"] == "buy" and price <= pos["sl"]) or (pos["side"] == "sell" and price >= pos["sl"]):
                        exit_single_position(pair, "SL HIT")
                elif bot_config["enabled"] and len(active_positions) < 2:
                    if rsi <= 30 and price > e50 and e9 > e21:
                        place_futures_order(pair, "buy", price)
                    elif rsi >= 70 and price < e50 and e9 < e21:
                        place_futures_order(pair, "sell", price)
                live_market_data[pair] = {"price": price, "rsi": rsi, "status": status}
            except Exception as e:
                live_market_data[pair] = {"price": "Err", "rsi": "-", "status": "Data Error"}
                add_log(f"DATA ERR ({pair}): {str(e)[:65]}")
            time.sleep(0.8)
        time.sleep(4)

HTML = (
    '<!DOCTYPE html><html><head><meta charset="UTF-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1.0">'
    '<title>CoinDCX Pro Bot</title><style>'
    'body{font-family:sans-serif;background:#0f172a;color:#f8fafc;padding:15px;max-width:600px;margin:auto}'
    '.card{background:#1e293b;padding:15px;border-radius:10px;margin-bottom:15px}'
    'input{width:95%;padding:8px;margin:5px 0 12px;border-radius:5px;border:1px solid #475569;background:#0f172a;color:#fff}'
    'button{padding:10px 15px;border:none;border-radius:6px;cursor:pointer;font-weight:bold;color:#fff}'
    '.btn-green{background:#10b981}.btn-red{background:#ef4444}.btn-blue{background:#3b82f6}'
    '.log{font-family:monospace;font-size:12px;max-height:200px;overflow-y:auto;background:#020617;padding:10px;border-radius:6px}'
    '</style></head><body><h2>CoinDCX Dual-Wallet Auto-Trade Pro</h2><div class="card">'
    '<p><b>USDT Bal:</b> {{ w.USDT }} | <b>INR Bal:</b> {{ w.INR }}</p>'
    '<p><b>Daily PnL:</b> {{ pnl }} USDT | <b>Trades:</b> {{ trades }}</p>'
    '<p><b>API Status:</b> {{ "Configured" if has_key else "Missing" }} | <b>Server IP:</b> {{ srv_ip }}</p>'
    '<form action="/toggle" method="post" style="display:inline">'
    '<button class="{{ \'btn-green\' if cfg.enabled else \'btn-red\' }}">'
    '{{ "BOT ON (Click to Pause)" if cfg.enabled else "BOT PAUSED (Click to Start)" }}</button></form>'
    '<form action="/panic" method="post" style="display:inline;margin-left:10px">'
    '<button class="btn-red">PANIC CLOSE ALL</button></form></div>'
    '<div class="card"><h3>Live Market & RSI</h3>{% for p in cfg.coins %}'
    '<p><b>{{ p }}</b>: Price {{ mkt.get(p, {}).get("price", "...") }} | RSI {{ mkt.get(p, {}).get("rsi", "...") }} | {{ mkt.get(p, {}).get("status", "Waiting") }}</p>'
    '{% endfor %}</div><div class="card"><h3>Settings</h3><form action="/save" method="post">'
    '<label>Update API Key:</label><input type="password" name="ak" placeholder="Leave blank to keep Render Key">'
    '<label>Update Secret Key:</label><input type="password" name="sk" placeholder="Leave blank to keep Render Key">'
    '<label>Coins:</label><input type="text" name="coins" value="{{ ",".join(cfg.coins) }}">'
    '<label>Margin:</label><input type="number" step="0.1" name="margin" value="{{ cfg.margin }}">'
    '<label>Leverage:</label><input type="number" name="leverage" value="{{ cfg.leverage }}">'
    '<label>TP %:</label><input type="number" step="0.1" name="tp_percent" value="{{ cfg.tp_percent }}">'
    '<label>SL %:</label><input type="number" step="0.1" name="sl_percent" value="{{ cfg.sl_percent }}">'
    '<label>Max Daily Loss:</label><input type="number" step="0.5" name="max_daily_loss" value="{{ cfg.max_daily_loss }}">'
    '<button class="btn-blue" type="submit">Save Settings</button></form></div>'
    '<div class="card"><h3>API & Trade Log</h3><div class="log">{% for l in logs %}<div>{{ l }}</div>{% endfor %}</div></div>'
    '</body></html>'
)

@app.route("/")
def index():
    return render_template_string(
        HTML,
        w=wallet_bal,
        pnl=round(daily_pnl_usdt, 4),
        trades=total_trades,
        cfg=bot_config,
        mkt=live_market_data,
        logs=error_logs,
        has_key=bool(API_KEY and API_SECRET),
        srv_ip=server_ip
    )

@app.route("/toggle", methods=["POST"])
def toggle():
    bot_config["enabled"] = not bot_config["enabled"]
    add_log(f"Auto-Trade: {'ON' if bot_config['enabled'] else 'PAUSED'}")
    return redirect("/")

@app.route("/save", methods=["POST"])
def save():
    global API_KEY, API_SECRET
    ak_new = request.form.get("ak", "").strip()
    sk_new = request.form.get("sk", "").strip()
    if ak_new and sk_new:
        API_KEY, API_SECRET = ak_new, sk_new
        with open(KEY_FILE, "w") as f:
            json.dump({"ak": API_KEY, "sk": API_SECRET}, f)
    fetch_wallet_balance()
    bot_config["coins"] = [x.strip().upper() for x in request.form.get("coins", "").split(",") if x.strip()]
    bot_config["margin"] = float(request.form.get("margin", 7.0))
    bot_config["leverage"] = int(request.form.get("leverage", 5))
    bot_config["tp_percent"] = float(request.form.get("tp_percent", 2.0))
    bot_config["sl_percent"] = float(request.form.get("sl_percent", 1.0))
    bot_config["max_daily_loss"] = float(request.form.get("max_daily_loss", 5.0))
    add_log("Pro Settings Updated")
    return redirect("/")

@app.route("/panic", methods=["POST"])
def panic():
    close_all()
    return redirect("/")

threading.Thread(target=trading_engine, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)

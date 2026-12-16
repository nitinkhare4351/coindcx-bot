import socket, urllib3.util.connection as u
u.allowed_gai_family = lambda: socket.AF_INET
import os, json, hmac, hashlib, time, math, threading, requests
from datetime import datetime
from flask import Flask, render_template_string, request, redirect

API_KEY = "7dfe25e4d5466d143750dc2377a4e40f70d16bc02de8fa62"
API_SECRET = "77e3f19a83075543702b901576183cf872a60ec1fe8da346f20fcc2320fa7d4a"
BASE_URL = "https://" + "api." + "coindcx" + ".com"
PUBLIC_URL = "https://" + "public." + "coindcx" + ".com"

import os, json
KEY_FILE = "keys.json"
if os.path.exists(KEY_FILE):
    try:
        kd = json.load(open(KEY_FILE))
        API_KEY = kd.get("ak", API_KEY)
        API_SECRET = kd.get("sk", API_SECRET)
    except Exception: pass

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

live_market_data, active_positions, instrument_cache = {}, {}, {}
error_logs, trade_history = [], []
wallet_bal = {"USDT": 0.0, "INR": 0.0}
daily_pnl_usdt, daily_pnl_inr, total_trades = 0.0, 0.0, 0
lock = threading.Lock()

def add_log(msg):
    entry = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    with lock:
        error_logs.insert(0, entry)
        if len(error_logs) > 40: error_logs.pop()
    print(entry, flush=True)
def api_post(endpoint, body_dict):
    body_dict["timestamp"] = int(round(time.time() * 1000))
    jbody = json.dumps(body_dict, separators=(",", ":"))
    sig = hmac.new(API_SECRET.encode("utf-8"), jbody.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "X-AUTH-APIKEY": API_KEY, "X-AUTH-SIGNATURE": sig}
    return requests.post(BASE_URL + endpoint, data=jbody, headers=headers, timeout=12)

def fetch_wallet_balance():
    try:
        r = api_post("/exchange/v1/users/balances", {})
        if r.status_code == 200 and isinstance(r.json(), list):
            for w in r.json():
                curr = w.get("currency")
                if curr in wallet_bal:
                    wallet_bal[curr] = round(float(w.get("balance", 0.0)), 3)
        else:
            add_log(f"WALLET ERR: {r.status_code} {r.text[:60]}")
    except Exception as e:
        add_log(f"WALLET EXC: {str(e)[:60]}")

def get_step_size(pair):
    if pair in instrument_cache: return instrument_cache[pair]
    curr = "INR" if pair.endswith("_INR") else "USDT"
    try:
        r = requests.get(f"{BASE_URL}/exchange/v1/derivatives/futures/data/instrument?pair={pair}&margin_currency_short_name={curr}", timeout=8)
        if r.status_code == 200:
            inst = r.json().get("instrument", r.json())
            step = float(inst.get("quantity_increment") or inst.get("min_trade_size") or 0.01)
            instrument_cache[pair] = step
            return step
    except Exception: pass
    return 0.001 if "BTC" in pair else (0.01 if "ETH" in pair else (0.1 if "SOL" in pair else 1.0))

def format_quantity(pair, raw_qty):
    step = get_step_size(pair)
    if step <= 0: return round(raw_qty, 3)
    prec = max(0, int(round(-math.log10(step))))
    return round(math.floor(raw_qty / step) * step, prec)

def calculate_rsi(closes, period=14):
    if len(closes) < period + 1: return None
    gains = [max(closes[i] - closes[i-1], 0.0) for i in range(1, period + 1)]
    losses = [max(closes[i-1] - closes[i], 0.0) for i in range(1, period + 1)]
    ag, al = sum(gains) / period, sum(losses) / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i-1]
        ag = (ag * (period - 1) + max(diff, 0.0)) / period
        al = (al * (period - 1) + max(-diff, 0.0)) / period
    return 100.0 if al == 0 else round(100.0 - (100.0 / (1.0 + (ag / al))), 2)

def calculate_ema(closes, period):
    if len(closes) < period: return None
    k = 2.0 / (period + 1)
    ema = sum(closes[:period]) / period
    for p in closes[period:]: ema = (p * k) + (ema * (1.0 - k))
    return ema

def fetch_candles(pair, res="15"):
    now_s = int(time.time())
    from_s = now_s - (150 * int(res) * 60)
    clean_pair = pair.replace("_INR", "_USDT")
    r = requests.get(f"{PUBLIC_URL}/market_data/candlesticks?pair={clean_pair}&from={from_s}&to={now_s}&resolution={res}&pcode=f", headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    if r.status_code != 200: raise Exception(f"HTTP {r.status_code}")
    data = r.json()
    candles = data.get("data", data) if isinstance(data, dict) else data
    if not candles or not isinstance(candles, list): raise Exception("No candles")
    candles.sort(key=lambda x: x.get("time", 0))
    return [float(c["close"]) for c in candles if "close" in c]
def place_futures_order(pair, side, price):
    global total_trades
    curr = "INR" if pair.endswith("_INR") else "USDT"
    qty = format_quantity(pair, (bot_config["margin"] * bot_config["leverage"]) / price)
    if qty <= 0:
        add_log(f"SKIP ({pair}): Margin too low")
        return
    body = {"order": {"side": side, "pair": pair, "order_type": "market_order", "total_quantity": qty, "leverage": int(bot_config["leverage"]), "margin_currency_short_name": curr, "notification": "no_notification", "hidden": False, "post_only": False}}
    try:
        r = api_post("/exchange/v1/derivatives/futures/orders/create", body)
        if r.status_code == 200:
            total_trades += 1
            tp_m = (bot_config["tp_percent"] / 100.0) / bot_config["leverage"]
            sl_m = (bot_config["sl_percent"] / 100.0) / bot_config["leverage"]
            tp = round(price * (1 + tp_m), 5) if side == "buy" else round(price * (1 - tp_m), 5)
            sl = round(price * (1 - sl_m), 5) if side == "buy" else round(price * (1 + sl_m), 5)
            active_positions[pair] = {"side": side, "entry": price, "qty": qty, "tp": tp, "sl": sl, "wallet": curr, "trailed": False}
            add_log(f"ORDER OK [{curr}]: {pair} {side.upper()} Qty:{qty} @ {price}")
            fetch_wallet_balance()
        else: add_log(f"REJECTED ({pair}): {r.text[:100]}")
    except Exception as e: add_log(f"ORDER ERR ({pair}): {str(e)[:70]}")

def exit_single_position(pair, reason="TP/SL"):
    global daily_pnl_usdt, daily_pnl_inr
    pos = active_positions.get(pair)
    if not pos: return
    c_side = "sell" if pos["side"] == "buy" else "buy"
    curr = pos["wallet"]
    body = {"order": {"side": c_side, "pair": pair, "order_type": "market_order", "total_quantity": pos["qty"], "leverage": int(bot_config["leverage"]), "margin_currency_short_name": curr, "notification": "no_notification", "hidden": False, "post_only": False}}
    try:
        r = api_post("/exchange/v1/derivatives/futures/orders/create", body)
        if r.status_code == 200:
            cp = live_market_data.get(pair, {}).get("price", pos["entry"])
            pnl = ((cp - pos["entry"]) if pos["side"] == "buy" else (pos["entry"] - cp)) * pos["qty"]
            if curr == "INR": daily_pnl_inr += pnl
            else: daily_pnl_usdt += pnl
            trade_history.insert(0, {"time": datetime.now().strftime("%H:%M"), "pair": pair, "side": pos["side"].upper(), "entry": pos["entry"], "exit": cp, "pnl": round(pnl, 3), "curr": curr, "reason": reason})
            add_log(f"CLOSED ({pair}) [{reason}] PnL: {pnl:+.3f} {curr}")
            active_positions.pop(pair, None)
            fetch_wallet_balance()
            if daily_pnl_usdt <= -abs(bot_config["max_daily_loss"]):
                bot_config["enabled"] = False
                add_log("AUTO-PAUSED: Daily Max Loss Limit Reached!")
        else: add_log(f"EXIT FAIL ({pair}): {r.text[:100]}")
    except Exception as e: add_log(f"EXIT ERR ({pair}): {str(e)[:70]}")

def close_all():
    add_log("PANIC: Closing all positions...")
    for pair in list(active_positions.keys()): exit_single_position(pair, "PANIC")
    try:
        r = api_post("/exchange/v1/derivatives/futures/positions", {"page": "1", "size": "50", "margin_currency_short_name": ["USDT", "INR"]})
        if r.status_code == 200 and isinstance(r.json(), list):
            for p in r.json():
                if float(p.get("active_pos", 0)) != 0:
                    api_post("/exchange/v1/derivatives/futures/positions/exit", {"id": p.get("id")})
                    add_log(f"EXITED: {p.get('pair')}")
        fetch_wallet_balance()
    except Exception as e: add_log(f"PANIC ERR: {str(e)[:70]}")
def trading_engine():
    add_log("Pro Engine Started... Syncing Wallet & Prices.")
    fetch_wallet_balance()
    cycle = 0
    while True:
        cycle += 1
        if cycle % 5 == 0: fetch_wallet_balance()
        for pair in list(bot_config["coins"]):
            try:
                closes = fetch_candles(pair, bot_config["timeframe"])
                if len(closes) < 55: continue
                price, rsi = closes[-1], calculate_rsi(closes, 14)
                e9, e21, e50 = calculate_ema(closes, 9), calculate_ema(closes, 21), calculate_ema(closes, 50)
                if rsi is None or e50 is None: continue
                trend = "UP" if (e9 > e21 and price > e50) else ("DOWN" if (e9 < e21 and price < e50) else "SIDEWAYS")
                status = f"Scan ({trend})"
                if pair in active_positions:
                    pos = active_positions[pair]
                    half_tp = abs(pos["tp"] - pos["entry"]) * 0.5
                    if not pos["trailed"]:
                        if pos["side"] == "buy" and price >= pos["entry"] + half_tp:
                            pos["sl"] = pos["entry"]; pos["trailed"] = True; add_log(f"SL MOVED TO BREAKEVEN: {pair}")
                        elif pos["side"] == "sell" and price <= pos["entry"] - half_tp:
                            pos["sl"] = pos["entry"]; pos["trailed"] = True; add_log(f"SL MOVED TO BREAKEVEN: {pair}")
                    status = f"ACTIVE {pos['side'].upper()} | TP:{pos['tp']} SL:{pos['sl']}"
                    if (pos["side"] == "buy" and price >= pos["tp"]) or (pos["side"] == "sell" and price <= pos["tp"]): exit_single_position(pair, "TP HIT")
                    elif (pos["side"] == "buy" and price <= pos["sl"]) or (pos["side"] == "sell" and price >= pos["sl"]): exit_single_position(pair, "SL HIT")
                elif bot_config["enabled"] and len(active_positions) < 2:
                    if rsi <= 30 and price > e50 and e9 > e21: place_futures_order(pair, "buy", price)
                    elif rsi >= 70 and price < e50 and e9 < e21: place_futures_order(pair, "sell", price)
                live_market_data[pair] = {"price": price, "rsi": rsi, "status": status}
            except Exception as e:
                live_market_data[pair] = {"price": "Err", "rsi": "-", "status": "Data Error"}
                add_log(f"DATA ERR ({pair}): {str(e)[:65]}")
            time.sleep(0.8)
        time.sleep(4)

HTML = """<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"><meta http-equiv="refresh" content="10"><title>Dual-Wallet Auto-Trade Pro</title><style>body{background:#0f172a;color:#f8fafc;font-family:sans-serif;padding:12px;margin:0}.card{background:#1e293b;border-radius:10px;padding:13px;margin-bottom:12px;border:1px solid #334155}h2{margin:0 0 10px;font-size:19px}h3{margin:0 0 8px;font-size:14px;color:#94a3b8}.panic{background:#dc2626;color:#fff;border:none;width:100%;padding:13px;border-radius:8px;font-weight:bold;font-size:15px;margin-bottom:8px}.on{background:#16a34a;color:#fff;border:none;width:100%;padding:10px;border-radius:8px;font-weight:bold;font-size:14px;margin-bottom:12px}.off{background:#d97706;color:#fff;border:none;width:100%;padding:10px;border-radius:8px;font-weight:bold;font-size:14px;margin-bottom:12px}.box{background:#0f172a;padding:9px;border-radius:6px;margin-bottom:7px;border-left:4px solid #38bdf8;font-size:13px}.act{border-left:4px solid #22c55e;background:#14281d}.g{color:#22c55e;font-weight:bold}.r{color:#ef4444;font-weight:bold}.bal{display:flex;justify-content:space-between;background:#0f172a;padding:10px;border-radius:6px;margin-bottom:8px;font-size:14px}table{width:100%;border-collapse:collapse;font-size:12px}th,td{padding:6px;text-align:left;border-bottom:1px solid #334155}label{font-size:12px;color:#cbd5e1;display:block;margin-top:7px}input{width:100%;padding:9px;margin-top:3px;border-radius:6px;border:1px solid #475569;background:#0f172a;color:#fff;box-sizing:border-box}.save{background:#2563eb;color:#fff;border:none;width:100%;padding:11px;border-radius:8px;font-weight:bold;font-size:14px;margin-top:10px}.log{background:#020617;color:#fbbf24;font-family:monospace;font-size:11.5px;padding:9px;border-radius:6px;height:130px;overflow-y:scroll;border:1px solid #334155}</style></head><body><h2>Dual-Wallet Auto-Trade Pro</h2><form action="/panic" method="post"><button class="panic">PANIC: CLOSE ALL TRADES</button></form><form action="/toggle" method="post"><button class="{{ 'on' if enabled else 'off' }}">{{ 'AUTO-TRADE: ON (Tap to Pause)' if enabled else 'AUTO-TRADE: PAUSED (Tap to Start)' }}</button></form><div class="card"><h3>Live CoinDCX Futures Wallet:</h3><div class="bal"><span>USDT Bal: <b class="g">{{ w['USDT'] }}</b></span><span>INR Bal: <b class="g">{{ w['INR'] }}</b></span></div><h3>Today PNL ({{ d }}):</h3><div class="{{ 'g' if u>=0 else 'r' }}">USDT PNL: {{ '%+.3f'|format(u) }} | INR PNL: {{ '%+.2f'|format(i) }} | Trades: {{ t }}</div></div><div class="card"><h3>Live Status (EMA50 + RSI):</h3>{% for c in coins %}{% set info = mkt.get(c, {}) %}<div class="box {{ 'act' if c in pos else '' }}"><b>{{ c }}</b>: {{ info.get('status','Waiting') }} | Price: <b>{{ info.get('price','...') }}</b> | RSI: <b>{{ info.get('rsi','...') }}</b></div>{% endfor %}</div><div class="card"><h3>Completed Trade History:</h3>{% if hist %}<table><tr><th>Time</th><th>Coin</th><th>Side</th><th>Entry/Exit</th><th>PnL</th></tr>{% for h in hist %}<tr><td>{{ h['time'] }}</td><td>{{ h['pair'] }}</td><td>{{ h['side'] }}</td><td>{{ h['entry'] }} / {{ h['exit'] }}</td><td class="{{ 'g' if h['pnl']>=0 else 'r' }}">{{ '%+.3f'|format(h['pnl']) }}</td></tr>{% endfor %}</table>{% else %}<div style="font-size:12px;color:#94a3b8">No completed trades yet today.</div>{% endif %}</div><div class="card"><form action="/save" method="post">
<label>CoinDCX API Key:</label><input type="text" name="ak" value="{{ ak }}" placeholder="Paste New API Key">
<label>CoinDCX Secret Key:</label><input type="password" name="sk" value="{{ sk }}" placeholder="Paste New Secret Key">
<label>Coins:</label><input type="text" name="coins" value="{{ ','.join(coins) }}">
<label>Margin:</label><input type="number" step="0.1" name="margin" value="{{ margin }}">
<label>Leverage:</label><input type="number" name="leverage" value="{{ lev }}">
<label>TP %:</label><input type="number" step="0.1" name="tp_percent" value="{{ tp }}">
<label>SL %:</label><input type="number" step="0.1" name="sl_percent" value="{{ sl }}">
<label>Max Daily Loss (USDT):</label><input type="number" step="0.5" name="max_loss" value="{{ mloss }}">
<button class="save">Save Settings</button></form></div>
<div class="card"><h3>API & Trade Log:</h3><div class="log">{% for l in logs %}<div>{{ l }}</div>{% endfor %}</div></div></body></html>"""

@app.route("/")
def index(): return render_template_string(HTML, d=datetime.now().strftime("%Y-%m-%d"), w=wallet_bal, u=daily_pnl_usdt, i=daily_pnl_inr, t=total_trades, coins=bot_config["coins"], pos=active_positions, mkt=live_market_data, hist=trade_history, margin=bot_config["margin"], lev=bot_config["leverage"], tp=bot_config["tp_percent"], sl=bot_config["sl_percent"], mloss=bot_config["max_daily_loss"], enabled=bot_config["enabled"], logs=error_logs, ak=API_KEY, sk=API_SECRET)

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
        json.dump({"ak": API_KEY, "sk": API_SECRET}, open(KEY_FILE, "w"))
        fetch_wallet_balance()
    bot_config["coins"] = [x.strip().upper() for x in request.form.get("coins", "").split(",") if x.strip()]
    bot_config["margin"] = float(request.form.get("margin", 7.0))
    bot_config["leverage"] = int(float(request.form.get("leverage", 5)))
    bot_config["tp_percent"] = float(request.form.get("tp_percent", 2.0))
    bot_config["sl_percent"] = float(request.form.get("sl_percent", 1.0))
    bot_config["max_daily_loss"] = float(request.form.get("max_loss", 5.0))
    add_log("Pro Settings Updated")
    return redirect("/")

@app.route("/panic", methods=["POST"])
def panic():
    close_all()
    return redirect("/")

if __name__ == "__main__":
    threading.Thread(target=trading_engine, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)

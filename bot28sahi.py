"""CoinSwitch PRO Futures - PAPER trading bot (asli order NAHI lagta).
Env: COINSWITCH_API_KEY, COINSWITCH_SECRET_KEY, BOT_PASSWORD
pip install flask requests cryptography
Run: python coinswitch_futures_bot.py  (gunicorn ho to --workers 1)"""
import os, time, json, threading
from collections import deque
from urllib.parse import urlencode, unquote_plus
import requests
from flask import Flask, jsonify, request, Response
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

BASE, PATH = "https://coinswitch.co", "/trade/api/v2/futures/ticker"
FEE = 0.001            # round-trip fee (notional ka 0.1%) - apne account ke rate se match karo
SL_COOLDOWN = 60       # SL ke baad itne sec nayi auto entry nahi
COINS = ["BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "BNB"]
LIMITS = {"leverage": (1, 20), "amount": (1, 100000), "tp": (0.1, 20), "sl": (0.1, 4), "trail": (0.1, 10),
          "close_pct": (0.02, 2), "min_range_pct": (0.05, 5), "win_sec": (3, 40), "tol_pct": (0, 0.5)}
FILE = "bot_state.json"

S = {"balance": 100.0, "pos": None, "history": [], "block_until": 0,
     "settings": {"auto": True, "coin": "BTC", "leverage": 20, "amount": 10, "tp": 1.0, "sl": 0.5,
                  "trail": 0.5, "close_pct": 0.1, "min_range_pct": 0.25, "win_sec": 10, "tol_pct": 0.02}}
try:
    with open(FILE) as f: S.update(json.load(f))
except (OSError, ValueError): pass

LOCK = threading.RLock()
TICKS = deque()
LIVE = {"coin": "", "price": 0, "time": 0, "msg": "Shuru ho raha hai"}

def save():
    with open(FILE, "w") as f: json.dump(S, f)

def fetch_price(coin):
    """Sirf CoinSwitch futures. Fail hone par None - koi backup source nahi."""
    try:
        path = PATH + "?" + urlencode({"exchange": "EXCHANGE_2", "symbol": coin + "USDT"})
        epoch = str(int(time.time() * 1000))
        key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(os.environ["COINSWITCH_SECRET_KEY"]))
        headers = {"Content-Type": "application/json", "X-AUTH-APIKEY": os.environ["COINSWITCH_API_KEY"],
                   "X-AUTH-SIGNATURE": key.sign(("GET" + unquote_plus(path) + epoch).encode()).hex(),
                   "X-AUTH-EPOCH": epoch}
        r = requests.get(BASE + path, headers=headers, timeout=5)
        r.raise_for_status()
        p = float(r.json()["data"]["EXCHANGE_2"]["last_price"])
        return p if p > 0 else None
    except Exception as e:
        LIVE["msg"] = f"Price nahi mila: {type(e).__name__} {str(e)[:100]}"
        return None

def pnl(pos, price):
    move = (price - pos["entry"]) / pos["entry"] * (1 if pos["side"] == "LONG" else -1)
    size = pos["amount"] * pos["lev"]
    return max(size * move - size * FEE, -pos["amount"])   # margin se zyada loss nahi

def open_pos(coin, side, price, target=None):
    s = S["settings"]
    if S["pos"] or not price or S["balance"] < s["amount"]: return False
    S["balance"] -= s["amount"]
    S["pos"] = {"coin": coin, "side": side, "entry": price, "amount": s["amount"], "lev": s["leverage"],
                "target": target, "best": price}
    S["history"].insert(0, f"{coin} {side} OPEN @ {price} ({'AUTO' if target else 'MANUAL'})")
    save(); return True

def close_pos(reason, price):
    pos = S["pos"]; net = pnl(pos, price)
    S["balance"] += pos["amount"] + net
    S["history"].insert(0, f"{pos['coin']} {pos['side']} {reason} @ {price} | Net {net:+.3f} USDT")
    del S["history"][50:]
    S["pos"] = None
    S["block_until"] = time.time() + (SL_COOLDOWN if reason == "SL" else 2)
    TICKS.clear(); save()

def on_price(coin, price):
    s, now = S["settings"], time.time()
    if LIVE["coin"] != coin or now - LIVE["time"] > 5: TICKS.clear()   # coin badla ya data gap
    LIVE.update(coin=coin, price=price, time=now)
    TICKS.append((now, price))
    while TICKS and now - TICKS[0][0] > 45: TICKS.popleft()
    pos = S["pos"]
    if pos:
        long = pos["side"] == "LONG"
        pos["best"] = max(pos["best"], price) if long else min(pos["best"], price)
        move = (price - pos["entry"]) / pos["entry"] * 100 * (1 if long else -1)
        back = (pos["best"] - price) / pos["best"] * 100 * (1 if long else -1)
        t = pos["target"]
        LIVE["msg"] = "Trade khula hai"
        if move <= -s["sl"]: close_pos("SL", price)
        elif t and (price >= t if long else price <= t) and move > FEE * 100: close_pos("TARGET", price)
        elif move >= s["tp"]: close_pos("TP", price)
        elif back >= s["trail"] and move > FEE * 100: close_pos("TRAIL", price)
        return
    win = [p for t, p in TICKS if now - t <= s["win_sec"]]
    lo, hi = min(win), max(win)
    rng = (hi - lo) / price * 100
    need = max(s["min_range_pct"], s["close_pct"] * 1.5)
    LIVE["msg"] = f"{s['win_sec']}s move {rng:.3f}% / chahiye {need:.3f}%"
    if not s["auto"]: LIVE["msg"] = "AUTO OFF"; return
    if now < S["block_until"]: LIVE["msg"] = f"Cooldown {int(S['block_until'] - now) + 1}s"; return
    if rng < need: return
    off, tol = price * s["close_pct"] / 100, price * s["tol_pct"] / 100
    if price >= hi - tol: open_pos(coin, "SHORT", price, lo + off)
    elif price <= lo + tol: open_pos(coin, "LONG", price, hi - off)

def bot_loop():
    while True:
        start = time.time()
        try:
            coin = S["pos"]["coin"] if S["pos"] else S["settings"]["coin"]
            price = fetch_price(coin)          # network call lock ke bahar
            if price:
                with LOCK:
                    if coin == (S["pos"]["coin"] if S["pos"] else S["settings"]["coin"]):
                        on_price(coin, price)
        except Exception as e:
            LIVE["msg"] = f"Bot error: {e}"
        time.sleep(max(0.2, 1 - (time.time() - start)))   # ticker limit 100/min

app = Flask(__name__)

BOT = {"thread": None}

def ensure_bot():
    """Loop is process me band ho to chalu karo (gunicorn fork ke baad bhi)."""
    with LOCK:
        if not BOT["thread"] or not BOT["thread"].is_alive():
            BOT["thread"] = threading.Thread(target=bot_loop, daemon=True)
            BOT["thread"].start()

@app.before_request
def auth():
    ensure_bot()
    if request.path == "/health": return
    pw, a = os.environ.get("BOT_PASSWORD"), request.authorization
    if not pw: return "BOT_PASSWORD env set karo", 503
    if not a or a.password != pw:
        return Response("Login", 401, {"WWW-Authenticate": 'Basic realm="bot"'})

@app.route("/health")
def health(): return "ok"

@app.route("/api/state")
def state():
    with LOCK:
        pos = S["pos"]
        fresh = time.time() - LIVE["time"] < 5 and (not pos or pos["coin"] == LIVE["coin"])
        return jsonify(**S, live=LIVE, fresh=fresh, net=pnl(pos, LIVE["price"]) if pos and fresh else None)

@app.post("/api/settings")
def settings():
    d = request.get_json()
    with LOCK:
        s = S["settings"]
        for k, (lo, hi) in LIMITS.items():
            try: s[k] = type(s[k] if k not in ("tp", "sl", "trail", "amount", "close_pct", "min_range_pct", "tol_pct") else 1.0)(max(lo, min(hi, float(d[k]))))
            except (KeyError, ValueError, TypeError): pass
        if d.get("coin") in COINS: s["coin"] = d["coin"]
        if "auto" in d: s["auto"] = str(d["auto"]) in ("1", "True", "true")
        save()
    return jsonify(s)

@app.post("/api/trade")
def trade():
    side = request.get_json().get("side")
    with LOCK:
        pos = S["pos"]
        coin = pos["coin"] if pos else S["settings"]["coin"]
        if LIVE["coin"] != coin or time.time() - LIVE["time"] > 5:
            return jsonify(msg="Fresh price nahi hai, trade nahi hua")
        if side == "CLOSE" and pos: close_pos("MANUAL", LIVE["price"]); return jsonify(msg="Trade band")
        if side in ("LONG", "SHORT") and open_pos(coin, side, LIVE["price"]): return jsonify(msg=side + " laga")
    return jsonify(msg="Nahi hua (trade khula hai ya balance kam)")

@app.post("/api/reset")
def reset():
    with LOCK:
        S.update(balance=100.0, pos=None, history=[], block_until=0); save()
    return jsonify(msg="Reset")

PAGE = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><title>Futures Paper Bot</title>
<style>*{box-sizing:border-box}html,body{max-width:100%;overflow-x:hidden}body{font-family:Arial;text-align:center;padding:8px}#topbar{position:sticky;top:0;z-index:50;background:#111;color:#fff;padding:8px 10px;margin:-8px -8px 8px;font-size:16px;font-weight:bold;display:flex;flex-wrap:wrap;gap:4px 14px;justify-content:center;align-items:center}#topbar .sm{font-size:13px;font-weight:normal;color:#ddd}#tb_age{color:#fbbf24;font-size:12px}button{padding:10px 14px;margin:3px;font-size:15px;border-radius:8px;border:1px solid #000}.long{background:#22c55e;color:#fff}.short{background:#ef4444;color:#fff}.close{background:#000;color:#fff}.tf{background:#eef}.tf.active{background:#000;color:#fff}.tool{background:#fff;border:2px solid #7c3aed}.tool.active{background:#7c3aed;color:#fff}.box{border:1px solid #ccc;border-radius:10px;padding:10px;margin:8px auto;max-width:860px;text-align:left}input,select{padding:8px;margin:4px;font-size:15px;width:110px}.on{color:green;font-weight:bold}.off{color:red;font-weight:bold}.live{color:#ef4444;font-weight:bold;animation:blink 1s infinite}@keyframes blink{50%{opacity:0.3}}.tpbox{background:#f0fdf4;border:1px solid #22c55e;border-radius:8px;padding:8px;margin-top:8px}.slbox{background:#fef2f2;border:1px solid #ef4444;border-radius:8px;padding:8px;margin-top:6px}.hlbox{background:#fff7ed;border:1px solid #f59e0b;border-radius:8px;padding:8px;margin-top:8px}#f label{display:flex;justify-content:space-between;align-items:center}#f input,#f select{width:140px}</style>
<div id=topbar><span id=tb_price>Loading...</span><span id=tb_pnl class=sm></span><span id=tb_wallet class=sm></span></div>
<h1 id=p>...</h1>
<div><span class=live>● LIVE</span> <span id=m style="font-size:14px"></span></div>
<h2 id=bal style="color:#0a7"></h2><h3 id=i style="color:blue"></h3>
<div class=box><b>⚙️ SETTING</b><div class=hlbox><b>⚡ HIGH-LOW FIXED LOGIC</b><div id=f></div><button onclick=apply()>Apply</button></div></div>
<div><button class=long onclick="trade('LONG')">🟢 LONG Lagao</button><button class=short onclick="trade('SHORT')">🔴 SHORT Lagao</button><button class=close onclick="trade('CLOSE')">❌ Band Karo</button><button onclick="if(confirm('Reset?'))post('reset',{})">🔄 Wallet Reset</button></div>
<h3>📜 History</h3><div id=h></div>
<script>
const $=x=>document.getElementById(x);let built=false;
async function post(u,b){let r=await fetch('/api/'+u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});return r.json()}
async function trade(side){alert((await post('trade',{side})).msg)}
async function apply(){let b={};document.querySelectorAll('#f [id]').forEach(e=>b[e.id]=e.value);await post('settings',b);built=false}
async function tick(){try{let d=await(await fetch('/api/state')).json(),s=d.settings,q=d.pos;
if(!built){$('f').innerHTML=Object.entries(s).map(([k,v])=>'<label>'+k+' '+(k=='coin'?'<select id=coin>'+__COINS__.map(c=>'<option '+(c==v?'selected':'')+'>'+c).join('')+'</select>':k=='auto'?'<select id=auto><option value=1>ON<option value=0 '+(v?'':'selected')+'>OFF</select>':'<input id='+k+' value="'+v+'">')+'</label>').join('');built=true}
$('p').textContent=$('tb_price').textContent=d.live.coin+' : $'+d.live.price+(d.fresh?'':' (purana)');
let w='💰 Wallet: '+d.balance.toFixed(3)+' USDT',n=q&&d.net!==null?'Live PnL: '+d.net.toFixed(3)+' USDT':'Live PnL: 0';
$('bal').textContent=$('tb_wallet').textContent=w;$('tb_pnl').textContent=n;
$('i').textContent=n+(q?' | '+q.coin+' '+q.side+' @ '+q.entry:' | No position');
$('m').textContent=d.live.msg;$('h').innerHTML=d.history.map(x=>'<div>'+x+'</div>').join('')}catch(e){$('m').textContent='Server se connection nahi'}}
setInterval(tick,1000);tick();
</script>""".replace("__COINS__", json.dumps(COINS))

@app.route("/")
def home(): return PAGE

ensure_bot()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))

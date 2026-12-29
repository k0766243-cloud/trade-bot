import requests
from flask import Flask, jsonify, render_template_string, request
import os, time, threading
from urllib.parse import urlencode, unquote_plus
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

VERSION = "v19 live open"   # top bar me dikhta hai: isse pata chalta hai naya code load hua ya nahi
from collections import deque

BOT = {"thread": None, "loops": 0, "last_loop": 0, "err": ""}   # bot thread ki sehat (heartbeat)
BOT_LOCK = threading.Lock()
TICK_GATE = threading.Lock()   # page/ping se ek hi tick ek waqt par
LOCK = threading.RLock()      # bot thread aur web requests ek saath STATE na badlein
TICKS = deque()               # (time, price) - pichhle ~45 sec ke live price readings
CANDLE_CACHE = {}             # candle API ko har second hit na karna (rate-limit se bachne ke liye)

app = Flask(__name__)

STATE = {
    "balance_inr": 10000.0,
    "locked_inr": 0.0,
    "pos": None,
    "history": [],
    "settings": {"auto": True, "leverage": 20, "amount": 1000, "tp": 1.0, "sl": 0.5, "trail": 0.5, "auto_pct": 0.5, "auto_coin": "BTC", "close_pct": 0.1, "min_range_pct": 0.25, "win_sec": 10, "tol_pct": 0.02, "fee_pct": 0.1, "strat": "open", "open_mode": 1, "open_tf": 1, "open_pct": 0.2, "trend_on": 1, "trend_tf": 5, "trend_pct": 0.2, "one_candle": 1},
    "last_price": 0, "last_time": 0, "last_close_time": 0, "last_coin": "BTC", "last_ch24": 0, "tick_time": 0, "tick_coin": "", "tick_src": "", "diag": "", "win_info": None,
}

# ---- Sirf ek price source: CoinSwitch PRO Futures (USDT) ----
BASE_URL = "https://coinswitch.co"
API_KEY = os.environ.get("COINSWITCH_API_KEY", "").strip()
API_SECRET = os.environ.get("COINSWITCH_SECRET_KEY", "").strip()
COINS = ("BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "BNB")
INTERVALS = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "1440"}
PRICE_CACHE = {}
PRICE_LOCK = threading.Lock()
CANDLE_LOCK = threading.Lock()
API = {"err": ""}

KL_CACHE = {}                        # klines ka jawab thodi der yaad rakho
KL_LOCK = threading.Lock()
BLOCK = {"klines": 0, "ticker": 0}   # 429 aaye to itni der tak call band

def cs_get(path, params):
    kind = "klines" if "klines" in path else "ticker"
    if kind != "klines": return _cs_call(kind, path, params)
    with KL_LOCK:
        key = (path, tuple(sorted(params.items()))); now = time.time()
        hit = KL_CACHE.get(key)
        # 15 sec cache; naya minute shuru hote hi dobara lao
        if hit and now - hit[0] < 15 and int(now // 60) == int(hit[0] // 60): return hit[1]
        data = _cs_call(kind, path, params)
        KL_CACHE[key] = (now, data)
        return data

def _cs_call(kind, path, params):
    wait = BLOCK[kind] - time.time()
    if wait > 0: raise RuntimeError(f"429 {kind} limit - {int(wait) + 1}s ruk rahe hain")
    if not API_KEY or not API_SECRET: raise RuntimeError("API key/secret env me set nahi hai")
    full = path + "?" + urlencode(params)
    epoch = str(int(time.time() * 1000))
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(API_SECRET))
    sign = key.sign(("GET" + unquote_plus(full) + epoch).encode()).hex()
    r = requests.get(BASE_URL + full, timeout=5, headers={"Content-Type": "application/json",
        "X-AUTH-APIKEY": API_KEY, "X-AUTH-SIGNATURE": sign, "X-AUTH-EPOCH": epoch})
    if r.status_code == 429:
        BLOCK[kind] = time.time() + (30 if kind == "klines" else 5)
        raise RuntimeError(f"429 {kind} limit - thodi der ruk rahe hain")
    if r.status_code != 200: raise RuntimeError(f"HTTP {r.status_code}: {r.text[:80]}")
    return r.json()["data"]

def get_live_price(coin):
    """(last_price, 24h %) - fail hone par (0, 0). Rate limit 100/min, isliye 1 sec cache."""
    with PRICE_LOCK:
        hit = PRICE_CACHE.get(coin)
        if hit and time.time() - hit[0] < 1.5: return hit[1]
        try:
            d = cs_get("/trade/api/v2/futures/ticker", {"exchange": "EXCHANGE_2", "symbol": coin + "USDT"})["EXCHANGE_2"]
            val = (float(d["last_price"]), float(d.get("price_24h_pcnt") or 0)); API["err"] = ""
        except Exception as e:
            val = (0, 0); API["err"] = str(e)[:100]
        PRICE_CACHE[coin] = (time.time(), val)
        return val

def get_candles(coin, interval="1m"):
    """Klines limit 30/min hai, isliye 5 sec cache. Sirf chart ke liye."""
    iv = INTERVALS.get(interval, "1")
    with CANDLE_LOCK:
        hit = CANDLE_CACHE.get((coin, iv))
        if not hit or time.time() - hit[0] >= 5:
            try:
                raw = cs_get("/trade/api/v2/futures/klines", {"exchange": "EXCHANGE_2", "symbol": coin + "USDT", "interval": iv, "limit": 50})
                rows = sorted(({"time": int(k["start_time"]) // 1000, "open": float(k["o"]), "high": float(k["h"]),
                                "low": float(k["l"]), "close": float(k["c"])} for k in raw), key=lambda x: x["time"])[-50:]
            except Exception as e:
                API["err"] = str(e)[:100]; rows = hit[1] if hit else []
            hit = CANDLE_CACHE[(coin, iv)] = (time.time(), rows)
        return [dict(c) for c in hit[1]]

HIST_CACHE = {}   # lambi window ke liye purane candles

def get_history(coin, win_sec):
    """45s se badi window: CoinSwitch candles se High/Low. Return (high, low, poori_window_mili)."""
    if win_sec <= 45: return None
    mins = next(m for m in (1, 5, 15, 60, 240, 1440) if win_sec <= m * 60 * 48)
    step = mins * 60
    hit = HIST_CACHE.get((coin, mins))
    if not hit or time.time() - hit[0] >= 30:
        try:
            raw = cs_get("/trade/api/v2/futures/klines", {"exchange": "EXCHANGE_2", "symbol": coin + "USDT", "interval": str(mins), "limit": 50})
            rows = [(int(k["start_time"]) // 1000, float(k["h"]), float(k["l"])) for k in raw]
        except Exception as e:
            API["err"] = str(e)[:100]; rows = hit[1] if hit else []
        hit = HIST_CACHE[(coin, mins)] = (time.time(), rows)
    start = time.time() - win_sec
    use = [r for r in hit[1] if r[0] + step > start]
    if not use: return (0, 0, False)
    covered = min(r[0] for r in use) <= start + step and max(r[0] for r in use) >= time.time() - 2 * step
    return (max(r[1] for r in use), min(r[2] for r in use), covered)

SIG_CACHE = {}
OWN_OPEN = {}   # (coin, mins, candle start) -> bot ke live price se mila open
TF_NAME = {1: "1m", 5: "5m", 15: "15m", 60: "1h", 360: "6h", 720: "12h", 1440: "1d"}

def _klines(coin, mins, limit):
    raw = cs_get("/trade/api/v2/futures/klines", {"exchange": "EXCHANGE_2", "symbol": coin + "USDT", "interval": str(mins), "limit": limit})
    return sorted((int(k["start_time"]) // 1000, float(k["o"]), float(k["c"])) for k in raw)

def _cached(key, fn):
    """Mil gaya to usi candle me dobara call nahi; fail ho to 5 sec baad retry."""
    hit = SIG_CACHE.get(key)
    if hit and (hit[1] or time.time() - hit[0] < 5): return hit[1]
    try: val = fn()
    except Exception as e:
        API["err"] = str(e)[:100]; val = None
    SIG_CACHE[key] = (time.time(), val)
    return val

def _candle_open(coin, mins, begin):
    """Chalu candle ka open. API chalu candle na de to chhoti candle, ya pichhli candle ka close."""
    base = 60 if mins in (360, 720) else mins
    rows = _klines(coin, base, 50)
    for t, o, c in rows:
        if t == begin: return o
    if base > 1:
        small = 5 if base > 60 else 1
        for t, o, c in _klines(coin, small, 50):
            if t == begin: return o
    # pichhli candle ka close lagbhag naye candle ka open hota hai
    for t, o, c in reversed(rows):
        if t == begin - base * 60: return c
    last = time.strftime("%d-%m %H:%M", time.gmtime(rows[-1][0])) if rows else "koi candle nahi"
    API["err"] = f"(API ki aakhri {base}m candle: {last} UTC)"
    return None

def get_signal_data(coin, mins, trend_min=5):
    """Chalu candle ka open aur 1 ghante pehle ka price. Candle UTC time se banti hai."""
    now = int(time.time()); step = mins * 60; begin = now - now % step
    op = _cached((coin, mins, begin), lambda: _candle_open(coin, mins, begin))
    k = 1 if trend_min <= 15 else 5; ks = k * 60
    ago = now - trend_min * 60; slot = ago - ago % ks
    ref = _cached((coin, "tr", trend_min, slot), lambda: next((o for t, o, c in reversed(_klines(coin, k, 50 if k > 1 else 30)) if slot - ks <= t <= slot), None))
    return {"open": op, "begin": begin, "mins": mins, "ref": ref, "trend_min": trend_min}

def _open_entry(coin, price, d):
    s = STATE["settings"]
    mode, use_trend = s["open_mode"], s["trend_on"]
    mins, need = s["open_tf"], s["open_pct"]
    op = d.get("open") if d and d.get("mins") == mins else None
    tm = s["trend_tf"]; tl = TF_NAME[tm]
    ref = d.get("ref") if d and d.get("trend_min") == tm else None
    # bot ke apne live price sabse sahi hain; utni history na ho tab candle wala ref
    ago = time.time() - tm * 60
    own = next((p for t, p in reversed(TICKS) if t <= ago), None)
    if own and any(ago - 15 <= t <= ago for t, _ in TICKS): ref = own
    # candle shuru hote hi (15 sec ke andar) jo live price mila, wahi open - candle API peeche ho to bhi chalega
    now = time.time(); begin = int(now - now % (mins * 60))
    first = next((p for t, p in TICKS if begin <= t <= begin + 15), None)
    if first: OWN_OPEN[(coin, mins, begin)] = first
    op = OWN_OPEN.get((coin, mins, begin)) or op
    move = (price - op) / op * 100 if op else None
    trend = (price - ref) / ref * 100 if ref else None
    t_side = None
    if trend is not None:
        t_side = "LONG" if trend >= s["trend_pct"] else ("SHORT" if trend <= -s["trend_pct"] else None)
    txt = []
    if mode: txt.append(f"{TF_NAME.get(mins)} open se " + ("-" if move is None else f"{move:+.3f}%") + f" / chahiye ±{need:g}%")
    if use_trend: txt.append(f"{tl} trend " + ("-" if trend is None else f"{trend:+.3f}% ({t_side or 'saaf nahi'})"))
    txt = " | ".join(txt) or "Dono rule OFF"
    goal = need if mode else s["trend_pct"]
    now_move = abs((move if mode else trend) or 0)
    STATE["win_info"] = {"txt": txt, "move": now_move, "need": goal}
    side = why = None
    if STATE["pos"]: why = "🔒 Trade khula hai - band hone ka intezaar"
    elif not s.get("auto", True): why = "⛔ AUTO OFF hai - nayi entry nahi lagegi"
    elif not mode and not use_trend: why = "⛔ Open rule aur Trend dono OFF hain"
    elif (mode and op is None) or (use_trend and trend is None): why = (f"⏳ {TF_NAME[mins]} open abhi nahi mila - agli candle shuru hote hi live price se le lenge" if mode and op is None
               else f"⏳ {tl} trend ke liye price history ban rahi hai")
    elif mode:
        if abs(move) < need: why = f"⏳ Open se {need:g}% move ka intezaar"
        else:
            up = move > 0
            side = ("SHORT" if up else "LONG") if mode == 1 else ("LONG" if up else "SHORT")
            if use_trend and side != t_side:
                why = f"⛔ Signal {side} hai par {tl} trend saath nahi"; side = None
    else:
        side = t_side
        if not side: why = f"⏳ {tl} me {s['trend_pct']:g}% ka saaf trend nahi"
    key = (coin, mins, d.get("begin") if d else None)
    if side and s["one_candle"] and STATE.get("last_sig") == key:
        why = "⏳ Is candle me trade ho chuka - agli candle ka intezaar"; side = None
    if side and open_pos(coin, side, price, auto=True):
        STATE["pos"]["rule"] = txt; STATE["last_sig"] = key
        why = f"✅ {side} khola: {txt}"
    STATE["diag"] = why or "⏳ Entry nahi lag payi (balance ya cooldown)"

def fmt(p):
    return f"{p:,.2f}" if p >= 100 else f"{p:,.5f}"

MMR = 0.005   # maintenance margin ka andaaza (0.5%); asli exchange ka alag ho sakta hai

def liq_price(side, entry, lev):
    d = max(1 / lev - MMR, 0)
    return entry * (1 - d) if side == "LONG" else entry * (1 + d)

def ist(ts):
    return time.strftime("%d-%m %H:%M:%S", time.gmtime(ts + 19800)) + " IST"

def calc_pnl(pos, curr_price):
    if not pos: return 0, 0, 0
    pct = ((curr_price - pos["entry"]) / pos["entry"] * 100) if pos["side"]=="LONG" else ((pos["entry"] - curr_price) / pos["entry"] * 100)
    gross = pos["amount"] * (pos["lev"] * pct / 100)
    fee = pos["amount"] * pos["lev"] * pos["fee_pct"] / 100
    net = max(gross - fee, -pos["amount"])   # margin se zyada loss nahi
    return round(pct,3), round(gross,2), round(net,2)

def close_pos(reason, curr_price, liquidated=False):
    pos = STATE["pos"]
    if not pos or curr_price <= 0: return
    pct, gross, net = calc_pnl(pos, curr_price)
    fee = pos["amount"] * pos["lev"] * pos["fee_pct"] / 100
    if liquidated:
        gross, net = fee - pos["amount"], -pos["amount"]   # poora margin gaya
        pct = round(-abs(curr_price - pos["entry"]) / pos["entry"] * 100, 3)
    STATE["locked_inr"] -= pos["amount"]
    STATE["balance_inr"] += pos["amount"] + net
    STATE["history"].insert(0, f"{pos['coin']} {pos['side']} {reason} @ ${curr_price:.8g} | Gross ₹{gross:.2f} - Fee ₹{fee:.2f} = Net ₹{net:.2f} ({pct}%) | Lev {pos['lev']}x | Window High ${pos.get('c_high',0):.8g} Low ${pos.get('c_low',0):.8g} | Open {ist(pos['time'])} | Close {ist(time.time())}")
    STATE["history"] = STATE["history"][:30]
    STATE["pos"] = None
    STATE["last_close_time"] = time.time()

def open_pos(coin, side, entry, auto=False, c_low=0, c_high=0):
    s = STATE["settings"]
    if STATE["pos"] or entry <= 0: return False
    if STATE["balance_inr"] < s["amount"]: return False
    if time.time() - STATE["last_close_time"] < 2: return False
    STATE["balance_inr"] -= s["amount"]
    STATE["locked_inr"] += s["amount"]
    STATE["pos"] = {"coin":coin,"side":side,"entry":entry,"amount":s["amount"],"lev":s["leverage"],"time":time.time(),"auto":auto,"peak":entry,"trough":entry,"c_low":c_low,"c_high":c_high,"candle_time":0,"fee_pct":s["fee_pct"]}
    STATE["history"].insert(0, f"{coin} {side} {'HIGH-LOW' if auto else 'MANUAL'} Open @ ${entry:.8g} | Amt ₹{s['amount']} Lev {s['leverage']}x | Open {ist(STATE['pos']['time'])}")
    return True

def check_trade_logic(coin, price, candles=None):
    with LOCK:
        _check_trade_logic(coin, price, candles)

def _check_trade_logic(coin, price, candles=None):
    s = STATE["settings"]
    now = time.time()
    # Fetch ke beech coin/position badal gayi ho to ye price use mat karo
    if coin != (STATE["pos"]["coin"] if STATE["pos"] else s.get("auto_coin", "BTC")): return
    # Live readings: coin badle to purane ticks hata do, pichhle 45s hi rakho
    if STATE.get("tick_coin") != coin:
        TICKS.clear(); STATE["tick_coin"] = coin
    TICKS.append((now, price))
    while TICKS and now - TICKS[0][0] > 3660: TICKS.popleft()
    if s.get("strat", "open") == "open":
        _open_entry(coin, price, candles)
        STATE["last_price"] = price; STATE["last_time"] = time.time()
        _check_exit(price)
        return
    # Time Window: pichhle win_sec seconds ka live High/Low (X% move isi me pura hona chahiye)
    win_sec = max(1, min(604800, float(s.get("win_sec", 10))))
    win = [pr for (t, pr) in TICKS if now - t <= win_sec]
    c_low = min(win); c_high = max(win)
    covered = True
    if win_sec > 45:
        # candles = (high, low, covered) - tick_once lock ke bahar se laata hai
        h_hi, h_lo, covered = candles or (0, 0, False)
        if h_hi > 0:
            c_high = max(c_high, h_hi); c_low = min(c_low, h_lo)
        # ticks khud poori window cover karte hon to bhi chalega
        covered = covered or now - TICKS[0][0] >= win_sec - 2
    # Entry Tolerance = Price ka tol_pct % (default 0.02%)
    tol = price * (s.get("tol_pct", 0.02) / 100)
    # Sahi Close Offset = Price ka 0.25% (Fee se 2.5x bada)
    close_off = price * (s.get("close_pct", 0.25) / 100)
    # --- Diagnostic: dashboard par dikhane ke liye ki trade kyon nahi khula (strategy nahi badalti)
    candle_range = c_high - c_low
    min_range = price * (max(s["min_range_pct"], s["close_pct"] * 1.5) / 100)
    try:
        eff_pct = max(s.get("min_range_pct", 0.40), s.get("close_pct", 0.25) * 1.5)
        rng_pct = candle_range / price * 100
        d_hi = (c_high - price) / price * 100
        d_lo = (price - c_low) / price * 100
        tp_ = s.get("tol_pct", 0.02)
        STATE["win_info"] = {"move": round(rng_pct, 3), "need": round(eff_pct, 3), "sec": win_sec, "n": len(win),
                             "d_hi": round(d_hi, 3), "d_lo": round(d_lo, 3)}
        if STATE["pos"]:
            STATE["diag"] = "🔒 Trade khula hai - band hone ka intezaar"
        elif not s.get("auto", True):
            STATE["diag"] = "⛔ AUTO OFF hai - nayi entry nahi lagegi (manual LONG/SHORT chalega)"
        elif not covered:
            STATE["diag"] = "⏳ Is window ka poora price history abhi nahi mila - nayi entry ruki hai"
        elif rng_pct < eff_pct:
            STATE["diag"] = f"⏳ Pichhle {win_sec:g}s me move {rng_pct:.3f}% hua, chahiye {eff_pct:.3f}% ({len(win)} readings) - X% pura hone ka intezaar"
        elif d_hi <= tp_ or d_lo <= tp_:
            STATE["diag"] = f"✅ {win_sec:g}s me {rng_pct:.3f}% move pura aur price High/Low ke paas hai - entry lagni chahiye"
        else:
            STATE["diag"] = f"⏳ {win_sec:g}s me {rng_pct:.3f}% move hua, par price High se {d_hi:.3f}% aur Low se {d_lo:.3f}% door hai - entry tab jab {tp_}% ke andar aaye"
    except Exception:
        pass
    if not STATE["pos"]:
        if not s.get("auto", True):
            STATE["last_price"] = price; STATE["last_time"] = time.time()
            return
        if not covered:
            STATE["last_price"] = price; STATE["last_time"] = time.time()
            return
        # Range chhota hai to skip - nahi to turant -₹10 fee me band hoga
        if candle_range < min_range:
            STATE["last_price"] = price; STATE["last_time"] = time.time()
            return
        if price >= (c_high - tol):
            # SHORT ke liye Close Target Entry se kam se kam close_off door hona chahiye
            if (c_high - (c_low + close_off)) < close_off * 0.5:
                STATE["last_price"] = price; return
            open_pos(coin, "SHORT", price, auto=True, c_low=c_low, c_high=c_high)
            STATE["last_price"] = price; STATE["last_time"] = time.time()
            return
        if price <= (c_low + tol):
            if ((c_high - close_off) - c_low) < close_off * 0.5:
                STATE["last_price"] = price; return
            open_pos(coin, "LONG", price, auto=True, c_low=c_low, c_high=c_high)
            STATE["last_price"] = price; STATE["last_time"] = time.time()
            return
    STATE["last_price"] = price; STATE["last_time"] = time.time()
    _check_exit(price)

def _check_exit(price):
    s = STATE["settings"]
    if STATE["pos"]:
        pos = STATE["pos"]
        curr = price
        if pos["side"]=="LONG":
            if curr > pos["peak"]: pos["peak"]=curr
        else:
            if curr < pos["trough"]: pos["trough"]=curr
        liq = liq_price(pos["side"], pos["entry"], pos["lev"])
        if (curr <= liq if pos["side"] == "LONG" else curr >= liq):
            close_pos("LIQUIDATED 💥", curr, liquidated=True); return
        live_pct, gross, net = calc_pnl(pos, curr)
        # Close Offset ko Entry wale Price se lock karo - baad me Price badle to Target na badle
        off = pos["entry"] * (s.get("close_pct", 0.25) / 100)
        if pos["auto"] and not pos.get("rule") and pos["side"]=="SHORT":
            target = pos["c_low"] + off
            # Turant band na ho - kam se kam 1000 ka move to ho
            if curr <= target and (pos["entry"] - curr) >= off * 0.5:
                close_pos(f"CLOSE ✅ Low ${pos['c_low']:.8g} + {s.get('close_pct',0.25)}% pe aaya", curr); return
        if pos["auto"] and not pos.get("rule") and pos["side"]=="LONG":
            target = pos["c_high"] - off
            if curr >= target and (curr - pos["entry"]) >= off * 0.5:
                close_pos(f"CLOSE ✅ High ${pos['c_high']:.8g} - {s.get('close_pct',0.25)}% pe aaya", curr); return
        if live_pct >= s["tp"]: close_pos("TP HIT ✅", curr)
        elif live_pct <= -s["sl"]: close_pos("SL HIT ❌", curr)
        elif pos["side"]=="LONG" and curr <= pos["peak"] * (1 - s["trail"]/100) and net > 0: close_pos(f"TRAIL HIT 📈", curr)
        elif pos["side"]=="SHORT" and curr >= pos["trough"] * (1 + s["trail"]/100) and net > 0: close_pos(f"TRAIL HIT 📉", curr)

def tick_once(src="thread"):
    """Ek baar live price lo aur bot logic chalao. Network call kisi lock ke andar nahi hai."""
    s = STATE["settings"]
    coin = STATE["pos"]["coin"] if STATE["pos"] else s.get("auto_coin", "BTC")
    price, ch24 = get_live_price(coin)
    if price > 0:
        STATE["last_coin"] = coin; STATE["last_ch24"] = ch24; STATE["tick_time"] = time.time(); STATE["tick_src"] = src
        hist = get_signal_data(coin, s["open_tf"], s["trend_tf"]) if s.get("strat", "open") == "open" else get_history(coin, int(s.get("win_sec", 10)))
        check_trade_logic(coin, price, hist)
        return True
    STATE["diag"] = "⚠️ Bot ko live price nahi mil raha (CoinSwitch): " + API["err"]
    return False

def maybe_tick(src="page"):
    """Background thread atka/band ho to page (ya ping) ki request se tick chalao."""
    if time.time() - STATE.get("tick_time", 0) < 1.2: return
    if not TICK_GATE.acquire(blocking=False): return
    try:
        if time.time() - STATE.get("tick_time", 0) >= 1.2:
            tick_once(src)
    except Exception as e:
        BOT["err"] = str(e)[:80]; STATE["diag"] = f"⚠️ Bot error: {e}"
    finally:
        TICK_GATE.release()

def background_bot():
    print("🤖 HIGH-LOW FIXED BOT START")
    time.sleep(3)   # worker poori tarah ready ho jaye, uske baad network calls shuru
    while True:
        BOT["loops"] += 1; BOT["last_loop"] = time.time()
        try:
            tick_once("thread")
        except Exception as e:
            print("BG Error:", e)
            BOT["err"] = str(e)[:80]
            STATE["diag"] = f"⚠️ Bot error: {e}"
        time.sleep(0.5)

def ensure_bot():
    """Bot thread band/mara ho (jaise gunicorn --preload ya worker fork ke baad) to dobara chalu karo."""
    t = BOT["thread"]
    if t is not None and t.is_alive(): return
    with BOT_LOCK:
        t = BOT["thread"]
        if t is not None and t.is_alive(): return
        BOT["thread"] = threading.Thread(target=background_bot, daemon=True, name="bot")
        BOT["thread"].start()

ensure_bot()

HTML = """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>*{box-sizing:border-box}html,body{max-width:100%;overflow-x:hidden}body{font-family:Arial;text-align:center;padding:8px}#topbar{position:sticky;top:0;z-index:50;background:#111;color:#fff;padding:8px 10px;margin:-8px -8px 8px;font-size:16px;font-weight:bold;display:flex;flex-wrap:wrap;gap:4px 14px;justify-content:center;align-items:center}#topbar .sm{font-size:13px;font-weight:normal;color:#ddd}#tb_age{color:#fbbf24;font-size:12px}button{padding:10px 14px;margin:3px;font-size:15px;border-radius:8px;border:1px solid #000}.long{background:#22c55e;color:#fff}.short{background:#ef4444;color:#fff}.close{background:#000;color:#fff}.tf{background:#eef}.tf.active{background:#000;color:#fff}.tool{background:#fff;border:2px solid #7c3aed}.tool.active{background:#7c3aed;color:#fff}.box{border:1px solid #ccc;border-radius:10px;padding:10px;margin:8px auto;max-width:860px;text-align:left}input,select{padding:8px;margin:4px;font-size:15px;width:110px}.on{color:green;font-weight:bold}.off{color:red;font-weight:bold}.live{color:#ef4444;font-weight:bold;animation:blink 1s infinite}@keyframes blink{50%{opacity:0.3}}.tpbox{background:#f0fdf4;border:1px solid #22c55e;border-radius:8px;padding:8px;margin-top:8px}.slbox{background:#fef2f2;border:1px solid #ef4444;border-radius:8px;padding:8px;margin-top:6px}.hlbox{background:#fff7ed;border:1px solid #f59e0b;border-radius:8px;padding:8px;margin-top:8px}</style>
<div id="topbar"><span id="tb_price">Loading...</span><span class="sm" style="color:#9ca3af">__VER__</span><span id="tb_ch" class="sm"></span><span id="tb_pnl" class="sm"></span><span id="tb_wallet" class="sm"></span><span id="tb_age"></span>
<div style="flex-basis:100%;text-align:left"><div id="tb_win" style="font-size:13px;font-weight:bold;color:#fbbf24">⏱ Bot ke pehle price ka intezaar...</div>
<div style="height:7px;background:#444;border-radius:4px;margin:3px 0"><div id="tb_fill" style="height:7px;border-radius:4px;width:0%;background:#f59e0b"></div></div>
<div id="tb_diag" style="font-size:12px;font-weight:normal;color:#fbbf24;word-break:break-word"></div></div></div>
<h2>🚀 Future Bot - Open % + Trend ✅ + 24x7 AUTO 🤖</h2>
<div><button onclick="load('BTC')">BTC</button><button onclick="load('ETH')">ETH</button><button onclick="load('SOL')">SOL</button><button onclick="load('DOGE')">DOGE</button><button onclick="load('XRP')">XRP</button><button onclick="load('ADA')">ADA</button><button onclick="load('BNB')">BNB</button></div>
<h1 id="p">Loading...</h1>
<div><span class="live">● LIVE</span> <span id="liveInfo" style="font-size:14px"></span></div>
<h2 id="bal" style="color:#0a7">💰 Wallet: ₹10,000</h2>
<h3 id="locked" style="color:#d97706">🔒 Locked: ₹0 | Total: ₹10,000</h3>
<h3 id="pos">No Position</h3>
<h3 id="trailInfo" style="color:#7c3aed">Trailing: -</h3>
<div id="diag" style="font-size:14px;font-weight:bold;color:#b45309;margin:4px auto;max-width:860px"></div>
<h3 id="pnl" style="color:blue">Live PnL: ₹0</h3>
<div class="box"><b>⚙️ SETTING</b><br>
Leverage: <input id="lev" type="number" min="1" max="150" step="1" value="20" style="width:80px" onchange="this.value=Math.max(1,Math.min(150,Math.round(this.value||1)));saveSet();updateEff()"> x &nbsp;
Amount ₹: <input id="amt" type="number" value="1000" onchange="saveSet()"> &nbsp;
TP %: <input id="tp" type="number" value="1.0" step="0.1" onchange="saveSet()"> &nbsp;
SL %: <input id="sl" type="number" value="0.5" step="0.1" onchange="saveSet()"> &nbsp;
Trail %: <input id="trail" type="number" value="0.5" step="0.1" onchange="saveSet()"><br>
<b>🤖 AUTO:</b> <select id="auto" onchange="saveSet()"><option value="1" selected>ON ✅</option><option value="0">OFF ❌</option></select>
Fee % (round trip): <input id="fee_pct" type="number" value="0.1" step="0.01" onchange="saveSet();updateEff()">
<input id="auto_pct" type="hidden" value="0.5">
Auto Coin: <select id="auto_coin" onchange="saveSet()"><option>BTC</option><option>ETH</option><option>SOL</option><option>DOGE</option><option>XRP</option><option>ADA</option><option>BNB</option></select><br>
<span id="autoTxt" class="on">AUTO ON</span>
<div class="hlbox"><b>🎯 ENTRY LOGIC</b><br>
Logic: <select id="strat" onchange="saveSet()"><option value="open" selected>Open % + Trend</option><option value="window">Purana Time Window</option></select><br>
Open rule: <select id="open_mode" onchange="saveSet()"><option value="1" selected>High pe SHORT / Low pe LONG</option><option value="2">High pe LONG / Low pe SHORT</option><option value="0">OFF</option></select> Candle: <select id="open_tf" onchange="saveSet()"><option value="1" selected>1m</option><option value="5">5m</option><option value="15">15m</option><option value="60">1h</option><option value="360">6h</option><option value="720">12h</option><option value="1440">1d</option></select> Open se %: <input id="open_pct" type="number" value="0.2" step="0.05" min="0.01" onchange="saveSet()"><br>
Trend time: <select id="trend_tf" onchange="saveSet();updateEff()"><option value="5" selected>5m</option><option value="15">15m</option><option value="60">1h</option></select> Trend: <select id="trend_on" onchange="saveSet()"><option value="1" selected>ON</option><option value="0">OFF</option></select> kam se kam %: <input id="trend_pct" type="number" value="0.2" step="0.05" min="0" onchange="saveSet()"><br>
Ek candle me ek hi trade: <select id="one_candle" onchange="saveSet()"><option value="1" selected>ON</option><option value="0">OFF</option></select></div>
<div class="hlbox"><b>⚡ PURANA TIME WINDOW LOGIC (Logic me chunne par hi chalega)</b><br>
Close %: <input id="close_pct" type="number" value="0.25" step="0.05" oninput="updateEff()" onchange="saveSet();updateEff()"> % &nbsp;
Min Move X %: <input id="min_range_pct" type="number" value="0.40" step="0.05" oninput="updateEff()" onchange="saveSet();updateEff()"> % <span id="effRange" style="font-size:13px;color:#b45309"></span><br>
Time Window: <input id="win_val" type="number" min="1" step="1" value="10" oninput="winChange();queueSave()" onchange="winChange();saveSet()"> <select id="win_unit" onchange="winChange();saveSet()"><option value="1">sec</option><option value="60">min</option><option value="3600">ghante</option><option value="86400">din</option></select><input id="win_sec" type="hidden" value="10"> &nbsp;
Entry Tol %: <input id="tol_pct" type="number" min="0" step="0.01" value="0.02" onchange="saveSet()"> %<br>
<span style="font-size:12px;color:#666">Min Move X% itne time (1 sec se 7 din) ke andar pura hona chahiye. Price ~1 baar/sec aata hai, isliye 3-5s se chhota window kam kaam karega.</span><br>
<span id="stratTxt" style="font-size:13px"></span><br><b id="applyStatus" style="font-size:13px;color:#888">Setting abhi apply nahi hui</b>
</div>
<div id="tpPreview"></div>
</div>
<div><button class="long" onclick="trade('LONG')">🟢 LONG Lagao</button><button class="short" onclick="trade('SHORT')">🔴 SHORT Lagao</button><button class="close" onclick="trade('CLOSE')">❌ Band Karo</button><button onclick="resetBal()">🔄 Wallet Reset ₹10,000</button></div>
<div style="margin-top:12px"><b>⏱️ TIME FRAME:</b>
<button class="tf active" id="tf-1m" onclick="setTF('1m')">1m</button><button class="tf" id="tf-5m" onclick="setTF('5m')">5m</button><button class="tf" id="tf-15m" onclick="setTF('15m')">15m</button><button class="tf" id="tf-1h" onclick="setTF('1h')">1h</button><button class="tf" id="tf-4h" onclick="setTF('4h')">4h</button><button class="tf" id="tf-1d" onclick="setTF('1d')">1D</button>
</div>
<div style="margin-top:8px"><b>📐 LINE TOOL:</b>
<button class="tool active" id="tool-none" onclick="setTool('none')">🖱️ Normal</button><button class="tool" id="tool-h" onclick="setTool('h')">➖ H-Line (Price)</button><button class="tool" id="tool-v" onclick="setTool('v')">➡️ V-Line (Time)</button><button class="tool" onclick="clearLines()">🗑️ Lines Clear</button>
</div>
<canvas id="c" width="860" height="340" style="border:1px solid #000;width:100%;max-width:860px;margin-top:10px;cursor:crosshair"></canvas>
<h3>📜 History</h3><div id="h"></div>
<script>
let cur='BTC'; let tf='1m'; let tool='none'; let hLines=[]; let vLines=[]; let lastCandles=[]; let lastPrice=0; let curPos=null; let curEntry=0;
function setTF(t){tf=t;document.querySelectorAll('.tf').forEach(b=>b.classList.remove('active'));document.getElementById('tf-'+t).classList.add('active');fetchData();}
function setTool(t){tool=t;document.querySelectorAll('.tool').forEach(b=>b.classList.remove('active'));if(t!='none')document.getElementById('tool-'+t).classList.add('active');else document.getElementById('tool-none').classList.add('active');}
function clearLines(){hLines=[];vLines=[];drawChart();}
async function load(coin){cur=coin;document.getElementById('auto_coin').value=coin;saveSet();fetchData();}
function winChange(){let v=parseFloat(document.getElementById('win_val').value);if(!(v>0))return;let t=Math.round(v*document.getElementById('win_unit').value);document.getElementById('win_sec').value=Math.max(1,Math.min(604800,t));updateEff();}
function showWin(t){let u=t%86400==0?86400:(t%3600==0?3600:(t%60==0?60:1));document.getElementById('win_unit').value=u;document.getElementById('win_val').value=t/u;}
function fmtDur(t){t=Math.round(t);let out=[];[[86400,'din'],[3600,'ghante'],[60,'min'],[1,'s']].forEach(a=>{let n=Math.floor(t/a[0]);if(n){out.push(n+(a[1]=='s'?'s':' '+a[1]));t-=n*a[0];}});return out.join(' ');}
let saveTimer=null;function queueSave(){clearTimeout(saveTimer);saveTimer=setTimeout(saveSet,800);}
async function saveSet(){let s={leverage:document.getElementById('lev').value,amount:document.getElementById('amt').value,tp:document.getElementById('tp').value,sl:document.getElementById('sl').value,trail:document.getElementById('trail').value,auto:document.getElementById('auto').value,auto_pct:document.getElementById('auto_pct').value,auto_coin:document.getElementById('auto_coin').value,close_pct:document.getElementById('close_pct').value,min_range_pct:document.getElementById('min_range_pct').value,win_sec:document.getElementById('win_sec').value,tol_pct:document.getElementById('tol_pct').value,fee_pct:document.getElementById('fee_pct').value};await fetch('/api/settings?leverage='+s.leverage+'&amount='+s.amount+'&tp='+s.tp+'&sl='+s.sl+'&trail='+s.trail+'&auto='+s.auto+'&auto_pct='+s.auto_pct+'&auto_coin='+s.auto_coin+'&close_pct='+s.close_pct+'&min_range_pct='+s.min_range_pct+'&win_sec='+s.win_sec+'&tol_pct='+s.tol_pct+'&fee_pct='+s.fee_pct+['strat','open_mode','open_tf','open_pct','trend_on','trend_tf','trend_pct','one_candle'].map(k=>'&'+k+'='+document.getElementById(k).value).join('')).then(r=>r.json()).then(d=>showApplied(d.settings)).catch(()=>{let a=document.getElementById('applyStatus');a.innerText='❌ Server tak nahi pahunchi - setting apply NAHI hui';a.style.color='#dc2626';});document.getElementById('autoTxt').innerText=s.auto=='1'?'AUTO ON - High pe SHORT | Low pe LONG | Close '+s.close_pct+'%':'AUTO OFF';updateTpSlPreview();}
async function trade(side){let r=await fetch('/api/trade?coin='+cur+'&side='+side);let d=await r.json();alert(d.msg);fetchData();}
async function resetBal(){await fetch('/api/reset');fetchData();}
function fmtINR(n){return '$'+fmtPrice(n);}
function fmtPrice(n){let d=Math.abs(n)>=100?2:5;return Number(n).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:d});}
function updateTpSlPreview(){
let tp=parseFloat(document.getElementById('tp').value)||0;let sl=parseFloat(document.getElementById('sl').value)||0;let lev=parseFloat(document.getElementById('lev').value)||10;let amt=parseFloat(document.getElementById('amt').value)||1000;let fee=amt*lev*(parseFloat(document.getElementById('fee_pct').value)||0)/100;let tpGross=amt*lev*tp/100;let slGross=amt*lev*sl/100;let tpNet=tpGross-fee;let slNet=-(slGross+fee);let basePrice=(curPos&&curEntry>0)?curEntry:lastPrice;let side=(curPos&&curPos.side)?curPos.side:'LONG';let tpPrice,slPrice;if(side=='LONG'){tpPrice=basePrice*(1+tp/100);slPrice=basePrice*(1-sl/100);}else{tpPrice=basePrice*(1-tp/100);slPrice=basePrice*(1+sl/100);}let baseLabel=(curPos&&curEntry>0)?('Entry $'+fmtPrice(basePrice)+' ('+side+') se'):('Live $'+fmtPrice(basePrice)+' pe '+side+' lagao to');let html='<div class="tpbox"><b>🎯 TP Preview - '+baseLabel+'</b><br>✅ TP '+tp+'% → Price <b>$'+fmtPrice(tpPrice)+'</b> | Gross +₹'+tpGross.toFixed(2)+' - Fee ₹'+fee.toFixed(2)+' = Net <b style="color:green">+₹'+tpNet.toFixed(2)+'</b></div>';html+='<div class="slbox"><b>🛑 SL Preview - '+baseLabel+'</b><br>❌ SL '+sl+'% → Price <b>$'+fmtPrice(slPrice)+'</b> | Gross -₹'+slGross.toFixed(2)+' - Fee ₹'+fee.toFixed(2)+' = Net <b style="color:red">₹'+slNet.toFixed(2)+'</b></div>';document.getElementById('tpPreview').innerHTML=html;}
function drawChart(){let cv=document.getElementById('c');let x=cv.getContext('2d');x.clearRect(0,0,860,340);if(!lastCandles.length)return;let allLow=[...lastCandles.map(a=>a.low),lastPrice];let allHigh=[...lastCandles.map(a=>a.high),lastPrice];let lo=Math.min(...allLow);let hi=Math.max(...allHigh);let pl=(curPos&&curPos.coin==cur)?curPos:null;if(pl){[pl.entry,pl.tp,pl.sl,pl.liq].forEach(v=>{if(Math.abs(v-lastPrice)/lastPrice<0.02){lo=Math.min(lo,v);hi=Math.max(hi,v);}});}let rg=hi-lo||1;lo-=rg*0.08;hi+=rg*0.08;rg=hi-lo;let chartW=700;let w=chartW/lastCandles.length;let yOf=p=>10+((hi-p)/rg)*300;let xOf=i=>i*w+w/2;x.font='12px Arial';x.fillStyle='#666';x.strokeStyle='#eee';for(let i=0;i<=5;i++){let p=lo+(rg*i/5);let y=yOf(p);x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.fillText(fmtINR(p),708,y+4);}let yL=yOf(lastPrice);x.strokeStyle='#2563eb';x.setLineDash([4,3]);x.lineWidth=1;x.beginPath();x.moveTo(0,yL);x.lineTo(chartW,yL);x.stroke();x.setLineDash([]);x.lineWidth=1;hLines.forEach(p=>{let y=yOf(p);x.strokeStyle='#7c3aed';x.setLineDash([6,4]);x.lineWidth=1;x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.setLineDash([]);});vLines.forEach(idx=>{let px=xOf(idx);x.strokeStyle='#f59e0b';x.setLineDash([6,4]);x.lineWidth=1;x.beginPath();x.moveTo(px,0);x.lineTo(px,310);x.stroke();x.setLineDash([]);});lastCandles.forEach((c,i)=>{let px=xOf(i);let yH=yOf(c.high);let yL2=yOf(c.low);let yO=yOf(c.open);let yC=yOf(c.close);let isLast=(i==lastCandles.length-1);let g=c.close>=c.open;x.strokeStyle=g?'green':'red';x.fillStyle=g?'green':'red';x.beginPath();x.moveTo(px,yH);x.lineTo(px,yL2);x.stroke();let bw=isLast?10:7;x.fillRect(px-bw/2,Math.min(yO,yC),bw,Math.max(3,Math.abs(yC-yO)));if(isLast){x.strokeStyle='#000';x.lineWidth=2.5;x.setLineDash([]);x.strokeRect(px-bw/2-1,Math.min(yO,yC)-1,bw+2,Math.max(4,Math.abs(yC-yO))+2);x.lineWidth=1;x.fillStyle='#000';x.font='bold 11px Arial';x.fillText('● LIVE',px-18,Math.min(yO,yC)-6);x.font='12px Arial';}});x.fillStyle='#2563eb';x.fillRect(708,yL-10,142,20);x.fillStyle='#fff';x.fillText(fmtINR(lastPrice),712,yL+4);x.fillStyle='#666';hLines.forEach(p=>{let y=yOf(p);x.fillStyle='#7c3aed';x.fillRect(708,y-10,142,20);x.fillStyle='#fff';x.fillText(fmtINR(p),712,y+4);x.fillStyle='#666';});if(pl){[['ENTRY',pl.entry,'#111827'],['TP',pl.tp,'#16a34a'],['SL',pl.sl,'#dc2626'],['LIQ',pl.liq,'#ea580c']].forEach(a=>{let raw=yOf(a[1]);let y=Math.max(12,Math.min(308,raw));let mark=raw<12?' ↑':(raw>308?' ↓':'');x.strokeStyle=a[2];x.lineWidth=2;x.setLineDash([8,4]);x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.setLineDash([]);x.lineWidth=1;x.fillStyle=a[2];x.font='bold 13px Arial';x.fillText(a[0]+' '+fmtINR(a[1])+mark,6,y-4);x.font='12px Arial';});}}
document.getElementById('c').addEventListener('click',function(e){if(tool=='none')return;let rect=this.getBoundingClientRect();let cx=(e.clientX-rect.left)*(860/rect.width);let cy=(e.clientY-rect.top)*(340/rect.height);if(!lastCandles.length)return;let lo=Math.min(...lastCandles.map(a=>a.low),lastPrice||Infinity);let hi=Math.max(...lastCandles.map(a=>a.high),lastPrice);let rg=hi-lo||1;lo-=rg*0.08;hi+=rg*0.08;rg=hi-lo;if(tool=='h'){let price=hi-((cy-10)/300)*rg;hLines.push(price);alert('H-Line Price: $'+fmtPrice(price));}if(tool=='v'){let idx=Math.floor(cx/(700/lastCandles.length));vLines.push(idx);}drawChart();});
async function fetchData(){let r=await fetch('/api/data?coin='+cur+'&interval='+tf);let d=await r.json();lastCandles=d.candles;lastPrice=d.price;curPos=d.pos_obj;curEntry=d.entry;document.getElementById('p').innerText=cur+'USDT : $'+fmtPrice(d.price)+' | '+d.position+' ('+d.change+'%)';document.getElementById('bal').innerText='💰 Available Wallet: ₹'+d.balance.toLocaleString('en-IN',{maximumFractionDigits:2});document.getElementById('locked').innerText='🔒 Locked: ₹'+d.locked.toLocaleString('en-IN',{maximumFractionDigits:2})+' | Total: ₹'+(d.balance+d.locked).toLocaleString('en-IN',{maximumFractionDigits:2});document.getElementById('pos').innerText=d.pos_msg;document.getElementById('diag').innerText=d.diag||'';document.getElementById('trailInfo').innerText=d.trail_msg;let p=document.getElementById('pnl');p.innerText='Live PnL Net (Fee kat ke): ₹'+d.live_pnl+' ('+d.live_pct+'%) | Gross ₹'+d.live_gross; p.style.color=d.live_pnl>=0?'green':'red';document.getElementById('h').innerHTML=d.history.map(x=>'<div>'+x+'</div>').join('');drawChart();updateTpSlPreview();}
function updateEff(){updateEffOld();if(document.getElementById('strat').value=='open'){let m=document.getElementById('open_mode').value;let t=document.getElementById('open_tf');document.getElementById('liveInfo').innerText=(m=='0'?'Open rule OFF':t.options[t.selectedIndex].text+' open se '+document.getElementById('open_pct').value+'% upar '+(m=='1'?'SHORT | neeche LONG':'LONG | neeche SHORT'))+' | '+(document.getElementById('trend_tf').value=='60'?'1h':document.getElementById('trend_tf').value+'m')+' Trend '+(document.getElementById('trend_on').value=='1'?'ON':'OFF');}}
function updateEffOld(){let mr=parseFloat(document.getElementById('min_range_pct').value)||0;let cp=parseFloat(document.getElementById('close_pct').value)||0;let amt=parseFloat(document.getElementById('amt').value)||0;let lev=parseFloat(document.getElementById('lev').value)||1;let eff=Math.max(mr,cp*1.5);let fee=amt*lev*(parseFloat(document.getElementById('fee_pct').value)||0)/100;let net=amt*lev*(eff-cp)/100-fee;let n=(net>=0?'+':'-')+'₹'+Math.abs(net).toFixed(2);document.getElementById('effRange').innerText='→ Asli Min Range = '+eff.toFixed(3)+'% (kam se kam 1.5 x Close %)';document.getElementById('liveInfo').innerText='High pe SHORT | Low pe LONG | Close = '+cp+'% andar | Fee ₹'+fee.toFixed(2)+' | Min Range '+eff.toFixed(3)+'% (Move '+fmtDur(document.getElementById('win_sec').value||10)+' me) | Kam Move Skip';let st=document.getElementById('stratTxt');st.innerText='Pichhle '+fmtDur(document.getElementById('win_sec').value||10)+' ka live High/Low. SHORT = High pe khulega, Low + '+cp+'% pe band. LONG = Low pe khulega, High - '+cp+'% pe band. Asli Min Range '+eff.toFixed(3)+'% se kam move pe trade nahi khulega. Sabse chhoti range par Net lagbhag '+n+' (Fee ₹'+fee.toFixed(2)+' ke baad).';st.style.color=net>=0?'#166534':'#b91c1c';}
function showApplied(st){if(!st)return;updateEff();let a=document.getElementById('applyStatus');a.innerText='✅ Server par apply hui ('+new Date().toLocaleTimeString()+'): Window '+fmtDur(st.win_sec)+' | Close '+st.close_pct+'% | Min Range '+st.min_range_pct+'% | Asli Min '+Math.max(st.min_range_pct,st.close_pct*1.5).toFixed(3)+'%';a.style.color='#16a34a';}
async function syncSettings(){try{let r=await fetch('/api/get_settings');let d=await r.json();let m={lev:'leverage',amt:'amount',tp:'tp',sl:'sl',trail:'trail',auto_pct:'auto_pct',auto_coin:'auto_coin',close_pct:'close_pct',min_range_pct:'min_range_pct',win_sec:'win_sec',tol_pct:'tol_pct',fee_pct:'fee_pct',strat:'strat',open_mode:'open_mode',open_tf:'open_tf',open_pct:'open_pct',trend_on:'trend_on',trend_tf:'trend_tf',trend_pct:'trend_pct',one_candle:'one_candle'};for(let id in m){if(d[m[id]]!==undefined)document.getElementById(id).value=d[m[id]];}showWin(d.win_sec);document.getElementById('auto').value=d.auto?'1':'0';cur=d.auto_coin||cur;showApplied(d);}catch(e){}updateEff();}
let lastTick=0,lastTickCoin='',lastPid=0,multiPid=false;
async function fetchPrice(){let age=document.getElementById('tb_age');try{let r=await fetch('/api/price');let d=await r.json();let el=document.getElementById('tb_price');if(d.price>0){if(lastTickCoin==d.coin&&lastTick){el.style.color=d.price>lastTick?'#4ade80':(d.price<lastTick?'#f87171':'#fff');}lastTick=d.price;lastTickCoin=d.coin;el.innerText=d.coin+' $'+fmtPrice(d.price);}else{el.innerText=d.coin+' $ --';}let c=document.getElementById('tb_ch');c.innerText='24h '+d.ch24+'%';c.style.color=d.ch24>=0?'#4ade80':'#f87171';let pn=document.getElementById('tb_pnl');if(d.side){pn.innerText=d.side+' Net ₹'+d.net+' ('+d.pct+'%)';pn.style.color=d.net>=0?'#4ade80':'#f87171';}else{pn.innerText='No Position';pn.style.color='#ddd';}document.getElementById('tb_wallet').innerText='Wallet ₹'+Number(d.balance).toLocaleString('en-IN')+' | Locked ₹'+Number(d.locked).toLocaleString('en-IN');let stale=(d.age===null||d.age>10);age.innerText=d.age===null?'⚠️ bot ko abhi tak price nahi mila':(stale?'⚠️ bot data '+Math.round(d.age)+'s purana':'');if(!stale&&d.bot&&d.bot.loop_age!==null&&d.bot.loop_age>15&&d.bot.src!=='thread'){age.innerText='⚠️ bot thread atka hai - abhi sirf page khula hone par chal raha hai';}let w=d.win;let tw=document.getElementById('tb_win');let f=document.getElementById('tb_fill');if(w&&w.txt&&!stale){let pc=w.need>0?Math.min(100,w.move/w.need*100):100;tw.innerText='⏱ '+w.txt;f.style.width=pc+'%';f.style.background=pc>=100?'#22c55e':'#f59e0b';}else if(w&&!stale){let pc=w.need>0?Math.min(100,w.move/w.need*100):0;tw.innerText='⏱ Pichhle '+fmtDur(w.sec)+' me move: '+w.move.toFixed(3)+'% / chahiye '+w.need.toFixed(3)+'%  ('+Math.round(pc)+'%)  | High se '+w.d_hi.toFixed(3)+'% , Low se '+w.d_lo.toFixed(3)+'% door | '+w.n+' readings';f.style.width=pc+'%';f.style.background=pc>=100?'#22c55e':'#f59e0b';}else{tw.innerText='⏱ Window move abhi nahi mil raha (bot ko price chahiye)';f.style.width='0%';}let bi=d.bot;if(bi){if(lastPid&&lastPid!==bi.pid)multiPid=true;lastPid=bi.pid;}let bs=bi?('🤖 Bot thread '+(bi.alive?'chal raha':'BAND')+' | loops '+bi.loops+' | last loop '+(bi.loop_age===null?'-':bi.loop_age+'s pehle')+' | pid '+bi.pid+(bi.src?' | tick: '+bi.src:'')+(bi.err?' | err: '+bi.err:'')):'';let dg=(d.diag||'')+((stale||!d.diag)&&bs?'  ['+bs+']':'')+(multiPid?'  ⚠️ Server me 1 se zyada worker chal rahe hain - Start Command me --workers 1 karo':'');document.getElementById('tb_diag').innerText=dg;let dd=document.getElementById('diag');if(dd)dd.innerText=dg;}catch(e){age.innerText='⚠️ server se connection nahi';}}
syncSettings().then(()=>{fetchData();});setInterval(fetchData,5000);setInterval(fetchPrice,1000);fetchPrice();
</script>
"""

@app.route("/")
def home(): return render_template_string(HTML.replace("__VER__", VERSION))

@app.before_request
def _watchdog():
    ensure_bot()
    pw = os.environ.get("BOT_PASSWORD")
    a = request.authorization
    if pw and request.path not in ("/health", "/api/tick") and not (a and a.password == pw):
        return "Login chahiye", 401, {"WWW-Authenticate": 'Basic realm="bot"'}

@app.after_request
def no_cache(resp):
    # Mobile Chrome purana page/data cache na kare - Ctrl+F5 ki zaroorat nahi
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp

LIMITS = {"leverage": (int,1,150), "amount": (float,100,1000000), "tp": (float,0.05,100), "sl": (float,0.05,100),
          "trail": (float,0.05,100), "auto_pct": (float,0,100), "close_pct": (float,0.01,10),
          "min_range_pct": (float,0,20), "win_sec": (lambda v: int(float(v)),1,604800), "tol_pct": (float,0,1), "fee_pct": (float,0,1),
          "open_mode": (int,0,2), "open_tf": (int,1,1440), "open_pct": (float,0.01,50), "trend_on": (int,0,1), "trend_tf": (int,5,60), "trend_pct": (float,0,50), "one_candle": (int,0,1)}

@app.route("/api/settings")
def settings():
    with LOCK:
        for k, (fn, lo, hi) in LIMITS.items():
            try:
                v = fn(request.args[k])
                if v == v: STATE["settings"][k] = max(lo, min(hi, v))
            except Exception: pass
        if request.args.get("strat") in ("open", "window"): STATE["settings"]["strat"] = request.args["strat"]
        if "auto" in request.args: STATE["settings"]["auto"] = request.args["auto"] == "1"
        if request.args.get("auto_coin") in COINS: STATE["settings"]["auto_coin"] = request.args["auto_coin"]
    return jsonify({"ok": True, "settings": STATE["settings"]})

@app.route("/api/get_settings")
def get_settings():
    return jsonify(STATE["settings"])

@app.route("/api/tick")
def api_tick():
    # Bahar se ping (UptimeRobot etc.) ke liye: ek tick chalata hai
    maybe_tick("ping")
    return jsonify({"ok": True, "tick_age": round(time.time() - STATE["tick_time"], 1) if STATE.get("tick_time") else None})

@app.route("/health")
def health():
    return "ok"

@app.route("/api/price")
def api_price():
    # Top bar har 1 sec me ise padhta hai. Bot thread atka ho to yahin se tick chala dete hain
    maybe_tick("page")
    with LOCK:
        pos = STATE["pos"]
        coin = pos["coin"] if pos else STATE["settings"].get("auto_coin", "BTC")
        price = STATE["last_price"] if STATE.get("last_coin") == coin else 0
        net = pct = None
        if pos and price > 0:
            pct, _, net = calc_pnl(pos, price)
        age = (time.time() - STATE["tick_time"]) if STATE.get("tick_time") else None
        return jsonify({"coin": coin, "price": price, "ch24": round(STATE.get("last_ch24", 0), 2),
                        "side": pos["side"] if pos else None, "net": net, "pct": pct,
                        "balance": round(STATE["balance_inr"], 2), "locked": round(STATE["locked_inr"], 2),
                        "age": None if age is None else round(age, 1),
                        "diag": STATE.get("diag", ""), "win": STATE.get("win_info"),
                        "bot": {"alive": bool(BOT["thread"] and BOT["thread"].is_alive()), "loops": BOT["loops"],
                                "loop_age": round(time.time() - BOT["last_loop"], 1) if BOT["last_loop"] else None,
                                "err": BOT["err"], "pid": os.getpid(), "src": STATE.get("tick_src", "")}})

@app.route("/api/reset")
def reset():
    with LOCK:
        STATE["balance_inr"]=10000.0; STATE["locked_inr"]=0.0; STATE["pos"]=None; STATE["history"]=[]
    return jsonify({"ok":True})

@app.route("/api/trade")
def trade():
    coin = request.args.get("coin", "BTC"); side = request.args.get("side", "")
    if coin not in COINS or side not in ("LONG", "SHORT", "CLOSE"): return jsonify({"msg": "Galat request"})
    pos = STATE["pos"]
    if side == "CLOSE":
        if not pos: return jsonify({"msg": "Koi trade khula nahi hai"})
        coin = pos["coin"]   # hamesha position wale coin ka price
    price, _ = get_live_price(coin)
    if price <= 0: return jsonify({"msg": "CoinSwitch se price nahi mila: " + API["err"]})
    with LOCK:
        if side == "CLOSE":
            if not STATE["pos"] or STATE["pos"]["coin"] != coin: return jsonify({"msg": "Trade badal chuka hai, dobara try karo"})
            close_pos("MANUAL BAND", price)
            return jsonify({"msg": f"Trade band! Wallet ab ₹{STATE['balance_inr']:.2f}"})
        if STATE["pos"]: return jsonify({"msg": f"Pehle {STATE['pos']['coin']} {STATE['pos']['side']} band karo"})
        if open_pos(coin, side, price): return jsonify({"msg": f"{coin} {side} lag gaya @ ${fmt(price)}"})
    return jsonify({"msg": "Trade nahi laga (wallet kam hai ya abhi-abhi band hua hai)"})

@app.route("/api/data")
def api():
    coin=request.args.get("coin","BTC")
    interval=request.args.get("interval","1m")
    if coin not in COINS: coin = "BTC"
    price, ch24 = get_live_price(coin)
    candles = get_candles(coin, interval)
    if candles and price > 0:
        last = candles[-1]
        last.update(close=price, high=max(last["high"], price), low=min(last["low"], price))
    live_pct, live_gross, live_pnl = 0, 0, 0
    pos_msg = "No Position"
    trail_msg = "Trailing: -"
    pos_obj = None
    entry = 0
    if STATE["pos"]:
        pos = STATE["pos"]
        curr_p, _ = get_live_price(pos["coin"])
        curr = curr_p if curr_p>0 else pos["entry"]
        off = pos["entry"] * (STATE["settings"]["close_pct"]/100)
        if pos["side"]=="LONG":
            trail_msg = f"Trailing: High ${pos['peak']:.8g} | Entry Window High ${pos['c_high']:.8g} Low ${pos['c_low']:.8g} | Close Target = High - {STATE['settings']['close_pct']}% = ${pos['c_high']-off:.8g} | Candle Range ${pos['c_high']-pos['c_low']:.8g}"
        else:
            trail_msg = f"Trailing: Low ${pos['trough']:.8g} | Entry Window High ${pos['c_high']:.8g} Low ${pos['c_low']:.8g} | Close Target = Low + {STATE['settings']['close_pct']}% = ${pos['c_low']+off:.8g} | Candle Range ${pos['c_high']-pos['c_low']:.8g}"
        live_pct, live_gross, live_pnl = calc_pnl(pos, curr)
        pos_msg = f"Open: {pos['coin']} {pos['side']} @ ${pos['entry']:.8g} | Amt ₹{pos['amount']} Lev {pos['lev']}x | Fee ₹{pos['amount']*pos['lev']*pos['fee_pct']/100:.2f}"
        if pos.get("rule"):
            trail_msg = f"Entry: {pos['rule']} | Band hoga TP / SL / Trail se"
        sg = 1 if pos["side"] == "LONG" else -1
        st = STATE["settings"]
        pos_msg += f" | Open {ist(pos['time'])}"
        pos_obj = {"side": pos["side"], "coin": pos["coin"], "entry": pos["entry"],
                   "tp": pos["entry"] * (1 + sg * st["tp"] / 100), "sl": pos["entry"] * (1 - sg * st["sl"] / 100),
                   "liq": liq_price(pos["side"], pos["entry"], pos["lev"])}
        entry = pos["entry"]
    pos_sig = "24h UP 🟢" if ch24>=0 else "24h DOWN 🔴"
    return jsonify({"price":price,"change":round(ch24,2),"position":pos_sig,"candles":candles,"history":STATE["history"],"balance":round(STATE["balance_inr"],2),"locked":round(STATE["locked_inr"],2),"pos_msg":pos_msg,"trail_msg":trail_msg,"live_pnl":live_pnl,"live_gross":live_gross,"live_pct":live_pct,"pos_obj":pos_obj,"entry":entry,"diag":STATE.get("diag","Bot ka pehla check abhi baaki hai")})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT",10000)))


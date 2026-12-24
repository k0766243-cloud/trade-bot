import requests
from flask import Flask, jsonify, render_template_string, request
import os, time, threading
from urllib.parse import urlencode, unquote_plus
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

VERSION = "v13 fast-v2"   # top bar me dikhta hai: isse pata chalta hai naya code load hua ya nahi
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
    "settings": {"auto": True, "leverage": 20, "amount": 1000, "tp": 1.0, "sl": 0.5, "trail": 0.5, "auto_pct": 0.5, "auto_coin": "BTC", "close_pct": 0.1, "min_range_pct": 0.25, "win_sec": 10, "tol_pct": 0.02, "fee_pct": 0.1, "fast_on": True, "fast_pct": 0.2, "fast_sec": 10,
                 "fast_sl": 0.25, "fast_confirm": 0.03, "fast_conf_sec": 3, "fast_trail_start": 0.2, "fast_trail": 0.1,
                 "trend_pct": 0.15, "trend_sec": 120, "fast_max": 0.8, "cooldown_sec": 90, "max_losses": 3, "pause_min": 15},
    "trades": [], "cooldown_until": 0, "pause_until": 0, "loss_times": [],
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

def cs_get(path, params):
    if not API_KEY or not API_SECRET: raise RuntimeError("API key/secret env me set nahi hai")
    full = path + "?" + urlencode(params)
    epoch = str(int(time.time() * 1000))
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(API_SECRET))
    sign = key.sign(("GET" + unquote_plus(full) + epoch).encode()).hex()
    r = requests.get(BASE_URL + full, timeout=5, headers={"Content-Type": "application/json",
        "X-AUTH-APIKEY": API_KEY, "X-AUTH-SIGNATURE": sign, "X-AUTH-EPOCH": epoch})
    if r.status_code != 200: raise RuntimeError(f"HTTP {r.status_code}: {r.text[:80]}")
    return r.json()["data"]

def get_live_price(coin):
    """(last_price, 24h %) - fail hone par (0, 0). Rate limit 100/min, isliye 1 sec cache."""
    with PRICE_LOCK:
        hit = PRICE_CACHE.get(coin)
        if hit and time.time() - hit[0] < 1.0: return hit[1]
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

def fmt(p):
    return f"{p:,.2f}" if p >= 100 else f"{p:,.5f}"

def calc_pnl(pos, curr_price):
    if not pos: return 0, 0, 0
    pct = ((curr_price - pos["entry"]) / pos["entry"] * 100) if pos["side"]=="LONG" else ((pos["entry"] - curr_price) / pos["entry"] * 100)
    gross = pos["amount"] * (pos["lev"] * pct / 100)
    fee = pos["amount"] * pos["lev"] * pos["fee_pct"] / 100
    net = max(gross - fee, -pos["amount"])   # margin se zyada loss nahi
    return round(pct,3), round(gross,2), round(net,2)

def close_pos(reason, curr_price):
    pos = STATE["pos"]
    if not pos or curr_price <= 0: return
    pct, gross, net = calc_pnl(pos, curr_price)
    fee = pos["amount"] * pos["lev"] * pos["fee_pct"] / 100
    STATE["locked_inr"] -= pos["amount"]
    STATE["balance_inr"] += pos["amount"] + net
    STATE["history"].insert(0, f"{pos['coin']} {pos['side']} {reason} @ ${curr_price:.8g} | Gross ₹{gross:.2f} - Fee ₹{fee:.2f} = Net ₹{net:.2f} ({pct}%) | Lev {pos['lev']}x | Window High ${pos.get('c_high',0):.8g} Low ${pos.get('c_low',0):.8g}")
    STATE["history"] = STATE["history"][:30]
    STATE["pos"] = None
    now = time.time(); st = STATE["settings"]
    STATE["last_close_time"] = now
    STATE["trades"].insert(0, {"mode": (pos.get("mode", "HL") if pos["auto"] else "MANUAL"), "side": pos["side"], "coin": pos["coin"],
                               "entry": pos["entry"], "exit": curr_price, "pct": pct, "net": net, "reason": reason[:30], **pos.get("info", {})})
    del STATE["trades"][300:]
    if net < 0 and pos["auto"]:   # loss ke baad auto entry kuch der band
        STATE["cooldown_until"] = now + st["cooldown_sec"]
        lt = [t for t in STATE["loss_times"] if now - t < 3600] + [now]
        if len(lt) >= st["max_losses"]:
            STATE["pause_until"] = now + st["pause_min"] * 60; lt = []
        STATE["loss_times"] = lt

def stats():
    out = {}
    for k in ("FAST", "HL", "MANUAL"):
        t = [x["net"] for x in list(STATE["trades"]) if x["mode"] == k]
        w = [x for x in t if x > 0]; l = [x for x in t if x <= 0]
        out[k] = {"n": len(t), "wr": round(len(w) / len(t) * 100) if t else 0, "net": round(sum(t), 2),
                  "avg_w": round(sum(w) / len(w), 2) if w else 0, "avg_l": round(sum(l) / len(l), 2) if l else 0}
    return out

def fast_log():
    return [f"{x['side']} move {x.get('mv', 0)}%/{x.get('fs', 0):g}s | trend {x.get('trend', 0):+.2f}% | 60s {x.get('r60', 0)}% -> ₹{x['net']} ({x['reason']})"
            for x in list(STATE["trades"]) if x["mode"] == "FAST"][:10]

def fast_check(side, price, now, fs, s, fw):
    """Fast entry ke filter. (rok-ne ki wajah ya '', info) lautata hai."""
    w60 = [pr for (t, pr) in TICKS if now - t <= 60]
    r60 = (max(w60) - min(w60)) / min(w60) * 100
    seg = [pr for (t, pr) in TICKS if fs < now - t <= s["trend_sec"]]      # fast move se pehle ka trend
    tr = (seg[-1] - seg[0]) / seg[0] * 100 if len(seg) >= 2 else 0.0
    info = {"fs": fs, "trend": round(tr, 3), "r60": round(r60, 3)}
    cf, cs = s["fast_confirm"], s["fast_conf_sec"]
    if cf > 0:   # 1) confirmation: naya low/high + aakhri cs sec me usi taraf cf% chala
        cw = [pr for (t, pr) in TICKS if now - t <= cs]
        prog = ((cw[0] - price) if side == "SHORT" else (price - cw[0])) / cw[0] * 100 if len(cw) >= 2 else 0
        newx = price <= min(fw) if side == "SHORT" else price >= max(fw)
        if not newx or prog < cf:
            return f"confirmation ka intezaar - aakhri {cs}s me {prog:.3f}% (chahiye {cf}%), naya {'low' if side == 'SHORT' else 'high'}: {'haan' if newx else 'nahi'}", info
    if r60 >= s["fast_max"]: return f"60s me {r60:.2f}% move ho chuka (limit {s['fast_max']}%) - skip", info
    tp = s["trend_pct"]
    if tp > 0 and ((side == "SHORT" and tr >= tp) or (side == "LONG" and tr <= -tp)):
        return f"pehle ka trend {'UP' if tr > 0 else 'DOWN'} ({tr:+.2f}%) hai - {side} skip", info
    return "", info

def open_pos(coin, side, entry, auto=False, c_low=0, c_high=0, mode="HL", info=None):
    s = STATE["settings"]
    if STATE["pos"] or entry <= 0: return False
    if STATE["balance_inr"] < s["amount"]: return False
    if time.time() - STATE["last_close_time"] < 2: return False
    if auto and time.time() < max(STATE["cooldown_until"], STATE["pause_until"]): return False
    STATE["balance_inr"] -= s["amount"]
    STATE["locked_inr"] += s["amount"]
    STATE["pos"] = {"coin":coin,"side":side,"entry":entry,"amount":s["amount"],"lev":s["leverage"],"time":time.time(),"auto":auto,"peak":entry,"trough":entry,"c_low":c_low,"c_high":c_high,"candle_time":0,"fee_pct":s["fee_pct"],"mode":mode,"info":info or {}}
    STATE["history"].insert(0, f"{coin} {side} {('FAST-MOMENTUM' if mode=='FAST' else 'HIGH-LOW') if auto else 'MANUAL'} Open @ ${entry:.8g} | Amt ₹{s['amount']} Lev {s['leverage']}x")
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
    while TICKS and now - TICKS[0][0] > 200: TICKS.popleft()
    # ---- FAST MOVE: pichhle fast_sec (1-20s) me fast_pct% se tez move ----
    if s.get("fast_on", True):
        fs = max(1, min(20, float(s.get("fast_sec", 10)))); fp = float(s.get("fast_pct", 0.2))
        fw = [pr for (t, pr) in TICKS if now - t <= fs]
        if len(fw) >= 2:
            drop = (max(fw) - price) / max(fw) * 100     # upar se neeche girawat
            rise = (price - min(fw)) / min(fw) * 100     # neeche se upar uchhal
            pos = STATE["pos"]
            if pos:
                if pos["side"] == "LONG" and drop >= fp:
                    close_pos(f"FAST ULTA EXIT ⚡ {drop:.2f}% girawat {fs:g}s me", price); return
                if pos["side"] == "SHORT" and rise >= fp:
                    close_pos(f"FAST ULTA EXIT ⚡ {rise:.2f}% uchhal {fs:g}s me", price); return
            elif max(drop, rise) >= fp:
                STATE["last_price"] = price; STATE["last_time"] = now
                if not s.get("auto", True):
                    STATE["diag"] = f"⚡ Fast move {max(drop, rise):.2f}% - AUTO OFF, entry nahi"; return
                side = "SHORT" if drop >= rise else "LONG"; mv = max(drop, rise)
                why, info = fast_check(side, price, now, fs, s, fw)
                if why:
                    STATE["diag"] = f"⚡ {fs:g}s me {mv:.2f}% {'girawat' if side=='SHORT' else 'uchhal'} - {side} nahi: {why}"; return
                info["mv"] = round(mv, 3)
                ok = open_pos(coin, side, price, auto=True, mode="FAST", info=info)
                STATE["diag"] = f"⚡ {fs:g}s me {'girawat' if side=='SHORT' else 'uchhal'} {mv:.2f}% - {side} " + ("khula" if ok else "(abhi nahi khul paya: cooldown/wallet)")
                return
    # Time Window: pichhle win_sec seconds ka live High/Low (X% move isi me pura hona chahiye)
    win_sec = max(1, min(40, float(s.get("win_sec", 10))))
    win = [pr for (t, pr) in TICKS if now - t <= win_sec]
    c_low = min(win); c_high = max(win)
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
        elif rng_pct < eff_pct:
            STATE["diag"] = f"⏳ Pichhle {win_sec:g}s me move {rng_pct:.3f}% hua, chahiye {eff_pct:.3f}% ({len(win)} readings) - X% pura hone ka intezaar"
        elif d_hi <= tp_ or d_lo <= tp_:
            STATE["diag"] = f"✅ {win_sec:g}s me {rng_pct:.3f}% move pura aur price High/Low ke paas hai - entry lagni chahiye"
        else:
            STATE["diag"] = f"⏳ {win_sec:g}s me {rng_pct:.3f}% move hua, par price High se {d_hi:.3f}% aur Low se {d_lo:.3f}% door hai - entry tab jab {tp_}% ke andar aaye"
    except Exception:
        pass
    if not STATE["pos"] and s.get("auto", True):
        wait = max(STATE["cooldown_until"], STATE["pause_until"]) - now
        if wait > 0: STATE["diag"] = ("⏸ Loss-streak pause" if STATE["pause_until"] > now else "⏸ Loss ke baad cooldown") + f" - {wait:.0f}s baaki, auto entry ruki hai"
    if not STATE["pos"]:
        if not s.get("auto", True):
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
    if STATE["pos"]:
        pos = STATE["pos"]
        curr = price
        if pos["side"]=="LONG":
            if curr > pos["peak"]: pos["peak"]=curr
        else:
            if curr < pos["trough"]: pos["trough"]=curr
        live_pct, gross, net = calc_pnl(pos, curr)
        # Close Offset ko Entry wale Price se lock karo - baad me Price badle to Target na badle
        off = pos["entry"] * (s.get("close_pct", 0.25) / 100)
        if pos["auto"] and pos.get("mode") != "FAST" and pos["side"]=="SHORT":
            target = pos["c_low"] + off
            # Turant band na ho - kam se kam 1000 ka move to ho
            if curr <= target and (pos["entry"] - curr) >= off * 0.5:
                close_pos(f"CLOSE ✅ Low ${pos['c_low']:.8g} + {s.get('close_pct',0.25)}% pe aaya", curr); return
        if pos["auto"] and pos.get("mode") != "FAST" and pos["side"]=="LONG":
            target = pos["c_high"] - off
            if curr >= target and (curr - pos["entry"]) >= off * 0.5:
                close_pos(f"CLOSE ✅ High ${pos['c_high']:.8g} - {s.get('close_pct',0.25)}% pe aaya", curr); return
        if live_pct >= s["tp"]: close_pos("TP HIT ✅", curr)
        elif live_pct <= -(s["fast_sl"] if pos.get("mode") == "FAST" else s["sl"]): close_pos("FAST SL ❌" if pos.get("mode") == "FAST" else "SL HIT ❌", curr)
        elif pos.get("mode") == "FAST":   # jaldi chalu hone wala trailing (fee se upar profit par hi band)
            ft = s["fast_trail"] / 100; st0 = s["fast_trail_start"]
            if pos["side"] == "LONG": hit = (pos["peak"] - pos["entry"]) / pos["entry"] * 100 >= st0 and curr <= pos["peak"] * (1 - ft)
            else: hit = (pos["entry"] - pos["trough"]) / pos["entry"] * 100 >= st0 and curr >= pos["trough"] * (1 + ft)
            if hit and net > 0: close_pos("FAST TRAIL 🎯", curr)
        elif pos["side"]=="LONG" and curr <= pos["peak"] * (1 - s["trail"]/100) and net > 0: close_pos(f"TRAIL HIT 📈", curr)
        elif pos["side"]=="SHORT" and curr >= pos["trough"] * (1 + s["trail"]/100) and net > 0: close_pos(f"TRAIL HIT 📉", curr)

def tick_once(src="thread"):
    """Ek baar live price lo aur bot logic chalao. Network call kisi lock ke andar nahi hai."""
    s = STATE["settings"]
    coin = STATE["pos"]["coin"] if STATE["pos"] else s.get("auto_coin", "BTC")
    price, ch24 = get_live_price(coin)
    if price > 0:
        STATE["last_coin"] = coin; STATE["last_ch24"] = ch24; STATE["tick_time"] = time.time(); STATE["tick_src"] = src
        check_trade_logic(coin, price)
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
<h2>🚀 Future Bot - 1m HIGH-LOW FIXED ✅ + Fee Cover + 24x7 AUTO 🤖</h2>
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
Leverage: <select id="lev" onchange="saveSet()"><option>1</option><option>2</option><option>5</option><option selected>10</option><option>20</option></select> x &nbsp;
Amount ₹: <input id="amt" type="number" value="1000" onchange="saveSet()"> &nbsp;
TP %: <input id="tp" type="number" value="1.0" step="0.1" onchange="saveSet()"> &nbsp;
SL %: <input id="sl" type="number" value="0.5" step="0.1" onchange="saveSet()"> &nbsp;
Trail %: <input id="trail" type="number" value="0.5" step="0.1" onchange="saveSet()"><br>
<b>🤖 AUTO:</b> <select id="auto" onchange="saveSet()"><option value="1" selected>ON ✅</option><option value="0">OFF ❌</option></select>
Fee % (round trip): <input id="fee_pct" type="number" value="0.1" step="0.01" onchange="saveSet();updateEff()">
<input id="auto_pct" type="hidden" value="0.5">
Auto Coin: <select id="auto_coin" onchange="saveSet()"><option>BTC</option><option>ETH</option><option>SOL</option><option>DOGE</option><option>XRP</option><option>ADA</option><option>BNB</option></select><br>
<span id="autoTxt" class="on">AUTO ON</span>
<div class="hlbox"><b>⚡ HIGH-LOW FIXED LOGIC - Live 1m Candle</b><br>
Close %: <input id="close_pct" type="number" value="0.25" step="0.05" oninput="updateEff()" onchange="saveSet();updateEff()"> % &nbsp;
Min Move X %: <input id="min_range_pct" type="number" value="0.40" step="0.05" oninput="updateEff()" onchange="saveSet();updateEff()"> % <span id="effRange" style="font-size:13px;color:#b45309"></span><br>
Time Window: <input id="win_sec" type="number" min="1" max="40" step="1" value="10" oninput="updateEff()" onchange="saveSet();updateEff()"> sec &nbsp;
<br><b>⚡ Fast Ulta Move:</b> <select id="fast_on" onchange="saveSet()"><option value="1" selected>ON</option><option value="0">OFF</option></select>
Min Move: <input id="fast_pct" type="number" min="0.05" step="0.05" value="0.2" onchange="saveSet()"> % in last
<input id="fast_sec" type="number" min="1" max="20" step="1" value="10" onchange="saveSet()"> sec
<span style="font-size:12px;color:#6b7280">(trade ulta jaye to band; trade na ho to girawat pe SHORT, uchhal pe LONG)</span><br>
<b>🛡 Fast v2:</b>
Confirm <input id="fast_confirm" type="number" min="0" step="0.01" value="0.03" onchange="saveSet()">% in <input id="fast_conf_sec" type="number" min="1" max="10" value="3" onchange="saveSet()">s + naya low/high (0 = off) &nbsp;
Fast SL <input id="fast_sl" type="number" min="0.05" step="0.05" value="0.25" onchange="saveSet()">% (entry se) &nbsp;
Trail start <input id="fast_trail_start" type="number" min="0.05" step="0.05" value="0.2" onchange="saveSet()">% pullback <input id="fast_trail" type="number" min="0.02" step="0.02" value="0.1" onchange="saveSet()">% &nbsp;
Trend skip <input id="trend_pct" type="number" min="0" step="0.05" value="0.15" onchange="saveSet()">% / <input id="trend_sec" type="number" min="30" max="180" value="120" onchange="saveSet()">s (0 = off) &nbsp;
Bada move skip: 60s me <input id="fast_max" type="number" min="0.2" step="0.1" value="0.8" onchange="saveSet()">% &nbsp;
Loss ke baad cooldown <input id="cooldown_sec" type="number" min="0" value="90" onchange="saveSet()">s &nbsp;
<input id="max_losses" type="number" min="1" value="3" onchange="saveSet()"> loss/ghanta &rarr; <input id="pause_min" type="number" min="1" value="15" onchange="saveSet()"> min pause<br>
Entry Tol %: <input id="tol_pct" type="number" min="0" step="0.01" value="0.02" onchange="saveSet()"> %<br>
<span style="font-size:12px;color:#666">Min Move X% itne seconds (1-40) ke andar pura hona chahiye. Price ~1 baar/sec aata hai, isliye 3-5s se chhota window kam kaam karega.</span><br>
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
<h3>📊 Stats (paper)</h3><div id="stats" style="text-align:center"></div><div id="flog" style="font-size:12px;color:#374151"></div>
<h3>📜 History</h3><div id="h"></div>
<script>
let cur='BTC'; let tf='1m'; let tool='none'; let hLines=[]; let vLines=[]; let lastCandles=[]; let lastPrice=0; let curPos=null; let curEntry=0;
function setTF(t){tf=t;document.querySelectorAll('.tf').forEach(b=>b.classList.remove('active'));document.getElementById('tf-'+t).classList.add('active');fetchData();}
function setTool(t){tool=t;document.querySelectorAll('.tool').forEach(b=>b.classList.remove('active'));if(t!='none')document.getElementById('tool-'+t).classList.add('active');else document.getElementById('tool-none').classList.add('active');}
function clearLines(){hLines=[];vLines=[];drawChart();}
async function load(coin){cur=coin;document.getElementById('auto_coin').value=coin;saveSet();fetchData();}
async function saveSet(){let M={leverage:'lev',amount:'amt',tp:'tp',sl:'sl',trail:'trail',auto:'auto',auto_pct:'auto_pct',auto_coin:'auto_coin',close_pct:'close_pct',min_range_pct:'min_range_pct',win_sec:'win_sec',tol_pct:'tol_pct',fee_pct:'fee_pct',fast_on:'fast_on',fast_pct:'fast_pct',fast_sec:'fast_sec',fast_sl:'fast_sl',fast_confirm:'fast_confirm',fast_conf_sec:'fast_conf_sec',fast_trail_start:'fast_trail_start',fast_trail:'fast_trail',trend_pct:'trend_pct',trend_sec:'trend_sec',fast_max:'fast_max',cooldown_sec:'cooldown_sec',max_losses:'max_losses',pause_min:'pause_min'};let s={};for(let k in M)s[k]=document.getElementById(M[k]).value;await fetch('/api/settings?'+new URLSearchParams(s)).then(r=>r.json()).then(d=>showApplied(d.settings)).catch(()=>{let a=document.getElementById('applyStatus');a.innerText='❌ Server tak nahi pahunchi - setting apply NAHI hui';a.style.color='#dc2626';});document.getElementById('autoTxt').innerText=s.auto=='1'?'AUTO ON - High pe SHORT | Low pe LONG | Close '+s.close_pct+'%':'AUTO OFF';updateTpSlPreview();}
async function trade(side){let r=await fetch('/api/trade?coin='+cur+'&side='+side);let d=await r.json();alert(d.msg);fetchData();}
async function resetBal(){await fetch('/api/reset');fetchData();}
function fmtINR(n){return '$'+fmtPrice(n);}
function fmtPrice(n){let d=Math.abs(n)>=100?2:5;return Number(n).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:d});}
function updateTpSlPreview(){
let tp=parseFloat(document.getElementById('tp').value)||0;let sl=parseFloat(document.getElementById('sl').value)||0;let lev=parseFloat(document.getElementById('lev').value)||10;let amt=parseFloat(document.getElementById('amt').value)||1000;let fee=amt*lev*(parseFloat(document.getElementById('fee_pct').value)||0)/100;let tpGross=amt*lev*tp/100;let slGross=amt*lev*sl/100;let tpNet=tpGross-fee;let slNet=-(slGross+fee);let basePrice=(curPos&&curEntry>0)?curEntry:lastPrice;let side=(curPos&&curPos.side)?curPos.side:'LONG';let tpPrice,slPrice;if(side=='LONG'){tpPrice=basePrice*(1+tp/100);slPrice=basePrice*(1-sl/100);}else{tpPrice=basePrice*(1-tp/100);slPrice=basePrice*(1+sl/100);}let baseLabel=(curPos&&curEntry>0)?('Entry $'+fmtPrice(basePrice)+' ('+side+') se'):('Live $'+fmtPrice(basePrice)+' pe '+side+' lagao to');let html='<div class="tpbox"><b>🎯 TP Preview - '+baseLabel+'</b><br>✅ TP '+tp+'% → Price <b>$'+fmtPrice(tpPrice)+'</b> | Gross +₹'+tpGross.toFixed(2)+' - Fee ₹'+fee.toFixed(2)+' = Net <b style="color:green">+₹'+tpNet.toFixed(2)+'</b></div>';html+='<div class="slbox"><b>🛑 SL Preview - '+baseLabel+'</b><br>❌ SL '+sl+'% → Price <b>$'+fmtPrice(slPrice)+'</b> | Gross -₹'+slGross.toFixed(2)+' - Fee ₹'+fee.toFixed(2)+' = Net <b style="color:red">₹'+slNet.toFixed(2)+'</b></div>';document.getElementById('tpPreview').innerHTML=html;}
function drawChart(){let cv=document.getElementById('c');let x=cv.getContext('2d');x.clearRect(0,0,860,340);if(!lastCandles.length)return;let allLow=[...lastCandles.map(a=>a.low),lastPrice];let allHigh=[...lastCandles.map(a=>a.high),lastPrice];let lo=Math.min(...allLow);let hi=Math.max(...allHigh);let rg=hi-lo||1;lo-=rg*0.08;hi+=rg*0.08;rg=hi-lo;let chartW=700;let w=chartW/lastCandles.length;let yOf=p=>10+((hi-p)/rg)*300;let xOf=i=>i*w+w/2;x.font='12px Arial';x.fillStyle='#666';x.strokeStyle='#eee';for(let i=0;i<=5;i++){let p=lo+(rg*i/5);let y=yOf(p);x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.fillText(fmtINR(p),708,y+4);}let yL=yOf(lastPrice);x.strokeStyle='#2563eb';x.setLineDash([4,3]);x.lineWidth=1;x.beginPath();x.moveTo(0,yL);x.lineTo(chartW,yL);x.stroke();x.setLineDash([]);x.lineWidth=1;hLines.forEach(p=>{let y=yOf(p);x.strokeStyle='#7c3aed';x.setLineDash([6,4]);x.lineWidth=1;x.beginPath();x.moveTo(0,y);x.lineTo(chartW,y);x.stroke();x.setLineDash([]);});vLines.forEach(idx=>{let px=xOf(idx);x.strokeStyle='#f59e0b';x.setLineDash([6,4]);x.lineWidth=1;x.beginPath();x.moveTo(px,0);x.lineTo(px,310);x.stroke();x.setLineDash([]);});lastCandles.forEach((c,i)=>{let px=xOf(i);let yH=yOf(c.high);let yL2=yOf(c.low);let yO=yOf(c.open);let yC=yOf(c.close);let isLast=(i==lastCandles.length-1);let g=c.close>=c.open;x.strokeStyle=g?'green':'red';x.fillStyle=g?'green':'red';x.beginPath();x.moveTo(px,yH);x.lineTo(px,yL2);x.stroke();let bw=isLast?10:7;x.fillRect(px-bw/2,Math.min(yO,yC),bw,Math.max(3,Math.abs(yC-yO)));if(isLast){x.strokeStyle='#000';x.lineWidth=2.5;x.setLineDash([]);x.strokeRect(px-bw/2-1,Math.min(yO,yC)-1,bw+2,Math.max(4,Math.abs(yC-yO))+2);x.lineWidth=1;x.fillStyle='#000';x.font='bold 11px Arial';x.fillText('● LIVE',px-18,Math.min(yO,yC)-6);x.font='12px Arial';}});x.fillStyle='#2563eb';x.fillRect(708,yL-10,142,20);x.fillStyle='#fff';x.fillText(fmtINR(lastPrice),712,yL+4);x.fillStyle='#666';hLines.forEach(p=>{let y=yOf(p);x.fillStyle='#7c3aed';x.fillRect(708,y-10,142,20);x.fillStyle='#fff';x.fillText(fmtINR(p),712,y+4);x.fillStyle='#666';});}
document.getElementById('c').addEventListener('click',function(e){if(tool=='none')return;let rect=this.getBoundingClientRect();let cx=(e.clientX-rect.left)*(860/rect.width);let cy=(e.clientY-rect.top)*(340/rect.height);if(!lastCandles.length)return;let lo=Math.min(...lastCandles.map(a=>a.low),lastPrice||Infinity);let hi=Math.max(...lastCandles.map(a=>a.high),lastPrice);let rg=hi-lo||1;lo-=rg*0.08;hi+=rg*0.08;rg=hi-lo;if(tool=='h'){let price=hi-((cy-10)/300)*rg;hLines.push(price);alert('H-Line Price: $'+fmtPrice(price));}if(tool=='v'){let idx=Math.floor(cx/(700/lastCandles.length));vLines.push(idx);}drawChart();});
async function fetchData(){let r=await fetch('/api/data?coin='+cur+'&interval='+tf);let d=await r.json();lastCandles=d.candles;lastPrice=d.price;curPos=d.pos_obj;curEntry=d.entry;document.getElementById('p').innerText=cur+'USDT : $'+fmtPrice(d.price)+' | '+d.position+' ('+d.change+'%)';document.getElementById('bal').innerText='💰 Available Wallet: ₹'+d.balance.toLocaleString('en-IN',{maximumFractionDigits:2});document.getElementById('locked').innerText='🔒 Locked: ₹'+d.locked.toLocaleString('en-IN',{maximumFractionDigits:2})+' | Total: ₹'+(d.balance+d.locked).toLocaleString('en-IN',{maximumFractionDigits:2});document.getElementById('pos').innerText=d.pos_msg;document.getElementById('diag').innerText=d.diag||'';document.getElementById('trailInfo').innerText=d.trail_msg;let p=document.getElementById('pnl');p.innerText='Live PnL Net (Fee kat ke): ₹'+d.live_pnl+' ('+d.live_pct+'%) | Gross ₹'+d.live_gross; p.style.color=d.live_pnl>=0?'green':'red';let st=d.stats||{};let nm={FAST:'⚡ Fast',HL:'📏 High-Low',MANUAL:'🖐 Manual'};document.getElementById('stats').innerHTML='<table style="margin:auto;font-size:13px"><tr><th>Mode</th><th>Trade</th><th>Jeet%</th><th>Net ₹</th><th>Avg jeet</th><th>Avg haar</th></tr>'+Object.keys(nm).map(k=>{let x=st[k]||{n:0,wr:0,net:0,avg_w:0,avg_l:0};return '<tr><td>'+nm[k]+'</td><td>'+x.n+'</td><td>'+x.wr+'%</td><td style="color:'+(x.net>=0?'green':'red')+'">'+x.net+'</td><td>'+x.avg_w+'</td><td>'+x.avg_l+'</td></tr>';}).join('')+'</table>';document.getElementById('flog').innerHTML=(d.fast_log||[]).map(x=>'<div>'+x+'</div>').join('');document.getElementById('h').innerHTML=d.history.map(x=>'<div>'+x+'</div>').join('');drawChart();updateTpSlPreview();}
function updateEff(){let mr=parseFloat(document.getElementById('min_range_pct').value)||0;let cp=parseFloat(document.getElementById('close_pct').value)||0;let amt=parseFloat(document.getElementById('amt').value)||0;let lev=parseFloat(document.getElementById('lev').value)||1;let eff=Math.max(mr,cp*1.5);let fee=amt*lev*(parseFloat(document.getElementById('fee_pct').value)||0)/100;let net=amt*lev*(eff-cp)/100-fee;let n=(net>=0?'+':'-')+'₹'+Math.abs(net).toFixed(2);document.getElementById('effRange').innerText='→ Asli Min Range = '+eff.toFixed(3)+'% (kam se kam 1.5 x Close %)';document.getElementById('liveInfo').innerText='High pe SHORT | Low pe LONG | Close = '+cp+'% andar | Fee ₹'+fee.toFixed(2)+' | Min Range '+eff.toFixed(3)+'% (Move '+(document.getElementById('win_sec').value||10)+'s me) | Kam Move Skip';let st=document.getElementById('stratTxt');st.innerText='Pichhle '+(document.getElementById('win_sec').value||10)+' sec ka live High/Low. SHORT = High pe khulega, Low + '+cp+'% pe band. LONG = Low pe khulega, High - '+cp+'% pe band. Asli Min Range '+eff.toFixed(3)+'% se kam move pe trade nahi khulega. Sabse chhoti range par Net lagbhag '+n+' (Fee ₹'+fee.toFixed(2)+' ke baad).';st.style.color=net>=0?'#166534':'#b91c1c';}
function showApplied(st){if(!st)return;updateEff();let a=document.getElementById('applyStatus');a.innerText='✅ Server par apply hui ('+new Date().toLocaleTimeString()+'): Close '+st.close_pct+'% | Min Range '+st.min_range_pct+'% | Asli Min '+Math.max(st.min_range_pct,st.close_pct*1.5).toFixed(3)+'%';a.style.color='#16a34a';}
async function syncSettings(){try{let r=await fetch('/api/get_settings');let d=await r.json();let m={lev:'leverage',amt:'amount',tp:'tp',sl:'sl',trail:'trail',auto_pct:'auto_pct',auto_coin:'auto_coin',close_pct:'close_pct',min_range_pct:'min_range_pct',win_sec:'win_sec',tol_pct:'tol_pct',fee_pct:'fee_pct',fast_pct:'fast_pct',fast_sec:'fast_sec',fast_sl:'fast_sl',fast_confirm:'fast_confirm',fast_conf_sec:'fast_conf_sec',fast_trail_start:'fast_trail_start',fast_trail:'fast_trail',trend_pct:'trend_pct',trend_sec:'trend_sec',fast_max:'fast_max',cooldown_sec:'cooldown_sec',max_losses:'max_losses',pause_min:'pause_min'};for(let id in m){if(d[m[id]]!==undefined)document.getElementById(id).value=d[m[id]];}document.getElementById('auto').value=d.auto?'1':'0';document.getElementById('fast_on').value=d.fast_on?'1':'0';cur=d.auto_coin||cur;showApplied(d);}catch(e){}updateEff();}
let lastTick=0,lastTickCoin='',lastPid=0,multiPid=false;
async function fetchPrice(){let age=document.getElementById('tb_age');try{let r=await fetch('/api/price');let d=await r.json();let el=document.getElementById('tb_price');if(d.price>0){if(lastTickCoin==d.coin&&lastTick){el.style.color=d.price>lastTick?'#4ade80':(d.price<lastTick?'#f87171':'#fff');}lastTick=d.price;lastTickCoin=d.coin;el.innerText=d.coin+' $'+fmtPrice(d.price);}else{el.innerText=d.coin+' $ --';}let c=document.getElementById('tb_ch');c.innerText='24h '+d.ch24+'%';c.style.color=d.ch24>=0?'#4ade80':'#f87171';let pn=document.getElementById('tb_pnl');if(d.side){pn.innerText=d.side+' Net ₹'+d.net+' ('+d.pct+'%)';pn.style.color=d.net>=0?'#4ade80':'#f87171';}else{pn.innerText='No Position';pn.style.color='#ddd';}document.getElementById('tb_wallet').innerText='Wallet ₹'+Number(d.balance).toLocaleString('en-IN')+' | Locked ₹'+Number(d.locked).toLocaleString('en-IN');let stale=(d.age===null||d.age>10);age.innerText=d.age===null?'⚠️ bot ko abhi tak price nahi mila':(stale?'⚠️ bot data '+Math.round(d.age)+'s purana':'');if(!stale&&d.bot&&d.bot.loop_age!==null&&d.bot.loop_age>15&&d.bot.src!=='thread'){age.innerText='⚠️ bot thread atka hai - abhi sirf page khula hone par chal raha hai';}let w=d.win;let tw=document.getElementById('tb_win');let f=document.getElementById('tb_fill');if(w&&!stale){let pc=w.need>0?Math.min(100,w.move/w.need*100):0;tw.innerText='⏱ Pichhle '+w.sec+'s me move: '+w.move.toFixed(3)+'% / chahiye '+w.need.toFixed(3)+'%  ('+Math.round(pc)+'%)  | High se '+w.d_hi.toFixed(3)+'% , Low se '+w.d_lo.toFixed(3)+'% door | '+w.n+' readings';f.style.width=pc+'%';f.style.background=pc>=100?'#22c55e':'#f59e0b';}else{tw.innerText='⏱ Window move abhi nahi mil raha (bot ko price chahiye)';f.style.width='0%';}let bi=d.bot;if(bi){if(lastPid&&lastPid!==bi.pid)multiPid=true;lastPid=bi.pid;}let bs=bi?('🤖 Bot thread '+(bi.alive?'chal raha':'BAND')+' | loops '+bi.loops+' | last loop '+(bi.loop_age===null?'-':bi.loop_age+'s pehle')+' | pid '+bi.pid+(bi.src?' | tick: '+bi.src:'')+(bi.err?' | err: '+bi.err:'')):'';let dg=(d.diag||'')+((stale||!d.diag)&&bs?'  ['+bs+']':'')+(multiPid?'  ⚠️ Server me 1 se zyada worker chal rahe hain - Start Command me --workers 1 karo':'');document.getElementById('tb_diag').innerText=dg;let dd=document.getElementById('diag');if(dd)dd.innerText=dg;}catch(e){age.innerText='⚠️ server se connection nahi';}}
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

LIMITS = {"leverage": (int,1,25), "amount": (float,100,1000000), "tp": (float,0.05,100), "sl": (float,0.05,100),
          "trail": (float,0.05,100), "auto_pct": (float,0,100), "close_pct": (float,0.01,10),
          "min_range_pct": (float,0,20), "win_sec": (int,1,40), "tol_pct": (float,0,1), "fee_pct": (float,0,1), "fast_pct": (float,0.05,10), "fast_sec": (int,1,20),
          "fast_sl": (float,0.05,5), "fast_confirm": (float,0,1), "fast_conf_sec": (int,1,10), "fast_trail_start": (float,0.05,5),
          "fast_trail": (float,0.02,2), "trend_pct": (float,0,2), "trend_sec": (int,30,180), "fast_max": (float,0.2,10),
          "cooldown_sec": (int,0,3600), "max_losses": (int,1,20), "pause_min": (int,1,240)}

@app.route("/api/settings")
def settings():
    with LOCK:
        for k, (fn, lo, hi) in LIMITS.items():
            try:
                v = fn(request.args[k])
                if v == v: STATE["settings"][k] = max(lo, min(hi, v))
            except Exception: pass
        if "fast_on" in request.args: STATE["settings"]["fast_on"] = request.args["fast_on"] == "1"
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
        STATE["trades"]=[]; STATE["loss_times"]=[]; STATE["cooldown_until"]=0; STATE["pause_until"]=0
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
        if pos.get("mode") == "FAST":
            ss = STATE["settings"]; ex = pos["peak"] if pos["side"] == "LONG" else pos["trough"]
            trail_msg = f"⚡ FAST trade | SL entry se {ss['fast_sl']}% | Trail {ss['fast_trail_start']}% profit ke baad {ss['fast_trail']}% pullback | Best ${ex:.8g}"
        elif pos["side"]=="LONG":
            trail_msg = f"Trailing: High ${pos['peak']:.8g} | Entry Window High ${pos['c_high']:.8g} Low ${pos['c_low']:.8g} | Close Target = High - {STATE['settings']['close_pct']}% = ${pos['c_high']-off:.8g} | Candle Range ${pos['c_high']-pos['c_low']:.8g}"
        else:
            trail_msg = f"Trailing: Low ${pos['trough']:.8g} | Entry Window High ${pos['c_high']:.8g} Low ${pos['c_low']:.8g} | Close Target = Low + {STATE['settings']['close_pct']}% = ${pos['c_low']+off:.8g} | Candle Range ${pos['c_high']-pos['c_low']:.8g}"
        live_pct, live_gross, live_pnl = calc_pnl(pos, curr)
        pos_msg = f"Open: {pos['coin']} {pos['side']} @ ${pos['entry']:.8g} | Amt ₹{pos['amount']} Lev {pos['lev']}x | Fee ₹{pos['amount']*pos['lev']*pos['fee_pct']/100:.2f}"
        pos_obj = {"side": pos["side"], "coin": pos["coin"]}
        entry = pos["entry"]
    pos_sig = "24h UP 🟢" if ch24>=0 else "24h DOWN 🔴"
    return jsonify({"price":price,"change":round(ch24,2),"position":pos_sig,"candles":candles,"history":STATE["history"],"balance":round(STATE["balance_inr"],2),"locked":round(STATE["locked_inr"],2),"pos_msg":pos_msg,"trail_msg":trail_msg,"live_pnl":live_pnl,"live_gross":live_gross,"live_pct":live_pct,"pos_obj":pos_obj,"entry":entry,"stats":stats(),"fast_log":fast_log(),"diag":STATE.get("diag","Bot ka pehla check abhi baaki hai")})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT",10000)))


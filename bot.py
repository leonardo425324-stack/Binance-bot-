import datetime
import decimal
import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request

# --- ENV CONFIG ---
TG_TOKEN = os.environ.get("TG_BOT_TOKEN", "")
ALLOWED_CHAT_ID = int(os.environ.get("TG_CHAT_ID", "0"))
BINANCE_KEY = os.environ.get("BINANCE_API_KEY", "")
BINANCE_SECRET = os.environ.get("BINANCE_API_SECRET", "")
BINANCE_URL = "https://api.binance.com"

STATE_FILE = "bot_state_v3.json"

INTERVAL_SEC = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

DEFAULT_STATE = {
    "symbol": "SOLUSDC",
    "interval": "15m",
    "trade_usdt": 8.0,
    "reserve_quote": 0.15,
    "cooldown_candles": 2,
    "max_atr_pct": 6.0,
    "ema_fast": 9,
    "ema_slow": 21,
    "ema_mid": 50,
    "ema_trend": 200,
    "rsi_period": 14,
    "rsi_min": 52.0,
    "rsi_max": 68.0,
    "adx_min": 20.0,
    "vol_mult_min": 1.15,
    "atr_period": 14,
    "atr_sl_mult": 1.5,
    "atr_trail_mult": 1.3,
    "atr_tp_mult": 3.2,
    "max_daily_loss_pct": 3.0,
    "dry_run": True,
    "autonomous": True,
    "in_position": False,
    "held_qty": 0.0,
    "entry_price": 0.0,
    "stop_price": 0.0,
    "target_price": 0.0,
    "highest_price": 0.0,
    "entry_atr": 0.0,
    "breakeven_done": False,
    "last_acted_candle": 0,
    "last_exit_candle": 0,
    "day_key": "",
    "daily_pnl_pct": 0.0,
    "trades_today": 0,
    "wins_today": 0,
    "poll_sec": 12,
    "last_saved_utc": "",
}

SYMBOL_FILTERS_CACHE = {}
TIME_OFFSET_MS = 0


def load_state():
    st = dict(DEFAULT_STATE)
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                st.update(json.load(f))
        except Exception:
            pass
    return st


def save_state(st):
    st["last_saved_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATE_FILE)


STATE = load_state()


def reset_daily_if_needed():
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    if STATE["day_key"] != today:
        STATE["day_key"] = today
        STATE["daily_pnl_pct"] = 0.0
        STATE["trades_today"] = 0
        STATE["wins_today"] = 0
        save_state(STATE)


# --- HTTP & BINANCE SIGNED WITH RETRY & CLOCK SYNC ---
def http_json(url, method="GET", payload=None, headers=None, retries=3):
    hdrs = {"User-Agent": "ollfx-daytrader/3.5"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if payload is not None:
        hdrs["Content-Type"] = "application/json"

    last_err = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise last_err


def sync_binance_time():
    global TIME_OFFSET_MS
    try:
        local_before = int(time.time() * 1000)
        data = http_json(f"{BINANCE_URL}/api/v3/time", retries=2)
        local_after = int(time.time() * 1000)
        srv = int(data["serverTime"])
        TIME_OFFSET_MS = srv - ((local_before + local_after) // 2)
    except Exception:
        pass


def binance_signed(method, path, params=None):
    if not BINANCE_KEY or not BINANCE_SECRET:
        raise RuntimeError("Mancano BINANCE_API_KEY o BINANCE_API_SECRET")
    q = dict(params or {})
    q["timestamp"] = int(time.time() * 1000) + TIME_OFFSET_MS
    q["recvWindow"] = 5000
    qs = urllib.parse.urlencode(q)
    sig = hmac.new(BINANCE_SECRET.encode(), qs.encode(), hashlib.sha256).hexdigest()
    url = f"{BINANCE_URL}{path}?{qs}&signature={sig}"
    return http_json(url, method=method, headers={"X-MBX-APIKEY": BINANCE_KEY})


def tg_call(method, payload=None):
    if not TG_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    return http_json(url, method="POST" if payload else "GET", payload=payload)


# --- EXCHANGE PRECISION & WALLET ---
def get_symbol_rules(symbol):
    if symbol in SYMBOL_FILTERS_CACHE:
        return SYMBOL_FILTERS_CACHE[symbol]
    data = http_json(f"{BINANCE_URL}/api/v3/exchangeInfo?symbol={symbol}")
    s_info = data["symbols"][0]
    step_size = "0.00001000"
    min_notional = 5.0
    for f in s_info["filters"]:
        if f["filterType"] == "LOT_SIZE":
            step_size = f["stepSize"]
        elif f["filterType"] in ("NOTIONAL", "MIN_NOTIONAL"):
            val = f.get("minNotional")
            if val is not None:
                min_notional = float(val)
    rules = {
        "base": s_info["baseAsset"],
        "quote": s_info["quoteAsset"],
        "step_size": step_size,
        "min_notional": min_notional,
    }
    SYMBOL_FILTERS_CACHE[symbol] = rules
    return rules


def floor_step(qty, step_str):
    d_qty = decimal.Decimal(str(max(0.0, qty)))
    d_step = decimal.Decimal(str(step_str)).normalize()
    if d_step <= 0:
        return float(d_qty)
    floored = (d_qty // d_step) * d_step
    return float(floored.quantize(d_step, rounding=decimal.ROUND_DOWN))


def get_spot_balances(assets):
    if not BINANCE_KEY or not BINANCE_SECRET:
        return {a: 0.0 for a in assets}
    acc = binance_signed("GET", "/api/v3/account")
    wanted = set(assets)
    out = {a: 0.0 for a in assets}
    for b in acc.get("balances", []):
        if b["asset"] in wanted:
            out[b["asset"]] = float(b["free"])
    return out


# --- INDICATORI TECNICI ---
def calc_ema_series(values, period):
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    ema = [sum(values[:period]) / period]
    for price in values[period:]:
        ema.append(price * k + ema[-1] * (1.0 - k))
    return ema


def calc_rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag = sum(gains) / period
    al = sum(losses) / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (period - 1) + max(d, 0.0)) / period
        al = (al * (period - 1) + max(-d, 0.0)) / period
    if al == 0:
        return 100.0
    return 100.0 - (100.0 / (1.0 + (ag / al)))


def calc_macd_hist(closes):
    ema12 = calc_ema_series(closes, 12)
    ema26 = calc_ema_series(closes, 26)
    if len(ema26) < 12:
        return None, None
    offset = len(ema12) - len(ema26)
    macd_line = [ema12[i + offset] - ema26[i] for i in range(len(ema26))]
    sig_line = calc_ema_series(macd_line, 9)
    if len(sig_line) < 2:
        return None, None
    h_prev = macd_line[-2] - sig_line[-2]
    h_curr = macd_line[-1] - sig_line[-1]
    return h_prev, h_curr


def calc_atr_and_adx(highs, lows, closes, period=14):
    if len(closes) < period * 2 + 2:
        return None, None
    trs, plus_dm, minus_dm = [], [], []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        pdm = up if (up > dn and up > 0) else 0.0
        mdm = dn if (dn > up and dn > 0) else 0.0
        trs.append(tr)
        plus_dm.append(pdm)
        minus_dm.append(mdm)

    atr = sum(trs[:period]) / period
    s_pdm = sum(plus_dm[:period])
    s_mdm = sum(minus_dm[:period])
    s_tr = sum(trs[:period])
    dx_list = []

    for i in range(period, len(trs)):
        atr = (atr * (period - 1) + trs[i]) / period
        s_tr = s_tr - (s_tr / period) + trs[i]
        s_pdm = s_pdm - (s_pdm / period) + plus_dm[i]
        s_mdm = s_mdm - (s_mdm / period) + minus_dm[i]
        if s_tr > 0:
            pdi = 100.0 * (s_pdm / s_tr)
            mdi = 100.0 * (s_mdm / s_tr)
            denom = pdi + mdi
            dx = 100.0 * abs(pdi - mdi) / denom if denom > 0 else 0.0
            dx_list.append(dx)

    if len(dx_list) < period:
        return atr, None
    adx = sum(dx_list[:period]) / period
    for dx in dx_list[period:]:
        adx = (adx * (period - 1) + dx) / period
    return atr, adx


# --- ANALISI CONFLUENZA ---
def analyze_market():
    q = urllib.parse.urlencode(
        {"symbol": STATE["symbol"], "interval": STATE["interval"], "limit": 260}
    )
    klines = http_json(f"{BINANCE_URL}/api/v3/klines?{q}")
    closed = klines[:-1]

    highs = [float(k[2]) for k in closed]
    lows = [float(k[3]) for k in closed]
    closes = [float(k[4]) for k in closed]
    vols = [float(k[5]) for k in closed]

    live_price = float(klines[-1][4])
    last_closed_time = int(closed[-1][0])
    last_close = closes[-1]

    ef = calc_ema_series(closes, STATE["ema_fast"])
    es = calc_ema_series(closes, STATE["ema_slow"])
    em = calc_ema_series(closes, STATE["ema_mid"])
    et = calc_ema_series(closes, STATE["ema_trend"])
    rsi = calc_rsi(closes, STATE["rsi_period"])
    macd_prev, macd_curr = calc_macd_hist(closes)
    atr, adx = calc_atr_and_adx(highs, lows, closes, STATE["atr_period"])

    avg_vol = sum(vols[-21:-1]) / 20.0 if len(vols) >= 21 else vols[-1]
    vol_ratio = (vols[-1] / avg_vol) if avg_vol > 0 else 1.0

    atr_pct = ((atr / live_price) * 100.0) if (atr and live_price > 0) else 0.0
    vol_spike_safe = atr_pct <= float(STATE["max_atr_pct"])

    macro_bull = (last_close > et[-1]) and (em[-1] > et[-1])
    cross_up = (ef[-2] <= es[-2]) and (ef[-1] > es[-1])
    cross_down = (ef[-2] >= es[-2]) and (ef[-1] < es[-1])
    rsi_ok = (rsi is not None) and (STATE["rsi_min"] <= rsi <= STATE["rsi_max"])
    macd_ok = (macd_prev is not None) and (macd_curr > 0) and (macd_curr >= macd_prev)
    adx_ok = (adx is not None) and (adx >= STATE["adx_min"])
    vol_ok = vol_ratio >= STATE["vol_mult_min"]

    signal = "HOLD"
    if macro_bull and cross_up and rsi_ok and macd_ok and adx_ok and vol_ok and vol_spike_safe:
        signal = "BUY"
    elif cross_down or (rsi is not None and rsi >= 78.0):
        signal = "SELL"

    return {
        "closed_time": last_closed_time,
        "closed_price": last_close,
        "live_price": live_price,
        "ema_f": round(ef[-1], 4),
        "ema_s": round(es[-1], 4),
        "ema_t": round(et[-1], 4),
        "rsi": round(rsi, 1) if rsi else 0.0,
        "adx": round(adx, 1) if adx else 0.0,
        "atr": round(atr, 6) if atr else 0.0,
        "atr_pct": round(atr_pct, 2),
        "vol_spike_safe": vol_spike_safe,
        "vol_ratio": round(vol_ratio, 2),
        "macro_bull": macro_bull,
        "signal": signal,
    }


# --- ESECUZIONE ORDINI SPOT ---
def execute_buy(live_price, reason):
    rules = get_symbol_rules(STATE["symbol"])
    target_quote = float(STATE["trade_usdt"])

    if STATE["dry_run"]:
        quote_amt = target_quote
        if quote_amt < rules["min_notional"]:
            return False, 0.0, live_price, f"ERR: size {quote_amt:.2f} < minimo Binance {rules['min_notional']}"
        est_qty = floor_step(quote_amt / live_price, rules["step_size"])
        return True, est_qty, live_price, f"DRY_BUY [{reason}] {est_qty} {rules['base']} (~{quote_amt:.2f} {rules['quote']})"

    bals = get_spot_balances([rules["quote"]])
    avail_quote = max(0.0, bals.get(rules["quote"], 0.0) - float(STATE["reserve_quote"]))
    quote_amt = min(target_quote, avail_quote)

    if quote_amt < rules["min_notional"]:
        return (
            False,
            0.0,
            live_price,
            f"ERR: {rules['quote']} disp {avail_quote:.2f} < minNotional {rules['min_notional']}",
        )

    est_qty = floor_step(quote_amt / live_price, rules["step_size"])
    if est_qty <= 0:
        return False, 0.0, live_price, "ERR: quantita' arrotondata a 0"

    res = binance_signed(
        "POST",
        "/api/v3/order",
        {
            "symbol": STATE["symbol"],
            "side": "BUY",
            "type": "MARKET",
            "quoteOrderQty": f"{quote_amt:.2f}",
        },
    )
    exec_qty = float(res.get("executedQty", est_qty))
    cum_quote = float(res.get("cummulativeQuoteQty", quote_amt))
    avg_fill = (cum_quote / exec_qty) if exec_qty > 0 else live_price
    fee_base = 0.0
    for fill in res.get("fills", []):
        if fill.get("commissionAsset") == rules["base"]:
            fee_base += float(fill.get("commission", 0.0))
    net_qty = floor_step(max(0.0, exec_qty - fee_base), rules["step_size"])
    return True, net_qty, avg_fill, f"LIVE_BUY #{res.get('orderId')} [{reason}] {net_qty} {rules['base']} @ {avg_fill:.4f}"


def execute_sell(live_price, reason):
    rules = get_symbol_rules(STATE["symbol"])
    qty = floor_step(STATE["held_qty"], rules["step_size"])
    if STATE["dry_run"]:
        return True, live_price, f"DRY_SELL [{reason}] {qty} {rules['base']} @ {live_price:.4f}"

    bal = get_spot_balances([rules["base"]])[rules["base"]]
    sell_qty = floor_step(min(qty, bal) if bal > 0 else qty, rules["step_size"])
    if sell_qty <= 0:
        return False, live_price, "ERR: saldo base 0 su Binance"

    est_notional = sell_qty * live_price
    if est_notional < (rules["min_notional"] * 0.95):
        return (
            False,
            live_price,
            f"WARN: valore vendita ~{est_notional:.2f} < minNotional {rules['min_notional']}",
        )

    res = binance_signed(
        "POST",
        "/api/v3/order",
        {
            "symbol": STATE["symbol"],
            "side": "SELL",
            "type": "MARKET",
            "quantity": f"{sell_qty:.8f}".rstrip("0").rstrip("."),
        },
    )
    exec_qty = float(res.get("executedQty", sell_qty))
    cum_quote = float(res.get("cummulativeQuoteQty", exec_qty * live_price))
    avg_fill = (cum_quote / exec_qty) if exec_qty > 0 else live_price
    return True, avg_fill, f"LIVE_SELL #{res.get('orderId')} [{reason}] {exec_qty} {rules['base']} @ {avg_fill:.4f}"


def close_and_record(live_price, reason, closed_time=0):
    ok, fill_px, msg = execute_sell(live_price, reason)
    if not ok:
        return msg
    pnl_pct = ((fill_px - STATE["entry_price"]) / STATE["entry_price"]) * 100.0
    STATE["daily_pnl_pct"] = round(STATE["daily_pnl_pct"] + pnl_pct, 3)
    STATE["trades_today"] += 1
    if pnl_pct > 0:
        STATE["wins_today"] += 1

    STATE["in_position"] = False
    STATE["held_qty"] = 0.0
    STATE["entry_price"] = 0.0
    STATE["stop_price"] = 0.0
    STATE["target_price"] = 0.0
    STATE["highest_price"] = 0.0
    STATE["entry_atr"] = 0.0
    STATE["breakeven_done"] = False
    if closed_time:
        STATE["last_exit_candle"] = closed_time
    save_state(STATE)
    return f"{msg} | PnL: {pnl_pct:+.2f}%"


def is_in_cooldown(closed_time):
    cd = int(STATE.get("cooldown_candles", 0))
    last_exit = int(STATE.get("last_exit_candle", 0))
    if cd <= 0 or last_exit <= 0 or closed_time <= last_exit:
        return False
    tf_ms = INTERVAL_SEC.get(STATE.get("interval", "15m"), 900) * 1000
    candles_elapsed = (closed_time - last_exit) // tf_ms
    return candles_elapsed < cd


# --- TICK AUTONOMO ---
def engine_tick(mkt):
    reset_daily_if_needed()
    events = []
    live = mkt["live_price"]
    ctime = mkt["closed_time"]

    if STATE["in_position"] and STATE["entry_price"] > 0:
        if live > STATE["highest_price"]:
            STATE["highest_price"] = live

        if not STATE["breakeven_done"] and live >= STATE["entry_price"] + STATE["entry_atr"]:
            be_price = round(STATE["entry_price"] * 1.0025, 6)
            if be_price > STATE["stop_price"]:
                STATE["stop_price"] = be_price
                STATE["breakeven_done"] = True

        if live >= STATE["entry_price"] + (1.3 * STATE["entry_atr"]):
            trail = round(STATE["highest_price"] - (STATE["atr_trail_mult"] * STATE["entry_atr"]), 6)
            if trail > STATE["stop_price"]:
                STATE["stop_price"] = trail

        save_state(STATE)

        if live <= STATE["stop_price"]:
            events.append(close_and_record(live, "STOP_TRAIL_EXIT", ctime))
            return events
        if live >= STATE["target_price"]:
            events.append(close_and_record(live, "TAKE_PROFIT_EXIT", ctime))
            return events

    if not STATE["autonomous"]:
        return events

    if STATE["daily_pnl_pct"] <= -abs(STATE["max_daily_loss_pct"]):
        return events

    if ctime != STATE["last_acted_candle"]:
        in_cd = is_in_cooldown(ctime)
        if mkt["signal"] == "BUY" and not STATE["in_position"] and not in_cd and mkt["atr"] > 0:
            ok, qty, fill_px, msg = execute_buy(
                live, f"CONFLUENCE_RSI{mkt['rsi']}_ADX{mkt['adx']}_V{mkt['vol_ratio']}x"
            )
            STATE["last_acted_candle"] = ctime
            if ok and qty > 0:
                atr = mkt["atr"]
                STATE["in_position"] = True
                STATE["held_qty"] = qty
                STATE["entry_price"] = fill_px
                STATE["highest_price"] = fill_px
                STATE["entry_atr"] = atr
                STATE["breakeven_done"] = False
                STATE["stop_price"] = round(fill_px - (STATE["atr_sl_mult"] * atr), 6)
                STATE["target_price"] = round(fill_px + (STATE["atr_tp_mult"] * atr), 6)
                save_state(STATE)
                events.append(f"{msg} | SL: {STATE['stop_price']} | TP: {STATE['target_price']}")
            else:
                save_state(STATE)
                events.append(msg)

        elif mkt["signal"] == "SELL" and STATE["in_position"]:
            STATE["last_acted_candle"] = ctime
            events.append(close_and_record(live, "CONFLUENCE_EXIT", ctime))

    return events


# --- TELEGRAM PANEL ---
def keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "🤖 AUTO: ON" if STATE["autonomous"] else "⏸️ AUTO: PAUSA", "callback_data": "TOGGLE_AUTO"},
                {"text": "🛡️ DRY: ON" if STATE["dry_run"] else "🔥 LIVE: ON", "callback_data": "TOGGLE_DRY"},
            ],
            [
                {"text": "📊 Aggiorna", "callback_data": "STATUS"},
                {"text": "💰 Saldo Wallet", "callback_data": "WALLET"},
            ],
            [
                {"text": "⏱ 5m", "callback_data": "TF_5m"},
                {"text": "⏱ 15m", "callback_data": "TF_15m"},
                {"text": "⏱ 1h", "callback_data": "TF_1h"},
                {"text": "🚨 Chiudi Ora", "callback_data": "CLOSE_NOW"},
            ],
        ]
    }


def render_panel(mkt, note=""):
    pnl_live = "—"
    if STATE["in_position"] and STATE["entry_price"] > 0:
        p = ((mkt["live_price"] - STATE["entry_price"]) / STATE["entry_price"]) * 100.0
        pnl_live = f"{p:+.2f}%"

    pos_line = (
        f"LONG <code>{STATE['held_qty']}</code> @ <code>{STATE['entry_price']}</code>\n"
        f"SL: <code>{STATE['stop_price']}</code> {'(BE)' if STATE['breakeven_done'] else ''} | TP: <code>{STATE['target_price']}</code>"
        if STATE["in_position"]
        else "FLAT (attesa setup)"
    )

    lines = [
        f"<b>⚡ {STATE['symbol']} [{STATE['interval']}]</b> — {'<b>AUTONOMO</b>' if STATE['autonomous'] else '<b>PAUSA</b>'}",
        f"Prezzo: <code>{mkt['live_price']}</code> | Trend: <code>{'BULL' if mkt['macro_bull'] else 'BEAR'}</code>",
        f"EMA 9/21: <code>{mkt['ema_f']}</code> / <code>{mkt['ema_s']}</code>",
        f"RSI: <code>{mkt['rsi']}</code> | ADX: <code>{mkt['adx']}</code> | Vol: <code>{mkt['vol_ratio']}x</code>",
        f"ATR%: <code>{mkt['atr_pct']}%</code> | Size: <code>{STATE['trade_usdt']}</code> | Mode: <code>{'DRY-RUN' if STATE['dry_run'] else 'LIVE'}</code>",
        f"Posizione: {pos_line}",
        f"PnL Live: <code>{pnl_live}</code> | Oggi: <code>{STATE['daily_pnl_pct']:+.2f}%</code> ({STATE['wins_today']}/{STATE['trades_today']}W)",
    ]
    if note:
        lines.append(f"\n→ <code>{note}</code>")
    return "\n".join(lines)


def notify(text):
    if ALLOWED_CHAT_ID and TG_TOKEN:
        tg_call("sendMessage", {
            "chat_id": ALLOWED_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": keyboard(),
        })


def main():
    offset = 0
    sync_binance_time()
    save_state(STATE)
    print("oll.fx v3.5 production day-trading engine online")
    try:
        ip_info = http_json("https://api.ipify.org?format=json")
        print("MY_OUTBOUND_IP:", ip_info.get("ip", "unknown"))
    except Exception as e:
        print("MY_OUTBOUND_IP lookup error:", e)

    loop_count = 0
    while True:
        try:
            loop_count += 1
            if loop_count % 150 == 0:
                sync_binance_time()

            mkt = analyze_market()
            for e in engine_tick(mkt):
                notify(render_panel(mkt, e))

            if TG_TOKEN:
                ups = tg_call("getUpdates", {"offset": offset, "timeout": 2})
                for u in (ups or {}).get("result", []):
                    offset = u["update_id"] + 1
                    if "message" in u:
                        cid = u["message"]["chat"]["id"]
                        if ALLOWED_CHAT_ID and cid != ALLOWED_CHAT_ID:
                            continue
                        txt = u["message"].get("text", "").strip()
                        if txt.startswith(("/start", "/status")):
                            notify(render_panel(mkt))
                        elif txt.startswith("/symbol "):
                            sym = txt.split(" ", 1)[1].strip().upper()
                            if sym and not STATE["in_position"]:
                                STATE["symbol"] = sym
                                save_state(STATE)
                                mkt = analyze_market()
                                notify(render_panel(mkt, f"Coppia: {sym}"))
                        elif txt.startswith("/size "):
                            raw_size = txt.split(" ", 1)[1].strip().replace(",", ".")
                            try:
                                val = float(raw_size)
                                if val >= 5.0:
                                    STATE["trade_usdt"] = val
                                    save_state(STATE)
                                    notify(render_panel(mkt, f"Size impostata a {val}"))
                                else:
                                    notify(render_panel(mkt, "Size minima consigliata: >= 5.0"))
                            except ValueError:
                                notify(render_panel(mkt, "Valore size non valido"))
                        elif txt.startswith("/set "):
                            parts = txt.split()
                            if len(parts) == 3:
                                k, raw_v = parts[1].lower(), parts[2].replace(",", ".")
                                try:
                                    v = float(raw_v)
                                    if k == "max_loss" and v > 0:
                                        STATE["max_daily_loss_pct"] = v
                                    elif k == "max_atr" and v > 0:
                                        STATE["max_atr_pct"] = v
                                    elif k == "cooldown" and v >= 0:
                                        STATE["cooldown_candles"] = int(v)
                                    elif k == "poll" and v >= 3:
                                        STATE["poll_sec"] = int(v)
                                    save_state(STATE)
                                    notify(render_panel(mkt, f"{k} = {v}"))
                                except ValueError:
                                    pass
                        elif txt.startswith("/wallet"):
                            rules = get_symbol_rules(STATE["symbol"])
                            bals = get_spot_balances([rules["base"], rules["quote"], "USDT", "USDC"])
                            b_str = " | ".join(f"{k}: {v:.4f}" for k, v in bals.items())
                            notify(render_panel(mkt, b_str))

                    elif "callback_query" in u:
                        cq = u["callback_query"]
                        cid = cq["message"]["chat"]["id"]
                        mid = cq["message"]["message_id"]
                        if ALLOWED_CHAT_ID and cid != ALLOWED_CHAT_ID:
                            continue
                        act = cq["data"]
                        tg_call("answerCallbackQuery", {"callback_query_id": cq["id"]})
                        note = ""
                        if act == "STATUS":
                            note = "aggiornato"
                        elif act == "TOGGLE_AUTO":
                            STATE["autonomous"] = not STATE["autonomous"]
                            save_state(STATE)
                            note = f"autonomous = {STATE['autonomous']}"
                        elif act == "TOGGLE_DRY":
                            STATE["dry_run"] = not STATE["dry_run"]
                            save_state(STATE)
                            note = f"dry_run = {STATE['dry_run']}"
                        elif act == "WALLET":
                            rules = get_symbol_rules(STATE["symbol"])
                            bals = get_spot_balances([rules["base"], rules["quote"], "USDT", "USDC"])
                            note = " | ".join(f"{k}: {v:.4f}" for k, v in bals.items())
                        elif act == "CLOSE_NOW":
                            if STATE["in_position"]:
                                note = close_and_record(mkt["live_price"], "MANUAL_PANIC_CLOSE", mkt["closed_time"])
                            else:
                                note = "nessuna posizione aperta"
                        elif act.startswith("TF_"):
                            tf = act.split("_", 1)[1]
                            STATE["interval"] = tf
                            save_state(STATE)
                            mkt = analyze_market()
                            note = f"timeframe = {tf}"

                        tg_call("editMessageText", {
                            "chat_id": cid,
                            "message_id": mid,
                            "text": render_panel(mkt, note),
                            "parse_mode": "HTML",
                            "reply_markup": keyboard(),
                        })

            time.sleep(STATE["poll_sec"])
        except Exception as e:
            print("engine error:", e)
            time.sleep(5)


if __name__ == "__main__":
    main()

"""
mt5_chart_bridge.py
--------------------
Flask bridge that exposes MT5 candle history, live ticks, and account
summary as JSON, for consumption by dashboard.html (Lightweight Charts).

Run this on the Windows machine where your MT5 terminal is installed
and logged in.

Install:
    pip install MetaTrader5 flask flask-cors pandas numpy

Run:
    python mt5_chart_bridge.py

Then open dashboard.html in a browser (it points at http://localhost:5000).
"""

import MetaTrader5 as mt5
import numpy as np
import pandas as pd
from flask import Flask, jsonify, request
from flask_cors import CORS
from datetime import datetime
import time

app = Flask(__name__)

# ---- Remote access (Cloudflare Tunnel) -------------------------------------
# Serves dashboard.html from this same server so one tunnel URL is enough, and
# optionally protects everything (including /order and /close_position) with a
# login. Set DASH_PASS before starting to enable it, e.g. in run.bat:
#     set DASH_USER=hamid
#     set DASH_PASS=a-long-random-password
import os, hmac, hashlib
from urllib.parse import urlparse
from flask import Response, send_from_directory

DASH_USER = os.environ.get("DASH_USER", "admin")
DASH_PASS = os.environ.get("DASH_PASS", "")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Which web pages may talk to this bridge from the browser. The GitHub Pages
# origin is just scheme + host (no repo path). Override with the ALLOWED_ORIGINS
# environment variable (comma separated) if your GitHub username differs.
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS",
    "https://ameedshaik.github.io,http://localhost:5000,http://127.0.0.1:5000").split(",") if o.strip()]
CORS(app, origins=ALLOWED_ORIGINS)


@app.after_request
def private_network_header(resp):
    # Chrome asks for this when a public https page (GitHub Pages) calls http://localhost
    if request.headers.get("Access-Control-Request-Private-Network") == "true":
        resp.headers["Access-Control-Allow-Private-Network"] = "true"
    return resp


STATIC_FILES = {"manifest.webmanifest", "sw.js", "icon-192.png", "icon-512.png", "icon-512-maskable.png"}
LOCAL_HOSTS = ("localhost:5000", "127.0.0.1:5000")
TOKEN_DAYS = 30
_fails = {}   # ip -> recent failed-login timestamps


def _sig(payload):
    return hmac.new((DASH_PASS + "|mt5dash").encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_token(user):
    payload = f"{user}.{int(time.time()) + TOKEN_DAYS * 86400}"
    return payload + "." + _sig(payload)


def check_token(tok):
    try:
        payload, sig = tok.rsplit(".", 1)
        return hmac.compare_digest(sig, _sig(payload)) and int(payload.rsplit(".", 1)[1]) > time.time()
    except Exception:
        return False


def _client_ip():
    return request.headers.get("Cf-Connecting-Ip") or request.remote_addr or "?"


@app.before_request
def require_login():
    if request.method == "OPTIONS":
        return None
    # Block other websites from driving /order or /close_position through your browser.
    # Allowed: the pages in ALLOWED_ORIGINS, and this server's own pages.
    origin = request.headers.get("Origin")
    if origin and request.method != "GET" and origin not in ALLOWED_ORIGINS:
        same_site = urlparse(origin).netloc == request.host and (
            request.host in LOCAL_HOSTS or "Cf-Connecting-Ip" in request.headers)
        if not same_site:
            return Response("Origin not allowed", 403)
    if not DASH_PASS:
        return None
    if request.path == "/api/login" or request.path.lstrip("/") in STATIC_FILES:
        return None
    # Requests made on this PC straight to localhost skip the login. Anything that
    # came through the Cloudflare tunnel carries Cf-* headers and always needs it.
    if request.host in LOCAL_HOSTS and request.remote_addr in ("127.0.0.1", "::1") and "Cf-Connecting-Ip" not in request.headers:
        return None
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and check_token(auth[7:]):
        return None
    a = request.authorization
    if a and hmac.compare_digest(a.username or "", DASH_USER) and hmac.compare_digest(a.password or "", DASH_PASS):
        return None
    # Only the page itself asks the browser for a password; API calls just get a 401
    if request.path == "/":
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="MT5 dashboard"'})
    return jsonify({"error": "login required"}), 401


@app.route("/api/login", methods=["POST"])
def api_login():
    if not DASH_PASS:
        return jsonify({"ok": True, "token": ""})          # no password configured
    ip, now = _client_ip(), time.time()
    _fails[ip] = [t for t in _fails.get(ip, []) if now - t < 600]
    if len(_fails[ip]) >= 8:
        return jsonify({"error": "too many attempts, wait 10 minutes"}), 429
    d = request.get_json(silent=True) or {}
    if hmac.compare_digest(str(d.get("user", "")), DASH_USER) and hmac.compare_digest(str(d.get("pass", "")), DASH_PASS):
        return jsonify({"ok": True, "token": make_token(DASH_USER)})
    _fails[ip].append(now)
    time.sleep(1)
    return jsonify({"error": "wrong username or password"}), 401


@app.route("/<path:fname>")
def static_files(fname):
    if fname in STATIC_FILES:
        return send_from_directory(BASE_DIR, fname)
    return jsonify({"error": "not found"}), 404


@app.route("/")
def dashboard_page():
    return send_from_directory(BASE_DIR, "dashboard.html")

TF_MAP = {
    "M1": mt5.TIMEFRAME_M1,
    "M5": mt5.TIMEFRAME_M5,
    "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1,
}

# Add / edit broker symbol names here if your broker uses suffixes
# (e.g. XAUUSDm, XAUUSD.a, BTCUSDm, etc.)
DEFAULT_SYMBOLS = ["XAUUSD", "BTCUSD", "EURUSD"]


def ensure_symbol(symbol):
    """Make sure the symbol is visible in Market Watch, or MT5 returns empty data."""
    info = mt5.symbol_info(symbol)
    if info is None:
        return False
    if not info.visible:
        mt5.symbol_select(symbol, True)
    return True


@app.route("/symbols")
def list_symbols():
    """Return the configured symbol list, filtered to ones that actually resolve."""
    valid = [s for s in DEFAULT_SYMBOLS if ensure_symbol(s)]
    return jsonify(valid)


@app.route("/candles/<symbol>/<timeframe>")
def get_candles(symbol, timeframe):
    if timeframe not in TF_MAP:
        return jsonify({"error": f"unknown timeframe {timeframe}"}), 400
    if not ensure_symbol(symbol):
        return jsonify({"error": f"symbol {symbol} not found on this broker"}), 404

    count = int(request.args.get("count", 500))
    rates = mt5.copy_rates_from_pos(symbol, TF_MAP[timeframe], 0, count)
    if rates is None:
        return jsonify({"error": "no data returned from MT5"}), 500

    candles = [
        {
            "time": int(r["time"]),
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
            "volume": int(r["tick_volume"]),
        }
        for r in rates
    ]
    return jsonify(candles)


def calc_indicators(df, ema_fast=20, ema_slow=50, rsi_period=14,
                     macd_fast=12, macd_slow=26, macd_signal=9,
                     bb_period=20, bb_std=2.0,
                     cci_period=20,
                     stoch_k=14, stoch_slowing=3, stoch_d=3,
                     mom_period=10,
                     smi_period=10, smi_smooth1=3, smi_smooth2=3, smi_signal_period=3):
    """
    df must have 'close', 'high', 'low' columns, indexed in chronological order.
    Returns a dict of indicator arrays, each aligned to df's rows (NaN before
    the indicator has enough bars to compute — the frontend should skip those).
    All periods are adjustable via query params on /indicators.
    """
    close, high, low = df["close"], df["high"], df["low"]

    ema_fast_line = close.ewm(span=ema_fast, adjust=False).mean()
    ema_slow_line = close.ewm(span=ema_slow, adjust=False).mean()

    # RSI (Wilder's smoothing)
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / rsi_period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / rsi_period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))

    # MACD
    macd_ema_fast = close.ewm(span=macd_fast, adjust=False).mean()
    macd_ema_slow = close.ewm(span=macd_slow, adjust=False).mean()
    macd_line = macd_ema_fast - macd_ema_slow
    signal_line = macd_line.ewm(span=macd_signal, adjust=False).mean()
    histogram = macd_line - signal_line

    # Bollinger Bands
    sma = close.rolling(bb_period).mean()
    std = close.rolling(bb_period).std()
    bb_upper = sma + bb_std * std
    bb_lower = sma - bb_std * std

    # ATR (14) — useful for your grid-spacing logic
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    atr14 = tr.ewm(alpha=1 / 14, adjust=False).mean()

    # CCI — Commodity Channel Index
    typical_price = (high + low + close) / 3
    tp_sma = typical_price.rolling(cci_period).mean()
    # mean absolute deviation from the SMA over the same window
    mean_dev = typical_price.rolling(cci_period).apply(
        lambda x: np.abs(x - x.mean()).mean(), raw=True
    )
    cci = (typical_price - tp_sma) / (0.015 * mean_dev.replace(0, np.nan))

    # Stochastic Oscillator (%K slowed, %D)
    lowest_low = low.rolling(stoch_k).min()
    highest_high = high.rolling(stoch_k).max()
    raw_k = 100 * (close - lowest_low) / (highest_high - lowest_low).replace(0, np.nan)
    slow_k = raw_k.rolling(stoch_slowing).mean()
    stoch_d_line = slow_k.rolling(stoch_d).mean()

    # Momentum — MT5-style: (current close / close N bars ago) * 100.
    # Oscillates around a baseline of 100; readings above 100 mean price is
    # higher than mom_period bars ago (bullish momentum), below 100 = bearish.
    # (Kept for backward compatibility; the dashboard now uses SMI below.)
    momentum = (close / close.shift(mom_period)) * 100

    # SMI — Stochastic Momentum Index (Blau). Unlike the plain Stochastic,
    # SMI measures where the close sits relative to the MIDPOINT of the
    # high/low range (not the low), then double-smooths that distance and
    # the range with EMAs before normalizing to roughly -100..+100.
    hh = high.rolling(smi_period).max()
    ll = low.rolling(smi_period).min()
    center = (hh + ll) / 2
    dist = close - center          # distance of close from the range midpoint
    rng = hh - ll                  # range width

    dist_s = dist.ewm(span=smi_smooth1, adjust=False).mean() \
                 .ewm(span=smi_smooth2, adjust=False).mean()
    rng_s = rng.ewm(span=smi_smooth1, adjust=False).mean() \
                .ewm(span=smi_smooth2, adjust=False).mean()

    smi = 100 * (dist_s / (rng_s / 2).replace(0, np.nan))
    smi_signal = smi.ewm(span=smi_signal_period, adjust=False).mean()

    return {
        "ema_fast": ema_fast_line, "ema_slow": ema_slow_line,
        "rsi": rsi,
        "macd": macd_line, "macd_signal": signal_line, "macd_hist": histogram,
        "bb_upper": bb_upper, "bb_mid": sma, "bb_lower": bb_lower,
        "atr14": atr14,
        "cci": cci,
        "stoch_k": slow_k, "stoch_d": stoch_d_line,
        "momentum": momentum,
        "smi": smi, "smi_signal": smi_signal,
    }


@app.route("/indicators/<symbol>/<timeframe>")
def get_indicators(symbol, timeframe):
    """
    Returns per-bar indicator series aligned to the same 'time' values as
    /candles. NaN entries are dropped per-series so the frontend just gets
    a clean, plottable array for each indicator.

    Query params (all optional, sensible defaults if omitted):
      count, ema_fast, ema_slow, rsi_period,
      macd_fast, macd_slow, macd_signal, bb_period, bb_std,
      cci_period, stoch_k, stoch_slowing, stoch_d, mom_period,
      smi_period, smi_smooth1, smi_smooth2, smi_signal_period
    """
    if timeframe not in TF_MAP:
        return jsonify({"error": f"unknown timeframe {timeframe}"}), 400
    if not ensure_symbol(symbol):
        return jsonify({"error": f"symbol {symbol} not found on this broker"}), 404

    count = int(request.args.get("count", 500))
    rates = mt5.copy_rates_from_pos(symbol, TF_MAP[timeframe], 0, count)
    if rates is None or len(rates) == 0:
        return jsonify({"error": "no data returned from MT5"}), 500

    df = pd.DataFrame(rates)
    ind = calc_indicators(
        df,
        ema_fast=int(request.args.get("ema_fast", 20)),
        ema_slow=int(request.args.get("ema_slow", 50)),
        rsi_period=int(request.args.get("rsi_period", 14)),
        macd_fast=int(request.args.get("macd_fast", 12)),
        macd_slow=int(request.args.get("macd_slow", 26)),
        macd_signal=int(request.args.get("macd_signal", 9)),
        bb_period=int(request.args.get("bb_period", 20)),
        bb_std=float(request.args.get("bb_std", 2.0)),
        cci_period=int(request.args.get("cci_period", 20)),
        stoch_k=int(request.args.get("stoch_k", 14)),
        stoch_slowing=int(request.args.get("stoch_slowing", 3)),
        stoch_d=int(request.args.get("stoch_d", 3)),
        mom_period=int(request.args.get("mom_period", 10)),
        smi_period=int(request.args.get("smi_period", 10)),
        smi_smooth1=int(request.args.get("smi_smooth1", 3)),
        smi_smooth2=int(request.args.get("smi_smooth2", 3)),
        smi_signal_period=int(request.args.get("smi_signal_period", 3)),
    )

    result = {}
    for name, series in ind.items():
        points = [
            {"time": int(t), "value": float(v)}
            for t, v in zip(df["time"], series)
            if not pd.isna(v)
        ]
        result[name] = points

    return jsonify(result)


@app.route("/server_time")
def server_time():
    """
    MT5 candle timestamps are BROKER SERVER time (epoch-style numbers that are
    NOT UTC). The dashboard's Pine-style session boxes / US-open markers need
    the offset between server time and real UTC to land on the right bars.

    We take the freshest tick across the configured symbols (BTC ticks 24/7, so
    this still works at the weekend) and compare it with the PC's UTC clock,
    rounded to the nearest 30 minutes. Returns e.g. 7200 for GMT+2 / 10800 for GMT+3.
    """
    best = None
    for s in DEFAULT_SYMBOLS:
        if not ensure_symbol(s):
            continue
        tick = mt5.symbol_info_tick(s)
        if tick is not None and (best is None or tick.time > best.time):
            best = tick
    if best is None:
        return jsonify({"error": "no tick data"}), 500
    raw = best.time - time.time()
    offset = int(round(raw / 1800.0)) * 1800
    return jsonify({
        "server_offset_seconds": offset,
        "server_offset_hours": offset / 3600.0,
        "tick_age_hint_seconds": round(abs(raw - offset)),
    })


@app.route("/fib_levels/<symbol>")
def fib_levels(symbol):
    """
    Auto-fib levels from the LAST COMPLETED 1H, 4H and 1D candles (server-side twin of the
    dashboard's Auto Fib). Level = low + (high - low) * ratio.
    Query params: a (default 0.5), b (default 0.68).
    Handy for checking the dashboard, or for an EA / auto-trader that wants the same levels.
    """
    if not ensure_symbol(symbol):
        return jsonify({"error": f"symbol {symbol} not found on this broker"}), 404
    try:
        a = float(request.args.get("a", 0.5))
        b = float(request.args.get("b", 0.68))
    except ValueError:
        return jsonify({"error": "a and b must be numbers"}), 400

    out = {}
    for tag, tf_key, secs in (("1H", "H1", 3600), ("4H", "H4", 14400), ("1D", "D1", 86400)):
        # start_pos=1 skips the still-forming candle -> the last COMPLETED one
        rates = mt5.copy_rates_from_pos(symbol, TF_MAP[tf_key], 1, 1)
        if rates is None or len(rates) == 0:
            out[tag] = {"error": "no data returned from MT5"}
            continue
        r = rates[0]
        hi, lo = float(r["high"]), float(r["low"])
        rng = hi - lo
        out[tag] = {
            "candle_time": int(r["time"]),          # broker server time (candle open)
            "next_close_time": int(r["time"]) + 2 * secs,
            "high": hi,
            "low": lo,
            "level_a": {"ratio": a, "price": lo + rng * a},
            "level_b": {"ratio": b, "price": lo + rng * b},
        }
    return jsonify(out)


@app.route("/tick/<symbol>")
def get_tick(symbol):
    if not ensure_symbol(symbol):
        return jsonify({"error": f"symbol {symbol} not found on this broker"}), 404
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return jsonify({"error": "no tick data"}), 500
    return jsonify(
        {
            "time": int(tick.time),
            "bid": tick.bid,
            "ask": tick.ask,
            "spread": round(tick.ask - tick.bid, 5),
        }
    )


@app.route("/account")
def get_account():
    acc = mt5.account_info()
    if acc is None:
        return jsonify({"error": "no account info"}), 500
    return jsonify(
        {
            "balance": acc.balance,
            "equity": acc.equity,
            "margin": acc.margin,
            "free_margin": acc.margin_free,
            "profit": acc.profit,
            "currency": acc.currency,
            "server": acc.server,
        }
    )


@app.route("/positions")
def get_positions():
    positions = mt5.positions_get()
    if positions is None:
        return jsonify([])
    return jsonify(
        [
            {
                "ticket": p.ticket,
                "symbol": p.symbol,
                "type": "BUY" if p.type == 0 else "SELL",
                "volume": p.volume,
                "price_open": p.price_open,
                "price_current": p.price_current,
                "profit": p.profit,
                "sl": p.sl,
                "tp": p.tp,
                "auto": p.magic == AUTO_TRADE_MAGIC,
            }
            for p in positions
        ]
    )


# ---------------------------------------------------------------------------
# Auto-trading endpoints, used by the dashboard's "Auto Trading" toggle.
#
# SL and TP are both sent with the order (the 30M-Bollinger signal engine knows
# its SL and its TP - the 30M middle band - at entry), so MT5 manages the exit.
# /positions flags bot-placed trades with "auto": true so the dashboard can keep
# to one auto position per symbol.
# ---------------------------------------------------------------------------
AUTO_TRADE_MAGIC = 990011  # tags every bot-placed order so it's easy to spot in MT5 history


@app.route("/order", methods=["POST"])
def place_order():
    data = request.get_json(force=True) or {}
    symbol = data.get("symbol")
    side = data.get("side")  # "BUY" or "SELL"
    volume = float(data.get("volume", 0.1))
    sl = data.get("sl")  # optional price level
    tp = data.get("tp")  # optional price level
    comment = str(data.get("comment", "AutoSignal"))[:30]  # MT5 truncates long comments anyway
    try:
        magic = int(data.get("magic", AUTO_TRADE_MAGIC))  # manual chart trades send their own magic
    except (TypeError, ValueError):
        magic = AUTO_TRADE_MAGIC

    if side not in ("BUY", "SELL"):
        return jsonify({"error": "side must be 'BUY' or 'SELL'"}), 400
    if not ensure_symbol(symbol):
        return jsonify({"error": f"symbol {symbol} not found on this broker"}), 404

    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return jsonify({"error": "no tick data"}), 500

    order_type = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
    price = tick.ask if side == "BUY" else tick.bid

    order_request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": order_type,
        "price": price,
        "deviation": 20,
        "magic": magic,
        "comment": comment,
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    if sl is not None:
        try:
            order_request["sl"] = float(sl)
        except (TypeError, ValueError):
            pass
    if tp is not None:
        try:
            order_request["tp"] = float(tp)
        except (TypeError, ValueError):
            pass

    # brokers differ in which fill mode they accept - try IOC, then FOK, then RETURN
    result = None
    for fill in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
        order_request["type_filling"] = fill
        result = mt5.order_send(order_request)
        if result is None or result.retcode != mt5.TRADE_RETCODE_INVALID_FILL:
            break
    if result is None:
        return jsonify({"error": "order_send returned None", "last_error": mt5.last_error()}), 500
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        return jsonify({
            "error": "order rejected",
            "retcode": result.retcode,
            "comment": result.comment,
        }), 400

    return jsonify({
        "ticket": result.order,
        "deal": result.deal,
        "price": result.price,
        "volume": result.volume,
        "side": side,
        "symbol": symbol,
    })


@app.route("/close_position/<int:ticket>", methods=["POST"])
def close_position(ticket):
    positions = mt5.positions_get(ticket=ticket)
    if not positions:
        return jsonify({"error": f"position {ticket} not found (already closed?)"}), 404
    pos = positions[0]
    symbol = pos.symbol
    volume = pos.volume
    is_buy = pos.type == mt5.POSITION_TYPE_BUY

    if not ensure_symbol(symbol):
        return jsonify({"error": f"symbol {symbol} not found"}), 404
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return jsonify({"error": "no tick data"}), 500

    close_type = mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY
    price = tick.bid if is_buy else tick.ask

    close_request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": symbol,
        "volume": volume,
        "type": close_type,
        "position": ticket,
        "price": price,
        "deviation": 20,
        "magic": AUTO_TRADE_MAGIC,
        "comment": "AutoTP-close",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    result = mt5.order_send(close_request)
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        return jsonify({
            "error": "close failed",
            "retcode": getattr(result, "retcode", None),
            "comment": getattr(result, "comment", None),
        }), 400

    return jsonify({"closed": True, "ticket": ticket, "price": result.price})


if __name__ == "__main__":
    if not mt5.initialize():
        print("MT5 initialize() failed:", mt5.last_error())
        print("Make sure the MT5 terminal is open and logged in on this machine.")
        raise SystemExit(1)

    acc = mt5.account_info()
    if acc:
        print(f"Connected to MT5 — account {acc.login} on {acc.server}")
    else:
        print("Connected to MT5 terminal, but no account info (are you logged in?)")

    print("Starting bridge on http://localhost:5000")
    try:
        app.run(host="0.0.0.0", port=5000, debug=False)
    finally:
        mt5.shutdown()

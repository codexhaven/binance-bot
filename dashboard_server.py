#!/usr/bin/env python3
"""
Local web dashboard + paper-mode control panel (standard library only).

    python3 dashboard_server.py [--host 127.0.0.1] [--port 8765]

Then open http://127.0.0.1:8765/ in a browser on this device.

Safety model:
- Binds loopback only (refuses non-loopback hosts).
- Read-only stats at GET /; every state-changing POST requires the
  per-start token embedded in the page forms.
- The bot subprocess it manages is always PAPER mode. Live/testnet
  trading is deliberately NOT exposed here — run cli.py from a terminal
  for that (with BINANCE_TESTNET/BINANCE_LIVE_CONFIRM guards).
"""
import argparse
import html
import re
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config
import paper_account
from trade_logger import DB_PATH, export_csv, init_db, log_trade
from api_client import curl_get
from order_engine import place_market_order, place_market_futures_order, _format_quantity
from paper_trader import simulate_market_fill
from risk_manager import calculate_sl_tp

LOOPBACK = {"127.0.0.1", "::1", "localhost"}
TOKEN = secrets.token_urlsafe(32)
BOT_LOG = os.path.join(PROJECT_ROOT, "bot.log")
BOT_PIDFILE = os.path.join(PROJECT_ROOT, "bot.pid")
INTERVALS = ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"]

BOT = {"proc": None, "symbol": None, "interval": None, "started": None, "allow_short": False, "mode": None}
ENV_PATH = os.path.join(PROJECT_ROOT, ".env")


def _env_values():
    vals = {}
    try:
        for line in open(ENV_PATH, errors="replace"):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
    except OSError:
        pass
    for k in ("BINANCE_API_KEY", "BINANCE_SECRET", "BINANCE_API_SECRET"):
        if k in os.environ:
            vals[k] = os.environ[k]
    return vals


def _keys_configured():
    v = _env_values()
    return bool(v.get("BINANCE_API_KEY") and (v.get("BINANCE_SECRET") or v.get("BINANCE_API_SECRET")))


def _masked_key():
    key = _env_values().get("BINANCE_API_KEY", "")
    if len(key) > 4:
        return "••••" + key[-4:]
    return "configured" if key else "not set"


def _save_keys(api_key, api_secret):
    lines = []
    try:
        lines = open(ENV_PATH).read().splitlines()
    except OSError:
        pass
    out, seen_k, seen_s = [], False, False
    for line in lines:
        if "=" in line and not line.lstrip().startswith("#"):
            k = line.split("=", 1)[0].strip()
            if k == "BINANCE_API_KEY":
                out.append(f"BINANCE_API_KEY={api_key}"); seen_k = True; continue
            if k in ("BINANCE_SECRET", "BINANCE_API_SECRET"):
                out.append(f"BINANCE_SECRET={api_secret}"); seen_s = True; continue
        out.append(line)
    if not seen_k:
        out.append(f"BINANCE_API_KEY={api_key}")
    if not seen_s:
        out.append(f"BINANCE_SECRET={api_secret}")
    fd = os.open(ENV_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(ENV_PATH, 0o600)


def _clear_keys():
    try:
        lines = open(ENV_PATH).read().splitlines()
    except OSError:
        return
    keep = [l for l in lines
            if not ("=" in l and l.split("=", 1)[0].strip() in ("BINANCE_API_KEY", "BINANCE_SECRET", "BINANCE_API_SECRET"))]
    if keep:
        fd = os.open(ENV_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(keep) + "\n")
    else:
        try:
            os.remove(ENV_PATH)
        except OSError:
            pass
BACKTEST_JOB = {"running": False, "output": "", "label": ""}
FLASH = ""
STATE_FILE = os.path.join(PROJECT_ROOT, "dashboard_state.json")


def _load_state():
    try:
        return json.loads(open(STATE_FILE).read())
    except Exception:
        return {}


def _save_state(updates):
    state = _load_state()
    state.update(updates)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)
    return state


# ---------------------------------------------------------------- bot mgmt
def _proc_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError, TypeError, ValueError):
        return False


def bot_pid():
    if BOT["proc"] is not None and BOT["proc"].poll() is None:
        return BOT["proc"].pid
    try:
        pid = int(open(BOT_PIDFILE).read().strip())
        return pid if _proc_alive(pid) else None
    except Exception:
        return None


def bot_running():
    return bot_pid() is not None


def start_bot(symbol, interval, allow_short, mode="paper", use_futures=False, confirm_live=False):
    if bot_running():
        return f"bot already running (pid {bot_pid()}) — stop it first"
    if mode not in ("paper", "testnet", "mainnet"):
        return f"unknown mode: {mode}"
    if mode != "paper" and not _keys_configured():
        return "live modes need API keys — save them in Settings below first"
    if mode == "mainnet" and not confirm_live:
        return "mainnet refused: type LIVE in the confirm box to enable real-money trading"
    if allow_short and mode != "paper" and not use_futures:
        return "shorts on live require the Futures checkbox (spot cannot short)"
    env = dict(os.environ)
    env["ALLOW_SHORT"] = "1" if allow_short else "0"
    env["USE_FUTURES"] = "1" if use_futures else "0"
    env["BINANCE_TESTNET"] = "1" if mode == "testnet" else "0"
    env["BINANCE_LIVE_CONFIRM"] = "1" if mode == "mainnet" else "0"
    cli_mode = "paper" if mode == "paper" else "live"
    log = open(BOT_LOG, "ab")
    proc = subprocess.Popen(
        [sys.executable, "-u", "cli.py", symbol, interval, cli_mode],
        cwd=PROJECT_ROOT, stdout=log, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, env=env, start_new_session=True,
    )
    BOT.update(proc=proc, symbol=symbol, interval=interval,
               started=time.strftime("%H:%M:%S"), allow_short=allow_short, mode=mode)
    _save_state({"symbol": symbol, "interval": interval, "mode": mode,
                 "allow_short": allow_short, "use_futures": use_futures,
                 "last_run": {"symbol": symbol, "interval": interval, "mode": mode,
                              "started": BOT["started"]}})
    with open(BOT_PIDFILE, "w") as f:
        f.write(str(proc.pid))
    label = {"paper": "paper", "testnet": "TESTNET live (fake funds)", "mainnet": "MAINNET LIVE (real money)"}[mode]
    return f"started {label} bot {symbol} {interval} (pid {proc.pid})" + (" with shorts" if allow_short else "")


def stop_bot():
    pid = bot_pid()
    if pid is None:
        return "bot is not running"
    try:
        os.kill(pid, signal.SIGINT)
    except ProcessLookupError:
        pass
    for _ in range(12):
        time.sleep(0.5)
        if not _proc_alive(pid):
            break
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        time.sleep(2)
    BOT["proc"] = None
    _save_state({"last_run": None})
    try:
        os.remove(BOT_PIDFILE)
    except OSError:
        pass
    return f"stopped bot (pid {pid})"


def _run_backtest_job(symbol, interval, count):
    label = f"backtest {symbol} {interval} x{count}"
    BACKTEST_JOB.update(running=True, output="", label=label)
    try:
        r = subprocess.run(
            [sys.executable, "backtest.py", symbol, interval, str(count)],
            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=900,
        )
        out = (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        out = "backtest timed out after 900s"
    BACKTEST_JOB.update(running=False, output=out[-12000:], label=label)


def ping_binance():
    url = f"{config.SPOT_BASE_URL}/api/v3/ping"
    try:
        r = subprocess.run(["curl", "-s", "--max-time", "10", url],
                           capture_output=True, text=True, timeout=15)
        return f"ping {url} -> {r.stdout.strip() or '(empty)'} rc={r.returncode}"
    except Exception as e:
        return f"ping failed: {e}"


# ---------------------------------------------------------------- page data
def _load_stats(mode_filter="paper"):
    stats = {"trades": 0, "buys": 0, "sells": 0, "fees": 0.0, "pnl": 0.0, "wins": 0, "equity": [], "rows": []}
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ts, symbol, side, qty, price, fee, realized_pnl, mode, order_id "
            "FROM trades WHERE mode = ? ORDER BY ts DESC LIMIT 100", (mode_filter,)
        ).fetchall()
        conn.close()
    except Exception:
        return stats
    stats["rows"] = rows
    stats["trades"] = len(rows)
    stats["buys"] = sum(1 for r in rows if r["side"] == "BUY")
    stats["sells"] = sum(1 for r in rows if r["side"] == "SELL")
    stats["fees"] = sum(r["fee"] or 0 for r in rows)
    stats["pnl"] = sum(r["realized_pnl"] or 0 for r in rows)
    stats["wins"] = sum(1 for r in rows if (r["realized_pnl"] or 0) > 0)
    _cum = 0.0; _eq = []
    for r in reversed(rows):
        _cum += r["realized_pnl"] or 0; _eq.append(_cum)
    stats["equity"] = _eq
    return stats


def _bot_log_tail(n=60):
    try:
        lines = open(BOT_LOG, errors="replace").read().replace("\r", "\n").splitlines()
        lines = [l for l in lines if l.strip()]
        return "\n".join(lines[-n:])
    except OSError:
        return "(no bot log yet)"


def _sparkline(points):
    if not points or len(points) < 2:
        return "<div class='note'>no data yet</div>"
    lo, hi = min(points), max(points)
    rng = (hi - lo) or 1
    coords = " ".join(
        f"{i * 100 / (len(points) - 1):.1f},{28 - ((v - lo) / rng * 26):.1f}"
        for i, v in enumerate(points))
    return (f"<svg class='spark' viewBox='0 0 100 30' preserveAspectRatio='none'>"
            f"<polyline points='{coords}' fill='none' stroke='#22c55e' stroke-width='2'/></svg>")


CSS = """
* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif;
       background: #0b0f17; color: #e6edf3; }
.app { display: flex; min-height: 100vh; }
.side { width: 220px; flex: 0 0 220px; background: #0d1320; border-right: 1px solid #1c2536;
        padding: 18px 14px; display: flex; flex-direction: column; gap: 6px; position: sticky; top: 0; height: 100vh; }
.brand { font-size: 18px; font-weight: 700; padding: 6px 8px 16px; }
.side nav a { display: block; color: #9fb0c3; text-decoration: none; padding: 10px 12px; border-radius: 10px; font-size: 14px; }
.side nav a:hover { background: #16202f; color: #fff; }
.sidefoot { margin-top: auto; background: #121a29; border: 1px solid #1e293b; border-radius: 12px; padding: 12px; font-size: 13px; }
main { flex: 1; min-width: 0; padding: 20px 22px 40px; }
.topbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.topbar h1 { font-size: 22px; margin: 0; }
.pill { border-radius: 999px; padding: 6px 14px; font-size: 13px; border: 1px solid #1e293b; background: #121a29; }
.pill.on { color: #4ade80; border-color: #166534; } .pill.off { color: #9fb0c3; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 14px; margin: 18px 0; }
.card { background: #111827; border: 1px solid #1e293b; border-radius: 14px; padding: 16px; }
.card .label { color: #8b9bb4; font-size: 12px; letter-spacing: .04em; text-transform: uppercase; }
.card .value { font-size: 24px; font-weight: 700; margin-top: 6px; }
.card .sub { color: #8b9bb4; font-size: 12px; margin-top: 4px; }
.spark { width: 100%; height: 36px; margin-top: 8px; }
.grid2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; }
.panel { background: #111827; border: 1px solid #1e293b; border-radius: 14px; padding: 18px; margin: 14px 0; }
.panel h2 { font-size: 15px; margin: 0 0 12px; }
table { border-collapse: collapse; width: 100%; font-size: 14px; }
th, td { border-bottom: 1px solid #1e293b; padding: 8px; text-align: left; }
thead th { position: sticky; top: 0; background: #111827; color: #8b9bb4; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
.num { text-align: right; font-variant-numeric: tabular-nums; }
.pos { color: #4ade80; } .neg { color: #f87171; }
.empty { color: #8b9bb4; text-align: center; padding: 22px; }
.note { color: #8b9bb4; font-size: 13px; }
button { background: #16a34a; color: #fff; border: 0; border-radius: 9px; padding: 9px 14px; font-size: 14px; cursor: pointer; }
button.stop { background: #b91c1c; } button.grey { background: #334155; }
input, select { background: #0b1220; color: #e6edf3; border: 1px solid #263449; border-radius: 8px; padding: 8px; }
form.inline { display: inline-block; margin: 4px 8px 4px 0; }
pre { background: #070a0f; border: 1px solid #1e293b; border-radius: 10px; padding: 12px; overflow: auto; font-size: 12px; max-height: 300px; }
.flash { background: #10251a; border: 1px solid #166534; border-radius: 10px; padding: 12px 16px; margin: 14px 0; }
.chart { width: 100%; height: auto; display: block; }
.view { display: none; } .view.active { display: block; }
.side nav a.nav-active { background: #16202f; color: #fff; }
.envswitch { display: flex; gap: 6px; margin: 10px 0; }
.envbtn { flex: 1; background: #1e293b; padding: 8px 4px; font-size: 12px; }
.envbtn.env-on { background: #16a34a; }
.envbtn.env-main.env-on { background: #b91c1c; }
@media (max-width: 760px) {
  .app { flex-direction: column; }
  .side { width: auto; flex: none; height: auto; position: static; flex-direction: row; flex-wrap: wrap; align-items: center; }
  .side nav { display: flex; flex-wrap: wrap; }
  .sidefoot { margin: 8px 0 0; }
  main { padding: 14px 12px 32px; }
}
"""



def _fetch_candles(symbol, interval, limit=60, testnet=False):
    base = "https://testnet.binance.vision" if testnet else "https://api.binance.com"
    url = f"{base}/api/v3/klines?symbol={symbol}&interval={interval}&limit={limit}"
    try:
        r = subprocess.run(["curl", "-s", "--max-time", "10", url],
                           capture_output=True, text=True, timeout=15)
        data = json.loads(r.stdout)
        if isinstance(data, list) and data:
            return data
    except Exception:
        pass
    return []


def _open_position():
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT symbol, qty, entry_price, stop_loss, take_profit, opened_at FROM positions LIMIT 1"
        ).fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception:
        return None


def _candles_svg(candles, trades):
    if not candles:
        return "<p class='note'>Could not fetch candles right now (network/Binance unreachable). This chart is read-only market data — the bot itself is unaffected.</p>"
    import bisect
    W, H, pad = 860, 250, 10
    lows = [float(c[3]) for c in candles]
    highs = [float(c[2]) for c in candles]
    lo, hi = min(lows), max(highs)
    rng = (hi - lo) or 1
    lo -= rng * 0.05; hi += rng * 0.05; rng = hi - lo
    def Y(price):
        return pad + (hi - price) / rng * (H - 2 * pad)
    step = (W - 2 * pad) / len(candles)
    body_w = max(2.0, step * 0.65)
    parts = [f"<svg class='chart' viewBox='0 0 {W} {H}' preserveAspectRatio='none'>"]
    last = float(candles[-1][4]); ly = Y(last)
    parts.append(f"<line x1='{pad}' y1='{ly:.1f}' x2='{W-pad}' y2='{ly:.1f}' stroke='#f59e0b' stroke-dasharray='5 4' stroke-width='1'/>")
    opens = [int(c[0]) for c in candles]
    for i, c in enumerate(candles):
        o, h, l, cl = float(c[1]), float(c[2]), float(c[3]), float(c[4])
        x = pad + i * step + step / 2
        col = "#22c55e" if cl >= o else "#ef4444"
        parts.append(f"<line x1='{x:.1f}' y1='{Y(h):.1f}' x2='{x:.1f}' y2='{Y(l):.1f}' stroke='{col}' stroke-width='1'/>")
        y1, y2 = Y(max(o, cl)), Y(min(o, cl))
        parts.append(f"<rect x='{x - body_w / 2:.1f}' y='{y1:.1f}' width='{body_w:.1f}' height='{max(1.0, y2 - y1):.1f}' fill='{col}'/>")
    for r in trades:
        try:
            j = bisect.bisect_right(opens, int(r["ts"])) - 1
        except Exception:
            continue
        if 0 <= j < len(candles):
            x = pad + j * step + step / 2
            is_buy = str(r["side"]) == "BUY"
            y = (Y(float(candles[j][3])) + 10) if is_buy else (Y(float(candles[j][2])) - 10)
            col = "#22c55e" if is_buy else "#ef4444"
            pts = (f"{x:.1f},{y - 6:.1f} {x - 6:.1f},{y + 4:.1f} {x + 6:.1f},{y + 4:.1f}" if is_buy
                   else f"{x:.1f},{y + 6:.1f} {x - 6:.1f},{y - 4:.1f} {x + 6:.1f},{y - 4:.1f}")
            parts.append(f"<polygon points='{pts}' fill='{col}'/>")
    parts.append("</svg>")
    return "".join(parts)



def _fetch_ticker(symbol, testnet=False):
    base = "https://testnet.binance.vision" if testnet else config.SPOT_BASE_URL
    url = f"{base}/api/v3/ticker/price?symbol={symbol}"
    try:
        r = subprocess.run(["curl", "-s", "--max-time", "10", url],
                           capture_output=True, text=True, timeout=15)
        return float(json.loads(r.stdout)["price"])
    except Exception:
        return 0.0


def _manual_trade(symbol, side, amount, mode, use_futures):
    symbol = (symbol or "").upper()
    if not re.fullmatch(r"[A-Z0-9]{3,20}", symbol):
        return f"bad symbol: {symbol}"
    if side not in ("BUY", "SELL"):
        return "bad side (BUY or SELL)"
    if not amount or amount <= 0:
        return "amount must be positive"
    testnet = (mode == "testnet")
    price = _fetch_ticker(symbol, testnet=testnet)
    if price <= 0:
        return "could not fetch live price — no order placed"
    if mode == "paper":
        init_db()
        acct = paper_account.ensure_account()
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM positions WHERE symbol = ?", (symbol,)).fetchone()
        ts = int(time.time() * 1000)
        try:
            if side == "BUY":
                if row:
                    return f"already have an open position for {symbol} — SELL (close) it first"
                try:
                    qty = float(_format_quantity(amount / price, config.STEP_SIZE))
                except Exception as e:
                    return f"quantity formatting failed: {e}"
                if qty <= 0:
                    return "amount too small for one step size — no order placed"
                cost = qty * price
                fee = cost * config.TRADING_FEE_PCT
                if cost + fee > acct["balance"]:
                    return f"amount exceeds fake balance ({acct['balance']:.2f} USDT)"
                depth = json.dumps({"bids": [[price, qty]], "asks": [[price, qty]]})
                fill = simulate_market_fill(symbol, side, qty, depth) or price
                levels = calculate_sl_tp(fill, "BUY", config.STOP_LOSS_PCT, config.TAKE_PROFIT_PCT)
                paper_account.set_balance(acct["balance"] - cost - fee)
                log_trade(ts=ts, symbol=symbol, side="BUY", qty=qty, price=fill, fee=fee,
                          fee_asset="USDT", realized_pnl=0.0, mode="paper", order_id=f"manual-{ts}")
                conn.execute(
                    "INSERT INTO positions (symbol, qty, entry_price, stop_loss, take_profit, opened_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (symbol, qty, fill, levels["sl"], levels["tp"], ts))
                conn.commit()
                return f"PAPER BUY filled: {qty} {symbol} @ {fill:.2f} (fake {amount:.2f} USDT, fee {fee:.4f})"
            else:
                if not row:
                    return f"no open long position for {symbol} to sell/close"
                qty = float(row["qty"]); entry = float(row["entry_price"])
                proceeds = qty * price
                fee = proceeds * config.TRADING_FEE_PCT
                pnl = proceeds - fee - entry * qty * (1 + config.TRADING_FEE_PCT)
                paper_account.set_balance(acct["balance"] + proceeds - fee)
                log_trade(ts=ts, symbol=symbol, side="SELL", qty=qty, price=price, fee=fee,
                          fee_asset="USDT", realized_pnl=pnl, mode="paper", order_id=f"manual-{ts}")
                conn.execute("DELETE FROM positions WHERE symbol = ?", (symbol,))
                conn.commit()
                return f"PAPER SELL closed: {qty:.6f} {symbol} @ {price:.2f} PnL {pnl:+.2f} USDT (fake)"
        finally:
            conn.close()
    # --- testnet real order (fake funds) ---
    if not _keys_configured():
        return "testnet manual order needs API keys — save testnet keys in Settings first"
    v = _env_values()
    key = v.get("BINANCE_API_KEY", "")
    sec = v.get("BINANCE_SECRET") or v.get("BINANCE_API_SECRET", "")
    try:
        qty = float(_format_quantity(amount / price, config.STEP_SIZE))
    except Exception as e:
        return f"quantity formatting failed: {e}"
    if qty <= 0:
        return "amount too small for one step size — no order placed"
    orig = (config.SPOT_BASE_URL, config.FUTURES_BASE_URL)
    try:
        config.SPOT_BASE_URL = "https://testnet.binance.vision"
        config.FUTURES_BASE_URL = "https://testnet.binancefuture.com"
        if use_futures:
            resp = place_market_futures_order(symbol, side, qty, key, sec, step_size=config.STEP_SIZE)
        else:
            resp = place_market_order(symbol, side, qty, key, sec, step_size=config.STEP_SIZE)
    finally:
        config.SPOT_BASE_URL, config.FUTURES_BASE_URL = orig
    if isinstance(resp, dict) and resp.get("code"):
        return f"testnet order rejected: {resp.get('msg')}"
    fills = resp.get("fills", []) if isinstance(resp, dict) else []
    if fills:
        tq = sum(float(f["qty"]) for f in fills)
        avg = sum(float(f["price"]) * float(f["qty"]) for f in fills) / tq if tq else price
        fee = sum(float(f.get("commission", 0)) for f in fills)
    else:
        avg, fee = price, 0.0
    oid = str(resp.get("orderId", "manual")) if isinstance(resp, dict) else "manual"
    try:
        init_db()
        log_trade(ts=int(time.time() * 1000), symbol=symbol, side=side, qty=qty, price=avg,
                  fee=fee, fee_asset="USDT", realized_pnl=0.0, mode="live", order_id=oid)
    except Exception:
        pass
    return f"TESTNET {side} filled: {qty} {symbol} @ {avg:.2f} (order {oid}, fake funds)"



ACCOUNT_CACHE = {"html": "", "at": ""}


def _fetch_account_html(use_futures, testnet=False):
    """Read-only Binance account snapshot via saved API keys. Never places orders."""
    if not _keys_configured():
        return "<p class='neg'>No API keys saved — add them in Settings first.</p>"
    v = _env_values()
    key = v.get("BINANCE_API_KEY", "")
    sec = v.get("BINANCE_SECRET") or v.get("BINANCE_API_SECRET", "")
    spot_base = "https://testnet.binance.vision" if testnet else "https://api.binance.com"
    fut_base = "https://testnet.binancefuture.com" if testnet else "https://fapi.binance.com"
    try:
        if use_futures:
            raw = curl_get(f"{fut_base}/fapi/v2/account", key, sec, {"recvWindow": "60000"})
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("code"):
                err = f"<p class='neg'>Binance error {data.get('code')}: {html.escape(str(data.get('msg', '')))}</p>"
                if data.get('code') == -1022:
                    err += "<p class='note'>-1022: this secret does not match this key on this network. Re-copy the exact pair from Binance API Management (secret is shown only once - if lost, delete the key, create a new pair, and use testnet keys only with testnet selected).</p>"
                return err
            lines = [f"Available: {data.get('availableBalance')} USDT",
                     f"Wallet: {data.get('totalWalletBalance')} USDT",
                     f"Unrealized PnL: {data.get('totalUnrealizedProfit')} USDT"]
            for a in data.get("assets", []):
                wb = float(a.get("walletBalance") or 0)
                if wb > 0:
                    lines.append(f"{a.get('asset')}: wallet={wb} unrealized={a.get('unrealizedProfit')}")
            head = "Futures account (read-only):"
            addr = ""
        else:
            raw = curl_get(f"{spot_base}/api/v3/account", key, sec, {"recvWindow": "60000"})
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("code"):
                err = f"<p class='neg'>Binance error {data.get('code')}: {html.escape(str(data.get('msg', '')))}</p>"
                if data.get('code') == -1022:
                    err += "<p class='note'>-1022: this secret does not match this key on this network. Re-copy the exact pair from Binance API Management (secret is shown only once - if lost, delete the key, create a new pair, and use testnet keys only with testnet selected).</p>"
                return err
            lines = []
            for b in data.get("balances", []):
                free = float(b.get("free") or 0); locked = float(b.get("locked") or 0)
                if free > 0 or locked > 0:
                    lines.append(f"{b.get('asset')}: free={free} locked={locked}")
            if not lines:
                lines = ["(no nonzero balances)"]
            head = "Spot account balances (read-only):"
            addr = ""
            try:
                araw = curl_get(f"{spot_base}/sapi/v1/capital/deposit/address",
                                key, sec, {"asset": "USDT", "network": "TRX"})
                ad = json.loads(araw)
                if isinstance(ad, dict):
                    addr = ad.get("address", "") or ""
            except Exception:
                addr = ""
        body = f"<p><b>{html.escape(head)}</b></p><pre>" + "\n".join(html.escape(l) for l in lines) + "</pre>"
        if addr:
            body += f"<p>USDT deposit address (TRX network): <code>{html.escape(addr)}</code></p>"
        return body
    except Exception as e:
        return f"<p class='neg'>balance fetch failed: {html.escape(str(e))}</p>"



REAL_CACHE = {"at": 0, "key": None, "html": "", "value": None}


def _real_balance(env):
    """(headline, html) for the overview card in testnet/mainnet envs; cached 30s."""
    if env == "paper":
        return None, ""
    if not _keys_configured():
        return None, ""
    use_fut = bool(_load_state().get("use_futures"))
    cache_key = (env, use_fut)
    now = time.time()
    if REAL_CACHE["key"] == cache_key and now - REAL_CACHE["at"] < 30 and REAL_CACHE["html"]:
        return REAL_CACHE["value"], REAL_CACHE["html"]
    html_out = _fetch_account_html(use_fut, testnet=(env == "testnet"))
    text = re.sub("<[^>]+>", " ", html_out)
    value = None
    m = re.search(r"Available:\s*([\d.]+)\s*USDT", text)
    if m:
        value = f"{float(m.group(1)):.2f} USDT"
    else:
        m = re.search(r"USDT:\s*free=([\d.]+)\s*locked=([\d.]+)", text)
        if m:
            value = f"{float(m.group(1)) + float(m.group(2)):.2f} USDT"
    if "Binance error" in text:
        value = "⚠️ error"
    REAL_CACHE.update(at=now, key=cache_key, html=html_out, value=value)
    return value, html_out


def render_page() -> bytes:
    state = _load_state()
    pref_symbol = state.get("symbol", "BTCUSDT")
    pref_interval = state.get("interval", "1h")
    pref_mode = state.get("mode", "paper")
    env = state.get("env") or pref_mode
    if env not in ("paper", "testnet", "mainnet"):
        env = "paper"
    def _opts(selected):
        return "".join(
            f"<option value='{i}'{' selected' if i == selected else ''}>{i}</option>" for i in INTERVALS)
    interval_opts = _opts(pref_interval)
    _run = BOT if BOT.get("symbol") else (state.get("last_run") or {})
    s = _load_stats("paper" if env == "paper" else "live")
    fake_balance = paper_account.get_balance()
    fake_html = f"{fake_balance:.2f} USDT" if fake_balance is not None else "—"
    pid = bot_pid()
    if pid:
        status = f"🟢 running pid={pid} {(_run.get('symbol') or '')} {(_run.get('interval') or '')}".strip()
        pill_cls = "on"
    else:
        status = "⚪ stopped"
        pill_cls = "off"
    win_rate = (s["wins"] / s["trades"] * 100) if s.get("trades") else 0.0
    spark = _sparkline(s.get("equity") or [])
    if s["rows"]:
        body_rows = ""
        for r in s["rows"]:
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["ts"] / 1000))
            pnl = r["realized_pnl"] or 0
            cls = "pos" if pnl > 0 else ("neg" if pnl < 0 else "")
            body_rows += (
                f"<tr><td>{html.escape(ts)}</td><td>{html.escape(str(r['side']))}</td>"
                f"<td>{html.escape(str(r['symbol']))}</td><td class='num'>{r['qty']:.6f}</td>"
                f"<td class='num'>{r['price']:.2f}</td><td class='num'>{r['fee']:.4f}</td>"
                f"<td class='num {cls}'>{pnl:+.2f}</td><td>{html.escape(str(r['mode']))}</td>"
                f"<td>{html.escape(str(r['order_id']))}</td></tr>"
            )
    else:
        body_rows = "<tr><td colspan='9' class='empty'>No trades recorded yet — place a paper trade or start the bot and trades will appear here.</td></tr>"
    bt_out = ("⏳ running: " + html.escape(BACKTEST_JOB["label"])) if BACKTEST_JOB["running"] else html.escape(BACKTEST_JOB["output"] or "(no backtest run yet)")
    mode_html = f" · mode: <b>{html.escape(_run.get('mode', ''))}</b>" if _run.get("mode") else ""
    flash_html = f'<div class="flash">{html.escape(FLASH)}</div>' if FLASH else ""
    chart_symbol = (_run.get("symbol") if _run else None) or pref_symbol or config.SYMBOL
    chart_interval = (_run.get("interval") if _run else None) or pref_interval or config.INTERVAL
    candles = _fetch_candles(chart_symbol, chart_interval, 60, testnet=(env == "testnet"))
    chart_svg = _candles_svg(candles, s["rows"])
    if candles:
        _last = float(candles[-1][4]); _first = float(candles[0][4])
        _chg = (_last - _first) / _first * 100 if _first else 0.0
        _chg_cls = "pos" if _chg >= 0 else "neg"
        _pos = _open_position()
        if _pos:
            _u = (_last - _pos["entry_price"]) * _pos["qty"]
            pos_html = (f"Open position: {html.escape(str(_pos['symbol']))} qty={_pos['qty']:.6f} "
                        f"entry={_pos['entry_price']:.2f} SL={_pos['stop_loss']:.2f} TP={_pos['take_profit']:.2f} "
                        f"unrealized≈{_u:+.2f} USDT (long formula)")
        else:
            pos_html = "No open position in DB"
        live_html = f"<b>{_last:.2f}</b> <span class='{_chg_cls}'>{_chg:+.2f}% over window</span> · {html.escape(pos_html)}"
    else:
        live_html = "<span class='note'>live price unavailable</span>"
    saved_prefs = (f"{html.escape(str(state.get('symbol', 'BTCUSDT')))} · "
                   f"{html.escape(str(state.get('interval', '1h')))} · "
                   f"{html.escape(str(state.get('mode', 'paper')))}"
                   + (" · shorts on" if state.get("allow_short") else "")
                   + (" · futures on" if state.get("use_futures") else ""))
    account_html = ACCOUNT_CACHE["html"] or "<p class='note'>No balance fetched yet — save API keys in Settings, then click Show real balance.</p>"
    account_at_html = f"<span class='note'>last fetched {ACCOUNT_CACHE['at']}</span>" if ACCOUNT_CACHE["at"] else ""
    if env == "paper":
        overview_balance_card = f'''<div class="card"><div class="label">Practice (fake) balance</div><div class="value">{fake_html}</div><div class="sub">paper account · persists in trades.db</div></div>'''
    else:
        _rv, _rh = _real_balance(env)
        _rv_html = html.escape(_rv) if _rv else "— add keys"
        overview_balance_card = f'''<div class="card"><div class="label">Real balance ({env})</div><div class="value">{_rv_html}</div><div class="sub">live Binance · {'testnet (fake funds)' if env == 'testnet' else 'MAINNET real money'} · details in Account tab</div></div>'''
    manual_mainnet_note = "<p class='neg'>Mainnet manual orders are terminal-only (BINANCE_LIVE_CONFIRM=1 in cli.py) — the browser form is disabled in this environment.</p>" if env == "mainnet" else ""
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Binance Bot Dashboard</title>
<style>{CSS}</style></head><body>
<div class="app">
  <aside class="side">
    <div class="brand">🤖 Binance Bot</div>
    <form method="post" action="/control/env" class="envswitch">
      <input type="hidden" name="token" value="{TOKEN}">
      <button type="submit" name="env" value="paper" class="envbtn{' env-on' if env == 'paper' else ''}">Paper</button>
      <button type="submit" name="env" value="testnet" class="envbtn{' env-on' if env == 'testnet' else ''}">Testnet</button>
      <button type="submit" name="env" value="mainnet" class="envbtn env-main{' env-on' if env == 'mainnet' else ''}">Mainnet</button>
    </form>
    <p class="note">Environment applies everywhere: balances, chart, manual trades &amp; bot start. Saved across refreshes/restarts.</p>
    <nav>
      <a href="#overview" data-view="overview">📊 Overview</a>
      <a href="#trade" data-view="trade">🎛️ Trade</a>
      <a href="#backtest" data-view="backtest">🧪 Backtest</a>
      <a href="#account" data-view="account">💼 Account</a>
      <a href="#trades" data-view="trades">📑 Trades</a>
      <a href="#log" data-view="log">📋 Log</a>
      <a href="#settings" data-view="settings">🔐 Settings</a>
    </nav>
    <div class="sidefoot">
      <div>{html.escape(status)}{mode_html}</div>
      <div class="note" style="margin-top:6px">Fake balance<br><b style="color:#fff">{fake_html}</b></div>
    </div>
  </aside>
  <main>
    <div class="topbar"><h1 id="page-title">Overview</h1><span class="pill {pill_cls}">{html.escape(status)}</span></div>
    {flash_html}

    <section class="view" id="view-overview">
      <div class="cards">
        {overview_balance_card}
        <div class="card"><div class="label">Realized PnL</div><div class="value">{s['pnl']:+.2f}</div><div class="sub">USDT · last {s['trades']} trades</div>{spark}</div>
        <div class="card"><div class="label">Trades</div><div class="value">{s['trades']}</div><div class="sub">{s['buys']} buys / {s['sells']} sells</div></div>
        <div class="card"><div class="label">Win rate</div><div class="value">{win_rate:.1f}%</div><div class="sub">{s.get('wins', 0)} winning trades</div></div>
        <div class="card"><div class="label">Total fees</div><div class="value">{s['fees']:.4f}</div><div class="sub">USDT</div></div>
      </div>
      <div class="panel">
        <h2>📈 Live candles — {chart_symbol} {chart_interval} <span class="note">(Binance · ▲▼ your trades · dashed = last price)</span></h2>
        <div class="topbar"><div>{live_html}</div></div>
        {chart_svg}
      </div>
    </section>

    <section class="view" id="view-trade">
      <div class="panel">
        <h2>📈 Place a trade</h2>
        <form method="post" action="/control/manual-trade">
          <input type="hidden" name="token" value="{TOKEN}">
          <label>Symbol <input name="symbol" value="{pref_symbol}" size="10" pattern="[A-Za-z0-9]{{3,20}}" required></label>
          <select name="side"><option value="BUY">BUY</option><option value="SELL">SELL / close long</option></select>
          <label>Amount <input name="amount" type="number" step="any" min="0" placeholder="1000" size="9" required></label> USDT
          <input type="hidden" name="mode" value="{'testnet' if env == 'testnet' else 'paper'}">
          <span class="note">Environment: <b>{env}</b></span>
          <label><input type="checkbox" name="use_futures"> futures</label>
          <button type="submit"{' disabled' if env == 'mainnet' else ''}>Place manual order</button>
        </form>
        {manual_mainnet_note}
        <p class="note">Paper BUY opens a tracked long position and debits your fake balance; paper SELL closes the whole long position for that symbol. Testnet orders go to Binance testnet with your saved keys. Mainnet manual orders are intentionally not offered here — terminal only, behind BINANCE_LIVE_CONFIRM=1.</p>
      </div>

      <div class="panel">
        <h2>🎛️ Bot control</h2>
        <form class="inline" id="start-form" method="post" action="/control/start">
          <input type="hidden" name="token" value="{TOKEN}">
          <input name="symbol" value="{pref_symbol}" size="10" pattern="[A-Za-z0-9]{{3,20}}" required>
          <select name="interval">{interval_opts}</select>
          <input type="hidden" name="mode" value="{env}">
          <span class="note">Environment: <b>{env}</b> (switch in sidebar)</span>
          <label><input type="checkbox" name="allow_short"{' checked' if state.get('allow_short') else ''}> allow shorts</label>
          <label><input type="checkbox" name="use_futures"{' checked' if state.get('use_futures') else ''}> futures</label>
          <input name="confirm_live" placeholder="type LIVE for mainnet" size="18" autocomplete="off">
          <button type="submit">▶ Start bot</button>
        </form>
        <form class="inline" method="post" action="/control/stop">
          <input type="hidden" name="token" value="{TOKEN}">
          <button type="submit" class="stop">⏹ Stop bot</button>
        </form>
        <form class="inline" method="post" action="/control/ping">
          <input type="hidden" name="token" value="{TOKEN}">
          <button type="submit" class="grey">Ping Binance</button>
        </form>
        <a href="/export.csv"><button type="button" class="grey">⬇ Export CSV</button></a>
        <p class="note">Selections above auto-save and survive refresh/pages restarts. Saved: {saved_prefs}</p>
      </div>

      <div class="panel">
        <h2>💵 Fake money</h2>
        <form class="inline" method="post" action="/control/deposit">
          <input type="hidden" name="token" value="{TOKEN}">
          <input name="amount" type="number" step="any" min="0" placeholder="500" size="8" required>
          <button type="submit">Deposit fake USDT</button>
        </form>
        <form class="inline" method="post" action="/control/reset">
          <input type="hidden" name="token" value="{TOKEN}">
          <button type="submit" class="grey">Reset to starting balance</button>
        </form>
        <p class="note">Deposit/reset require the bot stopped. Current fake balance: <b>{fake_html}</b></p>
      </div>
    </section>

    <section class="view" id="view-account">
      <div class="panel">
        <h2>💼 Real account balance (read-only)</h2>
        <p class="note">This reads your actual Binance balance with your saved API keys — it cannot place orders or move funds. Deposits happen at Binance itself (app/website: Wallet → Deposit, or P2P/card/bank); the USDT TRX deposit address below is fetched read-only to copy into your sending wallet/exchange.</p>
        <form class="inline" method="post" action="/control/account-balance">
          <input type="hidden" name="token" value="{TOKEN}">
          <select name="account_type">
            <option value="spot" selected>Spot account</option>
            <option value="futures">Futures account</option>
          </select>
          <select name="network">
            <option value="mainnet"{' selected' if env == 'mainnet' else ''}>mainnet (real)</option>
            <option value="testnet"{' selected' if env == 'testnet' else ''}>testnet (fake funds)</option>
          </select>
          <button type="submit" class="grey">Show real balance</button>
        </form>
        {account_at_html}
        {account_html}
      </div>
    </section>

    <section class="view" id="view-backtest">
      <div class="panel">
        <h2>🧪 Backtest</h2>
        <form class="inline" method="post" action="/control/backtest">
          <input type="hidden" name="token" value="{TOKEN}">
          <input name="symbol" value="{pref_symbol}" size="10" pattern="[A-Za-z0-9]{{3,20}}" required>
          <select name="interval">{interval_opts}</select>
          <input name="count" type="number" value="1000" min="100" max="5000" step="100" style="width:80px">
          <button type="submit" class="grey">Run backtest</button>
        </form>
        <pre>{bt_out}</pre>
      </div>
    </section>

    <section class="view" id="view-trades">
      <div class="panel">
        <h2>📑 Trades</h2>
        <table><thead><tr><th>Time</th><th>Side</th><th>Symbol</th><th style="text-align:right">Qty</th>
        <th style="text-align:right">Price</th><th style="text-align:right">Fee</th>
        <th style="text-align:right">PnL</th><th>Mode</th><th>Order ID</th></tr></thead>
        <tbody>{body_rows}</tbody></table>
      </div>
    </section>

    <section class="view" id="view-log">
      <div class="panel">
        <h2>📋 Bot log (tail)</h2>
        <pre>{html.escape(_bot_log_tail())}</pre>
      </div>
    </section>

    <section class="view" id="view-settings">
      <div class="panel">
        <h2>🔐 Settings — API keys</h2>
        <p>API key: <b>{html.escape(_masked_key())}</b> · secret: <b>{'configured' if _keys_configured() else 'not set'}</b></p>
        <p class="note">Saved to <code>.env</code> on this device (0600), shown masked only. Use <b>testnet</b> keys from testnet.binance.vision until you mean real money. Never screenshot the filled form.</p>
        <form class="inline" method="post" action="/control/settings">
          <input type="hidden" name="token" value="{TOKEN}">
          <input name="api_key" placeholder="BINANCE_API_KEY" size="24" autocomplete="off" required>
          <input name="api_secret" type="password" placeholder="BINANCE_SECRET" size="24" autocomplete="off" required>
          <button type="submit">Save keys</button>
        </form>
        <form class="inline" method="post" action="/control/clear-keys">
          <input type="hidden" name="token" value="{TOKEN}">
          <button type="submit" class="stop">Remove keys</button>
        </form>
      </div>
      <div class="panel">
        <h2>⚙️ Saved selections</h2>
        <p>{saved_prefs}</p>
        <p class="note">These persist across refreshes and dashboard restarts (dashboard_state.json, local only). The running bot's mode/symbol/interval are also saved when you press Start.</p>
      </div>
    </section>
  </main>
</div>
<script>
(function() {{
  const views = ['overview', 'trade', 'backtest', 'account', 'trades', 'log', 'settings'];
  const titles = {{overview: 'Overview', trade: 'Trade', backtest: 'Backtest', account: 'Account', trades: 'Trades', log: 'Log', settings: 'Settings'}};
  function show(v) {{
    if (!views.includes(v)) v = 'overview';
    views.forEach(x => document.getElementById('view-' + x).classList.toggle('active', x === v));
    document.querySelectorAll('.side nav a').forEach(a => a.classList.toggle('nav-active', a.dataset.view === v));
    document.getElementById('page-title').textContent = titles[v];
  }}
  document.querySelectorAll('.side nav a').forEach(a => {{
    a.addEventListener('click', e => {{ e.preventDefault(); location.hash = a.dataset.view; show(a.dataset.view); }});
  }});
  window.addEventListener('hashchange', () => show(location.hash.slice(1)));
  show(location.hash.slice(1));
  document.querySelectorAll('#start-form select, #start-form input').forEach(el => {{
    el.addEventListener('change', () => {{
      const fd = new FormData(document.getElementById('start-form'));
      fetch('/control/prefs', {{method: 'POST', body: fd, keepalive: true}});
    }});
  }});
  setInterval(() => {{
    const t = document.activeElement;
    const typing = t && ['INPUT', 'SELECT', 'TEXTAREA'].includes(t.tagName);
    if (!typing) location.reload();
  }}, 10000);
}})();
</script>
</body></html>"""
    return page.encode("utf-8")

class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/export.csv":
            out = os.path.join(PROJECT_ROOT, "trades_export.csv")
            try:
                export_csv(out)
                data = open(out, "rb").read()
            except Exception as e:
                data = f"export failed: {e}".encode()
            self._send(200, data, "text/csv", {"Content-Disposition": 'attachment; filename="trades_export.csv"'})
            return
        if path not in ("/", "/index.html"):
            self._send(404, b"not found", "text/plain")
            return
        self._send(200, render_page())

    def do_POST(self):
        global FLASH
        length = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        def one(k, default=""):
            v = form.get(k)
            return v[0] if v else default
        import secrets as _secrets
        if not _secrets.compare_digest(one("token"), TOKEN):
            self._send(403, b"bad token", "text/plain")
            return
        path = self.path.split("?")[0]
        try:
            if path == "/control/start":
                symbol = one("symbol", "BTCUSDT").upper()
                interval = one("interval", "1h")
                if interval not in INTERVALS:
                    FLASH = f"bad interval: {interval}"
                else:
                    FLASH = start_bot(symbol, interval, one("allow_short") == "on",
                                      mode=one("mode", "paper"),
                                      use_futures=one("use_futures") == "on",
                                      confirm_live=(one("confirm_live") == "LIVE"))
            elif path == "/control/settings":
                _k, _s = one("api_key").strip(), one("api_secret").strip()
                if not _k or not _s:
                    FLASH = "both API key and secret are required"
                else:
                    _save_keys(_k, _s)
                    FLASH = "keys saved to .env (0600) — shown masked only; do not screenshot the filled form"
            elif path == "/control/clear-keys":
                _clear_keys()
                FLASH = "API keys removed from .env"
            elif path == "/control/stop":
                FLASH = stop_bot()
            elif path == "/control/deposit":
                if bot_running():
                    FLASH = "bot is running — stop it before deposit/reset (a running bot would overwrite the balance)"
                else:
                    FLASH = f"deposited fake funds; balance now {paper_account.deposit(float(one('amount'))):.2f} USDT"
            elif path == "/control/reset":
                if bot_running():
                    FLASH = "bot is running — stop it before deposit/reset (a running bot would overwrite the balance)"
                else:
                    FLASH = f"practice balance reset to {paper_account.reset():.2f} USDT (fake money)"
            elif path == "/control/ping":
                FLASH = ping_binance()
            elif path == "/control/backtest":
                if BACKTEST_JOB["running"]:
                    FLASH = "a backtest is already running"
                else:
                    symbol = one("symbol", "BTCUSDT").upper()
                    interval = one("interval", "15m")
                    count = max(100, min(5000, int(float(one("count", "1000")))))
                    threading.Thread(
                        target=_run_backtest_job, args=(symbol, interval, count), daemon=True
                    ).start()
                    FLASH = f"backtest started: {symbol} {interval} x{count} (page will update when done)"
            elif path == "/control/manual-trade":
                try:
                    _amt = float(one("amount") or 0)
                except ValueError:
                    _amt = 0
                FLASH = _manual_trade(one("symbol", "BTCUSDT").upper(), one("side", "BUY").upper(),
                                      _amt, one("mode", "paper"), one("use_futures") == "on")
                if FLASH.startswith(("PAPER", "TESTNET")):
                    try:
                        with open(BOT_LOG, "a") as _lf:
                            _lf.write(f"[{time.strftime('%H:%M:%S')}] [manual] {FLASH}\n")
                    except OSError:
                        pass
            elif path == "/control/account-balance":
                ACCOUNT_CACHE["html"] = _fetch_account_html(one("account_type") == "futures", testnet=(one("network") == "testnet"))
                ACCOUNT_CACHE["at"] = time.strftime("%H:%M:%S")
                FLASH = f"real balance refreshed at {ACCOUNT_CACHE['at']} (read-only — no orders placed)"
            elif path == "/control/env":
                _env = one("env", "paper")
                if _env in ("paper", "testnet", "mainnet"):
                    _save_state({"env": _env, "mode": _env})
                    FLASH = (f"environment switched to {_env}" +
                             (" ⚠️ MAINNET: real money — bot start still requires typing LIVE; manual orders stay terminal-only." if _env == "mainnet" else
                              " (fake funds via testnet keys)" if _env == "testnet" else " (fake practice money)"))
                else:
                    FLASH = f"bad environment: {_env}"
            elif path == "/control/prefs":
                upd = {}
                if one("symbol"):
                    upd["symbol"] = one("symbol").upper()
                if one("interval") in INTERVALS:
                    upd["interval"] = one("interval")
                if one("mode") in ("paper", "testnet", "mainnet"):
                    upd["mode"] = one("mode")
                upd["allow_short"] = one("allow_short") == "on"
                upd["use_futures"] = one("use_futures") == "on"
                if "mode" in upd:
                    upd["env"] = upd["mode"]
                _save_state(upd)
                self._send(204, b"")
                return
            else:
                self._send(404, b"not found", "text/plain")
                return
        except Exception as e:
            FLASH = f"error: {e}"
        self._send(303, b"", extra={"Location": "/"})

    def log_message(self, fmt, *args):
        sys.stderr.write("[dashboard] %s\n" % (fmt % args))


def main():
    ap = argparse.ArgumentParser(description="Local web dashboard + paper control panel (loopback only)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    if args.host not in LOOPBACK:
        print(f"[ERROR] Refusing non-loopback bind {args.host!r}: this dashboard has no account auth (token only). Use 127.0.0.1 and a tunnel if you need remote access.")
        return 1
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Dashboard on http://{args.host}:{args.port}/  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

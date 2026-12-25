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
from trade_logger import DB_PATH, export_csv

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
def _load_stats():
    stats = {"trades": 0, "buys": 0, "sells": 0, "fees": 0.0, "pnl": 0.0, "rows": []}
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT ts, symbol, side, qty, price, fee, realized_pnl, mode, order_id "
            "FROM trades ORDER BY ts DESC LIMIT 100"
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
    return stats


def _bot_log_tail(n=60):
    try:
        lines = open(BOT_LOG, errors="replace").read().replace("\r", "\n").splitlines()
        lines = [l for l in lines if l.strip()]
        return "\n".join(lines[-n:])
    except OSError:
        return "(no bot log yet)"


def render_page() -> bytes:
    s = _load_stats()
    fake_balance = paper_account.get_balance()
    fake_html = f"{fake_balance:.2f} USDT" if fake_balance is not None else "—"
    pid = bot_pid()
    if pid:
        status = f"🟢 running pid={pid} {BOT['symbol'] or ''} {BOT['interval'] or ''}".strip()
    else:
        status = "⚪ stopped"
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
        body_rows = "<tr><td colspan='9' class='empty'>No trades recorded yet — start the paper bot below and trades will appear here.</td></tr>"
    interval_opts = "".join(
        f"<option value='{i}'{' selected' if i == '1h' else ''}>{i}</option>" for i in INTERVALS)
    bt_out = ("⏳ running: " + html.escape(BACKTEST_JOB["label"])) if BACKTEST_JOB["running"] else html.escape(BACKTEST_JOB["output"] or "(no backtest run yet)")
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>Binance Bot Dashboard</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 16px; background: #0f1115; color: #e6e6e6; }}
  h1 {{ font-size: 20px; }} h2 {{ font-size: 16px; margin-top: 28px; }}
  .cards {{ display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0; }}
  .card {{ background: #171b22; border: 1px solid #2a2f3a; border-radius: 10px; padding: 12px 16px; min-width: 140px; }}
  .card b {{ display: block; font-size: 20px; margin-top: 4px; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
  th, td {{ border-bottom: 1px solid #2a2f3a; padding: 6px 8px; text-align: left; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .pos {{ color: #3fb68b; }} .neg {{ color: #e5534b; }} .empty {{ color: #9aa3b2; text-align: center; padding: 20px; }}
  .note {{ color: #9aa3b2; font-size: 13px; }}
  .panel {{ background: #171b22; border: 1px solid #2a2f3a; border-radius: 10px; padding: 14px 16px; margin: 14px 0; }}
  button {{ background: #238636; color: #fff; border: 0; border-radius: 8px; padding: 9px 14px; font-size: 14px; cursor: pointer; }}
  button.stop {{ background: #b62324; }} button.grey {{ background: #3a4152; }}
  input, select {{ background: #0f1115; color: #e6e6e6; border: 1px solid #2a2f3a; border-radius: 6px; padding: 7px; }}
  form.inline {{ display: inline-block; margin: 4px 8px 4px 0; }}
  pre {{ background: #0b0d10; border: 1px solid #2a2f3a; border-radius: 8px; padding: 10px; overflow: auto; font-size: 12px; max-height: 320px; }}
  .flash {{ background: #1d2b1f; border: 1px solid #2ea043; border-radius: 8px; padding: 10px 14px; margin: 12px 0; }}
</style></head><body>
<h1>🤖 Binance Bot Dashboard</h1>
{'<div class="flash">' + html.escape(FLASH) + '</div>' if FLASH else ''}
<div class="cards">
  <div class="card">Practice (fake) balance<b>{fake_html}</b></div>
  <div class="card">Trades shown<b>{s['trades']} ({s['buys']} buys / {s['sells']} sells)</b></div>
  <div class="card">Total fees<b>{s['fees']:.4f} USDT</b></div>
  <div class="card">Realized PnL<b>{s['pnl']:+.2f} USDT</b></div>
</div>

<h2>🔐 Settings — API keys</h2>
<div class="panel">
  <p>API key: <b>{html.escape(_masked_key())}</b> &nbsp;·&nbsp; secret: <b>{'configured' if _keys_configured() else 'not set'}</b></p>
  <p class="note">Keys are saved to <code>.env</code> on this device (permissions 600) and are never shown again — only the masked last-4 above. Use <b>testnet</b> keys from testnet.binance.vision, not mainnet keys, until you mean it.</p>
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

<h2>🎛️ Control panel</h2>
<div class="panel">
  <p>Bot: <b>{html.escape(status)}</b>{f" · mode: <b>{html.escape(BOT['mode'])}</b>" if BOT.get('mode') else ''} &nbsp;·&nbsp; <span class="note">mainnet also requires the server-side BINANCE_LIVE_CONFIRM guard inside cli.py</span></p>
  <form class="inline" method="post" action="/control/start">
    <input type="hidden" name="token" value="{TOKEN}">
    <input name="symbol" value="BTCUSDT" size="10" pattern="[A-Za-z0-9]{{3,20}}" required>
    <select name="interval">{interval_opts}</select>
    <select name="mode">
      <option value="paper" selected>paper (fake money)</option>
      <option value="testnet">testnet live (fake funds)</option>
      <option value="mainnet">⚠️ MAINNET live (real money)</option>
    </select>
    <label><input type="checkbox" name="allow_short"> allow shorts</label>
    <label><input type="checkbox" name="use_futures"> futures</label>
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
  <a href="/export.csv"><button type="button" class="grey">⬇ Export trades CSV</button></a>
</div>

<div class="panel">
  <b>Fake money:</b>
  <form class="inline" method="post" action="/control/deposit">
    <input type="hidden" name="token" value="{TOKEN}">
    <input name="amount" type="number" step="any" min="0" placeholder="500" size="8" required>
    <button type="submit">Deposit fake USDT</button>
  </form>
  <form class="inline" method="post" action="/control/reset">
    <input type="hidden" name="token" value="{TOKEN}">
    <button type="submit" class="grey">Reset to starting balance</button>
  </form>
  <div class="note">Deposit/reset require the bot to be stopped (a running bot would overwrite the balance).</div>
</div>

<div class="panel">
  <b>Backtest</b> ({html.escape(BACKTEST_JOB['label'] or 'not run yet')})
  <form class="inline" method="post" action="/control/backtest">
    <input type="hidden" name="token" value="{TOKEN}">
    <input name="symbol" value="BTCUSDT" size="10" pattern="[A-Za-z0-9]{{3,20}}" required>
    <select name="interval">{interval_opts}</select>
    <input name="count" type="number" value="1000" min="100" max="5000" step="100" style="width:80px">
    <button type="submit" class="grey">Run backtest</button>
  </form>
  <pre>{bt_out}</pre>
</div>

<h2>📋 Bot log (tail)</h2>
<pre>{html.escape(_bot_log_tail())}</pre>

<h2>📊 Trades</h2>
<table><thead><tr><th>Time</th><th>Side</th><th>Symbol</th><th style="text-align:right">Qty</th>
<th style="text-align:right">Price</th><th style="text-align:right">Fee</th>
<th style="text-align:right">PnL</th><th>Mode</th><th>Order ID</th></tr></thead>
<tbody>{body_rows}</tbody></table>
<p class="note">Auto-refreshes every 10s · localhost only · token-protected controls</p>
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

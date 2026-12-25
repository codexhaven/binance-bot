#!/usr/bin/env python3
"""
Local web dashboard for the Binance bot (read-only, standard library only).

    python3 dashboard_server.py [--host 127.0.0.1] [--port 8765]

Then open http://127.0.0.1:8765 in a browser on this device.
Binds loopback only by design — trade history is served without auth,
so it is never exposed on the LAN.
"""
import argparse
import html
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import paper_account
from trade_logger import DB_PATH

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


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


def render_page() -> bytes:
    s = _load_stats()
    fake_balance = paper_account.get_balance()
    fake_html = f"{fake_balance:.2f} USDT" if fake_balance is not None else "—"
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
        body_rows = "<tr><td colspan='9' class='empty'>No trades recorded yet — run the bot in paper mode and trades will appear here.</td></tr>"
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>Binance Bot Dashboard</title>
<style>
  body {{ font-family: system-ui, sans-serif; margin: 16px; background: #0f1115; color: #e6e6e6; }}
  h1 {{ font-size: 20px; }} .cards {{ display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0; }}
  .card {{ background: #171b22; border: 1px solid #2a2f3a; border-radius: 10px; padding: 12px 16px; min-width: 140px; }}
  .card b {{ display: block; font-size: 20px; margin-top: 4px; }}
  table {{ border-collapse: collapse; width: 100%; font-size: 14px; }}
  th, td {{ border-bottom: 1px solid #2a2f3a; padding: 6px 8px; text-align: left; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .pos {{ color: #3fb68b; }} .neg {{ color: #e5534b; }} .empty {{ color: #9aa3b2; text-align: center; padding: 20px; }}
  .note {{ color: #9aa3b2; font-size: 13px; }}
</style></head><body>
<h1>🤖 Binance Bot Dashboard</h1>
<div class="cards">
  <div class="card">Practice (fake) balance<b>{fake_html}</b></div>
  <div class="card">Trades shown<b>{s['trades']} ({s['buys']} buys / {s['sells']} sells)</b></div>
  <div class="card">Total fees<b>{s['fees']:.4f} USDT</b></div>
  <div class="card">Realized PnL<b>{s['pnl']:+.2f} USDT</b></div>
</div>
<table><thead><tr><th>Time</th><th>Side</th><th>Symbol</th><th style="text-align:right">Qty</th>
<th style="text-align:right">Price</th><th style="text-align:right">Fee</th>
<th style="text-align:right">PnL</th><th>Mode</th><th>Order ID</th></tr></thead>
<tbody>{body_rows}</tbody></table>
<p class="note">Auto-refreshes every 10s · read-only · localhost only · manage fake money with <code>python3 paper_account.py status|deposit|reset</code></p>
</body></html>"""
    return page.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] not in ("/", "/index.html"):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")
            return
        body = render_page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write("[dashboard] %s\n" % (fmt % args))


def main():
    ap = argparse.ArgumentParser(description="Local web dashboard (loopback only)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    if args.host not in LOOPBACK:
        print(f"[ERROR] Refusing non-loopback bind {args.host!r}: this dashboard has no auth. Use 127.0.0.1 and a tunnel if you need remote access.")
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

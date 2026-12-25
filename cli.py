#!/usr/bin/env python3
"""
Binance Trading Bot - Enhanced Edition v4
=========================================
Strategy: Buy oversold dips in uptrends (SMA rising)
Only evaluates on candle CLOSE (not every tick).
"""
import sys
import os
import json
import time
import threading
import queue
import subprocess
import sqlite3
from typing import List, Optional, Dict, Any

PROJECT_ROOT = os.path.abspath(os.path.dirname(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config
from kline_stream import start_kline_ws
from indicator import calc_rsi, calc_macd, _ema
from risk_manager import calc_position_size, calculate_sl_tp
from order_engine import place_market_order, place_market_futures_order
from paper_trader import simulate_market_fill, apply_fees
from trade_logger import init_db, log_trade, get_last_trade, DB_PATH as TRADE_DB_PATH
import paper_account
from api_client import curl_get
from ai_predictor import AIPredictor, extract_features as ai_extract_features


def load_env():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())

load_env()


def calc_sma(closes: List[float], period: int) -> float:
    if len(closes) < period:
        return 0.0
    return sum(closes[-period:]) / period


def is_uptrend(closes: List[float], period: int, lookback: int) -> bool:
    """Check if SMA is rising (current SMA > SMA from 'lookback' periods ago)."""
    if len(closes) < period + lookback:
        return False
    sma_now = sum(closes[-period:]) / period
    sma_prev = sum(closes[-(period + lookback):-lookback]) / period
    return sma_now > sma_prev


class Position:
    def __init__(self):
        self.in_position = False
        self.side = None
        self.entry_price = 0.0
        self.qty = 0.0
        self.entry_ts = 0
        self.stop_loss = 0.0
        self.take_profit = 0.0
        self.highest_since_entry = 0.0
        self.lowest_since_entry = 0.0

    def open(self, entry_price: float, qty: float, side: str = "LONG"):
        self.in_position = True
        self.side = side
        self.entry_price = entry_price
        self.qty = qty
        self.entry_ts = int(time.time() * 1000)
        self.highest_since_entry = entry_price
        self.lowest_since_entry = entry_price
        self._set_sl_tp(entry_price, side)

    def close(self):
        self.in_position = False
        self.side = None
        self.entry_price = 0.0
        self.qty = 0.0
        self.stop_loss = 0.0
        self.take_profit = 0.0
        self.highest_since_entry = 0.0
        self.lowest_since_entry = 0.0

    def _set_sl_tp(self, price: float, side: str = "LONG"):
        levels = calculate_sl_tp(
            entry_price=price, side=("SELL" if side == "SHORT" else "BUY"),
            sl_pct=config.STOP_LOSS_PCT, tp_pct=config.TAKE_PROFIT_PCT,
        )
        self.stop_loss = levels["sl"]
        self.take_profit = levels["tp"]

    def update_trailing(self, current_price: float):
        if self.side == "SHORT":
            if current_price < self.lowest_since_entry:
                self.lowest_since_entry = current_price
            if config.USE_TRAILING_STOP:
                new_sl = self.lowest_since_entry * (1 + config.TRAILING_STOP_PCT)
                if new_sl < self.stop_loss:
                    self.stop_loss = new_sl
            if getattr(config, "USE_BREAKEVEN_STOP", False) and self.lowest_since_entry <= self.entry_price * (1 - config.BREAKEVEN_AT_PCT):
                be_stop = self.entry_price * (1 - config.TRADING_FEE_PCT)
                if be_stop < self.stop_loss:
                    self.stop_loss = be_stop
            return
        if current_price > self.highest_since_entry:
            self.highest_since_entry = current_price
        if config.USE_TRAILING_STOP:
            new_sl = self.highest_since_entry * (1 - config.TRAILING_STOP_PCT)
            if new_sl > self.stop_loss:
                self.stop_loss = new_sl
        if getattr(config, "USE_BREAKEVEN_STOP", False) and self.highest_since_entry >= self.entry_price * (1 + config.BREAKEVEN_AT_PCT):
            be_stop = self.entry_price * (1 + config.TRADING_FEE_PCT)
            if be_stop > self.stop_loss:
                self.stop_loss = be_stop

    def check_exit(self, current_price: float, rsi: float) -> Optional[str]:
        if not self.in_position:
            return None
        if self.side == "SHORT":
            if current_price >= self.stop_loss:
                return "SL"
            if current_price <= self.take_profit:
                return "TP"
            if rsi < config.RSI_OVERSOLD:
                return "SIG"
            return None
        if current_price <= self.stop_loss:
            return "SL"
        if current_price >= self.take_profit:
            return "TP"
        if rsi > config.RSI_OVERBOUGHT:
            return "SIG"
        return None


def fetch_real_balance(api_key: str, secret: str, asset: str = "USDT") -> float:
    try:
        params = {"recvWindow": "5000"}
        if getattr(config, "USE_FUTURES", False):
            url = f"{config.FUTURES_BASE_URL}/fapi/v2/account"
            resp_str = curl_get(url, api_key, secret, params)
            data = json.loads(resp_str)
            if isinstance(data, dict) and data.get("code"):
                print(f"[ERROR] Binance futures balance API error: {data.get('msg')}", file=sys.stderr)
                return 0.0
            return float(data.get("availableBalance") or data.get("totalWalletBalance") or 0)
        url = f"{config.SPOT_BASE_URL}/api/v3/account"
        resp_str = curl_get(url, api_key, secret, params)
        data = json.loads(resp_str)
        if isinstance(data, dict) and data.get("code"):
            print(f"[ERROR] Binance balance API error: {data.get('msg')}", file=sys.stderr)
            return 0.0
        for bal in data.get("balances", []):
            if bal.get("asset") == asset:
                return float(bal.get("free", 0))
        return 0.0
    except Exception as e:
        print(f"[ERROR] Failed to fetch balance: {e}", file=sys.stderr)
        return 0.0


def fetch_recent_closes(symbol: str, interval: str, count: int = 200) -> List[float]:
    url = f"{config.SPOT_BASE_URL}/api/v3/klines?symbol={symbol.upper()}&interval={interval}&limit={count}"
    try:
        raw = subprocess.run(["curl", "-s", url], capture_output=True, text=True, timeout=15).stdout
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("code"):
            print(f"[ERROR] Binance klines error: {data.get('msg')}", file=sys.stderr)
            return []
        return [float(k[4]) for k in data]
    except Exception as e:
        print(f"[ERROR] Failed to fetch closes: {e}", file=sys.stderr)
        return []

def fetch_recent_candles(symbol: str, interval: str, count: int = 250) -> List[Dict]:
    """Fetch full OHLCV candle history for AI feature extraction."""
    url = f"{config.SPOT_BASE_URL}/api/v3/klines?symbol={symbol.upper()}&interval={interval}&limit={count}"
    try:
        raw = subprocess.run(["curl", "-s", url], capture_output=True, text=True, timeout=15).stdout
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("code"):
            print(f"[ERROR] Binance klines error: {data.get('msg')}", file=sys.stderr)
            return []
        candles = []
        for k in data:
            candles.append({
                "open_time": int(k[0]),
                "open": float(k[1]),
                "high": float(k[2]),
                "low": float(k[3]),
                "close": float(k[4]),
                "volume": float(k[5]),
            })
        return candles
    except Exception as e:
        print(f"[ERROR] Failed to fetch candles: {e}", file=sys.stderr)
        return []


# Global AI predictor cache
ai_predictors: Dict[str, AIPredictor] = {}

def get_ai_predictor(symbol: str) -> AIPredictor:
    """Load AI model for symbol (cached)"""
    if symbol not in ai_predictors:
        ai_predictors[symbol] = AIPredictor(symbol)
    return ai_predictors[symbol]

def evaluate_signal_ai(candles: list, symbol: str) -> tuple:
    """AI-powered entry signal. Returns (signal, confidence)"""
    if len(candles) < 200:
        return None, 0.0
    ai = get_ai_predictor(symbol)
    if not ai.trees:
        return None, 0.0
    should_buy, proba = ai.predict(candles)
    if should_buy:
        return "BUY", proba
    return None, proba


def candle_callback_factory(price_queue: queue.Queue):
    """
    Only process CLOSED candles.
    kline_stream calls: callback(open_time, o, h, l, c, v, is_closed)
    """
    def candle_cb(*args):
        try:
            candle = None
            is_closed = False

            if len(args) >= 7:
                # Format from kline_stream: (open_time, o, h, l, c, v, is_closed)
                candle = {
                    "open_time": int(args[0]),
                    "open": float(args[1]),
                    "high": float(args[2]),
                    "low": float(args[3]),
                    "close": float(args[4]),
                    "volume": float(args[5]),
                }
                is_closed = bool(args[6])
            elif len(args) >= 5:
                candle = {
                    "open_time": int(args[0]),
                    "open": float(args[1]),
                    "high": float(args[2]),
                    "low": float(args[3]),
                    "close": float(args[4]),
                    "volume": float(args[5]) if len(args) > 5 else 0,
                }
                is_closed = True
            elif len(args) == 1:
                cd = args[0]
                if isinstance(cd, dict):
                    k = cd.get("k", cd)
                    if isinstance(k, dict):
                        candle = {
                            "open_time": int(k.get("t", k.get("open_time", 0))),
                            "open": float(k.get("o", k.get("open", 0))),
                            "high": float(k.get("h", k.get("high", 0))),
                            "low": float(k.get("l", k.get("low", 0))),
                            "close": float(k.get("c", k.get("close", 0))),
                            "volume": float(k.get("v", k.get("volume", 0))),
                        }
                        is_closed = bool(k.get("x", k.get("isClosed", False)))
                    else:
                        candle = {
                            "open_time": int(cd.get("t", cd.get("open_time", 0))),
                            "open": float(cd.get("o", cd.get("open", 0))),
                            "high": float(cd.get("h", cd.get("high", 0))),
                            "low": float(cd.get("l", cd.get("low", 0))),
                            "close": float(cd.get("c", cd.get("close", 0))),
                            "volume": float(cd.get("v", cd.get("volume", 0))),
                        }
                        is_closed = bool(cd.get("x", cd.get("isClosed", False)))
                elif isinstance(cd, (list, tuple)):
                    candle = {
                        "open_time": int(cd[0]) if len(cd) > 0 else 0,
                        "open": float(cd[1]) if len(cd) > 1 else 0,
                        "high": float(cd[2]) if len(cd) > 2 else 0,
                        "low": float(cd[3]) if len(cd) > 3 else 0,
                        "close": float(cd[4]) if len(cd) > 4 else 0,
                        "volume": float(cd[5]) if len(cd) > 5 else 0,
                    }
                    is_closed = True
                else:
                    return
            else:
                return

            # CRITICAL: Only queue when candle is actually closed
            if is_closed and candle and candle["close"] > 0:
                price_queue.put_nowait(candle)
        except queue.Full:
            pass
        except Exception:
            pass
    return candle_cb


def execute_trade(
    symbol: str, side: str, qty: float, price: float,
    mode: str, api_key: str, secret: str, reason: str = "SIGNAL",
    realized_pnl: float = 0.0,
) -> Optional[Dict[str, Any]]:
    ts = int(time.time() * 1000)
    if mode == "paper":
        depth = json.dumps({"bids": [[price, qty]], "asks": [[price, qty]]})
        try:
            fill_price = simulate_market_fill(symbol, side, qty, depth)
            gross = fill_price * qty
            net_total = apply_fees(gross, is_futures=False)
            fee = gross - net_total
            net_price = net_total / qty if qty else price
        except Exception as e:
            print(f"[ERROR] Paper fill failed: {e}", file=sys.stderr)
            return None
        order_id = "simulated"
        avg_price = net_price
    else:
        try:
            if getattr(config, "USE_FUTURES", False):
                resp = place_market_futures_order(symbol, side, qty, api_key, secret, step_size=config.STEP_SIZE)
            else:
                resp = place_market_order(symbol, side, qty, api_key, secret, step_size=config.STEP_SIZE)
            if isinstance(resp, dict) and resp.get("code") and resp.get("code") != 200:
                print(f"[ERROR] Order rejected: {resp.get('msg')}", file=sys.stderr)
                return None
            fills = resp.get("fills", [])
            if fills:
                total_qty = sum(float(f["qty"]) for f in fills)
                avg_price = sum(float(f["price"]) * float(f["qty"]) for f in fills) / total_qty if total_qty else price
            else:
                avg_price = price
            fee = sum(float(f.get("commission", 0)) for f in fills)
            order_id = str(resp.get("orderId", "unknown"))
        except Exception as e:
            print(f"[ERROR] Live order failed: {e}", file=sys.stderr)
            return None
    try:
        log_trade(
            ts=ts, symbol=symbol, side=side, qty=qty, price=avg_price,
            fee=fee, fee_asset="USDT", realized_pnl=realized_pnl, mode=mode, order_id=order_id,
        )
    except Exception as e:
        print(f"[ERROR] Failed to log trade: {e}", file=sys.stderr)
    result = {"price": avg_price, "qty": qty, "fee": fee, "order_id": order_id}
    tag = "PAPER" if mode == "paper" else "LIVE"
    print(f"  [{tag}] {reason} -> {side} {qty:.6f} {symbol} @ {avg_price:.2f} (fee: {fee:.4f} USDT, id: {order_id})")
    return result


def run_bot(symbol: str, interval: str, mode: str, api_key: str, secret: str) -> None:
    if mode not in ("paper", "live"):
        print("[ERROR] Mode must be 'paper' or 'live'.", file=sys.stderr)
        return
    trend_str = f" + Trend(SMA{config.TREND_SMA_PERIOD} slope)" if config.USE_TREND_FILTER else ""
    print("=" * 65)
    print("  BINANCE TRADING BOT - ENHANCED EDITION v4")
    print(f"  Symbol: {symbol}  |  Interval: {interval}  |  Mode: {mode.upper()}")
    print(f"  Strategy: AI Random Forest (150 trees, 20 features){trend_str}")
    print(f"  Risk: {config.RISK_PER_TRADE*100:.1f}%/trade  |  SL: {config.STOP_LOSS_PCT*100:.1f}%  |  TP: {config.TAKE_PROFIT_PCT*100:.1f}%")
    if config.USE_TRAILING_STOP:
        print(f"  Trailing stop: {config.TRAILING_STOP_PCT*100:.1f}% from peak")
    print(f"  Cooldown: {config.COOLDOWN_SECONDS}s  |  Max positions: {config.MAX_POSITIONS}")
    print(f"  Signal eval: ON CANDLE CLOSE only")
    print("=" * 65)
    try:
        init_db()
    except Exception as e:
        print(f"[ERROR] DB init failed: {e}", file=sys.stderr)
        return
    position = Position()
    # Load open position from DB if exists
    try:
        conn = sqlite3.connect(TRADE_DB_PATH)
        row = conn.execute("SELECT symbol, qty, entry_price, stop_loss, take_profit FROM positions WHERE symbol=?", (symbol,)).fetchone()
        conn.close()
        if row:
            position.open(row[2], row[1], side="LONG")
            position.stop_loss = row[3]
            position.take_profit = row[4]
            print(f"[INFO] Restored open position: {row[1]:.6f} @ {row[2]:.2f} | SL: {row[3]:.2f} | TP: {row[4]:.2f}")
    except Exception as e:
        print(f"[INFO] No saved position to restore: {e}")
    last_trade_ts = 0
    prev_rsi = None
    price_q: queue.Queue = queue.Queue(maxsize=10)
    candle_cb = candle_callback_factory(price_q)
    try:
        threading.Thread(target=start_kline_ws, args=(symbol.lower(), interval, candle_cb), daemon=True).start()
    except Exception as e:
        print(f"[ERROR] WS start failed: {e}", file=sys.stderr)
    print(f"\n[INFO] Fetching {symbol} candle history (250 candles for AI)...")
    recent_candles = fetch_recent_candles(symbol, interval, count=250)
    recent_closes = [c["close"] for c in recent_candles]
    if recent_candles:
        print(f"[INFO] Loaded {len(recent_candles)} candles. Last close: {recent_candles[-1]['close']:.2f}")
        # Pre-load AI model
        ai = get_ai_predictor(symbol)
        if ai.trees:
            # Quick test prediction on current data
            _, test_proba = ai.predict(recent_candles)
            print(f"[INFO] AI model ready. Current confidence: {test_proba*100:.1f}% (threshold: {ai.threshold*100:.0f}%)")
        else:
            print(f"[INFO] No AI model for {symbol} — using RSI + trend fallback signal")
    else:
        print("[WARN] No candle data; waiting for websocket...")
        recent_candles = []
    if mode == "live":
        balance = fetch_real_balance(api_key, secret, config.QUOTE_ASSET)
        print(f"[INFO] Real {config.QUOTE_ASSET} balance: {balance:.2f}")
    else:
        balance = paper_account.ensure_account()["balance"]
        print(f"[INFO] Practice (fake) balance: {balance:.2f} {config.QUOTE_ASSET} — persists across restarts; reset with: python3 paper_account.py reset")
    print(f"[INFO] Bot running. Evaluates on {interval} candle close. Press Ctrl+C to stop.\n")
    while True:
        try:
            candle_data = price_q.get(timeout=60)
            close_price = candle_data["close"] if isinstance(candle_data, dict) else candle_data
        except queue.Empty:
            # Heartbeat: show we're alive and waiting
            interval_mins = int(interval[:-1]) if interval.endswith('m') else int(interval[:-1]) * 60 if interval.endswith('h') else 15
            mins_to_close = interval_mins - (int(time.time()) // 60 % interval_mins)
            ai_pct = 0.0
            if recent_candles and len(recent_candles) >= 200:
                try:
                    _, ai_pct = evaluate_signal_ai(recent_candles, symbol)
                except:
                    pass
            
            # Fetch live price for exit checking
            try:
                ticker_url = f"{config.SPOT_BASE_URL}/api/v3/ticker/price?symbol={symbol}"
                import urllib.request
                with urllib.request.urlopen(ticker_url, timeout=5) as resp:
                    import json
                    live_price = float(json.loads(resp.read())["price"])
            except Exception as conn_err:
                print(f"\n[{time.strftime('%H:%M:%S')}] [WARN] Network lost — retrying in 15s...", end="\r", flush=True)
                time.sleep(15)
                continue
            
            # Check exits on EVERY heartbeat (not just candle close!)
            if not position.in_position:
                try:
                    _conn = sqlite3.connect(TRADE_DB_PATH)
                    _row = _conn.execute("SELECT qty, entry_price, stop_loss, take_profit FROM positions WHERE symbol=?", (symbol,)).fetchone()
                    _conn.close()
                except Exception:
                    _row = None
                if _row:
                    position.open(float(_row[1]), float(_row[0]), side="LONG")
                    position.stop_loss = float(_row[2]); position.take_profit = float(_row[3])
                    print(f"\n[INFO] Adopted manual/external long position: {position.qty} {symbol} @ {position.entry_price:.2f} | SL: {position.stop_loss:.2f} | TP: {position.take_profit:.2f}")
            if position.in_position and live_price > 0:
                position.update_trailing(live_price)
                exit_reason = position.check_exit(live_price, 0)  # RSI=0, skip RSI exit
                if exit_reason:
                    reason_map = {"SL": "STOP-LOSS HIT", "TP": "TAKE-PROFIT HIT", "SIG": "RSI OVERBOUGHT SELL"}
                    reason_str = reason_map.get(exit_reason, exit_reason)
                    pnl_pct = ((live_price - position.entry_price) / position.entry_price) * 100
                    print(f"\n[EXIT] {reason_str} for {symbol} @ {live_price:.2f}!")
                    result = execute_trade(symbol, "SELL", position.qty, live_price, mode, api_key, secret, reason=reason_str)
                    if result:
                        pnl = ((position.entry_price - result["price"]) if position.side == "SHORT" else (result["price"] - position.entry_price)) * position.qty - result["fee"]
                        pnl_pct = (((position.entry_price - result["price"]) if position.side == "SHORT" else (result["price"] - position.entry_price)) / position.entry_price) * 100
                        print(f"  Realized PnL: {pnl:+.2f} USDT ({pnl_pct:+.2f}%)")
                        try:
                            conn = sqlite3.connect(TRADE_DB_PATH)
                            conn.execute("UPDATE trades SET realized_pnl=? WHERE order_id=? AND side='SELL'", (pnl, result["order_id"]))
                            conn.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
                            conn.commit(); conn.close()
                        except Exception:
                            pass
                        position.close()
                        last_trade_ts = int(time.time())
                        if mode == "paper":
                            balance += pnl
                            paper_account.set_balance(balance)
                    continue
            
            # Show position info in heartbeat
            pos_str = ""
            if position.in_position:
                pnl_pct = ((live_price - position.entry_price) / position.entry_price) * 100
                pos_str = f" | POS: {position.qty:.6f} @ {position.entry_price:.2f} | SL: {position.stop_loss:.2f} | TP: {position.take_profit:.2f} | PnL: {pnl_pct:+.2f}%"
            print(f"[{time.strftime('%H:%M:%S')}] Waiting for next candle close ({mins_to_close}m) | {symbol} @ {live_price:.2f} | AI: {ai_pct*100:.1f}%{pos_str}", end="\r", flush=True)
            continue
        except Exception as e:
            print(f"[ERROR] Queue error: {e}", file=sys.stderr)
            continue
        recent_closes.append(close_price)
        if isinstance(candle_data, dict):
            recent_candles.append(candle_data)
            if len(recent_candles) > 300:
                recent_candles.pop(0)
        if len(recent_closes) > 200:
            recent_closes.pop(0)
        if len(recent_closes) < config.MIN_CANDLES_FOR_SIGNAL:
            continue
        try:
            rsi = calc_rsi(recent_closes, period=14)
            macd, macd_signal, macd_hist = calc_macd(recent_closes, fast_period=12, slow_period=26, signal_period=9)
        except Exception as e:
            print(f"[WARN] Indicator error: {e}", file=sys.stderr)
            continue
        prev_rsi_entry = prev_rsi
        prev_rsi = rsi
        sma_val = calc_sma(recent_closes, config.TREND_SMA_PERIOD) if config.USE_TREND_FILTER else 0
        uptrend = is_uptrend(recent_closes, config.TREND_SMA_PERIOD, config.TREND_SLOPE_LOOKBACK) if config.USE_TREND_FILTER else True
        short_signal = False
        if getattr(config, "ALLOW_SHORT", False) and (mode == "paper" or getattr(config, "USE_FUTURES", False)) and len(recent_closes) >= 51 and not uptrend:
            _e20 = _ema(recent_closes, 20); _e50 = _ema(recent_closes, 50)
            short_signal = _e20[-2] >= _e50[-2] and _e20[-1] < _e50[-1]
        if config.LOG_STATUS_EVERY_TICK:
            ts_str = time.strftime("%H:%M:%S")
            pos_str = ""
            if position.in_position:
                pnl_pct = ((close_price - position.entry_price) / position.entry_price) * 100
                pos_str = (f" | POS: {position.qty:.6f} @ {position.entry_price:.2f}"
                           f" | SL: {position.stop_loss:.2f} | TP: {position.take_profit:.2f}"
                           f" | PnL: {pnl_pct:+.2f}%")
            sma_str = f" | SMA50: {sma_val:.2f}" if sma_val > 0 else ""
            trend_icon = "UP" if uptrend else "DN"
            ai_conf = 0.0
            if len(recent_candles) >= 200:
                _, ai_conf = evaluate_signal_ai(recent_candles, symbol)
            print(f"[{ts_str}] {symbol} @ {close_price:.2f} | RSI: {rsi:.1f} | MACD: {macd:.2f} > {macd_signal:.2f}{sma_str} [{trend_icon}] | AI: {ai_conf*100:.0f}%{pos_str}")
        # ---- EXIT LOGIC ----
        if position.in_position:
            position.update_trailing(close_price)
            exit_reason = position.check_exit(close_price, rsi)
            if exit_reason:
                reason_map = {"SL": "STOP-LOSS HIT", "TP": "TAKE-PROFIT HIT", "SIG": "RSI OVERBOUGHT SELL"}
                reason_str = reason_map.get(exit_reason, exit_reason)
                print(f"\n[EXIT] {reason_str} for {symbol}!")
                result = execute_trade(symbol, "SELL", position.qty, close_price, mode, api_key, secret, reason=reason_str)
                if result:
                    pnl = ((position.entry_price - result["price"]) if position.side == "SHORT" else (result["price"] - position.entry_price)) * position.qty - result["fee"]
                    pnl_pct = (((position.entry_price - result["price"]) if position.side == "SHORT" else (result["price"] - position.entry_price)) / position.entry_price) * 100
                    print(f"  Realized PnL: {pnl:+.2f} USDT ({pnl_pct:+.2f}%)")
                    try:
                        conn = sqlite3.connect(TRADE_DB_PATH)
                        conn.execute("UPDATE trades SET realized_pnl=? WHERE order_id=? AND side='SELL'",
                                     (pnl, result["order_id"]))
                        conn.commit()
                        conn.close()
                    except Exception:
                        pass
                    position.close()
                    last_trade_ts = int(time.time())
                    try:
                        conn = sqlite3.connect(TRADE_DB_PATH)
                        conn.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
                        conn.commit(); conn.close()
                    except Exception:
                        pass
                    if mode == "paper":
                        balance += pnl
                        paper_account.set_balance(balance)
                continue
        # ---- ENTRY LOGIC ----
        if not position.in_position:
            # Adopt manual/external positions placed via the dashboard while running
            try:
                _conn = sqlite3.connect(TRADE_DB_PATH)
                _row = _conn.execute("SELECT qty, entry_price, stop_loss, take_profit FROM positions WHERE symbol=?", (symbol,)).fetchone()
                _conn.close()
            except Exception:
                _row = None
            if _row:
                position.open(float(_row[1]), float(_row[0]), side="LONG")
                position.stop_loss = float(_row[2]); position.take_profit = float(_row[3])
                print(f"\n[INFO] Adopted manual/external long position: {position.qty} {symbol} @ {position.entry_price:.2f} | SL: {position.stop_loss:.2f} | TP: {position.take_profit:.2f}")
                continue
        if not position.in_position:
            now_ts = int(time.time())
            if now_ts - last_trade_ts < config.COOLDOWN_SECONDS:
                continue
            signal, ai_proba = evaluate_signal_ai(recent_candles, symbol)
            reason = "AI SIGNAL"
            if signal != "BUY":
                # No trained AI model loaded: fall back to the documented
                # RSI + trend strategy (same signal as backtest.py)
                if get_ai_predictor(symbol).trees and not short_signal:
                    continue
                if getattr(config, "ENTRY_CONFIRM_RSI_CROSS", False):
                    if not (prev_rsi_entry is not None and prev_rsi_entry < config.RSI_OVERSOLD <= rsi) and not short_signal:
                        continue
                elif rsi >= config.RSI_OVERSOLD and not short_signal:
                    continue
                if getattr(config, "ENTRY_REQUIRE_MACD_POS", False) and macd_hist <= 0:
                    continue
                signal = "BUY"
                reason = "RSI SIGNAL (no AI model)"

            # ---- SHORT ENTRY (paper only; live futures routing not yet wired) ----
            if short_signal and signal != "BUY":
                qty = calc_position_size(balance=balance, price=close_price, risk_pct=config.RISK_PER_TRADE, step_size=config.STEP_SIZE, min_notional=config.MIN_NOTIONAL, stop_loss_pct=config.STOP_LOSS_PCT)
                if qty <= 0:
                    print("[WARN] Short quantity too small; skipping.", file=sys.stderr)
                    continue
                result = execute_trade(symbol, "SELL", qty, close_price, mode, api_key, secret, reason=("EMA CROSS-DOWN SHORT (paper)" if mode == "paper" else "EMA CROSS-DOWN SHORT (futures)"))
                if result:
                    position.open(result["price"], result["qty"], side="SHORT")
                    last_trade_ts = int(time.time())
                    print(f"  Short opened: SL={position.stop_loss:.2f} | TP={position.take_profit:.2f}")
                    try:
                        conn = sqlite3.connect(TRADE_DB_PATH)
                        conn.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
                        conn.execute("INSERT INTO positions (symbol, qty, entry_price, stop_loss, take_profit, opened_at) VALUES (?,?,?,?,?,?)",
                                     (symbol, position.qty, position.entry_price, position.stop_loss, position.take_profit, int(time.time()*1000)))
                        conn.commit(); conn.close()
                    except Exception as e:
                        print(f"[WARN] Short position save failed: {e}", file=sys.stderr)
                continue

            # ENFORCE TREND FILTER: No buying in downtrends!
            if config.USE_TREND_FILTER and not uptrend:
                print(f"\n[SKIP] {reason} ({ai_proba*100:.1f}%) but SMA50 trending DOWN. Skipping.")
                continue

            if reason.startswith("AI"):
                print(f"\n[SIGNAL] AI BUY signal detected! Confidence={ai_proba*100:.1f}% | Trend: UP")
            else:
                print(f"\n[SIGNAL] RSI BUY signal detected! RSI={rsi:.1f} | Trend: UP")
            qty = calc_position_size(balance=balance, price=close_price, risk_pct=config.RISK_PER_TRADE, step_size=config.STEP_SIZE, min_notional=config.MIN_NOTIONAL, stop_loss_pct=config.STOP_LOSS_PCT)
            if qty <= 0:
                print("[WARN] Quantity too small; skipping.", file=sys.stderr)
                continue
            result = execute_trade(symbol, "BUY", qty, close_price, mode, api_key, secret, reason=reason)
            if result:
                position.open(result["price"], result["qty"], side="LONG")
                last_trade_ts = int(time.time())
                print(f"  Position opened: SL={position.stop_loss:.2f} | TP={position.take_profit:.2f}")
                if config.USE_TRAILING_STOP:
                    print(f"  Trailing stop active: {config.TRAILING_STOP_PCT*100:.1f}% from peak")
                # Persist position to DB
                try:
                    conn = sqlite3.connect(TRADE_DB_PATH)
                    conn.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
                    conn.execute("INSERT INTO positions (symbol, qty, entry_price, stop_loss, take_profit, opened_at) VALUES (?,?,?,?,?,?)",
                                 (symbol, position.qty, position.entry_price, position.stop_loss, position.take_profit, int(time.time()*1000)))
                    conn.commit(); conn.close()
                except Exception as e:
                    print(f"[WARN] Position save failed: {e}", file=sys.stderr)
                last_trade_ts = int(time.time())


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("Usage: python3 cli.py <symbol> <interval> <mode>")
        print("  symbol   - e.g. BTCUSDT")
        print("  interval - e.g. 1m, 5m, 15m, 1h")
        print("  mode     - paper or live")
        print("  Keys are loaded from .env / environment only (never CLI args,")
        print("  which leak into shell history and the process list).")
        print("\nEdit config.py to adjust strategy, risk, stops, etc.")
        sys.exit(1)
    if len(sys.argv) > 4:
        print("[ERROR] Extra arguments are not accepted; put keys in .env, not on the command line.", file=sys.stderr)
        sys.exit(1)
    _, symbol, interval, mode = sys.argv[:4]
    api_key = os.environ.get("BINANCE_API_KEY", "")
    secret = os.environ.get("BINANCE_SECRET") or os.environ.get("BINANCE_API_SECRET", "")
    if mode == "live" and not (api_key and secret):
        print("[ERROR] Live mode requires BINANCE_API_KEY and BINANCE_SECRET in .env.", file=sys.stderr)
        sys.exit(1)
    if mode == "live" and getattr(config, "ALLOW_SHORT", False) and not getattr(config, "USE_FUTURES", False):
        print("[ERROR] ALLOW_SHORT on live requires USE_FUTURES=1 — spot cannot short. Refusing to start.", file=sys.stderr)
        sys.exit(1)
    if mode == "live" and not config.BINANCE_TESTNET and os.environ.get("BINANCE_LIVE_CONFIRM") != "1":
        print("[ERROR] Refusing MAINNET live trading: set BINANCE_LIVE_CONFIRM=1 only when you intend real orders.", file=sys.stderr)
        print("[TIP] Rehearse first with BINANCE_TESTNET=1 (fake funds, testnet.binance.vision keys).", file=sys.stderr)
        sys.exit(1)
    if mode == "live" and config.BINANCE_TESTNET:
        print("[INFO] BINANCE_TESTNET=1 — orders go to testnet (fake funds).")
    if not all([symbol, interval, mode]):
        print("[ERROR] Missing arguments.", file=sys.stderr)
        sys.exit(1)
    if mode not in ("paper", "live"):
        print("Mode must be 'paper' or 'live'", file=sys.stderr)
        sys.exit(1)
    try:
        run_bot(symbol.upper(), interval, mode, api_key, secret)
    except KeyboardInterrupt:
        print("\n\n[INFO] Bot stopped by user. Goodbye!")
        sys.exit(0)

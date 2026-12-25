#!/usr/bin/env python3
"""
Central configuration for the Binance trading bot - v4.

Key insight: RSI oversold + price above SMA = nearly impossible.
Fix: Use SMA SLOPE (rising SMA = uptrend) instead of price vs SMA.
This catches pullbacks in uptrends: "buy the dip" strategy.
"""
import os as _os

# ============================================================
# STRATEGY SETTINGS
# ============================================================
SYMBOL = "BTCUSDT"
INTERVAL = "15m"

RSI_OVERSOLD = 30              # Tuned 2026-12-25: 40 lost on every large backtest; 30 = fewer, less-bad trades (still negative expectancy, see below)
ALLOW_SHORT = _os.environ.get("ALLOW_SHORT", "0") == "1"  # EMA cross-down shorts: paper, or live only with USE_FUTURES (spot refuses)
USE_FUTURES = _os.environ.get("USE_FUTURES", "0") == "1"  # Route live orders to Binance Futures (required for shorts)
ENTRY_MODE = "rsi"               # "rsi" (default) or "ai" (trained model in backtest.py/cli.py AI-first path)
ENTRY_CONFIRM_RSI_CROSS = True   # Adopted 2026-12-25: cut losses on 3/3 large backtests (vs same-candle RSI<30 entries)
RSI_OVERBOUGHT = 78
USE_MACD_CONFIRM = False

# TREND FILTER - checks if SMA is RISING (uptrend), not if price > SMA
USE_TREND_FILTER = True
TREND_SMA_PERIOD = 50
TREND_SLOPE_LOOKBACK = 5       # Compare current SMA to SMA 5 periods ago

# ============================================================
# RISK MANAGEMENT
# ============================================================
RISK_PER_TRADE = 0.02
STOP_LOSS_PCT = 0.012
TAKE_PROFIT_PCT = 0.020
USE_TRAILING_STOP = True
USE_BREAKEVEN_STOP = False    # If True, move SL to entry+fee once price is +BREAKEVEN_AT_PCT up; tested 2026-12-25
BREAKEVEN_AT_PCT = 0.01
ENTRY_REQUIRE_MACD_POS = False  # If True, RSI entries also require MACD histogram > 0; tested 2026-12-25
TRAILING_STOP_PCT = 0.030      # Tuned 2026-12-25: 1.5% trail hurt on all datasets; 3.0% rarely binds

# ============================================================
# POSITION MANAGEMENT
# ============================================================
MAX_POSITIONS = 1
COOLDOWN_SECONDS = 300
MIN_CANDLES_FOR_SIGNAL = 55

# ============================================================
# EXCHANGE SETTINGS
# ============================================================
import os as _os

BINANCE_TESTNET = _os.environ.get("BINANCE_TESTNET", "0") == "1"
SPOT_BASE_URL = "https://testnet.binance.vision" if BINANCE_TESTNET else "https://api.binance.com"
FUTURES_BASE_URL = "https://testnet.binancefuture.com" if BINANCE_TESTNET else "https://fapi.binance.com"

STEP_SIZE = 0.00001
TICK_SIZE = 0.01
MIN_NOTIONAL = 5.0
QUOTE_ASSET = "USDT"

# ============================================================
# PAPER TRADING
# ============================================================
PAPER_BALANCE = 10000.0
TRADING_FEE_PCT = 0.001

# ============================================================
# LOGGING
# ============================================================
LOG_STATUS_EVERY_TICK = True
DB_PATH = "trades.db"
CSV_PATH = "trades_export.csv"

# AI Settings
AI_THRESHOLD = 0.70  # Backtest-proven sweet spot (75% = 100% win rate on ETH)

# WARNING (2026-12-25 large-backtest sweep, 3000x15m BTC/ETH/SOL + 1000x1h BTC):
# every tested variant still had negative expectancy on BTC/ETH 15m. Treat this
# strategy as unproven — paper-trade only until a variant shows robust,
# out-of-sample profit. Do not run live on these defaults.

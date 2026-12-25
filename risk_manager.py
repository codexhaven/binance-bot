#!/usr/bin/env python3
import sys
import os
import math
import json
import time
import subprocess
from typing import Dict, Any, Optional

# Ensure the project root is on the import path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config
from api_client import curl_get, curl_post

def calc_position_size(balance: float, price: float, risk_pct: float, step_size: float, min_notional: float, stop_loss_pct: float = None) -> float:
    """
    Calculates the optimal position size based on account balance and risk percentage.
    Ensures the size adheres to the exchange's step size and minimum notional requirements.

    Args:
        balance: Current available balance in quote currency (e.g., USDT).
        price: Current market price of the asset.
        risk_pct: Percentage of balance to risk (e.g., 0.01 for 1%).
        step_size: The minimum quantity increment allowed by the exchange.
        min_notional: The minimum total order value allowed (qty * price).

    Returns:
        The calculated quantity as a float.
    """
    if price <= 0:
        return 0.0
    if balance < 0:
        return 0.0
    if risk_pct < 0:
        risk_pct = 0.0
    if step_size <= 0:
        step_size = 0.001
    if min_notional < 0:
        min_notional = 0.0

    # Calculate raw size based on risk: risk $ divided by loss per unit if
    # stopped out. Without stop_loss_pct (legacy), size by notional fraction.
    if stop_loss_pct and stop_loss_pct > 0:
        raw_size = (balance * risk_pct) / (price * stop_loss_pct)
    else:
        raw_size = (balance * risk_pct) / price
    
    # Handle step_size precision
    if step_size < 1:
        precision = abs(math.log10(step_size))
    else:
        precision = 0
    
    # Floor to the nearest step size to avoid "precision" errors
    size = math.floor(raw_size * (10**precision)) / (10**precision)
    
    # Never spend more than the balance (spot has no margin here)
    if balance > 0 and price > 0:
        max_qty = math.floor((balance / price) * (10**precision)) / (10**precision)
        size = min(size, max_qty)

    # Below minimum notional: skip the trade instead of sizing up past
    # the intended risk/balance just to satisfy the exchange minimum.
    if size * price < min_notional:
        return 0.0

    return size

def fetch_mark_price(symbol: str, api_key: str, secret: str) -> float:
    """
    Fetches the current mark price for a symbol from the Binance Futures API.
    
    Args:
        symbol: Trading pair (e.g., 'BTCUSDT').
        api_key: Binance API Key.
        secret: Binance Secret Key.

    Returns:
        The mark price as a float. Returns 0.0 on error.
    """
    if not symbol or not isinstance(symbol, str):
        return 0.0
        
    url = f"{config.FUTURES_BASE_URL}/fapi/v1/premiumIndex"
    timestamp = int(time.time() * 1000)
    
    # Mark price endpoint is public, but we use the client wrapper for consistency
    # Note: curl_get handles the signature if required, though premiumIndex is public
    response_str = curl_get(url, api_key, secret, {"symbol": symbol}, timestamp)
    
    try:
        data = json.loads(response_str)
        return float(data['markPrice'])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        print(f"Error fetching mark price for {symbol}: {e}")
        return 0.0

def convert_dust(asset: str, api_key: str, secret: str) -> str:
    """
    Triggers the Binance 'Convert Small Balances to BNB' feature for a specific asset.
    
    Args:
        asset: The asset symbol to convert (e.g., 'ADA').
        api_key: Binance API Key.
        secret: Binance Secret Key.

    Returns:
        The raw JSON response from the API.
    """
    if not asset or not isinstance(asset, str):
        return '{"error": "Invalid asset"}'
        
    url = f"{config.SPOT_BASE_URL}/sapi/v1/asset/assetDustTransfer"
    timestamp = int(time.time() * 1000)
    payload = {"asset": asset}

    return curl_post(url, api_key, secret, payload, timestamp)

def calculate_sl_tp(entry_price: float, side: str, sl_pct: float, tp_pct: float) -> Dict[str, float]:
    """
    Calculates Stop Loss and Take Profit price levels.

    Args:
        entry_price: The price at which the trade was entered.
        side: 'BUY' or 'SELL'.
        sl_pct: Stop loss percentage (e.g., 0.02 for 2%).
        tp_pct: Take profit percentage (e.g., 0.04 for 4%).

    Returns:
        A dictionary containing 'sl' and 'tp' prices.
    """
    if entry_price <= 0:
        raise ValueError("Entry price must be positive")
    if sl_pct < 0 or tp_pct < 0:
        raise ValueError("Percentages must be non-negative")
    side_upper = side.upper()
    if side_upper not in ['BUY', 'SELL']:
        raise ValueError("Side must be either 'BUY' or 'SELL'")
        
    if side_upper == 'BUY':
        sl = entry_price * (1 - sl_pct)
        tp = entry_price * (1 + tp_pct)
    else:  # SELL
        sl = entry_price * (1 + sl_pct)
        tp = entry_price * (1 - tp_pct)
        
    return {"sl": sl, "tp": tp}

if __name__ == "__main__":
    # Simple test suite for risk manager
    print("Testing Risk Manager...")
    
    # Test position sizing
    # Balance 1000, Price 50000, Risk 1%, Step 0.001, MinNotional 5
    size = calc_position_size(1000.0, 50000.0, 0.01, 0.001, 5.0)
    print(f"Calculated Size: {size} (Expected: 0.002)")
    
    # Test SL/TP
    levels = calculate_sl_tp(50000.0, 'BUY', 0.02, 0.05)
    print(f"SL/TP Levels: {levels}") # Expected SL: 49000, TP: 52500
    
    # Edge case tests
    print("\nEdge case tests:")
    print(f"Zero balance: {calc_position_size(0.0, 50000.0, 0.01, 0.001, 5.0)}")
    print(f"Zero price: {calc_position_size(1000.0, 0.0, 0.01, 0.001, 5.0)}")
    print(f"Negative risk: {calc_position_size(1000.0, 50000.0, -0.01, 0.001, 5.0)}")
    print(f"Invalid symbol mark price: {fetch_mark_price('', 'key', 'secret')}")
    try:
        calculate_sl_tp(50000.0, 'INVALID', 0.02, 0.05)
    except ValueError as e:
        print(f"Invalid side caught: {e}")
    try:
        calculate_sl_tp(-50000.0, 'BUY', 0.02, 0.05)
    except ValueError as e:
        print(f"Negative entry price caught: {e}")
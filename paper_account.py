#!/usr/bin/env python3
"""
Persistent fake-money practice account for paper mode.

Paper balance used to reset to config.PAPER_BALANCE on every start, so
practice results were not cumulative. The practice balance now persists
in the same SQLite database as the trade log (trade_logger.DB_PATH):

    python3 paper_account.py status            # show fake balance
    python3 paper_account.py deposit 500       # add fake funds
    python3 paper_account.py reset             # back to config.PAPER_BALANCE
    python3 paper_account.py reset 25000       # back to a custom fake amount

No API keys are needed for any of this — it is entirely simulated.
"""
import os
import sys
import sqlite3
import time

PROJECT_ROOT = os.path.abspath(os.path.dirname(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config
from trade_logger import DB_PATH


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_account (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            balance REAL NOT NULL,
            initial_balance REAL NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def ensure_account() -> dict:
    """Return the practice account, creating it at config.PAPER_BALANCE if missing."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT balance, initial_balance, updated_at FROM paper_account WHERE id = 1"
        ).fetchone()
        if row is None:
            now = int(time.time() * 1000)
            conn.execute(
                "INSERT INTO paper_account (id, balance, initial_balance, updated_at) VALUES (1, ?, ?, ?)",
                (config.PAPER_BALANCE, config.PAPER_BALANCE, now),
            )
            conn.commit()
            return {"balance": config.PAPER_BALANCE, "initial_balance": config.PAPER_BALANCE, "updated_at": now}
        return {"balance": row[0], "initial_balance": row[1], "updated_at": row[2]}
    finally:
        conn.close()


def get_balance():
    """Return the persisted fake balance, or None if no account exists yet."""
    conn = _connect()
    try:
        row = conn.execute("SELECT balance FROM paper_account WHERE id = 1").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def set_balance(amount: float) -> float:
    if amount < 0:
        raise ValueError("balance cannot be negative")
    acct = ensure_account()
    conn = _connect()
    try:
        conn.execute(
            "UPDATE paper_account SET balance = ?, updated_at = ? WHERE id = 1",
            (float(amount), int(time.time() * 1000)),
        )
        conn.commit()
    finally:
        conn.close()
    return float(amount)


def apply_pnl(delta: float) -> float:
    acct = ensure_account()
    return set_balance(max(0.0, acct["balance"] + float(delta)))


def deposit(amount: float) -> float:
    if amount <= 0:
        raise ValueError("deposit amount must be positive")
    acct = ensure_account()
    return set_balance(acct["balance"] + float(amount))


def reset(amount: float = None) -> float:
    target = config.PAPER_BALANCE if amount is None else float(amount)
    if target <= 0:
        raise ValueError("reset amount must be positive")
    ensure_account()
    conn = _connect()
    try:
        conn.execute(
            "UPDATE paper_account SET balance = ?, initial_balance = ?, updated_at = ? WHERE id = 1",
            (target, target, int(time.time() * 1000)),
        )
        conn.commit()
    finally:
        conn.close()
    return target


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="Fake-money practice account (paper mode)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="show fake balance")
    rp = sub.add_parser("reset", help="reset fake balance to PAPER_BALANCE (or given amount)")
    rp.add_argument("amount", nargs="?", type=float)
    dp = sub.add_parser("deposit", help="add fake funds")
    dp.add_argument("amount", type=float)
    args = p.parse_args()

    if args.cmd == "status":
        a = ensure_account()
        print(f"Practice (fake) balance: {a['balance']:.2f} USDT (started at {a['initial_balance']:.2f})")
    elif args.cmd == "reset":
        print(f"Practice balance reset to {reset(args.amount):.2f} USDT (fake money)")
    elif args.cmd == "deposit":
        print(f"Deposited fake funds. New practice balance: {deposit(args.amount):.2f} USDT")

import os
import sqlite3
import time
from flask import g

DB_PATH = os.environ.get("DB_PATH", "shadow_market.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS players(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT UNIQUE NOT NULL,
  pw TEXT NOT NULL,
  token TEXT UNIQUE NOT NULL,
  cash REAL NOT NULL,
  secret_cycle INTEGER NOT NULL DEFAULT -1,
  created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS holdings(
  player_id INTEGER NOT NULL,
  item TEXT NOT NULL,
  qty INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(player_id, item)
);
CREATE TABLE IF NOT EXISTS prices(item TEXT PRIMARY KEY, price REAL NOT NULL);
CREATE TABLE IF NOT EXISTS price_history(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item TEXT NOT NULL, price REAL NOT NULL, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hist ON price_history(item, id);
CREATE TABLE IF NOT EXISTS volume(item TEXT PRIMARY KEY, net REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  player_id INTEGER NOT NULL, item TEXT NOT NULL, side TEXT NOT NULL,
  qty INTEGER NOT NULL, price REAL NOT NULL, fee REAL NOT NULL,
  bm_id INTEGER NOT NULL DEFAULT 0, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trades ON trades(player_id, id);
CREATE TABLE IF NOT EXISTS state(k TEXT PRIMARY KEY, v TEXT);
"""


def connect():
    c = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_=None):
    d = g.pop("db", None)
    if d is not None:
        d.close()


def get_state(db, k, default=None):
    r = db.execute("SELECT v FROM state WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def set_state(db, k, v):
    db.execute("INSERT INTO state(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def init_db(items, cycle_seconds):
    """ينشئ الجداول والأسعار الأولية تلقائياً عند أول تشغيل."""
    c = connect()
    c.executescript(SCHEMA)
    now = time.time()
    for k, base in items.items():
        if not c.execute("SELECT 1 FROM prices WHERE item=?", (k,)).fetchone():
            c.execute("INSERT INTO prices(item,price) VALUES(?,?)", (k, float(base)))
            c.execute("INSERT INTO price_history(item,price,ts) VALUES(?,?,?)", (k, float(base), now))
            c.execute("INSERT INTO volume(item,net) VALUES(?,0)", (k,))
    if get_state(c, "next_tick") is None:
        set_state(c, "next_tick", now + cycle_seconds)
        set_state(c, "cycle", 0)
    return c

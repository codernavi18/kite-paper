"""Local paper ledger. Every write is restricted to SQLite; no broker writes."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import os
from pathlib import Path
import sqlite3


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def paise(value):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0:
            raise ValueError("Amount must be positive")
        cents = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if cents <= 0:
            raise ValueError("Amount must be at least ₹0.01")
        if cents > 1_000_000_000_000:
            raise ValueError("Amount is too large")
        return cents
    except InvalidOperation:
        raise ValueError("Invalid amount") from None


def rupees(value):
    return f"₹{value / 100:,.2f}"


def qty(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError("Quantity must be a positive whole number") from None
    if number <= 0 or number > 1_000_000 or str(number) != str(value):
        raise ValueError("Quantity must be a positive whole number")
    return number


SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS cash_txn (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('deposit','withdrawal')),
  amount INTEGER NOT NULL CHECK(amount>0), at TEXT NOT NULL, note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS instruments (
  symbol TEXT PRIMARY KEY, name TEXT NOT NULL, token INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS lots (
  id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, qty_initial INTEGER NOT NULL,
  qty_open INTEGER NOT NULL, price INTEGER NOT NULL, opened_at TEXT NOT NULL,
  peak INTEGER NOT NULL, max_dd_bp INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL CHECK(side IN ('buy','sell')),
  qty INTEGER NOT NULL, price INTEGER NOT NULL, at TEXT NOT NULL,
  order_id INTEGER, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS closed_trades (
  id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, name TEXT NOT NULL, qty INTEGER NOT NULL,
  invested INTEGER NOT NULL, closing INTEGER NOT NULL, entry_price INTEGER NOT NULL,
  exit_price INTEGER NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT NOT NULL,
  max_dd_bp INTEGER NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_orders (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('entry','exit')),
  symbol TEXT NOT NULL, qty INTEGER NOT NULL, entry_limit INTEGER,
  target INTEGER, stop INTEGER, status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL, filled_at TEXT, fill_price INTEGER,
  source TEXT, note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, direction TEXT NOT NULL,
  price INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL, triggered_at TEXT, source TEXT
);
CREATE TABLE IF NOT EXISTS marks (
  symbol TEXT PRIMARY KEY, price INTEGER NOT NULL, previous_close INTEGER,
  at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, cash INTEGER NOT NULL,
  equity INTEGER NOT NULL, note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS lots_open ON lots(symbol, qty_open);
CREATE INDEX IF NOT EXISTS orders_active ON paper_orders(status, symbol);
"""

PAPER_TABLES = (
    "cash_txn", "instruments", "lots", "fills", "closed_trades",
    "paper_orders", "alerts", "marks", "snapshots", "meta",
)


class Ledger:
    def __init__(self, path):
        path = Path(path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise ValueError("Paper database path must not be a symlink")
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        elif not path.is_file():
            raise ValueError("Paper database path is not a file")
        os.chmod(path, 0o600)
        self.path = path.resolve()
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def one(self, sql, args=()):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def reset_summary(self):
        return {
            "cash": self.cash(),
            "shares": self.one("SELECT COALESCE(SUM(qty_open),0) n FROM lots")["n"],
            "orders": self.one("SELECT COUNT(*) n FROM paper_orders")["n"],
            "alerts": self.one("SELECT COUNT(*) n FROM alerts")["n"],
            "closed_trades": self.one("SELECT COUNT(*) n FROM closed_trades")["n"],
            "transactions": self.one("SELECT COUNT(*) n FROM cash_txn")["n"],
        }

    def data_version(self):
        return self.db.execute("PRAGMA data_version").fetchone()[0]

    def reset(self, expected_version=None):
        """Atomically clear the local paper ledger, including caches and history."""
        if self.db.in_transaction:
            raise ValueError("Finish the current paper transaction before resetting")
        try:
            self.db.execute("BEGIN IMMEDIATE")
            if expected_version is not None and self.data_version() != expected_version:
                raise ValueError("Paper data changed during confirmation; reset cancelled")
            for table in PAPER_TABLES:
                self.db.execute(f"DELETE FROM {table}")
            self.db.commit()
        except ValueError:
            if self.db.in_transaction:
                self.db.rollback()
            raise
        except sqlite3.Error as exc:
            if self.db.in_transaction:
                self.db.rollback()
            raise ValueError(f"Paper reset failed: {exc}") from None

    def register(self, symbol, name, token):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO instruments VALUES (?,?,?)",
                (symbol, name, token),
            )

    def cash(self):
        tx = self.one("SELECT COALESCE(SUM(CASE kind WHEN 'deposit' THEN amount ELSE -amount END),0) v FROM cash_txn")
        fills = self.one("SELECT COALESCE(SUM(CASE side WHEN 'sell' THEN qty*price ELSE -qty*price END),0) v FROM fills")
        return tx["v"] + fills["v"]

    def reserved_cash(self):
        return self.one("SELECT COALESCE(SUM(qty*entry_limit),0) v FROM paper_orders WHERE kind='entry' AND status='active'")["v"]

    def open_qty(self, symbol):
        return self.one("SELECT COALESCE(SUM(qty_open),0) v FROM lots WHERE symbol=?", (symbol,))["v"]

    def reserved_qty(self, symbol):
        return self.one("SELECT COALESCE(SUM(qty),0) v FROM paper_orders WHERE kind='exit' AND status='active' AND symbol=?", (symbol,))["v"]

    def transfer(self, kind, amount, note=""):
        if kind not in ("deposit", "withdrawal"):
            raise ValueError("Invalid cash transaction")
        cents = paise(amount)
        if kind == "withdrawal" and cents > self.cash() - self.reserved_cash():
            raise ValueError("Withdrawal exceeds available paper cash")
        with self.db:
            self.db.execute("INSERT INTO cash_txn(kind,amount,at,note) VALUES (?,?,?,?)", (kind, cents, now(), note))
            self.snapshot(note=kind)

    def buy(self, symbol, amount_qty, price, source="manual", order_id=None, target=None, stop=None, at=None):
        n, cents = qty(amount_qty), paise(price)
        cost = n * cents
        if order_id is None and target and paise(target) <= cents:
            raise ValueError("Target must exceed buy price")
        if order_id is None and stop and paise(stop) >= cents:
            raise ValueError("Stop must be below buy price")
        reserved = self.reserved_cash()
        if order_id:
            own = self.one("SELECT qty*entry_limit amount FROM paper_orders WHERE id=? AND kind='entry' AND status='active'", (order_id,))
            if not own:
                raise ValueError("Active paper entry order not found")
            reserved -= own["amount"]
        if cost > self.cash() - reserved:
            raise ValueError("Insufficient paper cash")
        at = at or now()
        with self.db:
            self.db.execute(
                "INSERT INTO lots(symbol,qty_initial,qty_open,price,opened_at,peak) VALUES (?,?,?,?,?,?)",
                (symbol, n, n, cents, at, cents),
            )
            self.db.execute("INSERT INTO fills(symbol,side,qty,price,at,order_id,source) VALUES (?,?,?,?,?,?,?)", (symbol, "buy", n, cents, at, order_id, source))
            if target or stop:
                self.db.execute(
                    "INSERT INTO paper_orders(kind,symbol,qty,target,stop,created_at) VALUES ('exit',?,?,?,?,?)",
                    (symbol, n, paise(target) if target else None, paise(stop) if stop else None, at),
                )
            self.snapshot(note="buy")

    def sell(self, symbol, amount_qty, price, source="manual", order_id=None, at=None):
        n, cents = qty(amount_qty), paise(price)
        if n > self.open_qty(symbol):
            raise ValueError("Sell quantity exceeds paper holdings")
        if order_id is None and n > self.open_qty(symbol) - self.reserved_qty(symbol):
            raise ValueError("Shares reserved by an active exit order; cancel it first")
        at = at or now()
        name = self.one("SELECT name FROM instruments WHERE symbol=?", (symbol,))["name"]
        remaining = n
        invested = 0
        opened_at = None
        max_dd = 0
        with self.db:
            for lot in self.rows("SELECT * FROM lots WHERE symbol=? AND qty_open>0 ORDER BY opened_at,id", (symbol,)):
                take = min(remaining, lot["qty_open"])
                if take == 0:
                    break
                peak = max(lot["peak"], cents)
                dd = max(lot["max_dd_bp"], max(0, round((peak - cents) * 10000 / peak)))
                self.db.execute("UPDATE lots SET qty_open=qty_open-?,peak=?,max_dd_bp=? WHERE id=?", (take, peak, dd, lot["id"]))
                invested += take * lot["price"]
                opened_at = min(opened_at, lot["opened_at"]) if opened_at else lot["opened_at"]
                max_dd = max(max_dd, dd)
                remaining -= take
            self.db.execute(
                "INSERT INTO closed_trades(symbol,name,qty,invested,closing,entry_price,exit_price,opened_at,closed_at,max_dd_bp,source) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (symbol, name, n, invested, n*cents, round(invested/n), cents, opened_at, at, max_dd, source),
            )
            self.db.execute("INSERT INTO fills(symbol,side,qty,price,at,order_id,source) VALUES (?,?,?,?,?,?,?)", (symbol, "sell", n, cents, at, order_id, source))
            self.snapshot(note="sell")

    def entry_order(self, symbol, amount_qty, limit, target=None, stop=None):
        n, price = qty(amount_qty), paise(limit)
        if n*price > self.cash() - self.reserved_cash():
            raise ValueError("Insufficient unreserved paper cash")
        target_c, stop_c = (paise(target) if target else None), (paise(stop) if stop else None)
        if target_c and target_c <= price:
            raise ValueError("Sell target must exceed buy limit")
        if stop_c and stop_c >= price:
            raise ValueError("Stop must be below buy limit")
        with self.db:
            cur = self.db.execute(
                "INSERT INTO paper_orders(kind,symbol,qty,entry_limit,target,stop,created_at) VALUES ('entry',?,?,?,?,?,?)",
                (symbol, n, price, target_c, stop_c, now()),
            )
            return cur.lastrowid

    def exit_order(self, symbol, amount_qty, target=None, stop=None, at=None):
        n = qty(amount_qty)
        if not target and not stop:
            raise ValueError("Set a target, a stop, or both")
        if n > self.open_qty(symbol) - self.reserved_qty(symbol):
            raise ValueError("Exit quantity exceeds unreserved paper holdings")
        target_c, stop_c = (paise(target) if target else None), (paise(stop) if stop else None)
        if target_c and stop_c and target_c <= stop_c:
            raise ValueError("Target must exceed stop")
        with self.db:
            cur = self.db.execute(
                "INSERT INTO paper_orders(kind,symbol,qty,target,stop,created_at) VALUES ('exit',?,?,?,?,?)",
                (symbol, n, target_c, stop_c, at or now()),
            )
            return cur.lastrowid

    def cancel_order(self, order_id):
        with self.db:
            cur = self.db.execute("UPDATE paper_orders SET status='cancelled' WHERE id=? AND status='active'", (order_id,))
            if not cur.rowcount:
                raise ValueError("Active paper order not found")

    def add_alert(self, symbol, direction, price):
        if direction not in ("above", "below"):
            raise ValueError("Direction must be above or below")
        with self.db:
            cur = self.db.execute("INSERT INTO alerts(symbol,direction,price,created_at) VALUES (?,?,?,?)", (symbol,direction,paise(price),now()))
            return cur.lastrowid

    def cancel_alert(self, alert_id):
        with self.db:
            cur = self.db.execute("UPDATE alerts SET status='cancelled' WHERE id=? AND status='active'", (alert_id,))
            if not cur.rowcount:
                raise ValueError("Active alert not found")

    def observe(self, symbol, price, previous_close=None, at=None):
        cents = paise(price)
        prev = paise(previous_close) if previous_close else None
        at = at or now()
        with self.db:
            self.db.execute(
                """INSERT INTO marks(symbol,price,previous_close,at) VALUES (?,?,?,?)
                   ON CONFLICT(symbol) DO UPDATE SET
                     price=excluded.price,
                     previous_close=COALESCE(excluded.previous_close,marks.previous_close),
                     at=excluded.at""",
                (symbol,cents,prev,at),
            )
            for lot in self.rows("SELECT id,peak,max_dd_bp FROM lots WHERE symbol=? AND qty_open>0 AND opened_at<=?", (symbol,at)):
                peak = max(lot["peak"], cents)
                dd = max(lot["max_dd_bp"], max(0, round((peak-cents)*10000/peak)))
                self.db.execute("UPDATE lots SET peak=?,max_dd_bp=? WHERE id=?", (peak,dd,lot["id"]))

    def snapshot(self, note=""):
        positions = self.rows("SELECT symbol,SUM(qty_open) qty FROM lots WHERE qty_open>0 GROUP BY symbol")
        value = sum(p["qty"] * (self.one("SELECT price FROM marks WHERE symbol=?", (p["symbol"],)) or {"price": 0})["price"] for p in positions)
        cash = self.cash()
        if not note and not positions and not self.one("SELECT 1 FROM cash_txn LIMIT 1") and not self.one("SELECT 1 FROM fills LIMIT 1"):
            return
        # One sampled valuation per minute; cash movements and fills retain their own markers.
        if not note and self.one("SELECT at FROM snapshots ORDER BY id DESC LIMIT 1"):
            last = self.one("SELECT at FROM snapshots ORDER BY id DESC LIMIT 1")["at"]
            if last[:16] == now()[:16]:
                return
        self.db.execute("INSERT INTO snapshots(at,cash,equity,note) VALUES (?,?,?,?)", (now(),cash,cash+value,note))

    def portfolio(self):
        return self.rows("""
          SELECT l.symbol,i.name,SUM(l.qty_open) qty,SUM(l.qty_open*l.price) invested,
                 m.price mark,m.previous_close previous_close,m.at mark_at,
                 MIN(l.opened_at) oldest
          FROM lots l JOIN instruments i ON i.symbol=l.symbol
          LEFT JOIN marks m ON m.symbol=l.symbol
          WHERE l.qty_open>0 GROUP BY l.symbol ORDER BY l.symbol
        """)

    def active_symbols(self):
        return sorted({r["symbol"] for r in self.rows("SELECT symbol FROM lots WHERE qty_open>0 UNION SELECT symbol FROM paper_orders WHERE status='active' UNION SELECT symbol FROM alerts WHERE status='active'")})

    def get_meta(self, key):
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else None

    def set_meta(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key,value))

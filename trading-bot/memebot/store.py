"""SQLite storage. Positions survive restarts, and the learner reads its history here."""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import fields

from .models import Position

SCHEMA = """
CREATE TABLE IF NOT EXISTS positions(
  id INTEGER PRIMARY KEY, mint TEXT, strategy TEXT, source TEXT, paper INTEGER,
  status TEXT, cost INTEGER, qty_initial INTEGER, qty INTEGER, proceeds INTEGER DEFAULT 0,
  fees INTEGER DEFAULT 0, opened REAL, closed REAL, peak REAL DEFAULT 1,
  tp_done INTEGER DEFAULT 0, last_value INTEGER DEFAULT 0, reason TEXT DEFAULT '',
  note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS fills(
  id INTEGER PRIMARY KEY, position INTEGER, ts REAL, side TEXT, paper INTEGER,
  lamports INTEGER, qty INTEGER, pnl INTEGER, reason TEXT, signature TEXT);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY, ts REAL, strategy TEXT, mint TEXT, source TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE INDEX IF NOT EXISTS pos_status ON positions(status);
"""
COLS = [f.name for f in fields(Position)]


def day_start(now: float | None = None) -> float:
    now = time.time() if now is None else now
    return now - now % 86400


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    # -- key/value (control flags, cursors, vet results) --
    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, json.dumps(value)))

    # -- positions --
    def _positions(self, where: str, args=()) -> list[Position]:
        rows = self.db.execute(f"SELECT {','.join(COLS)} FROM positions WHERE {where}", args)
        return [Position(**dict(r)) for r in rows]

    def open_positions(self, paper: bool | None = None) -> list[Position]:
        if paper is None:
            return self._positions("status='open'")
        return self._positions("status='open' AND paper=?", (int(paper),))

    def pending(self) -> list[Position]:
        return self._positions("status='pending'")

    def active_mint(self, mint: str) -> bool:
        return bool(self._positions("mint=? AND status!='closed'", (mint,)))

    def last_closed(self, mint: str) -> float:
        row = self.db.execute("SELECT MAX(closed) FROM positions WHERE mint=?", (mint,)).fetchone()
        return row[0] or 0

    def closed(self, column: str, value: str, limit: int) -> list[Position]:
        assert column in ("strategy", "source")
        # 'external' = the user sold it by hand; the bot does not know the result.
        return self._positions(
            f"status='closed' AND reason!='external' AND {column}=? "
            "ORDER BY closed DESC LIMIT ?", (value, limit))

    def create_pending(self, mint, strategy, source, paper, lamports, note="") -> int:
        cur = self.db.execute(
            "INSERT INTO positions(mint,strategy,source,paper,status,cost,qty_initial,qty,opened,note)"
            " VALUES(?,?,?,?,'pending',?,0,0,?,?)",
            (mint, strategy, source, int(paper), lamports, time.time(), note))
        return cur.lastrowid

    def drop_pending(self, pid: int) -> None:
        self.db.execute("DELETE FROM positions WHERE id=? AND status='pending'", (pid,))

    def confirm(self, pid: int, cost: int, qty: int, fees: int, signature: str) -> None:
        self.db.execute("BEGIN")
        self.db.execute(
            "UPDATE positions SET status='open',cost=?,qty_initial=?,qty=?,fees=?,last_value=? WHERE id=?",
            (cost, qty, qty, fees, cost, pid))
        self.db.execute(
            "INSERT INTO fills(position,ts,side,paper,lamports,qty,pnl,reason,signature)"
            " SELECT id,?,'buy',paper,?,?,?,'entry',? FROM positions WHERE id=?",
            (time.time(), cost, qty, -fees, signature, pid))
        self.db.execute("COMMIT")

    def mark(self, pid: int, value: int, peak: float) -> None:
        self.db.execute("UPDATE positions SET last_value=?,peak=MAX(peak,?) WHERE id=?",
                        (value, peak, pid))

    def record_sell(self, p: Position, qty: int, proceeds: int, fees: int, reason: str,
                    signature: str = "") -> None:
        left = p.qty - qty
        pnl = proceeds - fees - round(p.cost * qty / p.qty_initial)
        value = round(p.last_value * left / p.qty) if p.qty else 0
        now = time.time()
        self.db.execute("BEGIN")
        self.db.execute(
            "UPDATE positions SET qty=?,proceeds=proceeds+?,fees=fees+?,last_value=?,reason=?,"
            "tp_done=MAX(tp_done,?),status=?,closed=? WHERE id=?",
            (left, proceeds, fees, value, reason, int(reason == "take-profit"),
             "open" if left > 0 else "closed", None if left > 0 else now, p.id))
        self.db.execute(
            "INSERT INTO fills(position,ts,side,paper,lamports,qty,pnl,reason,signature)"
            " VALUES(?,?,'sell',?,?,?,?,?,?)",
            (p.id, now, p.paper, proceeds, qty, pnl, reason, signature))
        self.db.execute("COMMIT")

    def close_external(self, pid: int) -> None:
        self.db.execute("UPDATE positions SET status='closed',reason='external',qty=0,last_value=0,"
                        "closed=? WHERE id=?", (time.time(), pid))

    # -- totals --
    def realized(self, paper: bool, since: float = 0) -> int:
        row = self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM fills WHERE paper=? AND ts>=?",
                              (int(paper), since)).fetchone()
        return row[0]

    def paper_cash(self, bankroll: int) -> int:
        row = self.db.execute(
            "SELECT COALESCE(SUM(proceeds-cost-fees),0) FROM positions WHERE paper=1").fetchone()
        return bankroll * (1 + self.get("paper_refills", 0)) + row[0]

    def decide(self, strategy: str, mint: str, source: str, result: str) -> None:
        self.db.execute("INSERT INTO decisions(ts,strategy,mint,source,result) VALUES(?,?,?,?,?)",
                        (time.time(), strategy, mint, source, result))

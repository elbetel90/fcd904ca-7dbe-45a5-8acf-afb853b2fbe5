"""Small SQLite state store for idempotency, approvals and report counts."""

from __future__ import annotations

import json
import sqlite3
import threading
import time


class Store:
    def __init__(self, path=":memory:"):
        self.path = str(path)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA busy_timeout=30000")
            if self.path != ":memory:":
                self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS effects (
                    idempotency_key TEXT PRIMARY KEY,
                    amount_cents INTEGER,
                    action TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS values_store (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS approval_aliases (
                    alias TEXT PRIMARY KEY,
                    ticket_id TEXT NOT NULL,
                    action_key TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS box_actions (
                    ticket_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    week TEXT NOT NULL,
                    delivery_day TEXT NOT NULL,
                    PRIMARY KEY(ticket_id, action)
                );
            """)
            self._db.commit()

    def add_effect(self, idempotency_key, amount_cents, action, result):
        encoded = json.dumps(result, ensure_ascii=False, default=str, sort_keys=True)
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO effects(idempotency_key,amount_cents,action,result_json,created_at) VALUES(?,?,?,?,?)",
                (idempotency_key, amount_cents, action, encoded, time.time()),
            )
            self._db.commit()
            row = self._db.execute("SELECT * FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        return self._effect_row(row)

    def effect(self, idempotency_key):
        with self._lock:
            row = self._db.execute("SELECT * FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
        return self._effect_row(row) if row else None

    @staticmethod
    def _effect_row(row):
        if row is None:
            return None
        return {
            "idempotency_key": row["idempotency_key"],
            "amount_cents": row["amount_cents"],
            "action": row["action"],
            "result": json.loads(row["result_json"]),
        }

    def set_value(self, key, value):
        encoded = json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)
        with self._lock:
            self._db.execute(
                "INSERT INTO values_store(key,value_json,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                (str(key), encoded, time.time()),
            )
            self._db.commit()

    def get_value(self, key, default=None):
        with self._lock:
            row = self._db.execute("SELECT value_json FROM values_store WHERE key=?", (str(key),)).fetchone()
        return json.loads(row[0]) if row else default

    def claim_once(self, idempotency_key, action="effect", amount_cents=None):
        """Atomically reserve a mutation before calling the repeat-safe world tool."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("SELECT * FROM effects WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if row:
                self._db.commit()
                return False, self._effect_row(row)
            self._db.execute(
                "INSERT INTO effects(idempotency_key,amount_cents,action,result_json,created_at) VALUES(?,?,?,?,?)",
                (idempotency_key, amount_cents, action, json.dumps({"in_progress": True}), time.time()),
            )
            self._db.commit()
            return True, None

    def finish_effect(self, idempotency_key, result):
        encoded = json.dumps(result, ensure_ascii=False, default=str, sort_keys=True)
        with self._lock:
            self._db.execute("UPDATE effects SET result_json=? WHERE idempotency_key=?", (encoded, idempotency_key))
            self._db.commit()
        return self.effect(idempotency_key)

    def add_approval_aliases(self, ticket_id, action_key, aliases):
        with self._lock:
            for alias in aliases:
                if isinstance(alias, (str, int)) and str(alias):
                    self._db.execute(
                        "INSERT OR IGNORE INTO approval_aliases(alias,ticket_id,action_key) VALUES(?,?,?)",
                        (str(alias), str(ticket_id), str(action_key)),
                    )
            self._db.commit()

    def find_approval(self, identifiers=(), subject="", summary=""):
        with self._lock:
            for identifier in identifiers:
                if identifier is None:
                    continue
                row = self._db.execute("SELECT ticket_id,action_key FROM approval_aliases WHERE alias=?", (str(identifier),)).fetchone()
                if row:
                    return {"ticket_id": row[0], "action_key": row[1]}
            candidates = self._db.execute("SELECT DISTINCT ticket_id,action_key FROM approval_aliases").fetchall()
        text = " ".join(str(x) for x in (subject, summary) if x)
        for row in candidates:
            if row[0] and row[0] in text:
                return {"ticket_id": row[0], "action_key": row[1]}
        return None

    def record_box_action(self, ticket_id, action, week, delivery_day):
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO box_actions(ticket_id,action,week,delivery_day) VALUES(?,?,?,?)",
                (str(ticket_id), str(action), str(week), str(delivery_day).lower()),
            )
            self._db.commit()

    def report_counts(self, week):
        with self._lock:
            rows = self._db.execute(
                "SELECT action,delivery_day,COUNT(*) AS n FROM box_actions WHERE week=? GROUP BY action,delivery_day",
                (str(week),),
            ).fetchall()
        result = {day: {kind: 0 for kind in ("skip", "pause", "swap")} for day in ("tue", "thu", "sat")}
        for row in rows:
            if row["delivery_day"] in result and row["action"] in result[row["delivery_day"]]:
                result[row["delivery_day"]][row["action"]] = row["n"]
        return result

    def close(self):
        with self._lock:
            self._db.close()

"""P0 副作用动作幂等键存储。"""
from __future__ import annotations

from typing import Any
from contextlib import closing
from p0_store import SQLiteStore, ConflictError, decode, json_text, utc_now


class IdempotencyStore(SQLiteStore):
    def reserve(self, key: str, *, action_id: str, task_id: str, outcome: dict[str, Any] | None = None) -> dict[str, Any]:
        now = utc_now()
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_idempotency WHERE idempotency_key=?", (key,)).fetchone()
            if row is not None:
                data = decode(row)
                if data["action_id"] != action_id or data["task_id"] != task_id:
                    raise ConflictError(f"幂等键已属于其他动作: {key}")
                return data
            con.execute("INSERT INTO p0_idempotency VALUES(?,?,?,?,?,?)", (key, action_id, task_id, json_text(outcome), now, now))
            return decode(con.execute("SELECT * FROM p0_idempotency WHERE idempotency_key=?", (key,)).fetchone())

    def get(self, key: str) -> dict[str, Any] | None:
        with closing(self.connect()) as con:
            return decode(con.execute("SELECT * FROM p0_idempotency WHERE idempotency_key=?", (key,)).fetchone())

    def set_outcome(self, key: str, outcome: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        with self.tx() as con:
            if con.execute("SELECT 1 FROM p0_idempotency WHERE idempotency_key=?", (key,)).fetchone() is None:
                raise KeyError(key)
            con.execute("UPDATE p0_idempotency SET outcome_json=?,updated_at=? WHERE idempotency_key=?", (json_text(outcome), now, key))
            return decode(con.execute("SELECT * FROM p0_idempotency WHERE idempotency_key=?", (key,)).fetchone())

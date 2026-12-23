"""P0 追加式事件存储。重复事件可安全重传，旧序号会被拒绝。"""
from __future__ import annotations

from typing import Any
from contextlib import closing
from p0_store import SQLiteStore, ConflictError, decode, json_text, utc_now


class EventStore(SQLiteStore):
    def append(
        self,
        *,
        event_id: str,
        task_id: str,
        event_type: str,
        action_id: str = "",
        device_id: str = "",
        brand: str = "",
        previous_event_id: str = "",
        event_sequence: int | None = None,
        task_revision: int = 0,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self.tx() as con:
            existing = con.execute("SELECT * FROM p0_events WHERE event_id=?", (event_id,)).fetchone()
            if existing is not None:
                current = decode(existing)
                if current["task_id"] != task_id or current["event_type"] != event_type or current["action_id"] != action_id:
                    raise ConflictError(f"event_id 内容冲突: {event_id}")
                return current
            if con.execute("SELECT 1 FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            last = con.execute("SELECT COALESCE(MAX(event_sequence),0) AS n FROM p0_events WHERE task_id=?", (task_id,)).fetchone()["n"]
            sequence = last + 1 if event_sequence is None else int(event_sequence)
            if sequence <= last:
                raise ConflictError(f"事件序号过旧: {task_id}#{sequence}")
            if sequence != last + 1:
                raise ConflictError(f"事件序号不连续: {task_id}#{sequence}, expected {last + 1}")
            con.execute(
                """INSERT INTO p0_events(event_id,task_id,action_id,event_type,device_id,brand,
                   previous_event_id,event_sequence,task_revision,payload_json,received_at,committed_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (event_id, task_id, action_id, event_type, device_id, brand, previous_event_id,
                 sequence, task_revision, json_text(payload), now, now),
            )
            return decode(con.execute("SELECT * FROM p0_events WHERE event_id=?", (event_id,)).fetchone())

    def get(self, event_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as con:
            return decode(con.execute("SELECT * FROM p0_events WHERE event_id=?", (event_id,)).fetchone())

    def list(self, task_id: str) -> list[dict[str, Any]]:
        with closing(self.connect()) as con:
            return [decode(x) for x in con.execute("SELECT * FROM p0_events WHERE task_id=? ORDER BY event_sequence", (task_id,)).fetchall()]

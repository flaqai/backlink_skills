"""P0 任务定义和当前状态存储。"""
from __future__ import annotations

from typing import Any
from contextlib import closing
from p0_store import SQLiteStore, ConflictError, decode, json_text, utc_now


class TaskStore(SQLiteStore):
    def create(self, task_id: str, spec: dict[str, Any], *, state: str = "queued") -> dict[str, Any]:
        now = utc_now()
        with self.tx() as con:
            try:
                con.execute(
                    "INSERT INTO p0_tasks(task_id,spec_json,state,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (task_id, json_text(spec), state, now, now),
                )
            except Exception as exc:
                if "UNIQUE" in str(exc).upper():
                    raise ConflictError(f"任务已存在: {task_id}") from exc
                raise
            return decode(con.execute("SELECT * FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone())

    def get(self, task_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as con:
            return decode(con.execute("SELECT * FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone())

    def update_state(
        self,
        task_id: str,
        state: str,
        *,
        wait_reason: str = "",
        reconciliation_status: str = "not_required",
        expected_revision: int | None = None,
        last_event_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            current = dict(row)
            if expected_revision is not None and current["task_revision"] != expected_revision:
                raise ConflictError(f"任务版本冲突: {task_id}")
            revision = current["task_revision"] + 1
            updated = con.execute(
                """UPDATE p0_tasks SET state=?,wait_reason=?,reconciliation_status=?,
                   task_revision=?,last_event_id=COALESCE(?,last_event_id),updated_at=?
                   WHERE task_id=? AND task_revision=?""",
                (state, wait_reason, reconciliation_status, revision, last_event_id, now, task_id, current["task_revision"]),
            )
            if updated.rowcount != 1:
                raise ConflictError(f"任务版本冲突: {task_id}")
            return decode(con.execute("SELECT * FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone())

    def list(self, *, state: str | None = None) -> list[dict[str, Any]]:
        with closing(self.connect()) as con:
            if state is None:
                rows = con.execute("SELECT * FROM p0_tasks ORDER BY created_at,task_id").fetchall()
            else:
                rows = con.execute("SELECT * FROM p0_tasks WHERE state=? ORDER BY created_at,task_id", (state,)).fetchall()
            return [decode(row) for row in rows]

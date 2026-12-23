"""P0 动作与 action lease 存储。

此模块只记录和校验动作，不调用浏览器、邮箱或任何外部服务。
"""
from __future__ import annotations

import time
from typing import Any
from contextlib import closing
from p0_store import SQLiteStore, ConflictError, InvalidTransitionError, StaleLeaseError, decode, json_text, new_id, utc_now

TRANSITIONS = {
    "accepted": {"started", "rejected", "expired"},
    "started": {"finished", "reconcile_required", "unknown", "failed"},
    "reconcile_required": {"finished", "unknown", "needs_human"},
    "finished": set(),
    "unknown": set(),
    "failed": set(),
    "rejected": set(),
    "expired": set(),
    "needs_human": set(),
}


class ActionStore(SQLiteStore):
    def create(self, task_id: str, action_type: str, *, effect_class: str, idempotency_key: str, lease_epoch: int, action_id: str | None = None, attempt_number: int = 1) -> tuple[dict[str, Any], bool]:
        action_id = action_id or new_id("act")
        now = utc_now()
        with self.tx() as con:
            if con.execute("SELECT 1 FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            existing = con.execute("SELECT * FROM p0_actions WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if existing is not None:
                if existing["task_id"] != task_id or existing["action_type"] != action_type:
                    raise ConflictError(f"幂等键已用于其他动作: {idempotency_key}")
                return decode(existing), False
            con.execute("INSERT INTO p0_actions(action_id,task_id,action_type,effect_class,idempotency_key,lease_epoch,state,attempt_number,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (action_id, task_id, action_type, effect_class, idempotency_key, lease_epoch, "accepted", attempt_number, now, now))
            return decode(con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone()), True

    def get(self, action_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as con:
            return decode(con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone())

    def list(self, task_id: str) -> list[dict[str, Any]]:
        with closing(self.connect()) as con:
            return [decode(row) for row in con.execute("SELECT * FROM p0_actions WHERE task_id=? ORDER BY created_at,action_id", (task_id,)).fetchall()]

    def acquire_lease(self, action_id: str, owner: str, *, ttl_seconds: float = 60, expected_task_epoch: int | None = None) -> dict[str, Any]:
        now = time.time()
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone()
            if row is None:
                raise KeyError(action_id)
            if expected_task_epoch is not None and int(row["lease_epoch"]) != int(expected_task_epoch):
                raise StaleLeaseError("动作绑定了旧任务租约")
            if row["state"] not in ("accepted", "started", "reconcile_required"):
                raise InvalidTransitionError(f"动作状态不可执行: {row['state']}")
            if row["action_owner"] and row["action_owner"] != owner and row["action_lease_expires"] and row["action_lease_expires"] > now:
                raise ConflictError(f"动作已由 {row['action_owner']} 持有")
            con.execute("UPDATE p0_actions SET action_owner=?,action_lease_expires=?,updated_at=? WHERE action_id=?", (owner, now + ttl_seconds, utc_now(), action_id))
            return decode(con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone())

    def assert_current(self, action_id: str, owner: str) -> dict[str, Any]:
        row = self.get(action_id)
        if row is None:
            raise KeyError(action_id)
        if row["action_owner"] != owner or not row["action_lease_expires"] or float(row["action_lease_expires"]) <= time.time():
            raise StaleLeaseError(action_id)
        return row

    def transition(self, action_id: str, to_state: str, *, owner: str | None = None, expected_task_epoch: int | None = None, outcome: dict[str, Any] | None = None, evidence_manifest_id: str | None = None) -> dict[str, Any]:
        now = utc_now()
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone()
            if row is None:
                raise KeyError(action_id)
            if expected_task_epoch is not None and int(row["lease_epoch"]) != int(expected_task_epoch):
                raise StaleLeaseError("动作绑定了旧任务租约")
            if owner is not None:
                if row["action_owner"] != owner or not row["action_lease_expires"] or float(row["action_lease_expires"]) <= time.time():
                    raise StaleLeaseError(action_id)
            if to_state not in TRANSITIONS.get(row["state"], set()):
                raise InvalidTransitionError(f"{row['state']} -> {to_state}")
            started = now if to_state == "started" and not row["started_at"] else row["started_at"]
            finished = now if to_state in ("finished", "unknown", "failed", "rejected", "expired", "needs_human") else row["finished_at"]
            con.execute("UPDATE p0_actions SET state=?,started_at=?,finished_at=?,outcome_json=COALESCE(?,outcome_json),evidence_manifest_id=COALESCE(?,evidence_manifest_id),updated_at=? WHERE action_id=?", (to_state, started, finished, json_text(outcome) if outcome is not None else None, evidence_manifest_id, now, action_id))
            return decode(con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone())

    def release_lease(self, action_id: str, owner: str) -> dict[str, Any]:
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone()
            if row is None:
                raise KeyError(action_id)
            if row["action_owner"] != owner:
                raise StaleLeaseError(action_id)
            con.execute("UPDATE p0_actions SET action_owner='',action_lease_expires=NULL,updated_at=? WHERE action_id=?", (utc_now(), action_id))
            return decode(con.execute("SELECT * FROM p0_actions WHERE action_id=?", (action_id,)).fetchone())

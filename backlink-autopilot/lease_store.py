"""P0 任务租约存储，使用递增 lease_epoch 拒绝旧执行器。"""
from __future__ import annotations

import time
from typing import Any
from contextlib import closing
from p0_store import SQLiteStore, LeaseConflictError, StaleLeaseError, decode, json_text, utc_now


class LeaseStore(SQLiteStore):
    def claim(self, task_id: str, owner: str, *, ttl_seconds: float = 60, page_identity: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.time()
        with self.tx() as con:
            if con.execute("SELECT 1 FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            row = con.execute("SELECT * FROM p0_leases WHERE task_id=?", (task_id,)).fetchone()
            if row is not None and row["status"] == "active" and row["lease_expires"] > now:
                if row["lease_owner"] != owner:
                    raise LeaseConflictError(f"任务已由 {row['lease_owner']} 持有")
                if page_identity is not None and json_text(page_identity) != row["page_identity_json"]:
                    raise LeaseConflictError("同一执行器不能用新页面覆盖活动租约")
                return decode(row)
            epoch = (int(row["lease_epoch"]) if row else 0) + 1
            values = (task_id, owner, epoch, utc_now(), now + ttl_seconds, now, "active", json_text(page_identity))
            if row is None:
                con.execute("INSERT INTO p0_leases VALUES(?,?,?,?,?,?,?,?)", values)
            else:
                con.execute("UPDATE p0_leases SET lease_owner=?,lease_epoch=?,lease_started=?,lease_expires=?,last_heartbeat=?,status=?,page_identity_json=? WHERE task_id=?", values[1:] + (task_id,))
            return decode(con.execute("SELECT * FROM p0_leases WHERE task_id=?", (task_id,)).fetchone())

    def get(self, task_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as con:
            return decode(con.execute("SELECT * FROM p0_leases WHERE task_id=?", (task_id,)).fetchone())

    def renew(self, task_id: str, owner: str, epoch: int, *, ttl_seconds: float = 60, page_identity: dict[str, Any] | None = None) -> dict[str, Any]:
        now = time.time()
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_leases WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["lease_owner"] != owner or int(row["lease_epoch"]) != int(epoch) or row["status"] != "active" or row["lease_expires"] <= now:
                raise StaleLeaseError(task_id)
            if page_identity is not None and json_text(page_identity) != row["page_identity_json"]:
                raise StaleLeaseError("页面身份变化，拒绝续租")
            con.execute("UPDATE p0_leases SET lease_expires=?,last_heartbeat=? WHERE task_id=? AND lease_epoch=?", (now + ttl_seconds, now, task_id, epoch))
            return decode(con.execute("SELECT * FROM p0_leases WHERE task_id=?", (task_id,)).fetchone())

    def release(self, task_id: str, owner: str, epoch: int, *, status: str = "released") -> dict[str, Any]:
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_leases WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["lease_owner"] != owner or int(row["lease_epoch"]) != int(epoch):
                raise StaleLeaseError(task_id)
            con.execute("UPDATE p0_leases SET status=?,lease_expires=? WHERE task_id=? AND lease_epoch=?", (status, time.time(), task_id, epoch))
            return decode(con.execute("SELECT * FROM p0_leases WHERE task_id=?", (task_id,)).fetchone())

    def assert_current(self, task_id: str, owner: str, epoch: int) -> dict[str, Any]:
        row = self.get(task_id)
        if row is None or row["lease_owner"] != owner or int(row["lease_epoch"]) != int(epoch) or row["status"] != "active" or float(row["lease_expires"]) <= time.time():
            raise StaleLeaseError(task_id)
        return row

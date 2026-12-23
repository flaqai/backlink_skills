"""二号机本地事件 outbox。

事件在本地持久化后才允许执行上传。收到主控 ``event_committed`` 或
``duplicate_event`` 后才标记确认。模块可独立使用，不直接改变任务状态。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Mapping


def _now() -> float:
    return time.time()


def _payload_hash(payload: Mapping[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class OutboxError(ValueError):
    pass


class Outbox:
    """本地可恢复事件队列。"""

    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS outbox (
                event_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                last_attempt_at REAL,
                committed_at REAL,
                last_error TEXT
            )"""
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> "Outbox":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def enqueue(self, payload: Mapping[str, Any], event_id: str | None = None) -> dict[str, Any]:
        data = dict(payload)
        event_id = event_id or str(data.get("event_id") or uuid.uuid4())
        data.setdefault("event_id", event_id)
        if data.get("event_id") != event_id:
            raise OutboxError("event_id 与 payload 不一致")
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        phash = _payload_hash(data)
        row = self.db.execute("SELECT * FROM outbox WHERE event_id=?", (event_id,)).fetchone()
        if row:
            if row["payload_hash"] != phash:
                raise OutboxError("同一 event_id 对应不同 payload")
            return dict(row)
        self.db.execute(
            "INSERT INTO outbox(event_id,payload,payload_hash,state,created_at) VALUES(?,?,?,?,?)",
            (event_id, encoded, phash, "pending", _now()),
        )
        self.db.commit()
        return self.get(event_id)  # type: ignore[return-value]

    def get(self, event_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM outbox WHERE event_id=?", (event_id,)).fetchone()
        return dict(row) if row else None

    def pending(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM outbox WHERE state IN ('pending','sent','received') ORDER BY created_at,event_id LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_sent(self, event_id: str) -> dict[str, Any]:
        row = self.get(event_id)
        if row is None:
            raise OutboxError("未知 event_id")
        if row["state"] == "committed":
            return row
        self.db.execute(
            "UPDATE outbox SET state='sent', attempts=attempts+1, last_attempt_at=? WHERE event_id=?",
            (_now(), event_id),
        )
        self.db.commit()
        return self.get(event_id)  # type: ignore[return-value]

    def mark_received(self, event_id: str) -> dict[str, Any]:
        row = self.get(event_id)
        if row is None:
            raise OutboxError("未知 event_id")
        if row["state"] == "committed":
            return row
        self.db.execute("UPDATE outbox SET state='received' WHERE event_id=?", (event_id,))
        self.db.commit()
        return self.get(event_id)  # type: ignore[return-value]

    def mark_committed(self, event_id: str, acknowledgement: str = "event_committed") -> dict[str, Any]:
        row = self.get(event_id)
        if row is None:
            raise OutboxError("未知 event_id")
        # duplicate_event 代表主控已经拥有相同事件，也可安全确认。
        if acknowledgement not in {"event_committed", "duplicate_event"}:
            raise OutboxError("只有 event_committed 或 duplicate_event 可以确认 outbox")
        if row["state"] != "committed":
            self.db.execute(
                "UPDATE outbox SET state='committed', committed_at=?, last_error=NULL WHERE event_id=?",
                (_now(), event_id),
            )
            self.db.commit()
        return self.get(event_id)  # type: ignore[return-value]

    def mark_failed(self, event_id: str, error: str) -> dict[str, Any]:
        if self.get(event_id) is None:
            raise OutboxError("未知 event_id")
        self.db.execute("UPDATE outbox SET state='pending', last_error=? WHERE event_id=?", (str(error), event_id))
        self.db.commit()
        return self.get(event_id)  # type: ignore[return-value]

    def uncommitted_count(self) -> int:
        row = self.db.execute("SELECT COUNT(*) AS n FROM outbox WHERE state!='committed'").fetchone()
        return int(row["n"])


__all__ = ["Outbox", "OutboxError"]

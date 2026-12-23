"""P0 安全内核共享的 SQLite 工具。

该模块只提供本地持久化和并发控制，不执行任何网页或外部副作用动作。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager, closing
from pathlib import Path
from typing import Any, Iterator


class P0StoreError(RuntimeError):
    """P0 存储层错误。"""


class ConflictError(P0StoreError):
    """版本、幂等键或唯一约束冲突。"""


class StaleLeaseError(P0StoreError):
    """租约已经过期或版本不匹配。"""


class LeaseConflictError(P0StoreError):
    """当前任务被另一执行器持有。"""


class InvalidTransitionError(P0StoreError):
    """动作状态转换不允许。"""


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def json_text(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True)


def decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    value = dict(row)
    for name in ("spec_json", "payload_json", "outcome_json", "manifest_json"):
        if name in value and value[name] is not None:
            try:
                value[name] = json.loads(value[name])
            except (TypeError, ValueError):
                pass
    return value


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS p0_tasks (
    task_id TEXT PRIMARY KEY,
    spec_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    wait_reason TEXT NOT NULL DEFAULT '',
    reconciliation_status TEXT NOT NULL DEFAULT 'not_required',
    task_revision INTEGER NOT NULL DEFAULT 1,
    last_event_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS p0_leases (
    task_id TEXT PRIMARY KEY REFERENCES p0_tasks(task_id) ON DELETE CASCADE,
    lease_owner TEXT NOT NULL,
    lease_epoch INTEGER NOT NULL,
    lease_started TEXT NOT NULL,
    lease_expires REAL NOT NULL,
    last_heartbeat REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    page_identity_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS p0_actions (
    action_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES p0_tasks(task_id) ON DELETE CASCADE,
    action_type TEXT NOT NULL,
    effect_class TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    lease_epoch INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'accepted',
    attempt_number INTEGER NOT NULL DEFAULT 1,
    action_owner TEXT NOT NULL DEFAULT '',
    action_lease_expires REAL,
    evidence_manifest_id TEXT NOT NULL DEFAULT '',
    outcome_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS p0_events (
    event_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES p0_tasks(task_id) ON DELETE CASCADE,
    action_id TEXT NOT NULL DEFAULT '',
    event_type TEXT NOT NULL,
    device_id TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    previous_event_id TEXT NOT NULL DEFAULT '',
    event_sequence INTEGER NOT NULL,
    task_revision INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    received_at TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    UNIQUE(task_id, event_sequence)
);
CREATE TABLE IF NOT EXISTS p0_idempotency (
    idempotency_key TEXT PRIMARY KEY,
    action_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    outcome_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS p0_evidence_manifests (
    evidence_manifest_id TEXT PRIMARY KEY,
    manifest_uri TEXT NOT NULL UNIQUE,
    manifest_hash TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES p0_tasks(task_id) ON DELETE CASCADE,
    action_id TEXT NOT NULL REFERENCES p0_actions(action_id) ON DELETE CASCADE,
    brand TEXT NOT NULL DEFAULT '',
    evidence_revision INTEGER NOT NULL,
    manifest_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'received',
    created_at TEXT NOT NULL,
    committed_at TEXT
);
CREATE INDEX IF NOT EXISTS p0_events_task_sequence ON p0_events(task_id, event_sequence);
CREATE INDEX IF NOT EXISTS p0_actions_task ON p0_actions(task_id, created_at);
"""


class SQLiteStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def init_schema(self) -> None:
        with closing(self.connect()) as con:
            con.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        con = self.connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise
        finally:
            con.close()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"

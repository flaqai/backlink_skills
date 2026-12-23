"""P0 证据清单在权威 SQLite 中的索引。"""
from __future__ import annotations
from typing import Any, Mapping
from p0_store import SQLiteStore, ConflictError, decode, json_text, utc_now


class ManifestStore(SQLiteStore):
    def put(self, manifest: Mapping[str, Any], *, manifest_id: str | None = None, status: str = "received") -> dict[str, Any]:
        uri = str(manifest.get("manifest_uri", ""))
        digest = str(manifest.get("manifest_hash", ""))
        task_id = str(manifest.get("task_id", ""))
        action_id = str(manifest.get("action_id", ""))
        if not uri or not digest or not task_id or not action_id:
            raise ValueError("证据清单缺少身份字段")
        manifest_id = manifest_id or uri
        now = utc_now()
        with self.tx() as con:
            if con.execute("SELECT 1 FROM p0_tasks WHERE task_id=?", (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            if con.execute("SELECT 1 FROM p0_actions WHERE action_id=? AND task_id=?", (action_id, task_id)).fetchone() is None:
                raise KeyError(action_id)
            existing = con.execute("SELECT * FROM p0_evidence_manifests WHERE evidence_manifest_id=?", (manifest_id,)).fetchone()
            if existing:
                if existing["manifest_hash"] != digest or existing["manifest_json"] != json_text(dict(manifest)):
                    raise ConflictError("证据清单身份已存在但内容不同")
                return decode(existing)
            try:
                con.execute("""INSERT INTO p0_evidence_manifests
                    (evidence_manifest_id,manifest_uri,manifest_hash,task_id,action_id,brand,evidence_revision,manifest_json,status,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""", (manifest_id, uri, digest, task_id, action_id,
                    str(manifest.get("brand", "")), int(manifest.get("evidence_revision", 0)), json_text(dict(manifest)), status, now))
            except Exception as exc:
                raise ConflictError("证据清单 URI 或哈希已存在") from exc
            return decode(con.execute("SELECT * FROM p0_evidence_manifests WHERE evidence_manifest_id=?", (manifest_id,)).fetchone())

    def commit(self, manifest_id: str) -> dict[str, Any]:
        with self.tx() as con:
            row = con.execute("SELECT * FROM p0_evidence_manifests WHERE evidence_manifest_id=?", (manifest_id,)).fetchone()
            if row is None:
                raise KeyError(manifest_id)
            if row["status"] != "committed":
                con.execute("UPDATE p0_evidence_manifests SET status='committed',committed_at=? WHERE evidence_manifest_id=?", (utc_now(), manifest_id))
            return decode(con.execute("SELECT * FROM p0_evidence_manifests WHERE evidence_manifest_id=?", (manifest_id,)).fetchone())

    def get(self, manifest_id: str) -> dict[str, Any] | None:
        with self.connect() as con:
            return decode(con.execute("SELECT * FROM p0_evidence_manifests WHERE evidence_manifest_id=?", (manifest_id,)).fetchone())

    def list(self, task_id: str) -> list[dict[str, Any]]:
        with self.connect() as con:
            return [decode(row) for row in con.execute("SELECT * FROM p0_evidence_manifests WHERE task_id=? ORDER BY created_at,evidence_revision", (task_id,)).fetchall()]

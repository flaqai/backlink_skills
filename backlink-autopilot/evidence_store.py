"""P0 证据存储。

证据采用内容寻址。账本保存 ``evidence://sha256/<digest>``，本地路径只作为缓存位置。
本模块不改变任务状态，只负责保存、生成和核验证据清单。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

_EVIDENCE_RE = re.compile(r"^evidence://sha256/([0-9a-f]{64})$")
_MANIFEST_RE = re.compile(r"^manifest://sha256/([0-9a-f]{64})$")


class EvidenceError(ValueError):
    """证据清单或内容无效。"""


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


class EvidenceStore:
    """本地内容寻址证据库。

    目录结构如下：

    ``root/objects/<first-two>/<digest>`` 保存内容。
    ``root/manifests/<digest>.json`` 保存不可变清单。
    """

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)
        self.objects = self.root / "objects"
        self.manifests = self.root / "manifests"
        self.objects.mkdir(parents=True, exist_ok=True)
        self.manifests.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def uri_for_digest(digest: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise EvidenceError("证据哈希必须是 64 位小写 SHA-256")
        return f"evidence://sha256/{digest}"

    @staticmethod
    def digest_for_uri(uri: str) -> str:
        match = _EVIDENCE_RE.fullmatch(uri)
        if not match:
            raise EvidenceError("证据引用必须使用 evidence://sha256/<hash>")
        return match.group(1)

    @staticmethod
    def manifest_digest(manifest: Mapping[str, Any]) -> str:
        body = {k: v for k, v in manifest.items() if k not in {"manifest_hash", "manifest_uri", "status", "committed_at"}}
        return _hash(_canonical(body))

    def put_bytes(self, data: bytes | bytearray | memoryview) -> str:
        content = bytes(data)
        digest = _hash(content)
        path = self.objects / digest[:2] / digest[2:]
        if path.exists():
            if path.read_bytes() != content:
                raise EvidenceError("内容寻址对象已存在但哈希内容不一致")
        else:
            _atomic_write(path, content)
        return self.uri_for_digest(digest)

    def put_text(self, text: str) -> str:
        return self.put_bytes(text.encode("utf-8"))

    def put_json(self, value: Any) -> str:
        return self.put_bytes(_canonical(value))

    def read_uri(self, uri: str) -> bytes:
        digest = self.digest_for_uri(uri)
        path = self.objects / digest[:2] / digest[2:]
        if not path.exists():
            raise EvidenceError(f"证据对象不存在: {uri}")
        content = path.read_bytes()
        if _hash(content) != digest:
            raise EvidenceError(f"证据对象哈希不匹配: {uri}")
        return content

    def build_manifest(
        self,
        *,
        task_id: str,
        action_id: str,
        evidence_revision: int,
        files: Iterable[Mapping[str, Any]],
        brand: str | None = None,
    ) -> dict[str, Any]:
        if not task_id or not action_id:
            raise EvidenceError("证据清单必须绑定 task_id 和 action_id")
        if int(evidence_revision) < 1:
            raise EvidenceError("evidence_revision 必须从 1 开始")
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in files:
            uri = str(item.get("uri", ""))
            digest = self.digest_for_uri(uri)
            if uri in seen:
                raise EvidenceError("证据清单不能重复引用同一对象")
            seen.add(uri)
            # read_uri 同时验证对象存在和哈希完整性
            content = self.read_uri(uri)
            expected = item.get("sha256", digest)
            if expected != digest or _hash(content) != digest:
                raise EvidenceError("证据清单中的 SHA-256 与对象不一致")
            entry = {
                "uri": uri,
                "sha256": digest,
                "size": len(content),
            }
            if item.get("name"):
                entry["name"] = str(item["name"])
            if item.get("kind"):
                entry["kind"] = str(item["kind"])
            entries.append(entry)
        entries.sort(key=lambda x: (x.get("name", ""), x["uri"]))
        manifest: dict[str, Any] = {
            "schema": "evidence-manifest-v1",
            "task_id": task_id,
            "action_id": action_id,
            "evidence_revision": int(evidence_revision),
            "files": entries,
            "created_at": _utc(),
        }
        if brand:
            manifest["brand"] = brand
        digest = self.manifest_digest(manifest)
        manifest["manifest_hash"] = digest
        manifest["manifest_uri"] = f"manifest://sha256/{digest}"
        return manifest

    def validate_manifest(
        self,
        manifest: Mapping[str, Any],
        *,
        task_id: str | None = None,
        action_id: str | None = None,
        brand: str | None = None,
    ) -> dict[str, Any]:
        if manifest.get("schema") != "evidence-manifest-v1":
            raise EvidenceError("未知的证据清单版本")
        if task_id is not None and manifest.get("task_id") != task_id:
            raise EvidenceError("证据清单与任务不匹配")
        if action_id is not None and manifest.get("action_id") != action_id:
            raise EvidenceError("证据清单与动作不匹配")
        if brand is not None and manifest.get("brand") != brand:
            raise EvidenceError("证据清单与品牌不匹配")
        try:
            revision = int(manifest["evidence_revision"])
        except (KeyError, TypeError, ValueError) as exc:
            raise EvidenceError("证据清单缺少有效 evidence_revision") from exc
        if revision < 1 or not isinstance(manifest.get("files"), list):
            raise EvidenceError("证据清单格式无效")
        expected_hash = str(manifest.get("manifest_hash", ""))
        if expected_hash != self.manifest_digest(manifest):
            raise EvidenceError("证据清单哈希不匹配")
        expected_uri = f"manifest://sha256/{expected_hash}"
        if manifest.get("manifest_uri") != expected_uri:
            raise EvidenceError("证据清单 URI 不匹配")
        seen: set[str] = set()
        for item in manifest["files"]:
            if not isinstance(item, Mapping):
                raise EvidenceError("证据清单文件项格式无效")
            uri = str(item.get("uri", ""))
            if uri in seen:
                raise EvidenceError("证据清单存在重复对象")
            seen.add(uri)
            digest = self.digest_for_uri(uri)
            if item.get("sha256") != digest:
                raise EvidenceError("证据文件哈希不匹配")
            content = self.read_uri(uri)
            if item.get("size") != len(content):
                raise EvidenceError("证据文件大小不匹配")
        return dict(manifest)

    def commit_manifest(self, manifest: Mapping[str, Any], **scope: str) -> dict[str, Any]:
        checked = self.validate_manifest(manifest, **scope)
        digest = str(checked["manifest_hash"])
        path = self.manifests / f"{digest}.json"
        existing = None
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if existing != checked and existing.get("manifest_hash") != digest:
                raise EvidenceError("同一 manifest_hash 对应不同清单")
        if existing is None:
            committed = dict(checked)
            committed["status"] = "committed"
            committed["committed_at"] = _utc()
            _atomic_write(path, _canonical(committed) + b"\n")
        else:
            committed = existing
        return committed

    def load_manifest(self, manifest_uri: str) -> dict[str, Any]:
        match = _MANIFEST_RE.fullmatch(manifest_uri)
        if not match:
            raise EvidenceError("清单引用必须使用 manifest://sha256/<hash>")
        path = self.manifests / f"{match.group(1)}.json"
        if not path.exists():
            raise EvidenceError("证据清单不存在")
        return self.validate_manifest(json.loads(path.read_text(encoding="utf-8")))

"""轻量会话登记，防止同一批次同一品牌重复启动执行器。

它只保存调度事实，不替代品牌账本，也不决定页面动作。
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ACTIVE = {"starting", "working", "stop_requested"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def registry_path(batch_dir: str | Path) -> Path:
    return Path(batch_dir) / "session-registry.json"


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"sessions": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"sessions": {}}
    return value if isinstance(value, dict) and isinstance(value.get("sessions"), dict) else {"sessions": {}}


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def claim(batch_dir: str | Path, brand: str, session_id: str, *, mode: str = "chat", retry_id: str = "") -> dict[str, Any]:
    """登记一个品牌会话，已有活动会话时返回拒绝信息。"""
    path = registry_path(batch_dir)
    value = _read(path)
    old = value["sessions"].get(brand)
    if isinstance(old, dict) and old.get("state") in ACTIVE and old.get("session_id") != session_id:
        return {"claimed": False, "reason": "active_session_exists", "existing": old}
    record = {
        "brand": brand,
        "session_id": session_id,
        "mode": mode,
        "retry_id": retry_id,
        "state": "starting",
        "updated_at": _now(),
    }
    value["sessions"][brand] = record
    _write(path, value)
    return {"claimed": True, "record": record}


def update(batch_dir: str | Path, brand: str, session_id: str, state: str, **extra: Any) -> bool:
    path = registry_path(batch_dir)
    value = _read(path)
    current = value["sessions"].get(brand)
    if not isinstance(current, dict) or current.get("session_id") != session_id:
        return False
    current.update(extra)
    current["state"] = state
    if "updated_at" not in extra:
        current["updated_at"] = _now()
    _write(path, value)
    return True


def release(batch_dir: str | Path, brand: str, session_id: str, *, reason: str = "") -> bool:
    return update(batch_dir, brand, session_id, "done", reason=reason)


def active(batch_dir: str | Path, brand: str) -> dict[str, Any] | None:
    current = _read(registry_path(batch_dir))["sessions"].get(brand)
    return current if isinstance(current, dict) and current.get("state") in ACTIVE else None

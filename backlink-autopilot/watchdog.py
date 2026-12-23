"""轻量会话看门器。

只读取会话登记和批次账本，发现长时间无进展时写入事件。
它不启动浏览器、不点击页面，也不直接重启模型。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from session_registry import registry_path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def check(batch_dir: str | Path, stale_seconds: int = 180) -> list[dict[str, Any]]:
    root = Path(batch_dir)
    path = registry_path(root)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [{"type": "registry_unreadable", "at": _now()}]
    events: list[dict[str, Any]] = []
    now = time.time()
    for brand, record in (data.get("sessions") or {}).items():
        if record.get("state") not in {"starting", "working", "stop_requested"}:
            continue
        if record.get("process_alive") is False:
            events.append({"type": "executor_unresponsive", "brand": brand,
                           "session_id": record.get("session_id"), "at": _now()})
            continue
        if record.get("browser_connected") is False:
            events.append({"type": "browser_disconnected", "brand": brand,
                           "session_id": record.get("session_id"), "at": _now()})
            continue
        updated = record.get("updated_at")
        age = None
        if updated:
            try:
                age = now - datetime.fromisoformat(updated).timestamp()
            except ValueError:
                pass
        if age is not None and age >= stale_seconds:
            events.append({
                "type": "executor_stalled",
                "brand": brand,
                "session_id": record.get("session_id"),
                "age_seconds": int(age),
                "at": _now(),
            })
    return events


def record_events(batch_dir: str | Path, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """追加事件并去重，返回本次新事件。"""
    path = Path(batch_dir) / "watchdog-events.jsonl"
    seen: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                seen.add(json.loads(line)["event_id"])
            except (ValueError, KeyError):
                continue
    fresh = []
    with path.open("a", encoding="utf-8") as stream:
        for event in events:
            marker = json.dumps({k: event.get(k) for k in ("type", "brand", "session_id")}, sort_keys=True)
            event_id = hashlib.sha256(marker.encode()).hexdigest()
            if event_id in seen:
                continue
            event = dict(event, event_id=event_id)
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            seen.add(event_id)
            fresh.append(event)
    return fresh


def notify_master(session_id: str, events: list[dict[str, Any]], environment: str | None = None) -> bool:
    if not events:
        return False
    text = "看门器发现异常，请立即读取账本和证据并处理：" + json.dumps(events, ensure_ascii=False)
    command = ["orca", "agent", "send", "--id", f"orca_session_id:{session_id}", "--now", "--text", text]
    if environment:
        command[3:3] = ["--environment", environment]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    return result.returncode == 0


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("batch_dir")
    parser.add_argument("--stale-seconds", type=int, default=180)
    parser.add_argument("--master-session")
    parser.add_argument("--environment")
    args = parser.parse_args()
    events = record_events(args.batch_dir, check(args.batch_dir, args.stale_seconds))
    notified = notify_master(args.master_session, events, args.environment) if args.master_session else False
    print(json.dumps({"events": events, "notified": notified}, ensure_ascii=False))


if __name__ == "__main__":
    main()

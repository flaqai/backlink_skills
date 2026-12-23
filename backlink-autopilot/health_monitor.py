"""任务健康监控。

HealthMonitor 只生成监控事件，不直接改变任务状态，也不写入 ``blocked``。
"""
from __future__ import annotations

import time
from typing import Any, Mapping


def _now() -> float:
    return time.time()


class HealthMonitor:
    def __init__(
        self,
        *,
        process_timeout: float = 90.0,
        progress_timeout: float = 600.0,
        page_timeout: float = 600.0,
        event_timeout: float = 600.0,
        action_timeout: float = 900.0,
        retry_limit: int = 3,
        outbox_limit: int = 100,
        disk_free_limit: int = 100 * 1024 * 1024,
    ) -> None:
        self.process_timeout = process_timeout
        self.progress_timeout = progress_timeout
        self.page_timeout = page_timeout
        self.event_timeout = event_timeout
        self.action_timeout = action_timeout
        self.retry_limit = retry_limit
        self.outbox_limit = outbox_limit
        self.disk_free_limit = disk_free_limit
        self._emitted: set[tuple[str, str]] = set()

    def _event(self, task_id: str, event_type: str, reason: str, *, now: float, payload: Mapping[str, Any] | None = None, key: str | None = None) -> dict[str, Any] | None:
        marker = (task_id, key or event_type)
        if marker in self._emitted:
            return None
        self._emitted.add(marker)
        result: dict[str, Any] = {
            "event_type": event_type,
            "task_id": task_id,
            "reason": reason,
            "severity": "warning",
            "at": now,
        }
        if payload:
            result["payload"] = dict(payload)
        return result

    def reset(self, task_id: str | None = None) -> None:
        if task_id is None:
            self._emitted.clear()
        else:
            self._emitted = {item for item in self._emitted if item[0] != task_id}

    def check(self, snapshot: Mapping[str, Any], *, now: float | None = None) -> list[dict[str, Any]]:
        """根据快照生成监控事件。

        时间字段可以是 Unix 时间戳。缺失字段不会被猜测为超时。
        """
        current = _now() if now is None else float(now)
        task_id = str(snapshot.get("task_id") or "unknown")
        events: list[dict[str, Any]] = []

        def age(field: str) -> float | None:
            value = snapshot.get(field)
            if value is None:
                return None
            try:
                return max(0.0, current - float(value))
            except (TypeError, ValueError):
                return None

        def add(event_type: str, reason: str, *, payload: Mapping[str, Any] | None = None, key: str | None = None) -> None:
            event = self._event(task_id, event_type, reason, now=current, payload=payload, key=key)
            if event:
                events.append(event)

        process_age = age("last_heartbeat")
        if process_age is not None and process_age > self.process_timeout:
            add("process_heartbeat_timeout", "进程心跳超时", payload={"age": process_age})

        progress_age = age("last_progress_at")
        if progress_age is not None and progress_age > self.progress_timeout:
            add("task_stalled", "任务长时间没有进展", payload={"age": progress_age})

        page_age = age("last_page_read_at")
        if page_age is not None and page_age > self.page_timeout:
            add("page_read_stalled", "页面长时间没有回读", payload={"age": page_age})

        event_age = age("last_event_at")
        if event_age is not None and event_age > self.event_timeout:
            add("event_stalled", "任务长时间没有新事件", payload={"age": event_age})

        action_age = age("last_action_at")
        if action_age is not None and action_age > self.action_timeout and snapshot.get("active_action"):
            add("action_stalled", "动作长时间未结束", payload={"age": action_age, "action_id": snapshot.get("active_action")})

        retries = snapshot.get("retry_count")
        try:
            retries_int = int(retries) if retries is not None else 0
        except (TypeError, ValueError):
            retries_int = 0
        if retries_int >= self.retry_limit:
            add("retry_loop_detected", "同一动作重复尝试过多", payload={"retry_count": retries_int})

        if snapshot.get("browser_connected") is False:
            add("browser_disconnected", "浏览器连接已断开")

        try:
            outbox_size = int(snapshot.get("outbox_pending", 0))
        except (TypeError, ValueError):
            outbox_size = 0
        if outbox_size > self.outbox_limit:
            add("outbox_backlog", "本地事件队列积压", payload={"pending": outbox_size})

        try:
            disk_free = int(snapshot.get("disk_free_bytes")) if snapshot.get("disk_free_bytes") is not None else None
        except (TypeError, ValueError):
            disk_free = None
        if disk_free is not None and disk_free < self.disk_free_limit:
            add("disk_space_low", "本地磁盘空间不足", payload={"free_bytes": disk_free})

        return events


__all__ = ["HealthMonitor"]

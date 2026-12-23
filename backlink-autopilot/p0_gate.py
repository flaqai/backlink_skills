"""旧业务执行器接入 P0 的统一门禁。

默认模式为 off，不改变旧批次。shadow 只记录动作观察。enforce 要求有效
P0 task、task lease 和 action lease，缺少任一项都拒绝副作用动作。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

from command_protocol import CommandRejected, validate_command
from policy_engine import effect_class


class P0GateDenied(CommandRejected):
    pass


class P0Gate:
    def __init__(self, *, kernel: Any | None = None, mode: str | None = None,
                 role: str = "brand_worker", policy: Mapping[str, Any] | None = None,
                 shadow_log: str | Path | None = None):
        self.kernel = kernel
        if mode is None:
            if os.environ.get("P0_ENFORCE") == "1":
                mode = "enforce"
            elif os.environ.get("P0_SHADOW") == "1":
                mode = "shadow"
            else:
                mode = os.environ.get("SPD_P0_MODE", "off")
        self.mode = str(mode).lower()
        if self.mode not in {"off", "shadow", "enforce"}:
            raise ValueError("SPD_P0_MODE 必须是 off、shadow 或 enforce")
        self.role = role
        self.policy = dict(policy or {})
        self.shadow_log = Path(shadow_log or os.environ.get("SPD_P0_SHADOW_LOG", "data/p0-shadow/events.jsonl"))

    def _context(self, session: Any, action_type: str, **extra: Any) -> dict[str, Any]:
        context = dict(getattr(session, "p0_context", {}) or {})
        context.update(extra)
        return {
            "task_id": str(context.get("task_id") or getattr(session, "q", "")),
            "brand": str(context.get("brand") or getattr(session, "brand", "")),
            "round": context.get("round") if context.get("round") is not None else getattr(getattr(session, "job", {}), "get", lambda *_: None)("round"),
            "device_id": str(context.get("device_id") or context.get("owner") or "legacy-worker"),
            "lease_epoch": context.get("lease_epoch"),
            "expected_revision": context.get("expected_revision"),
            "page_identity": context.get("page_identity"),
            "action_id": context.get("action_id"),
            "idempotency_key": context.get("idempotency_key"),
            "action_type": action_type,
            "command_id": str(context.get("command_id") or f"legacy-{getattr(session, 'q', 'task')}-{action_type}"),
        }

    def _write_shadow(self, item: Mapping[str, Any]) -> None:
        self.shadow_log.parent.mkdir(parents=True, exist_ok=True)
        with self.shadow_log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(item), ensure_ascii=False, sort_keys=True) + "\n")

    def check_state(self, session: Any, fields: Mapping[str, Any]) -> dict[str, Any]:
        status = str((fields or {}).get("Status", "")).strip()
        if status in FINAL_STATUS_FIELDS and self.mode == "enforce":
            raise P0GateDenied("最终任务状态必须由 state_reducer 生成")
        if status in FINAL_STATUS_FIELDS and self.mode == "shadow":
            context = self._context(session, "state_write", status=status)
            self._write_shadow({"event_type": "legacy_state_write_observed", "status": status, **context})
            return {"allowed": True, "mode": "shadow", "shadow": True, **context}
        return {"allowed": True, "mode": self.mode, "status": status}

    def check(self, session: Any, action_type: str, **extra: Any) -> dict[str, Any]:
        context = self._context(session, action_type, **extra)
        item = {
            "event_type": "legacy_action_observed" if self.mode == "shadow" else "legacy_action_checked",
            "at": time.time(),
            "mode": self.mode,
            "effect_class": effect_class(action_type),
            **context,
        }
        if self.mode == "off":
            return {"allowed": True, "mode": "off", **context}
        if self.mode == "shadow":
            self._write_shadow(item)
            return {"allowed": True, "mode": "shadow", "shadow": True, **context}
        if self.kernel is None:
            raise P0GateDenied("P0 action lease required")
        if effect_class(action_type) not in {"read_only", "local_reversible"}:
            if not context.get("action_id") or not context.get("idempotency_key") or context.get("lease_epoch") is None:
                raise P0GateDenied("副作用动作缺少 action_id、idempotency_key 或 lease_epoch")
        try:
            result = self.kernel.accept_command(context, role=self.role, policy=self.policy)
        except Exception as exc:
            raise P0GateDenied(str(exc)) from exc
        return {"allowed": True, "mode": "enforce", **result}


FINAL_STATUS_FIELDS = {
    "submitted", "submission outcome unknown", "email send outcome unknown",
    "published", "blocked", "blocked — manual verification",
    "blocked — missing verified data", "blocked — account or email policy",
    "closed", "unknown",
}


def gate_legacy_state(session: Any, fields: Mapping[str, Any]) -> dict[str, Any]:
    gate = getattr(session, "p0_gate", None) or _DEFAULT_GATE
    return gate.check_state(session, fields)


_DEFAULT_GATE = P0Gate()


def gate_legacy_action(session: Any, action_type: str, **extra: Any) -> dict[str, Any]:
    gate = getattr(session, "p0_gate", None) or _DEFAULT_GATE
    return gate.check(session, action_type, **extra)

"""SPD P0 影子模式适配器。

影子模式旁路记录旧执行器的命令、动作、事件和证据引用，并生成 P0 投影用于对账。
它不阻止旧执行器，不调用浏览器，不发送邮件，也不访问外部站点。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Mapping

from p0_store import ConflictError
from p0_kernel import P0Kernel
from policy_engine import EFFECT_CLASSES


class ShadowAdapter:
    def __init__(self, *, db_path: str | Path, evidence_root: str | Path,
                 journal_path: str | Path | None = None, batch_id: str = "",
                 device_id: str = "shadow"):
        self.kernel = P0Kernel(db_path, evidence_root)
        self.batch_id = batch_id
        self.device_id = device_id
        self.journal_path = Path(journal_path) if journal_path else Path(db_path).with_suffix(".shadow.jsonl")
        self.journal_path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, record: Mapping[str, Any]) -> dict[str, Any]:
        data = dict(record)
        data.setdefault("shadow", True)
        data.setdefault("batch_id", self.batch_id)
        data.setdefault("device_id", self.device_id)
        data.setdefault("at", time.time())
        line = json.dumps(data, ensure_ascii=False, sort_keys=True)
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
        return data

    @staticmethod
    def _event_id(task_id: str, event_type: str, payload: Mapping[str, Any] | None = None) -> str:
        body = json.dumps({"task_id": task_id, "event_type": event_type, "payload": payload or {}}, ensure_ascii=False, sort_keys=True)
        return "shadow-" + hashlib.sha256(body.encode()).hexdigest()[:32]

    def ensure_task(self, task_id: str, spec: Mapping[str, Any]) -> dict[str, Any]:
        existing = self.kernel.tasks.get(task_id)
        if existing:
            return existing
        record = self._write({"kind": "task_observed", "task_id": task_id, "spec": dict(spec)})
        return self.kernel.create_task(task_id, dict(spec))

    def observe_command(self, *, task_id: str, action_type: str, legacy_owner: str = "legacy",
                        command_id: str = "", page_identity: Mapping[str, Any] | None = None,
                        idempotency_key: str = "") -> dict[str, Any]:
        """记录旧执行器准备调用的命令。返回值不影响旧执行器。"""
        effect = EFFECT_CLASSES.get(action_type, "unknown")
        result = self._write({
            "kind": "legacy_command_observed", "task_id": task_id, "command_id": command_id,
            "action_type": action_type, "effect_class": effect, "legacy_owner": legacy_owner,
            "page_identity": dict(page_identity or {}), "idempotency_key": idempotency_key,
            "p0_gate": "shadow_only", "legacy_allowed": True,
        })
        return result

    def observe_event(self, *, task_id: str, event_type: str, action_id: str = "",
                      payload: Mapping[str, Any] | None = None, brand: str = "",
                      page_identity: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """把旧执行器事实映射为 P0 事件。直接状态字段会被记录为观察值，不会写入 P0 状态。"""
        payload = dict(payload or {})
        if event_type in {"submitted", "blocked", "closed", "unknown"}:
            payload = {"legacy_state_observed": event_type, **payload}
            event_type = "legacy_state_observed"
        event_id = self._event_id(task_id, event_type, payload)
        self._write({"kind": "legacy_event_observed", "task_id": task_id, "event_id": event_id,
                     "event_type": event_type, "action_id": action_id, "brand": brand,
                     "payload": payload, "page_identity": dict(page_identity or {})})
        task = self.kernel.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        try:
            event = self.kernel.append_event(event_id=event_id, task_id=task_id, event_type=event_type,
                                             action_id=action_id, device_id=self.device_id, brand=brand,
                                             payload=payload)
        except ConflictError:
            event = self.kernel.events.get(event_id)
        return event

    def observe_result(self, *, task_id: str, action_type: str, outcome: Mapping[str, Any],
                       action_id: str = "", evidence_refs: list[str] | None = None) -> dict[str, Any]:
        return self._write({"kind": "legacy_result_observed", "task_id": task_id,
                            "action_id": action_id, "action_type": action_type,
                            "outcome": dict(outcome), "evidence_refs": list(evidence_refs or []),
                            "p0_gate": "shadow_only", "legacy_allowed": True})

    def project(self, task_id: str) -> dict[str, Any]:
        return self.kernel.project(task_id)

    @staticmethod
    def compare(legacy: Mapping[str, Any], p0: Mapping[str, Any]) -> dict[str, Any]:
        fields = ("state", "brand", "page_identity", "attempt_count", "action_id")
        differences = {}
        for field in fields:
            left, right = legacy.get(field), p0.get(field)
            if left != right:
                differences[field] = {"legacy": left, "p0": right}
        return {"match": not differences, "differences": differences}

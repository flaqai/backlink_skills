"""P0 安全内核门面。

该模块把任务、租约、动作、事件和证据索引串成一个本地控制面。它不调用浏览器、邮箱或外部站点。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Mapping

from action_store import ActionStore
from command_protocol import validate_command
from event_store import EventStore
from evidence_store import EvidenceStore
from lease_store import LeaseStore
from manifest_store import ManifestStore
from policy_engine import authorize, effect_class
from p0_store import SQLiteStore, StaleLeaseError, InvalidTransitionError
from state_reducer import reduce_state
from task_store import TaskStore


class ReleaseRejected(RuntimeError):
    pass


class P0Kernel:
    def __init__(self, db_path: str | Path, evidence_root: str | Path):
        self.db = SQLiteStore(db_path)
        self.tasks = TaskStore(db_path)
        self.events = EventStore(db_path)
        self.leases = LeaseStore(db_path)
        self.actions = ActionStore(db_path)
        self.manifests = ManifestStore(db_path)
        self.evidence = EvidenceStore(evidence_root)

    def create_task(self, task_id: str, spec: Mapping[str, Any]) -> dict[str, Any]:
        return self.tasks.create(task_id, dict(spec))

    def claim_task(self, task_id: str, owner: str, *, ttl_seconds: float = 60,
                   page_identity: Mapping[str, Any] | None = None) -> dict[str, Any]:
        lease = self.leases.claim(task_id, owner, ttl_seconds=ttl_seconds, page_identity=dict(page_identity or {}))
        current = self.tasks.get(task_id)
        if current and current["state"] == "queued":
            self.tasks.update_state(task_id, "running", expected_revision=current["task_revision"])
        return lease

    def renew_lease(self, task_id: str, owner: str, epoch: int, *, ttl_seconds: float = 60,
                    page_identity: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return self.leases.renew(task_id, owner, epoch, ttl_seconds=ttl_seconds, page_identity=dict(page_identity or {}))

    def create_action(self, task_id: str, action_type: str, *, idempotency_key: str,
                      lease_owner: str, lease_epoch: int, policy: Mapping[str, Any] | None = None,
                      attempt_number: int = 1) -> dict[str, Any]:
        lease = self.leases.assert_current(task_id, lease_owner, lease_epoch)
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        spec = task.get("spec_json", {}) or {}
        brand = spec.get("brand", "")
        cls = authorize(role="brand_worker", action_type=action_type, brand=brand, policy=policy)
        action, _ = self.actions.create(task_id, action_type, effect_class=cls,
                                        idempotency_key=idempotency_key, lease_epoch=lease["lease_epoch"],
                                        attempt_number=attempt_number)
        self.actions.acquire_lease(action["action_id"], lease_owner, expected_task_epoch=lease["lease_epoch"])
        return self.actions.get(action["action_id"])

    def accept_command(self, command: Mapping[str, Any], *, role: str,
                       policy: Mapping[str, Any] | None = None,
                       current_page: Mapping[str, Any] | None = None) -> dict[str, Any]:
        task = self.tasks.get(str(command.get("task_id", "")))
        if task is None:
            raise KeyError(command.get("task_id"))
        lease = self.leases.get(task["task_id"])
        if lease is None:
            raise StaleLeaseError(task["task_id"])
        action = None
        if command.get("action_id"):
            action = self.actions.get(str(command["action_id"]))
        checked = validate_command(command, task, lease, role=role, policy=policy,
                                   action=action, current_page=current_page)
        return {"status": "accepted", **checked}

    def append_event(self, *, event_id: str, task_id: str, event_type: str,
                     action_id: str = "", device_id: str = "", brand: str = "",
                     previous_event_id: str = "", event_sequence: int | None = None,
                     payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        result = self.events.append(event_id=event_id, task_id=task_id, event_type=event_type,
                                    action_id=action_id, device_id=device_id, brand=brand,
                                    previous_event_id=previous_event_id,
                                    event_sequence=event_sequence, payload=dict(payload or {}))
        self.project(task_id)
        return result

    def project(self, task_id: str) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        manifests = {x["evidence_manifest_id"]: x for x in self.manifests.list(task_id)}
        projection = reduce_state(task, self.events.list(task_id), evidence=manifests)
        # Reducer 是唯一的状态写入入口，使用 CAS 防止两个主控覆盖状态。
        if projection["state"] != task["state"] or projection["wait_reason"] != task["wait_reason"] or projection["last_event_id"] != task["last_event_id"]:
            return self.tasks.update_state(task_id, projection["state"],
                                           wait_reason=projection["wait_reason"],
                                           reconciliation_status=projection["reconciliation_status"],
                                           expected_revision=task["task_revision"],
                                           last_event_id=projection["last_event_id"])
        return task

    def start_action(self, action_id: str, *, owner: str) -> dict[str, Any]:
        action = self.actions.transition(action_id, "started", owner=owner, expected_task_epoch=self.leases.get(self.actions.get(action_id)["task_id"])["lease_epoch"])
        self.append_event(event_id=f"evt-start-{action_id}", task_id=action["task_id"],
                          action_id=action_id, event_type="action_started", device_id=owner)
        return action

    def record_action_result(self, action_id: str, *, owner: str, outcome: Mapping[str, Any],
                             success: bool, evidence_manifest_id: str | None = None) -> dict[str, Any]:
        to_state = "finished" if success else "unknown"
        current_action = self.actions.get(action_id)
        current_lease = self.leases.get(current_action["task_id"]) if current_action else None
        action = self.actions.transition(action_id, to_state, owner=owner,
                                         expected_task_epoch=current_lease["lease_epoch"] if current_lease else None,
                                         outcome=dict(outcome), evidence_manifest_id=evidence_manifest_id)
        self.append_event(event_id=f"evt-{to_state}-{action_id}", task_id=action["task_id"],
                          action_id=action_id, event_type="action_finished" if success else "reconcile_completed",
                          device_id=owner, payload={"result_unknown": not success, **dict(outcome)})
        return action

    def register_manifest(self, manifest: Mapping[str, Any], *, manifest_id: str | None = None) -> dict[str, Any]:
        checked = self.evidence.validate_manifest(manifest, task_id=str(manifest["task_id"]),
                                                  action_id=str(manifest["action_id"]),
                                                  brand=str(manifest.get("brand", "")) or None)
        return self.manifests.put(checked, manifest_id=manifest_id)

    def commit_manifest(self, manifest_id: str) -> dict[str, Any]:
        manifest = self.manifests.commit(manifest_id)
        self.append_event(event_id=f"evt-evidence-{manifest_id}", task_id=manifest["task_id"],
                          action_id=manifest["action_id"], event_type="evidence_committed",
                          payload={"evidence_manifest_id": manifest_id})
        return manifest

    def reconcile_task(self, task_id: str) -> list[dict[str, Any]]:
        actions = self.actions.list(task_id)
        return [x for x in actions if x["state"] in {"started", "reconcile_required"}]

    def release_task(self, task_id: str, owner: str, epoch: int) -> str:
        task = self.tasks.get(task_id)
        if task is None:
            raise KeyError(task_id)
        active = [x for x in self.actions.list(task_id)
                  if x["state"] in {"accepted", "started", "reconcile_required"}]
        if active:
            raise ReleaseRejected("release_rejected")
        if task["state"] == "waiting":
            result = "released_waiting"
        elif task["state"] in {"unknown", "needs_human"}:
            result = "released_unknown"
        else:
            result = "released_clean"
        self.leases.release(task_id, owner, epoch, status=result)
        return result

"""P0 SPD 状态生成器。

执行器只能上报事件和证据。任务状态由本模块根据事件、证据和规则生成。
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping


class ReducerError(ValueError):
    pass


DIRECT_STATE_EVENTS = {"submitted", "blocked", "closed", "unknown"}


def _projection(task: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task.get("task_id", ""),
        "state": task.get("state", "queued"),
        "wait_reason": task.get("wait_reason", ""),
        "reconciliation_status": task.get("reconciliation_status", "not_required"),
        "task_revision": int(task.get("task_revision", 1)),
        "last_event_id": task.get("last_event_id", ""),
        "rule_version": "spd-state-v2",
        "evidence_ready": False,
        "request_observed": False,
        "receipt_confirmed": False,
        "challenge_present": False,
        "error_present": False,
        "active_action_id": "",
    }


def reduce_state(task: Mapping[str, Any], events: Iterable[Mapping[str, Any]], *,
                 evidence: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, Any]:
    out = _projection(task)
    evidence = evidence or {}
    ordered = sorted(events, key=lambda x: int(x.get("event_sequence", 0)))
    for event in ordered:
        event_type = str(event.get("event_type", ""))
        payload = event.get("payload", event.get("payload_json", {})) or {}
        if isinstance(payload, str):
            import json
            try: payload = json.loads(payload)
            except ValueError: payload = {}
        if event_type in DIRECT_STATE_EVENTS:
            raise ReducerError(f"执行器不能直接写入业务状态: {event_type}")
        out["last_event_id"] = event.get("event_id", out["last_event_id"])
        out["task_revision"] = max(out["task_revision"], int(event.get("task_revision", out["task_revision"])))
        action_id = str(event.get("action_id", ""))
        if action_id:
            out["active_action_id"] = action_id
        if event_type in {"task_claimed", "page_opened", "page_readback", "login_success"}:
            if out["state"] in {"queued", "waiting", "prepared"}:
                out["state"] = "running"
                out["wait_reason"] = ""
        elif event_type == "form_prepared":
            out["state"] = "prepared"
            out["wait_reason"] = ""
        elif event_type in {"captcha_detected", "verification_required"}:
            out["state"] = "waiting"
            out["wait_reason"] = "verification"
        elif event_type == "email_link_requested":
            out["state"] = "waiting"
            out["wait_reason"] = "email"
        elif event_type in {"site_review_pending", "host_approval_pending"}:
            out["state"] = "waiting"
            out["wait_reason"] = "site_review" if event_type == "site_review_pending" else "host_approval"
        elif event_type in {"device_unavailable", "lease_waiting"}:
            out["state"] = "waiting"
            out["wait_reason"] = "device" if event_type == "device_unavailable" else "lease"
        elif event_type == "action_started":
            out["state"] = "running"
        elif event_type == "submit_request_observed":
            out["request_observed"] = True
            out["state"] = "waiting"
            out["wait_reason"] = "evidence"
            out["reconciliation_status"] = "pending"
        elif event_type == "receipt_matched":
            out["receipt_confirmed"] = True
        elif event_type in {"error_observed", "verification_challenge_observed"}:
            out["error_present"] = event_type == "error_observed"
            out["challenge_present"] = event_type == "verification_challenge_observed"
        elif event_type == "evidence_committed":
            manifest_id = str(payload.get("evidence_manifest_id") or event.get("evidence_manifest_id") or "")
            manifest = evidence.get(manifest_id, {})
            if manifest.get("status") == "committed":
                out["evidence_ready"] = True
        elif event_type == "reconcile_started":
            out["state"] = "waiting"
            out["wait_reason"] = "evidence"
            out["reconciliation_status"] = "pending"
        elif event_type == "reconcile_completed":
            out["reconciliation_status"] = "passed"
            if payload.get("no_side_effect"):
                out["state"] = "prepared"
                out["wait_reason"] = ""
            elif payload.get("result_unknown"):
                out["state"] = "unknown"
                out["wait_reason"] = ""
        elif event_type == "needs_human":
            out["state"] = "needs_human"
            out["wait_reason"] = str(payload.get("reason", ""))
        elif event_type == "permission_revoked":
            out["state"] = "needs_human"
            out["wait_reason"] = "authorization"
        elif event_type == "blocked_eligible":
            if not payload.get("resolution_verified"):
                raise ReducerError("阻塞事件缺少 resolution_verified")
            out["state"] = "blocked"
            out["wait_reason"] = ""
        elif event_type == "close_eligible":
            if out["state"] not in {"submitted", "unknown", "needs_human", "blocked"}:
                raise ReducerError("任务尚未达到可关闭状态")
            out["state"] = "closed"
        elif event_type == "readonly_complete":
            if not payload.get("evidence_verified"):
                raise ReducerError("只读任务关闭缺少证据确认")
            out["state"] = "closed"
            out["wait_reason"] = ""
            out["reconciliation_status"] = "passed"
    # 正向状态由证据和规则决定，不能只由请求事件决定。
    if out["request_observed"]:
        if out["receipt_confirmed"] and out["evidence_ready"] and not out["error_present"] and not out["challenge_present"]:
            out["state"] = "submitted"
            out["wait_reason"] = ""
            out["reconciliation_status"] = "passed"
        elif out["reconciliation_status"] == "passed" and not out["receipt_confirmed"]:
            out["state"] = "unknown"
            out["wait_reason"] = ""
    return out

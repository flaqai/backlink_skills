"""P0 双机命令协议校验。

本模块只校验身份、租约、版本、页面和权限，不执行外部动作。
"""
from __future__ import annotations

import time
from typing import Any, Mapping

from policy_engine import authorize, effect_class


class CommandError(ValueError):
    pass


class CommandRejected(CommandError):
    pass


class StaleCommand(CommandRejected):
    pass


class PageMismatch(CommandRejected):
    pass


class RevisionConflict(CommandRejected):
    pass


def _same_page(expected: Any, actual: Any) -> bool:
    return expected == actual


def validate_command(command: Mapping[str, Any], task: Mapping[str, Any], lease: Mapping[str, Any], *,
                     role: str, policy: Mapping[str, Any] | None = None,
                     action: Mapping[str, Any] | None = None,
                     current_page: Mapping[str, Any] | None = None,
                     capabilities: set[str] | None = None,
                     now: float | None = None) -> dict[str, Any]:
    """校验并返回规范化命令。

    所有副作用命令都必须绑定当前租约、任务版本、品牌和页面身份。
    """
    now = time.time() if now is None else float(now)
    required = ("command_id", "task_id", "action_type")
    missing = [k for k in required if not str(command.get(k, ""))]
    if missing:
        raise CommandError("缺少命令字段: " + ",".join(missing))
    if command["task_id"] != task.get("task_id"):
        raise CommandRejected("wrong_task")
    spec = task.get("spec_json", task.get("spec", {})) or {}
    if isinstance(spec, str):
        raise CommandError("任务 spec 未解码")
    brand = command.get("brand") or spec.get("brand")
    if spec.get("brand") and brand != spec.get("brand"):
        raise CommandRejected("wrong_brand")
    if command.get("round") is not None and spec.get("round") is not None and int(command["round"]) != int(spec["round"]):
        raise CommandRejected("wrong_round")
    if command.get("device_id") and lease.get("lease_owner") != command.get("device_id"):
        raise CommandRejected("wrong_device")
    if int(command.get("lease_epoch", lease.get("lease_epoch", -1))) != int(lease.get("lease_epoch", -2)):
        raise StaleCommand("stale_lease")
    if lease.get("status") != "active" or float(lease.get("lease_expires", 0)) <= now:
        raise StaleCommand("stale_lease")
    expected = command.get("expected_revision")
    if expected is not None and int(expected) != int(task.get("task_revision", -1)):
        raise RevisionConflict("revision_conflict")
    expected_page = command.get("page_identity")
    if expected_page is not None:
        lease_page = lease.get("page_identity_json", lease.get("page_identity"))
        if isinstance(lease_page, str):
            import json
            try: lease_page = json.loads(lease_page)
            except ValueError: pass
        if lease_page and not _same_page(expected_page, lease_page):
            raise PageMismatch("wrong_page")
        if current_page is not None and not _same_page(expected_page, current_page):
            raise PageMismatch("wrong_page")
    action_type = str(command["action_type"])
    cls = authorize(role=role, action_type=action_type, brand=brand, policy=policy, capabilities=capabilities)
    if cls not in {"read_only", "local_reversible"}:
        if action is None:
            raise CommandRejected("副作用命令必须先建立 action lease")
        if action.get("task_id") != task.get("task_id") or action.get("action_type") != action_type:
            raise CommandRejected("wrong_action")
        if action.get("idempotency_key") != command.get("idempotency_key"):
            raise CommandRejected("wrong_idempotency_key")
        if int(action.get("lease_epoch", -1)) != int(lease.get("lease_epoch", -2)):
            raise StaleCommand("stale_action_lease")
        device_id = str(command.get("device_id", ""))
        if not device_id or action.get("action_owner") != device_id:
            raise StaleCommand("wrong_action_owner")
        expires = action.get("action_lease_expires")
        if expires is None or float(expires) <= now:
            raise StaleCommand("stale_action_lease")
        if action.get("state") in {"finished", "unknown", "rejected", "expired", "needs_human"}:
            raise CommandRejected("action_already_completed")
    return {
        "command_id": str(command["command_id"]),
        "task_id": str(command["task_id"]),
        "action_type": action_type,
        "effect_class": cls,
        "brand": brand or "",
        "lease_epoch": int(lease["lease_epoch"]),
        "expected_revision": int(expected) if expected is not None else None,
        "page_identity": expected_page,
    }

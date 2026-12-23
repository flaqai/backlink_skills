"""P0 授权策略和副作用能力检查。

策略只判断一条命令是否允许。它不执行浏览器、邮箱或站点动作。
"""
from __future__ import annotations

from typing import Any, Mapping


class PolicyDenied(PermissionError):
    pass


EFFECT_CLASSES = {
    "read_page_state": "read_only",
    "read_receipt": "read_only",
    "read_mail": "read_only",
    "read_backend": "read_only",
    "read_public_page": "read_only",
    "report_event": "read_only",
    "upload_evidence_manifest": "read_only",
    "fill_field": "local_reversible",
    "select_category": "local_reversible",
    "verification_action": "verification_side_effect",
    "request_login_link": "external_request",
    "register_account": "account_change",
    "submit_form": "business_side_effect",
    "send_email": "external_request",
    "publish_post": "public_publish",
    "publish_blog": "public_publish",
}

REQUIRED_CAPABILITY = {
    "submit_form": "ordinary_submit",
    "request_login_link": "email_verification",
    "register_account": "ordinary_register",
    "verification_action": "verification_action",
    "send_email": "official_email",
    "publish_post": "public_publish",
    "publish_blog": "public_publish",
}

ROLE_CAPABILITIES = {
    "brand_worker": {
        "read_page_state", "read_receipt", "read_mail", "read_backend", "read_public_page",
        "report_event", "upload_evidence_manifest", "fill_field", "select_category",
        "verification_action", "ordinary_login", "ordinary_submit", "email_verification",
    },
    "machine_controller": {
        "claim_task", "renew_lease", "release_task", "reconcile_task", "pause_task", "resume_task",
        "read_page_state", "read_receipt", "read_mail", "read_backend", "read_public_page",
        "report_event", "upload_evidence_manifest", "review_event", "handoff_task",
    },
    "orca_controller": {
        "assign_device", "grant_lease", "revoke_lease", "transfer_task", "pause_batch", "archive_batch",
        "claim_task", "renew_lease", "release_task", "reconcile_task", "review_event", "handoff_task",
    },
}


def effect_class(action_type: str) -> str:
    return EFFECT_CLASSES.get(action_type, "unknown")


def _allowed(policy: Mapping[str, Any] | None, action_type: str, brand: str | None = None) -> bool:
    if not policy:
        return False
    revoked = set(policy.get("revoked", ()) or ())
    if action_type in revoked or "*" in revoked:
        return False
    allowed = policy.get("allowed", ())
    if isinstance(allowed, Mapping):
        values = allowed.get(brand or "", allowed.get("*", ()))
        return action_type in set(values or ()) or "*" in set(values or ())
    return action_type in set(allowed or ()) or "*" in set(allowed or ())


def authorize(*, role: str, action_type: str, brand: str | None = None,
              policy: Mapping[str, Any] | None = None,
              capabilities: set[str] | None = None) -> str:
    allowed_caps = set(ROLE_CAPABILITIES.get(role, set()) if capabilities is None else capabilities)
    required = REQUIRED_CAPABILITY.get(action_type, action_type)
    if required not in allowed_caps and action_type not in allowed_caps:
        raise PolicyDenied(f"角色没有命令能力: {role}/{required}")
    # 读操作可以由角色能力直接允许。副作用必须同时命中本批授权快照。
    if effect_class(action_type) not in {"read_only", "local_reversible"} and not _allowed(policy, action_type, brand):
        raise PolicyDenied(f"本批授权不允许动作: {brand or ''}/{action_type}")
    return effect_class(action_type)


def authorization_snapshot(policy: Mapping[str, Any] | None) -> dict[str, Any]:
    policy = policy or {}
    allowed = policy.get("allowed", ())
    if isinstance(allowed, Mapping):
        allowed = {str(k): sorted(set(v or ())) for k, v in allowed.items()}
    else:
        allowed = sorted(set(allowed or ()))
    return {
        "policy_id": str(policy.get("policy_id", "")),
        "policy_version": int(policy.get("policy_version", 1)),
        "allowed": allowed,
        "revoked": sorted(set(policy.get("revoked", ()) or ())),
    }

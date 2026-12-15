"""Plan an email-link login in the original brand context."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re

from batch_record import find_site, record_lock, save_site
from check_final_action import require_allowed
from audit_submission_record import LOGIN_LINK_STAGES


def _time(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.utcoffset() is None:
        raise ValueError("邮件回查时间须包含时区")
    return timestamp


def next_login_link_action(record_path: Path, queue_id: str, *,
                           browser_ready: bool, mailbox_ready: bool,
                           now: datetime | None = None) -> str:
    """Return the next action. Readiness must be verified for this brand."""
    require_allowed(Path(record_path), queue_id, "verify")
    _, site = find_site(Path(record_path), queue_id)
    fields = site["fields"]
    stage = fields.get("Login-link stage")
    if stage == "signed in":
        return "resume_original_entry" if browser_ready else "handoff_matching_brand"
    if not browser_ready or not mailbox_ready:
        return "handoff_matching_brand"
    clock = now if now is not None else datetime.now().astimezone()
    if clock.utcoffset() is None:
        raise ValueError("当前时间须包含时区")
    if stage == "mail received":
        expires = fields.get("Login-link expires at")
        if expires and clock >= _time(expires):
            return "verify_expired_link"
        return "use_matching_link"
    if stage == "waiting for mail" or fields.get("Action pending") == "request-login-link":
        recheck = fields.get("Login-link recheck at")
        return "continue_other_sites" if recheck and clock < _time(recheck) else "check_matching_mailbox"

    require_allowed(Path(record_path), queue_id, "request-login-link")
    return "request_link"


def record_login_link_stage(record_path: Path, queue_id: str, stage: str, *,
                            evidence_ref: str, recheck_at: str = "", expires_at: str = "") -> None:
    """Save confirmed progress, using a controlled reference rather than a link URL."""
    if stage not in LOGIN_LINK_STAGES:
        raise ValueError("未知的登录邮件阶段")
    if not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", evidence_ref) or "://" in evidence_ref:
        raise ValueError("登录邮件证据须为本地引用，不能记录链接")
    for value in (recheck_at, expires_at):
        if value:
            _time(value)
    with record_lock(Path(record_path)) as path:
        text, site = find_site(path, queue_id)
        prior = site["fields"].get("Login-link stage")
        if prior == "signed in" and stage != prior:
            raise ValueError("已登录，先回原投稿入口")
        if prior == "mail received" and stage == "waiting for mail":
            raise ValueError("已收到邮件，先核验本次链接")
        changes = {
            "Login-link stage": stage,
            "Login-link evidence": evidence_ref,
            "Login-link recheck at": recheck_at or None,
            "Login-link expires at": expires_at or None,
        }
        if stage != "waiting for mail" and site["fields"].get("Action pending") == "request-login-link":
            changes["Action pending"] = None
        save_site(path, text, site, changes)

"""Preserve the page during user verification and verify its native state on return."""

from pathlib import Path
import re
from urllib.parse import urlsplit

from batch_record import find_site, record_lock, save_site
from check_final_action import OPEN_STATUSES, require_allowed
from skydive_visual import _target_id


UNKNOWN_SUBMISSION = "submission outcome unknown"
MANUAL_VERIFICATION = "blocked — manual verification"


def _origin(page):
    address = urlsplit(page.url)
    if address.scheme not in {"http", "https"} or not address.hostname:
        raise ValueError("当前页没有可核实的站点网址")
    return f"{address.scheme}://{address.hostname}:{address.port or (443 if address.scheme == 'https' else 80)}"


def begin_verification(record_path, queue_id, page, *, fields_entered=None, prefill_limitation=None):
    """Save the handoff in CDP immediately before entering real user takeover."""
    target, origin = _target_id(page), _origin(page)
    with record_lock(Path(record_path)) as path:
        require_allowed(path, queue_id, "verify")
        text, site = find_site(path, queue_id)
        status = site["fields"].get("Status")
        if status not in OPEN_STATUSES | {MANUAL_VERIFICATION, UNKNOWN_SUBMISSION}:
            raise ValueError("先确认该站还需要验证")
        saved = site["fields"].get("Verification resume status", status)
        changes = {
            "Status": UNKNOWN_SUBMISSION if status == UNKNOWN_SUBMISSION else MANUAL_VERIFICATION,
            "Handover mode": "live takeover",
            "Verification handoff": "awaiting user",
            "Verification target": target,
            "Verification origin": origin,
            "Verification resume status": saved if saved in OPEN_STATUSES else "form in progress",
            "Handover page": site["fields"].get("Handover page") or site["fields"].get("Website"),
            "Follow-up": "完成当前页的验证后归还浏览器控制。",
        }
        if fields_entered:
            changes["Fields entered"] = fields_entered
        if prefill_limitation:
            changes["Prefill limitation"] = prefill_limitation
        save_site(path, text, site, changes)


def resume_verification(record_path, queue_id, page, *, read_pass_evidence):
    """Call after the user returns control. Read matching site-native proof."""
    with record_lock(Path(record_path)) as path:
        _, site = find_site(path, queue_id)
        fields = site["fields"]
        if fields.get("Verification handoff") not in {"awaiting user", "awaiting site proof"}:
            raise ValueError("该站没有可恢复的验证交接")
        if fields.get("Skydive pending") == "yes":
            raise ValueError("先确认 Skydive 空闲并切回 CDP")
        try:
            matches_page = (_target_id(page), _origin(page)) == (
                fields.get("Verification target"), fields.get("Verification origin")
            )
        except Exception:
            matches_page = False
        handover = (fields.get("Verification target"), fields.get("Verification handoff"))

    # A site reader returns a local reference only for fresh, explicit proof.
    # Any unreadable or ambiguous condition remains pending.
    try:
        proof = read_pass_evidence(page) if matches_page else None
        if proof and (_target_id(page), _origin(page)) != (handover[0], fields.get("Verification origin")):
            proof = None
    except Exception:
        proof = None
    if not isinstance(proof, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", proof) or "://" in proof:
        proof = None

    with record_lock(Path(record_path)) as path:
        text, site = find_site(path, queue_id)
        fields = site["fields"]
        if (fields.get("Verification target"), fields.get("Verification handoff")) != handover:
            raise ValueError("验证交接状态已变化，请重新读取记录")
        unknown = fields.get("Status") == UNKNOWN_SUBMISSION
        if fields.get("Status") not in {UNKNOWN_SUBMISSION, MANUAL_VERIFICATION}:
            raise ValueError("站点状态已变化，请重新读取记录")
        status = UNKNOWN_SUBMISSION if unknown else MANUAL_VERIFICATION
        changes = {"Handover mode": None, "Verification handoff": "awaiting site proof"}
        if proof:
            if not unknown:
                status = fields.get("Verification resume status", "form in progress")
                if status not in OPEN_STATUSES:
                    status = "form in progress"
            changes.update({
                "Status": status,
                "Verification handoff": "verified",
                "Verification queued at": None,
                "Verification evidence": proof,
                "Verification target": None,
                "Verification origin": None,
                "Verification resume status": None,
            })
        save_site(path, text, site, changes)
    if not proof:
        return "awaiting_site_proof"
    return "verify_submission_only" if unknown else "resume_form"

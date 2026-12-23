"""Collect verification blockers across brands without operating the desktop."""

from contextlib import contextmanager
from datetime import datetime
import fcntl
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from audit_submission_record import SENSITIVE_QUERY_KEYS, is_public_http_url, parse_record
from batch_record import find_site, record_lock, save_site
from check_final_action import OPEN_STATUSES, require_allowed
from verification_handoff import MANUAL_VERIFICATION, UNKNOWN_SUBMISSION


@contextmanager
def device_visual_slot(lock_path=None):
    """Only one SPD process may control the visual handoff on this device."""
    path = Path(lock_path) if lock_path else Path.home() / ".codex" / "run" / "spd-visual.lock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def defer_verification(record_path, queue_id, *, recovery="", fields_entered=None,
                       prefill_limitation=None):
    """Save progress without asking either visual tool to handle the page."""
    with record_lock(Path(record_path)) as path:
        require_allowed(path, queue_id, "verify")
        raw, site = find_site(path, queue_id)
        fields = site["fields"]
        status = fields.get("Status")
        if status not in OPEN_STATUSES | {MANUAL_VERIFICATION, UNKNOWN_SUBMISSION}:
            raise ValueError("该站状态不适合加入验证待办")
        entry = recovery or fields.get("Handover page") or fields.get("Website", "")
        if not is_public_http_url(entry) or any(
            key.lower() in SENSITIVE_QUERY_KEYS for key, _ in parse_qsl(urlsplit(entry).query, keep_blank_values=True)
        ):
            entry = "从原品牌浏览器和已记录的站点入口恢复。"
        changes = {
            "Status": UNKNOWN_SUBMISSION if status == UNKNOWN_SUBMISSION else MANUAL_VERIFICATION,
            "Verification queued at": fields.get("Verification queued at")
            or datetime.now().astimezone().isoformat(),
            "Verification resume status": fields.get("Verification resume status")
            or (status if status in OPEN_STATUSES else "form in progress"),
            "Handover page": entry,
            "Follow-up": fields.get("Follow-up") or (
                "收尾时先在原品牌浏览器只读核验同次提交。" if status == UNKNOWN_SUBMISSION
                else "收尾时自动在原品牌原页核对，未解则记录原因并继续。"
            ),
        }
        if status == UNKNOWN_SUBMISSION:
            changes["Outcome checks"] = fields.get("Outcome checks") or "先只读核验同次提交。"
        if fields_entered:
            changes["Fields entered"] = fields_entered
        if prefill_limitation:
            changes["Prefill limitation"] = prefill_limitation
        save_site(path, raw, site, changes)


def pending_verifications(brand_records, *, order=()):
    """Merge verified local records. Keys are caller-supplied brand aliases."""
    pending = []
    preferred = {entry: index for index, entry in enumerate(order)}
    for b, (brand, path) in enumerate(brand_records.items()):
        _, rows = parse_record(Path(path).read_text(encoding="utf-8"))
        for pos, row in enumerate(rows):
            fields = row["fields"]
            queued = fields.get("Verification queued at")
            if (queued and fields.get("Status") in {MANUAL_VERIFICATION, UNKNOWN_SUBMISSION}
                    and fields.get("Verification handoff") != "verified"):
                pending.append((b, pos, brand, fields["Queue ID"], Path(path)))
    return [(brand, queue_id, path) for _, _, brand, queue_id, path in sorted(
        pending, key=lambda item: (preferred.get((item[2], item[3]), len(preferred)), item)
    )]

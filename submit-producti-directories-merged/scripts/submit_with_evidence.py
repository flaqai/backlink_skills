"""Reserve a single Playwright submission, observe it, and save the outcome."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
from uuid import uuid4

from audit_submission_record import is_public_http_url, SENSITIVE_QUERY_KEYS, parse_record
from batch_record import find_site, record_lock, save_site
from check_final_action import require_allowed
from urllib.parse import parse_qsl, urlsplit


@dataclass(frozen=True)
class SiteEvidence:
    """Caller provides evidence tied to this attempt, with a safe reference."""

    kind: str
    reference: str
    status: str = ""


def _timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def submit_with_evidence(record_path: Path, queue_id: str, page, button, *,
                         matches_request, observe=None,
                         click_timeout_ms: int = 3000, task_tabs=None) -> dict:
    """Pass a site-specific request matcher and optional bounded evidence reader.

    Evidence kinds: client validation blocked, rejected without effect,
    receipt matched, or backend matched. Mere HTTP status and generic UI
    messages do not provide evidence. The button is clicked at most once.
    """
    if not callable(matches_request) or (observe is not None and not callable(observe)):
        raise ValueError("提交前须提供业务请求匹配函数和可调用的取证步骤")
    controls, _ = parse_record(Path(record_path).read_text(encoding="utf-8"))
    tab_limit = controls.get("Maximum active tabs")
    if tab_limit is not None:
        if not tab_limit.isdecimal() or not 1 <= int(tab_limit) <= 10 or task_tabs is None:
            raise ValueError("带标签页上限的批次须接入任务标签页检查")
        task_tabs.require_managed(page, queue_id, int(tab_limit))
    if task_tabs is not None:
        task_tabs.save_peak(record_path)
    run_id = uuid4().hex
    active = False
    matched = 0
    statuses = []
    observer_failed = False

    def on_request(request):
        nonlocal matched, observer_failed
        if active:
            try:
                if matches_request(request):
                    matched += 1
            except Exception:
                observer_failed = True

    def on_response(response):
        nonlocal observer_failed
        if active:
            try:
                if matches_request(response.request):
                    statuses.append(response.status)
            except Exception:
                observer_failed = True

    listeners = [("request", on_request), ("response", on_response)]
    attached = []
    try:
        for event, handler in listeners:
            page.on(event, handler)
            attached.append((event, handler))
        with record_lock(Path(record_path)) as path:
            require_allowed(path, queue_id, "submit")
            raw, site = find_site(path, queue_id)
            fields = site["fields"]
            count, limit = map(int, fields.get("Form submit attempts", "0/4").split("/"))
            actions, action_limit = map(int, fields.get(
                "Form interaction attempts", f"{count}/{min(limit, 4)}"
            ).split("/"))
            if button.count() != 1:
                save_site(path, raw, site, {
                    "Status": "form in progress",
                    "Submit observation": "not dispatched",
                    "Form submit attempts": f"{count}/{limit}",
                    "Evidence reference": f"submit-preflight:{run_id}",
                    "Exact result": "提交按钮未唯一定位，未调用点击。",
                    "Last checked": _timestamp(),
                })
                return {"status": "form in progress", "observation": "not dispatched",
                        "confirmed_click": False, "matched_requests": 0,
                        "response_statuses": [], "run_id": run_id}
            entry = fields.get("Handover page") or fields.get("Website", "")
            if (not is_public_http_url(entry)
                    or {k.lower() for k, _ in parse_qsl(urlsplit(entry).query, keep_blank_values=True)}
                    & SENSITIVE_QUERY_KEYS):
                entry = "使用本品牌原浏览器，从站方公开入口重新进入并核对后台。"
            save_site(path, raw, site, {
                "Status": "submission outcome unknown",
                "Submit observation": "dispatch uncertain",
                "Submission run": run_id,
                "Form submit attempts": f"{count + 1}/{limit}",
                "Form interaction attempts": f"{actions + 1}/{action_limit}",
                "Handover page": entry,
                "Evidence reference": f"submit-run:{run_id}",
                "Exact result": "已保存提交前状态，确认结果前只读核验。",
                "Outcome checks": "提交可能已开始，尚未核验。",
                "Last checked": _timestamp(),
            })

        clicked = False
        proof = None
        active = True
        try:
            button.click(timeout=click_timeout_ms)
            clicked = True
            if observe is not None:
                proof = observe(page)
        except Exception:
            observer_failed = True
        finally:
            active = False

        state = "request observed" if matched else "dispatch uncertain"
        status = "submission outcome unknown"
        ref = f"submit-run:{run_id}"
        if (isinstance(proof, SiteEvidence)
                and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", proof.reference)
                and "://" not in proof.reference):
            if proof.kind == "client validation blocked" and clicked and not matched and not observer_failed:
                state, status = proof.kind, "form in progress"
                ref += f" / {proof.reference}"
            elif proof.kind == "rejected without effect" and matched:
                state, status = proof.kind, "form in progress"
                ref += f" / {proof.reference}"
            elif (proof.kind == "backend matched" or (proof.kind == "receipt matched" and matched)) and (
                proof.status in {"submitted", "awaiting approval"}
            ):
                state, status = "receipt matched", proof.status
                ref += f" / {proof.reference}"

        with record_lock(Path(record_path)) as path:
            raw, site = find_site(path, queue_id)
            fields = site["fields"]
            if fields.get("Submission run") != run_id or fields.get("Status") != "submission outcome unknown":
                raise ValueError("提交期间记录已变化，请回读当前记录")
            if state != "client validation blocked":
                count += 1
            detail = f"确认点击 {int(clicked)}，匹配请求 {matched}，匹配响应 {statuses}。"
            if observer_failed:
                detail += "动作或取证中断。"
            save_site(path, raw, site, {
                "Status": status,
                "Submit observation": state,
                "Form submit attempts": f"{count}/{limit}",
                "Evidence reference": ref,
                "Exact result": f"{state}。{detail}",
                "Outcome checks": detail if status == "submission outcome unknown" else None,
                "Last checked": _timestamp(),
            }, log=f"{_timestamp()} | form submit | {state} | {ref}")
        return {"status": status, "observation": state, "confirmed_click": clicked,
                "matched_requests": matched, "response_statuses": statuses, "run_id": run_id}
    finally:
        for event, handler in attached:
            try:
                page.remove_listener(event, handler)
            except Exception:
                pass
        if task_tabs is not None:
            task_tabs.save_peak(record_path)

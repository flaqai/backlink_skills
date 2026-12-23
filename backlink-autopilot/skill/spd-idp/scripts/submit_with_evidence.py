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


def _connection_lost(error) -> bool:
    return bool(re.search(
        r"ERR_(?:INTERNET_DISCONNECTED|NETWORK_CHANGED|CONNECTION_RESET|CONNECTION_CLOSED)"
        r"|connection (?:lost|reset|closed|was closed)|browser (?:has )?disconnected",
        str(error), re.IGNORECASE,
    )) or isinstance(error, ConnectionError)


def _local_site_evidence(proof) -> bool:
    return isinstance(proof, SiteEvidence) and bool(
        re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", proof.reference)
    ) and "://" not in proof.reference


def submit_with_evidence(record_path: Path, queue_id: str, page, button, *,
                         matches_request, observe=None,
                         click_timeout_ms: int = 3000, task_tabs=None, recheck_after_disconnect=None) -> dict:
    """Pass a site-specific request matcher and optional bounded evidence reader.

    Evidence kinds: client validation blocked, rejected without effect,
    receipt matched, or backend matched. Mere HTTP status and generic UI
    messages do not provide evidence. The button is clicked at most once.
    """
    if not callable(matches_request) or (observe is not None and not callable(observe)):
        raise ValueError("提交前须提供业务请求匹配函数和可调用的取证步骤")
    controls, _ = parse_record(Path(record_path).read_text(encoding="utf-8"))
    tab_limit = controls.get("Maximum active tabs")
    recovering = recheck_after_disconnect is not None
    if recovering and not callable(recheck_after_disconnect):
        raise ValueError("断网补投须提供重连后的核验步骤")

    def check_submission_tabs():
        if task_tabs is not None:
            task_tabs.require_managed(page, queue_id, None)

    if not recovering:
        check_submission_tabs()
    if task_tabs is not None:
        task_tabs.save_peak(record_path)
    run_id = uuid4().hex
    active = False
    matched = 0
    statuses = []
    observer_failed = False
    disconnected = False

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

    def on_request_failed(request):
        nonlocal disconnected, observer_failed
        if active:
            try:
                if matches_request(request) and _connection_lost(request.failure):
                    disconnected = True
            except Exception:
                observer_failed = True

    listeners = [("request", on_request), ("response", on_response), ("requestfailed", on_request_failed)]
    attached = []
    try:
        for event, handler in listeners:
            page.on(event, handler)
            attached.append((event, handler))
        with record_lock(Path(record_path)) as path:
            require_allowed(path, queue_id, "verify" if recovering else "submit")
            raw, site = find_site(path, queue_id)
            fields = site["fields"]
            count, limit = map(int, fields.get("Form submit attempts", "0/4").split("/"))
            recovery_ref = ""
            if recovering:
                if fields.get("Status") != "submission outcome unknown":
                    raise ValueError("此记录无需断网后的回执核验")
                recheck = recheck_after_disconnect(page)
                if not _local_site_evidence(recheck):
                    raise ValueError("重连后须记录同次提交的核验结果及本地证据")
                if recheck.kind in {"receipt matched", "backend matched"} and recheck.status in {
                    "submitted", "awaiting approval",
                }:
                    save_site(path, raw, site, {
                        "Status": recheck.status,
                        "Submit observation": "receipt matched",
                        "Evidence reference": recheck.reference,
                        "Exact result": "重连后确认原站方回执。",
                        "Outcome checks": None,
                        "Last checked": _timestamp(),
                    })
                    return {"status": recheck.status, "observation": "receipt matched",
                            "confirmed_click": False, "matched_requests": 0,
                            "response_statuses": [], "run_id": fields.get("Submission run")}
                if recheck.kind != "no receipt":
                    raise ValueError("断网后仍需先核对同次回执")
                require_allowed(path, queue_id, "submit", disconnect_recovery=True)
                check_submission_tabs()
                recovery_ref = recheck.reference
            if button.count() != 1:
                if recovering:
                    raise ValueError("重连后未唯一定位提交按钮，保留原结果待核")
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
            reservation = {
                "Status": "submission outcome unknown",
                "Submit observation": "dispatch uncertain",
                "Submission run": run_id,
                "Form submit attempts": f"{count}/{limit}",
                "Handover page": entry,
                "Evidence reference": f"submit-run:{run_id}",
                "Exact result": "已保存提交前状态，确认结果前只读核验。",
                "Outcome checks": "提交可能已开始，尚未核验。",
                "Last checked": _timestamp(),
                "Submit interruption": None,
            }
            if recovering:
                reservation["Disconnect retry used"] = "yes"
                reservation["Outcome checks"] = f"重连后未查到同次回执；核验证据 {recovery_ref}。"
            save_site(path, raw, site, reservation)

        clicked = False
        proof = None
        active = True
        try:
            try:
                button.click(timeout=click_timeout_ms)
                clicked = True
            except Exception as error:
                observer_failed = True
                disconnected = disconnected or _connection_lost(error)
            if observe is not None:
                try:
                    proof = observe(page)
                except Exception:
                    observer_failed = True
        finally:
            active = False

        state = "request observed" if matched else "dispatch uncertain"
        status = "submission outcome unknown"
        ref = f"submit-run:{run_id}"
        if recovery_ref:
            ref += f" / {recovery_ref}"
        if _local_site_evidence(proof):
            if proof.kind == "client validation blocked" and clicked and not matched and not observer_failed:
                state, status = proof.kind, "form in progress"
                ref += f" / {proof.reference}"
            elif proof.kind == "rejected without effect" and matched:
                state, status = proof.kind, "form in progress"
                ref += f" / {proof.reference}"
            elif proof.kind in {"backend matched", "receipt matched"} and (
                proof.status in {"submitted", "awaiting approval"}
            ):
                state, status = "receipt matched", proof.status
                ref += f" / {proof.reference}"

        with record_lock(Path(record_path)) as path:
            raw, site = find_site(path, queue_id)
            fields = site["fields"]
            if fields.get("Submission run") != run_id or fields.get("Status") != "submission outcome unknown":
                raise ValueError("提交期间记录已变化，请回读当前记录")
            if clicked:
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
                "Submit interruption": "connection lost" if disconnected and status == "submission outcome unknown" else None,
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

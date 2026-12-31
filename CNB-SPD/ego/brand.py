"""Run CNB's brand operations against the assigned Ego browser context."""

from __future__ import annotations

import time

from provision import check_device
import preview
import rolling
from ego import DEFAULT_EGO, connect_ego
from modules.browser import BrandBrowserSession, call_uds_rpc, serve_uds_rpc
from modules.config import SecretRedactor
from modules.ledger import AGENT_REPORTABLE_STATUSES, POSITIVE_STATUSES
from modules.paths import session_socket_path
from workflow import HUMAN_CHECK, OPEN

OPS = {
    "ping", "site_open", "site_navigate", "check_duplicates", "form_inspect",
    "select_options", "interact_step", "form_fill", "form_submit", "site_finish",
    "auth_links", "auth_navigate", "auth_fill", "auth_submit", "oauth_login", "oauth_continue",
    "backend_evidence",
}


class BrandGateway:
    def __init__(self, campaign, brand, context):
        if brand not in campaign.brands:
            raise ValueError("品牌未启用")
        self.campaign = campaign
        self.run = campaign.run
        self.brand = brand
        self.context = context
        self.redactor = SecretRedactor.from_env(campaign.env)
        self.sessions = {}
        self.preview = None

    def _session(self, batch):
        if batch not in self.sessions:
            instance = BrandBrowserSession(
                env=self.campaign.env, ledger=self.campaign.ledger, batch_id=batch,
                brand_name=self.brand, owner=f"ego-{self.brand}", base=self.run.path,
            )
            instance.context = self.context
            self.sessions[batch] = instance
        return self.sessions[batch]

    def _poll(self):
        results = []
        current = self.run.current()
        for batch, session in list(self.sessions.items()):
            self.run.active()
            if session._readbacks:
                results.extend(session.dispatch_rpc({"op": "poll_readbacks", "settle_ms": 150, "max_wait_ms": 450})["readbacks"])
            if batch != current and session.current_job is None:
                # Once a cycle advances, preserve unresolved actions for public
                # checks and release its owned pages instead of keeping tabs forever.
                for entry in session._readbacks.values():
                    self.run.active()
                    entry["state"] = "page_released"
                    session._persist_readback_entry(entry)
                session._readbacks.clear()
                session.close()
                del self.sessions[batch]
        return {"readbacks": results}

    def dispatch_rpc(self, request):
        self.run.active()
        op = request.get("op")
        if op == "approve_screenshot":
            return preview.approve(self.campaign, self.brand, self.preview, request)
        if op == "poll_readbacks":
            return self._poll()
        if op not in OPS:
            raise ValueError("不支持的品牌操作")
        if op == "ping":
            return {"brand": self.brand, "batch_id": self.run.current()}
        if self.campaign.rolling and op == "site_open":
            if self.brand in rolling.offline(self.campaign):
                return {"state":"brand_paused", "brand":self.brand}
            browser = getattr(self.context, "browser", None)
            if browser is not None and not browser.is_connected():
                rolling.mark_offline(self.campaign, self.brand, "browser_disconnected")
                return {"state":"brand_paused","reason":"browser_disconnected","brand":self.brand}
        with self.run.lock("schedule"):
            self.run.active()
            batch = self.run.current()
            if (self.run.local / "plan.json").exists() or not batch:
                return {"state": "waiting_dispatch"}
            phase = self.campaign.ledger.get_batch(batch)["phase"]
        if request.get("batch_id") not in (None, batch):
            raise ValueError("派单已换批，请从当前账本重新领站")
        if phase not in {"round1", "round2"}:
            return {"state": "waiting_dispatch"}
        if request.get("job_id"):
            bound = self.campaign.ledger.get_job(request["job_id"])
            if bound["batch_id"] != batch or bound["brand"] != self.brand:
                raise ValueError("站点任务与当前批次或品牌不符")
        # A delayed receipt can arrive after the next round has been allocated.
        if (self.campaign.goal and not request.get("dry_run") and op in {"site_open", "form_submit", "auth_submit", "oauth_login", "oauth_continue"}
                and self.campaign.progress()[self.brand]["remaining"] == 0):
            ledger = self.campaign.ledger
            for job in ledger.list_jobs(batch, brand=self.brand):
                if job["status"] in OPEN and not job["submit_attempts"]:
                    ledger.transition_job(job["id"], actor="cnb-ego", new_status="skipped",
                                          detail_patch={"reason": "品牌已达收件目标"})
            return {"state": "brand_goal_reached", "submitted": False}
        session = self._session(batch)
        if op == "site_open":
            if request.get("job_id") or request.get("entry_url"):
                raise ValueError("自动领站只接受当前队列的下一项")
            # Older runs and interrupted pre-submit checks may still have a
            # verification row. Close the record without opening another page.
            pending = self.campaign.ledger.list_jobs(batch, brand=self.brand, status="verification")
            if pending:
                return self._verification_stop(session, pending[0]["id"], pending=True)
            if session.current_job:
                current = self.campaign.ledger.get_job(session.current_job["id"])
                if current["status"] == "outcome_unknown":
                    finalized = session.site_finish(current["id"])
                    return {"state": "previous_job_unknown", **finalized}
            try:
                result = session.dispatch_rpc({"op": "site_open"})
            except Exception as exc:
                self.run.active()
                jobs = self.campaign.ledger.list_jobs(batch, brand=self.brand, status="in_progress")
                owned = [j for j in jobs if j["owner"] == session.owner and not (j["submit_attempts"] or j["login_attempts"] or j["email_attempts"])]
                if len(owned) != 1:
                    raise
                job_id = owned[0]["id"]
                failure = {"job_id":job_id, "domain":owned[0]["domain"],
                           "stage":"site_open","error_type":type(exc).__name__}
                browser = getattr(self.context, "browser", None)
                if self.campaign.rolling and (browser is not None and not browser.is_connected()
                        or type(exc).__name__ == "TargetClosedError"):
                    rolling.mark_offline(self.campaign, self.brand, "browser_disconnected")
                    return {"state":"brand_paused", "reason":"browser_disconnected", **failure}
                if session.current_job and session.page:
                    session.site_finish(job_id, status="unavailable", reason="无法打开已派发的站点")
                else:
                    self.campaign.ledger.transition_job(job_id, actor=session.owner, new_status="unavailable", detail_patch={"reason": "无法打开已派发的站点"})
                return {"state": "page_open_failed", "status": "unavailable", **failure}
            if result.get("done"):
                return {"state": "waiting_candidates", "batch_id": batch}
            if result.get("job_id"):
                job = self.campaign.ledger.get_job(result["job_id"])
                if job["detail"].get("receipt_job"):
                    result["route"] = "reuse"
                if self.preview:
                    result["product_preview"] = self.preview
                evidence = job["detail"].get("free_evidence")
                if evidence:
                    result["free_evidence"] = evidence
                    result["free_evidence_requires_current_form_check"] = True
            return result
        if op == "site_finish" and request.get("status") == "verification":
            return self._verification_stop(session, request["job_id"])
        if op == "site_finish":
            job = self.campaign.ledger.get_job(request["job_id"])
            if job["status"] in OPEN:
                if request.get("status") not in AGENT_REPORTABLE_STATUSES or request["status"] in OPEN or not request.get("reason"):
                    raise ValueError("未完成的站需要一个明确结论和原因")
        result = session.dispatch_rpc(request)
        if not request.get("dry_run") and (
            (op == "form_submit" and result.get("status") == "verification")
            or (op == "auth_submit" and result.get("state") == "verification_required" and result.get("captcha_visible"))
        ):
            return self._verification_stop(session, request["job_id"])
        if op == "form_submit" and not request.get("dry_run") and result.get("status") in POSITIVE_STATUSES | {"outcome_unknown"}:
            self.run.active()
            result["finished"] = session.dispatch_rpc({"op": "site_finish", "job_id": request["job_id"]})
        return result

    def _verification_stop(self, session, jid, *, pending=False):
        self.run.active()
        ledger = self.campaign.ledger
        job = ledger.get_job(jid)
        if (job["brand"] != self.brand or job["batch_id"] != session.batch_id
                or job["native_receipt"] or job["status"] not in {"in_progress", "verification"}):
            raise ValueError("验证记录不属于当前未完成的品牌任务")
        active = (session.current_job or {}).get("id") == jid
        if not active and not (pending and job["status"] == "verification"):
            raise ValueError("验证任务与当前页面不符")
        if job["submit_attempts"]:
            ledger.transition_job(jid, actor=session.owner, new_status="outcome_unknown",
                                  detail_patch={"reason": "已尝试投稿，只查回执"})
            if active:
                session.site_finish(jid)
            return {"job_id": jid, "status": "outcome_unknown", "finished": True}
        reason = HUMAN_CHECK
        if active:
            session._retained_pages.discard(id(session.page))
            session.site_finish(jid, status="blocked", reason=reason)
        else:
            ledger.transition_job(jid, actor=session.owner, new_status="blocked", detail_patch={"reason": reason})
        return {"job_id": jid, "status": "blocked", "reason": reason, "submitted": False, "finished": True}


def serve_brand(campaign, brand):
    campaign.run.active()
    check_device(campaign.config)
    cli = campaign.config.get("ego_cli", DEFAULT_EGO)
    target = preview.capture_url(campaign, brand)
    with connect_ego(campaign.run, brand, campaign.bindings[brand], ego_cli=cli, preview_url=target) as (context, _scope):
        gateway = BrandGateway(campaign, brand, context)
        if target:
            gateway.preview = preview.capture(campaign, brand, context, target)
        serve_uds_rpc(gateway, session_socket_path(brand, base=campaign.run.path))


def call_brand(campaign, brand, request, *, wait=0):
    if brand not in campaign.brands:
        raise ValueError("品牌未启用")
    if request.get("op") == "quit":
        raise ValueError("使用运行级 stop 结束任务")
    socket = session_socket_path(brand, base=campaign.run.path)
    until = time.monotonic() + wait
    while True:
        campaign.run.active()
        if socket.exists():
            reply = call_uds_rpc(socket, request, timeout=65 if request.get("op") == "site_open" else 45)
            if not reply.get("ok"):
                return reply
            if not reply["result"].get("state", "").startswith("waiting_"):
                return reply
        else:
            reply = {"ok": True, "result": {"state": "waiting_browser"}}
        if time.monotonic() >= until:
            return reply
        time.sleep(0.5)

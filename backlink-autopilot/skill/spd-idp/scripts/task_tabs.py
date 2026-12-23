"""Track only this batch's Playwright tabs, including their popups."""

from collections import Counter
from pathlib import Path
import re

from audit_submission_record import USER_REPORTED_SUBMISSION, missing_handover_fields, parse_record
from batch_record import record_lock, replace_text


MAX_TASK_TABS = None
FINISHED_SITES = {
    "verification test completed",
    "submitted", "awaiting approval", "published", "email sent — awaiting reply",
    USER_REPORTED_SUBMISSION, "duplicate — no action", "unavailable", "paid-only", "ineligible",
}
HANDOVER_SITES = {
    "form in progress", "draft saved", "submission outcome unknown", "email send outcome unknown",
    "awaiting email verification", "blocked — manual verification",
    "blocked — missing verified data", "blocked — account or email policy",
}


class TaskTabs:
    """Track one brand browser and its own batch record."""

    def __init__(self, limit=None, *, record_path=None):
        # 不设固定数量上限，只管理本批已登记且当前仍需操作的页面。
        # 兼容历史调用者传入的 limit，但不再以它阻塞页面。
        self.limit = None
        self.peak = 0
        self.rejected_popups = 0
        self._owners = {}
        self._context = None
        self._record_path = Path(record_path).resolve() if record_path is not None else None

    def _active(self):
        self._owners = {page: site for page, site in self._owners.items() if not page.is_closed()}
        return self._owners

    def require_room(self):
        return None

    def _check_context(self, context):
        if context is not None:
            if self._context is not None and context is not self._context:
                raise ValueError("每个品牌浏览器须使用独立的标签页检查")
            self._context = context

    def _check_record(self, record_path):
        path = Path(record_path).resolve()
        if self._record_path is not None and self._record_path != path:
            raise ValueError("任务标签页与本品牌记录不匹配")
        self._record_path = path

    def open_page(self, context, site: str):
        self._check_context(context)
        self.require_room()
        return self.adopt(context.new_page(), site)

    def adopt(self, page, site: str):
        self._check_context(getattr(page, "context", None))
        active = self._active()
        if page in active:
            if active[page] != site:
                raise ValueError("确认原站已处理完，再用 reuse_page 重新分配页面")
            return page
        if page.is_closed():
            raise ValueError("无法登记已关闭的页面")
        self.require_room()
        self._owners[page] = site
        self.peak = max(self.peak, len(self._owners))
        page.on("popup", lambda popup: self._accept_popup(page, popup))
        return page

    def _accept_popup(self, parent, popup):
        active = self._active()
        if popup in active or parent not in active or popup.is_closed():
            return
        self.peak = max(self.peak, len(active) + 1)
        self.adopt(popup, active[parent])

    def rebind_page(self, previous, page, site: str):
        """Rebind the same CDP target after the caller has verified its identity."""
        active = self._active()
        if page is previous or previous not in active:
            return self.adopt(page, site)
        if active[previous] != site:
            raise ValueError("原 CDP 页面归属已变化")
        old_context = self._context
        self._context = getattr(page, "context", old_context)
        del active[previous]
        try:
            return self.adopt(page, site)
        except Exception:
            self._owners[previous] = site
            self._context = old_context
            raise

    def reuse_page(self, page, site: str):
        active = self._active()
        if page not in active:
            raise ValueError("只复用本批已登记的页面")
        active[page] = site
        return page

    def close_page(self, page):
        if page not in self._active():
            raise ValueError("只关闭本批已登记的页面")
        page.close()
        self._active()

    def close_unneeded(self, record_path: Path, *, current_site=None, finished_helpers=()):
        """Clean up recorded sites and explicitly finished task helper pages."""
        self._check_record(record_path)
        _, sites = parse_record(Path(record_path).read_text(encoding="utf-8"))
        by_queue = {site["fields"].get("Queue ID"): site for site in sites}
        counts = Counter(site["fields"].get("Queue ID") for site in sites)
        finished_helpers = set(finished_helpers)
        closed = 0
        for page, queue in list(self._active().items()):
            row = by_queue.get(queue)
            if row is None or counts[queue] != 1:
                continue
            fields = row["fields"]
            if (len(re.findall(r"(?m)^- Status:", row["body"])) != 1
                    or fields.get("Handover mode") == "live takeover"
                    or fields.get("Skydive pending") == "yes"
                    or fields.get("Verification queued at")
                    or fields.get("AV stage") in {"desktop", "offered", "running"}
                    or fields.get("Visual stage") in {"queued", "av_running", "awaiting_proof"}
                    or (fields.get("Verification handoff") in {"awaiting user", "awaiting site proof"}
                        and missing_handover_fields(fields))):
                continue
            status = fields.get("Status")
            can_close = page in finished_helpers
            if queue != current_site and not fields.get("Action pending"):
                recorded_result = fields.get("Evidence reference", "").lower() not in {
                    "", "none", "not applicable", "not checked", "n/a",
                }
                can_close = can_close or (status in FINISHED_SITES and recorded_result) or (
                    status in HANDOVER_SITES and not missing_handover_fields(fields)
                )
            if can_close and not page.is_closed():
                self.close_page(page)
                closed += 1
        self.save_peak(record_path)
        return closed

    def require_managed(self, page, site: str, limit: int):
        active = self._active()
        if active.get(page) != site:
            raise ValueError("当前页面未登记为该任务页")

    def save_peak(self, record_path: Path):
        self._check_record(record_path)
        with record_lock(Path(record_path)) as path:
            text = path.read_text(encoding="utf-8")
            controls, _ = parse_record(text)
            prior = controls.get("Peak active task tabs", "0")
            if not prior.isdecimal():
                raise ValueError("任务标签页峰值记录无效")
            peak = max(int(prior), self.peak)
            heading = re.search(r"(?m)^## Campaign controls[ \t]*\n", text)
            if not heading:
                raise ValueError("批次缺少 Campaign controls")
            next_heading = re.search(r"(?m)^## ", text[heading.end():])
            end = heading.end() + next_heading.start() if next_heading else len(text)
            block = text[heading.end():end]
            field = re.compile(r"(?m)^- Peak active task tabs:[^\n]*$")
            if field.search(block):
                block = field.sub(f"- Peak active task tabs: {peak}", block)
            else:
                block = block.rstrip() + f"\n- Peak active task tabs: {peak}\n\n"
            updated = text[:heading.end()] + block + text[end:]
            if updated != text:
                replace_text(path, updated)

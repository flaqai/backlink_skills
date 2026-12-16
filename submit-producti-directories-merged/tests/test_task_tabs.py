from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from test_lean_record import MODULE, record, site
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from task_tabs import TaskTabs


class Page:
    def __init__(self):
        self.closed = False
        self.popup_handler = None

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def on(self, event, handler):
        if event == "popup":
            self.popup_handler = handler


class TaskTabTests(unittest.TestCase):
    def test_budget_includes_popups_and_excludes_unmanaged_pages(self):
        tabs = TaskTabs(limit=2)
        first, second, overflow, unrelated = (Page() for _ in range(4))
        tabs.adopt(first, "Q1")
        first.popup_handler(second)
        first.popup_handler(overflow)
        self.assertTrue(overflow.closed)
        self.assertFalse(first.closed)
        self.assertFalse(second.closed)
        self.assertFalse(unrelated.closed)
        with self.assertRaises(ValueError):
            tabs.adopt(unrelated, "Q3")
        self.assertEqual(tabs.peak, 3)
        tabs.close_page(second)
        tabs.reuse_page(first, "Q3")
        tabs.require_managed(first, "Q3", 2)
        with self.assertRaises(ValueError):
            tabs.require_managed(first, "Q1", 2)

    def test_audit_detects_peak_overrun_and_records_never_reduce_peak(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "batch.md"
            body = record(site("form in progress")).replace(
                "- Record scope:", "- Maximum active tabs: 2\n- Record scope:")
            path.write_text(body)
            tabs = TaskTabs(limit=2)
            first, second, overflow = (Page() for _ in range(3))
            tabs.adopt(first, "Q1")
            tabs.adopt(second, "Q2")
            first.popup_handler(overflow)
            tabs.save_peak(path)
            self.assertIn("Peak active task tabs: 3", path.read_text())
            self.assertTrue(any("exceeds limit 2" in error for error in MODULE.audit(path.read_text())["errors"]))
            TaskTabs().save_peak(path)
            self.assertIn("Peak active task tabs: 3", path.read_text())

    def test_default_cap_and_lower_batch_limits(self):
        self.assertEqual(TaskTabs().limit, 10)
        for value in (0, 11):
            with self.assertRaises(ValueError):
                TaskTabs(limit=value)

    def test_cleanup_uses_task_purpose_and_saved_handover(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "batch.md"
            path.write_text(record(
                site("form in progress", queue="Q1") +
                site("awaiting approval", queue="Q2") +
                site("blocked — manual verification", queue="Q3", extra=
                     "- Handover page: https://directory.test/form\n"
                     "- Fields entered: product name\n- Follow-up: finish human verification") +
                site("submission outcome unknown", queue="Q4", extra=
                     "- Handover page: https://directory.test/dashboard") +
                site("form in progress", queue="Q5", extra="- Handover mode: live takeover") +
                site("awaiting email verification", queue="Q6", extra=
                     "- Action pending: request-login-link\n- Handover page: https://directory.test/login\n"
                     "- Fields entered: registered email\n- Follow-up: check inbox")
            ))
            tabs = TaskTabs()
            ongoing, helper, done, handover, incomplete, takeover, waiting, unrelated = (Page() for _ in range(8))
            for page, queue in zip(
                (ongoing, helper, done, handover, incomplete, takeover, waiting),
                ("Q1", "Q1", "Q2", "Q3", "Q4", "Q5", "Q6"),
            ):
                tabs.adopt(page, queue)
            self.assertEqual(tabs.close_unneeded(
                path, current_site="Q1", finished_helpers=(helper, takeover, unrelated)), 3)
            self.assertTrue(all(page.closed for page in (helper, done, handover)))
            self.assertTrue(all(not page.closed for page in (ongoing, incomplete, takeover, waiting, unrelated)))

    def test_skydive_pending_keeps_page_even_when_listed_as_used_helper(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "batch.md"
            path.write_text(record(site("awaiting approval", extra="- Skydive pending: yes")))
            tabs = TaskTabs()
            page = tabs.adopt(Page(), "Q1")
            self.assertEqual(tabs.close_unneeded(path, finished_helpers=(page,)), 0)
            self.assertFalse(page.closed)

    def test_verified_cdp_target_can_rebind_without_using_an_extra_slot(self):
        tabs = TaskTabs(limit=1)
        old = tabs.adopt(Page(), "Q1")
        new = Page()
        tabs.rebind_page(old, new, "Q1")
        tabs.require_managed(new, "Q1", 1)
        self.assertFalse(old.closed)
        self.assertEqual(tabs.peak, 1)
        with self.assertRaises(ValueError):
            tabs.require_managed(old, "Q1", 1)

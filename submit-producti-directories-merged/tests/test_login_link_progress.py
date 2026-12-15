from datetime import datetime, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from test_lean_record import MODULE, record, site
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from check_final_action import require_allowed
from login_link_progress import next_login_link_action, record_login_link_stage


class LoginLinkProgressTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "batch.md")
        self.path.write_text(record(site("form in progress", extra="""- Login-link requests: 1/4
- Action pending: request-login-link

### Attempt log

- email link requested
""")))
        self.now = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)

    def plan(self, *, mailbox_ready=True, browser_ready=True, now=None):
        return next_login_link_action(
            self.path, "Q1", mailbox_ready=mailbox_ready, browser_ready=browser_ready,
            now=now or self.now,
        )

    def stage(self, label, **kw):
        record_login_link_stage(self.path, "Q1", label, evidence_ref="local:mail-event", **kw)

    def test_wait_then_recheck_without_requesting_again(self):
        self.stage("waiting for mail", recheck_at="2026-12-15T09:01:00+08:00")
        self.assertEqual(self.plan(), "continue_other_sites")
        self.assertEqual(self.plan(now=self.now.replace(minute=2)), "check_matching_mailbox")
        with self.assertRaises(ValueError):
            require_allowed(self.path, "Q1", "request-login-link")
        self.assertTrue(MODULE.audit(self.path.read_text())["valid"])

    def test_wrong_machine_handoffs_and_completed_login_resumes(self):
        self.stage("mail received")
        self.assertEqual(self.plan(mailbox_ready=False), "handoff_matching_brand")
        self.assertEqual(self.plan(browser_ready=False), "handoff_matching_brand")
        self.assertEqual(self.plan(), "use_matching_link")
        self.stage("signed in")
        self.assertEqual(self.plan(mailbox_ready=False), "resume_original_entry")
        self.assertNotIn("Action pending:", self.path.read_text())
        with self.assertRaises(ValueError):
            self.stage("waiting for mail")

    def test_expired_link_and_evidence_never_include_token(self):
        self.stage("mail received", expires_at="2026-12-15T08:59:00+08:00")
        self.assertEqual(self.plan(), "verify_expired_link")
        with self.assertRaises(ValueError):
            record_login_link_stage(self.path, "Q1", "mail received",
                                    evidence_ref="https://brand.test/link?token=secret")
        self.assertNotIn("token=", self.path.read_text())

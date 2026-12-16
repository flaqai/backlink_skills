from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from test_lean_record import record, site
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from check_final_action import require_allowed
from verification_handoff import begin_verification, resume_verification


class VerificationHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.record = Path(temp.name, "batch.md")
        self.page = Mock(url="https://directory.test/form")
        self.page.context.new_cdp_session.return_value.send.return_value = {
            "targetInfo": {"targetId": "original"}
        }
        self.write_record()

    def write_record(self, status="form in progress", extra=""):
        self.record.write_text(record(site(status, extra=extra)).replace(
            "- Record scope:", "- Form authorization: submit allowed\n- Record scope:"
        ))

    def begin(self):
        begin_verification(self.record, "Q1", self.page, fields_entered="title, description")

    def resume(self, proof):
        return resume_verification(self.record, "Q1", self.page, read_pass_evidence=lambda _: proof)

    def test_live_then_unconfirmed_blocks_submit_until_site_proof(self):
        self.begin()
        self.assertIn("Handover mode: live takeover", self.record.read_text())
        self.assertIn("Handover page: https://directory.test/submit", self.record.read_text())
        with self.assertRaisesRegex(ValueError, "正在接管"):
            require_allowed(self.record, "Q1", "close-handover")
        self.assertEqual(self.resume(None), "awaiting_site_proof")
        with self.assertRaisesRegex(ValueError, "通过证据"):
            require_allowed(self.record, "Q1", "submit")
        self.assertEqual(self.resume("fixture:verification-passed"), "resume_form")
        require_allowed(self.record, "Q1", "submit")

    def test_unknown_submission_remains_read_only_after_verification(self):
        self.write_record("submission outcome unknown", "- Form submit attempts: 1/4")
        self.begin()
        self.assertEqual(self.resume("fixture:verification-passed"), "verify_submission_only")
        self.assertIn("Status: submission outcome unknown", self.record.read_text())
        with self.assertRaisesRegex(ValueError, "只读"):
            require_allowed(self.record, "Q1", "submit")

    def test_wrong_origin_cannot_use_proof(self):
        self.begin()
        self.page.url = "https://other.test/form"
        with self.assertRaisesRegex(ValueError, "原验证页"):
            self.resume("fixture:verification-passed")
        self.assertIn("Handover mode: live takeover", self.record.read_text())

    def test_skydive_must_release_before_human_takeover(self):
        self.write_record(extra="- Skydive pending: yes")
        with self.assertRaisesRegex(ValueError, "尚未交还"):
            self.begin()
        self.assertNotIn("Verification handoff:", self.record.read_text())

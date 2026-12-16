from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

from test_lean_record import record, site
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from check_final_action import require_allowed
from skydive_visual import SkydiveVisual
from verification_queue import defer_verification, device_visual_slot, pending_verifications


class VerificationQueueTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.one = self.root / "brand-one.md"
        self.two = self.root / "brand-two.md"
        self.one.write_text(record(site("form in progress")))
        self.two.write_text(record(site("submission outcome unknown", extra="- Form submit attempts: 1/4")))

    def test_brands_keep_independent_records_and_unknown_never_reopens_writes(self):
        defer_verification(self.one, "Q1", fields_entered="title")
        defer_verification(self.two, "Q1", prefill_limitation="gate blocks form",
                           recovery="https://directory.test/login?token=private")
        pending = pending_verifications({"A": self.one, "B": self.two})
        self.assertEqual(set(pending), {("A", "Q1", self.one), ("B", "Q1", self.two)})
        self.assertIn("Status: blocked — manual verification", self.one.read_text())
        self.assertIn("Status: submission outcome unknown", self.two.read_text())
        self.assertIn("Form submit attempts: 1/4", self.two.read_text())
        self.assertNotIn("private", self.two.read_text())
        with self.assertRaisesRegex(ValueError, "只读"):
            require_allowed(self.two, "Q1", "submit")

    def test_first_pass_never_calls_desktop_and_closing_cannot_bypass_queue(self):
        visual = SkydiveVisual(SimpleNamespace(), "http://localhost:9222", cli="mock")
        with patch("skydive_visual._command") as command:
            self.assertEqual(visual.inspect(self.one, "Q1", Mock(), "validation").state,
                             "verification_deferred")
            self.assertEqual(visual.inspect(
                self.one, "Q1", Mock(), "validation", verification_closing=True
            ).state, "verification_deferred")
            defer_verification(self.one, "Q1", fields_entered="title")
            self.assertEqual(visual.inspect(self.one, "Q1", Mock(), "validation").state,
                             "verification_deferred")
            command.assert_not_called()

    def test_same_device_visual_slot_is_exclusive(self):
        lock = self.root / "desktop.lock"
        with device_visual_slot(lock) as owner:
            self.assertTrue(owner)
            with device_visual_slot(lock) as second:
                self.assertFalse(second)
        with device_visual_slot(lock) as next_owner:
            self.assertTrue(next_owner)

    def test_closing_phase_admits_one_queued_visual_job(self):
        defer_verification(self.one, "Q1", fields_entered="title")
        visual = SkydiveVisual(SimpleNamespace(), "http://localhost:9222", cli="mock")
        page = Mock()
        with patch.object(visual, "_inspect") as run:
            visual.inspect(self.one, "Q1", page, "validation", verification_closing=True)
        run.assert_called_once_with(self.one, "Q1", page, "validation", timeout=35)

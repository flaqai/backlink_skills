from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_lean_record import record, site
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from check_final_action import require_allowed
import skydive_visual as module


class SkydiveTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.record = Path(temp.name) / "batch.md"
        self.record.write_text(record(site("form in progress") + site(
            "form in progress", queue="Q2", website="https://other.test/submit"
        )))
        self.page = Mock(url="https://directory.test/submit")
        self.page.context.new_cdp_session.return_value.send.return_value = {
            "targetInfo": {"targetId": "original"}
        }
        chromium = Mock()
        chromium.connect_over_cdp.return_value = SimpleNamespace(
            contexts=[SimpleNamespace(pages=[self.page])]
        )
        self.visual = module.SkydiveVisual(SimpleNamespace(chromium=chromium), "http://localhost:1234", cli="mock")
        self.connect = chromium.connect_over_cdp

    def test_only_matching_host_readings_release_same_target(self):
        with patch.object(module, "_is_idle", return_value=True), patch.object(
            module, "_command", return_value=(0, {"state": "result", "text": "HOST=directory.test | Disabled button"})
        ) as command:
            result = self.visual.inspect(self.record, "Q1", self.page, "interaction")
        self.assertIs(result.page, self.page)
        self.assertEqual(result.state, "observation")
        self.assertEqual(result.evidence, "Disabled button")
        self.assertIn("Do not click, type", command.call_args.args[2])
        self.assertNotIn("Skydive pending", self.record.read_text())

    def test_timeout_busy_records_handoff_and_other_site_can_continue(self):
        with patch.object(module, "_is_idle", side_effect=[True, False]), patch.object(
            module, "_command", side_effect=subprocess.TimeoutExpired("mock", 1)
        ):
            result = self.visual.inspect(self.record, "Q1", self.page, "interaction")
        self.assertEqual(result.state, "skydive_pending")
        self.connect.assert_not_called()
        for action in ("verify", "submit", "close-handover"):
            with self.assertRaisesRegex(ValueError, "尚未交还"):
                require_allowed(self.record, "Q1", action)
        require_allowed(self.record, "Q2", "verify")
        with patch.object(module, "_is_idle", return_value=True):
            result = self.visual.resume(self.record, "Q1")
        self.assertIs(result.page, self.page)
        self.assertNotIn("Skydive pending", self.record.read_text())

    def test_wrong_host_discards_evidence_even_after_valid_reconnect(self):
        with patch.object(module, "_is_idle", return_value=True), patch.object(
            module, "_command", return_value=(0, {"state": "result", "text": "HOST=other.test | Evidence"})
        ):
            result = self.visual.inspect(self.record, "Q1", self.page, "receipt")
        self.assertEqual(result.state, "unconfirmed")
        self.assertFalse(result.evidence)

    def test_idle_without_original_target_leaves_pending(self):
        replacement = Mock(url=self.page.url)
        replacement.context.new_cdp_session.return_value.send.return_value = {
            "targetInfo": {"targetId": "different"}
        }
        self.connect.return_value = SimpleNamespace(contexts=[SimpleNamespace(pages=[replacement])])
        with patch.object(module, "_is_idle", return_value=True), patch.object(
            module, "_command", return_value=(0, {"state": "result", "text": "HOST=directory.test | Evidence"})
        ):
            result = self.visual.inspect(self.record, "Q1", self.page, "interaction")
        self.assertEqual(result.state, "original_page_unavailable")
        self.assertIsNone(result.page)
        self.assertIn("Skydive pending: yes", self.record.read_text())

    def test_reconnect_rebinds_registered_task_before_releasing(self):
        replacement = Mock(url=self.page.url)
        replacement.context.new_cdp_session.return_value.send.return_value = {
            "targetInfo": {"targetId": "original"}
        }
        self.connect.return_value = SimpleNamespace(contexts=[SimpleNamespace(pages=[replacement])])
        self.visual.task_tabs = Mock()
        with patch.object(module, "_is_idle", return_value=True), patch.object(
            module, "_command", return_value=(0, {"state": "result", "text": "HOST=directory.test | Evidence"})
        ):
            result = self.visual.inspect(self.record, "Q1", self.page, "interaction")
        self.assertIs(result.page, replacement)
        self.visual.task_tabs.rebind_page.assert_called_once_with(self.page, replacement, "Q1")

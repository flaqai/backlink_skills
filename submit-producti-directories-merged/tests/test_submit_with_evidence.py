from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from test_lean_record import MODULE, record, site
sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from check_final_action import require_allowed
from submit_with_evidence import SiteEvidence, submit_with_evidence


class Page:
    def __init__(self):
        self.listeners = {}

    def on(self, event, handler):
        self.listeners[event] = handler

    def remove_listener(self, event, handler):
        if self.listeners.get(event) is handler:
            del self.listeners[event]

    def respond(self, url, status):
        request = SimpleNamespace(url=url, method="POST")
        self.listeners["request"](request)
        self.listeners["response"](SimpleNamespace(request=request, status=status))


class SubmitWithEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "batch.md")
        self.path.write_text(record(site("form in progress")).replace(
            "- Record scope:", "- Form authorization: submit allowed\n- Record scope:"))
        self.page = Page()
        self.clicks = 0

    def run_submit(self, click, observation=None):
        def dispatch(**_):
            self.clicks += 1
            self.assertIn("Submit observation: dispatch uncertain", self.path.read_text())
            with self.assertRaisesRegex(ValueError, "只读"):
                require_allowed(self.path, "Q1", "submit")
            click()

        try:
            result = submit_with_evidence(
                self.path, "Q1", self.page, SimpleNamespace(click=dispatch, count=lambda: 1),
                matches_request=lambda r: r.method == "POST" and r.url == "https://directory.test/submit",
                observe=(lambda _: observation) if observation else None,
            )
        finally:
            self.assertEqual(self.page.listeners, {})
        return result

    def test_pre_click_state_is_saved_and_lost_connection_blocks_retry(self):
        def disconnect():
            raise TimeoutError("connection lost")
        result = self.run_submit(disconnect)
        self.assertEqual(result["observation"], "dispatch uncertain")
        self.assertFalse(result["confirmed_click"])
        self.assertIn("Form submit attempts: 1/4", self.path.read_text())
        require_allowed(self.path, "Q1", "verify")
        with self.assertRaisesRegex(ValueError, "只读"):
            self.run_submit(lambda: None)
        self.assertEqual(self.clicks, 1)
        self.assertTrue(MODULE.audit(self.path.read_text())["valid"])

    def test_explicit_client_error_can_be_fixed(self):
        result = self.run_submit(lambda: None, SiteEvidence("client validation blocked", "native-error"))
        self.assertEqual(result["observation"], "client validation blocked")
        self.assertIn("Form submit attempts: 0/4", self.path.read_text())
        self.assertIn("Form interaction attempts: 1/4", self.path.read_text())
        self.assertTrue(MODULE.audit(self.path.read_text())["valid"])
        with self.assertRaisesRegex(ValueError, "未生效证据"):
            require_allowed(self.path, "Q1", "submit")

    def test_corrected_validation_allows_one_later_business_request(self):
        self.run_submit(lambda: None, SiteEvidence("client validation blocked", "ev-entry-invalid"))
        body = self.path.read_text().replace(
            "- Form interaction attempts: 1/4",
            "- Form interaction attempts: 1/4\n- Form retry evidence: 1 | corrected field",
        )
        self.path.write_text(body)
        result = self.run_submit(
            lambda: self.page.respond("https://directory.test/submit", 201),
            SiteEvidence("receipt matched", "ev-saved", "awaiting approval"),
        )
        self.assertEqual(result["status"], "awaiting approval")
        self.assertIn("Form submit attempts: 1/4", self.path.read_text())
        self.assertIn("Form interaction attempts: 2/4", self.path.read_text())
        self.assertTrue(MODULE.audit(self.path.read_text())["valid"])

    def test_generic_success_or_http_200_does_not_prove_receipt(self):
        result = self.run_submit(lambda: self.page.respond("https://directory.test/submit", 200))
        self.assertEqual(result["status"], "submission outcome unknown")
        self.assertEqual(result["response_statuses"], [200])

    def test_unrelated_request_does_not_make_a_banner_a_receipt(self):
        result = self.run_submit(
            lambda: self.page.respond("https://directory.test/telemetry", 200),
            SiteEvidence("receipt matched", "generic-banner", "submitted"),
        )
        self.assertEqual(result["observation"], "dispatch uncertain")

    def test_matches_request_and_native_receipt(self):
        result = self.run_submit(
            lambda: self.page.respond("https://directory.test/submit", 201),
            SiteEvidence("receipt matched", "ev-native-receipt", "awaiting approval"),
        )
        self.assertEqual(result["status"], "awaiting approval")
        self.assertIn("ev-native-receipt", self.path.read_text())
        self.assertTrue(MODULE.audit(self.path.read_text())["valid"])

    def test_interrupted_process_leaves_recoverable_reserved_state(self):
        def cancel():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.run_submit(cancel)
        self.assertIn("Submit observation: dispatch uncertain", self.path.read_text())
        with self.assertRaisesRegex(ValueError, "只读"):
            self.run_submit(lambda: None)
        self.assertEqual(self.clicks, 1)
        self.assertTrue(MODULE.audit(self.path.read_text())["valid"])

    def test_missing_button_never_reserves_an_uncertain_click(self):
        def should_not_run(**_):
            self.fail("button click should not be called")
        result = submit_with_evidence(
            self.path, "Q1", self.page,
            SimpleNamespace(click=should_not_run, count=lambda: 0),
            matches_request=lambda _: False,
        )
        self.assertEqual(result["observation"], "not dispatched")
        self.assertIn("Form submit attempts: 0/4", self.path.read_text())
        require_allowed(self.path, "Q1", "submit")

    def test_second_worker_cannot_click_while_first_is_active(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        first_started = Event()
        finish_first = Event()
        second_page = Page()

        def first_click(**_):
            first_started.set()
            if not finish_first.wait(3):
                self.fail("first worker was never released")

        def second_click(**_):
            self.fail("second worker should not reach click")

        with ThreadPoolExecutor(max_workers=2) as workers:
            original = workers.submit(
                submit_with_evidence, self.path, "Q1", self.page,
                SimpleNamespace(click=first_click, count=lambda: 1), matches_request=lambda _: False,
            )
            try:
                self.assertTrue(first_started.wait(3))
                with self.assertRaisesRegex(ValueError, "只读"):
                    submit_with_evidence(
                        self.path, "Q1", second_page,
                        SimpleNamespace(click=second_click, count=lambda: 1),
                        matches_request=lambda _: False,
                    )
            finally:
                finish_first.set()
            self.assertEqual(original.result(timeout=3)["status"], "submission outcome unknown")

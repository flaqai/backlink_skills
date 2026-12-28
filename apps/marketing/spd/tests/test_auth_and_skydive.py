"""Authorized login/register flow and Skydive CLI protocol coverage."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.browser import AUTH_LINKS_JS, BrandBrowserSession, VISIBLE_CAPTCHA_JS
from modules.closing import run_skydive_task
from modules.config import EnvConfig
from modules.ledger import ExecutionNotAuthorizedError, Ledger
from modules.verification import ensure_skydive_ready


def _env(**policies: bool) -> EnvConfig:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    data["brands"]["ExampleBrand"]["public"]["home_url"] = "https://example.com/"
    data["brands"]["ExampleBrand"]["secrets"]["login_email"] = "worker@example.test"
    data["brands"]["ExampleBrand"]["secrets"]["business_email"] = "biz@example.test"
    data["brands"]["ExampleBrand"]["secrets"]["register_password"] = "secret-pass-123"
    data["brands"]["ExampleBrand"]["policies"].update(policies)
    return EnvConfig.model_validate(data)


def _setup(tmp_path: Path, **policies: bool):
    env = _env(**policies)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-AUTH", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-AUTH", batch_id="B-AUTH", brand="ExampleBrand", domain="dir.example.org", entry_url="https://dir.example.org/submit", target_url="https://example.com/")
    ledger.transition_job("J-AUTH", actor="w1", new_status="in_progress")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-AUTH", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    return env, ledger, sess


class _Loc:
    def __init__(self, page: "_Page", selector: str) -> None:
        self.page, self.selector = page, selector.removeprefix("css=")
        self._value = ""
    def count(self) -> int: return 1
    def is_visible(self) -> bool: return True
    def is_disabled(self) -> bool: return False
    def evaluate(self, js: str, *_a: Any, **_kw: Any) -> Any:
        if "formAction" in js:
            return self.page.url
        if "tagName" in js:
            override = self.page.metas.get(self.selector)
            if override is not None:
                return override
            typ = "email" if "email" in self.selector else ("password" if "password" in self.selector else "text")
            if self.selector == "#submit":
                return {"tag": "BUTTON", "type": "submit", "id": "", "name": "", "placeholder": "", "aria_label": "", "label": "Sign in", "role": "", "editable": False, "readonly": False, "max": -1}
            return {"tag": "INPUT", "type": typ, "id": self.selector.lstrip("#"), "name": "", "placeholder": "", "aria_label": "", "label": "", "role": "", "editable": False, "readonly": False, "max": -1}
        return {}
    def fill(self, value: str, **_kw: Any) -> None:
        self._value = value
        self.page.values[self.selector] = value
    def input_value(self, **_kw: Any) -> str: return self._value
    def get_attribute(self, _name: str, **_kw: Any) -> str: return ""
    def inner_text(self, **_kw: Any) -> str: return "Sign in" if self.selector == "#submit" else ""
    def click(self, **_kw: Any) -> None:
        self.page.clicked += 1
        self.page.url = "https://dir.example.org/dashboard"


class _Page:
    def __init__(self, url: str = "https://dir.example.org/submit") -> None:
        self.url = url
        self.values: dict[str, str] = {}
        self.clicked = 0
        self.body_text = "My account"
        self.captcha = False
        self.links: list[dict[str, str]] = []
        self.metas: dict[str, dict[str, Any]] = {}
        self.context = SimpleNamespace(pages=[self])
    def is_closed(self) -> bool: return False
    def locator(self, sel: str) -> _Loc:
        if sel == "body":
            return SimpleNamespace(inner_text=lambda **_kw: self.body_text, get_attribute=lambda *_a, **_kw: "")
        return _Loc(self, sel)
    def evaluate(self, js: str, *_a: Any, **_kw: Any) -> Any:
        if js == AUTH_LINKS_JS:
            return self.links
        if js == VISIBLE_CAPTCHA_JS or "grecaptcha-badge" in js:
            return self.captcha
        return {}
    def goto(self, url: str, **_kw: Any) -> Any:
        self.url = url
        return SimpleNamespace(status=200)
    def wait_for_timeout(self, _ms: int) -> None: return None


def test_auth_flow_links_navigate_fill_submit_and_policy_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("modules.browser.assert_public_host", lambda *_a, **_kw: None)
    env, ledger, sess = _setup(tmp_path)
    page = _Page()
    sess.page = page
    sess.current_job = ledger.get_job("J-AUTH")
    page.links = [
        {"url": "https://dir.example.org/login", "label": "Sign in"},
        {"url": "https://dir.example.org/register", "label": "Create account"},
        {"url": "https://dir.example.org/verify?token=abc", "label": "Verify email"},
        {"url": "https://dir.example.org/logout", "label": "Logout"},
        {"url": "https://other.example.org/login", "label": "External"},
    ]
    links = sess.auth_links("J-AUTH")["links"]
    assert [(x["kind"], x["url"]) for x in links] == [
        ("login", "https://dir.example.org/login"),
        ("register", "https://dir.example.org/register"),
        ("verify", "https://dir.example.org/verify?token=abc"),
    ]
    # General site_navigate still rejects auth paths; dedicated auth_navigate is explicitly allowed.
    with pytest.raises(ValueError, match="rejects authentication"):
        sess.site_navigate("J-AUTH", "https://dir.example.org/login")
    with pytest.raises(ValueError, match="only permits login/register/email-verification"):
        sess.auth_navigate("J-AUTH", "https://dir.example.org/checkout/payment")
    with pytest.raises(ValueError, match="same-domain"):
        sess.auth_navigate("J-AUTH", "https://other.example.org/login")
    turn_before = ledger.get_job("J-AUTH")["turn_count"]
    opened = sess.auth_navigate("J-AUTH", "https://dir.example.org/login")
    assert opened["state"] == "opened" and page.url == "https://dir.example.org/login"
    assert ledger.get_job("J-AUTH")["submit_attempts"] == 0
    filled = sess.auth_fill("J-AUTH", fields_map={"#email": "@secret:login_email", "#password": "@secret:register_password"})
    assert filled["state"] == "filled" and filled["filled"] == 2
    assert ledger.get_job("J-AUTH")["submit_attempts"] == 0 and ledger.get_job("J-AUTH")["login_attempts"] == 0
    submitted = sess.auth_submit("J-AUTH", "#submit")
    assert submitted["state"] == "logged_in_or_redirected" and submitted["attempts"] == 1
    job = ledger.get_job("J-AUTH")
    assert job["status"] == "in_progress" and job["submit_attempts"] == 0 and job["login_attempts"] == 1
    assert job["detail"]["auth_result_state"] == "logged_in_or_redirected"
    assert Path(tmp_path / job["detail"]["auth_evidence"]).is_file()
    assert job["turn_count"] == turn_before

    # Policy gates for login/register/verify
    env2, ledger2, sess2 = _setup(tmp_path / "p2", allow_login=False, allow_register=False, allow_email_verification=False)
    sess2.page = _Page("https://dir.example.org/login")
    sess2.current_job = ledger2.get_job("J-AUTH")
    with pytest.raises(ExecutionNotAuthorizedError, match="disallows login"):
        sess2.auth_navigate("J-AUTH", "https://dir.example.org/login")
    with pytest.raises(ExecutionNotAuthorizedError, match="disallows account registration"):
        sess2.auth_navigate("J-AUTH", "https://dir.example.org/register")
    with pytest.raises(ExecutionNotAuthorizedError, match="disallows email verification"):
        sess2.auth_navigate("J-AUTH", "https://dir.example.org/verify?token=abc")
    with pytest.raises(ExecutionNotAuthorizedError, match="disallows login"):
        sess2.oauth_login("J-AUTH")


def test_auth_submit_captcha_does_not_click_or_increment_attempts(tmp_path: Path) -> None:
    env, ledger, sess = _setup(tmp_path)
    page = _Page("https://dir.example.org/login")
    page.captcha = True
    sess.page = page
    sess.current_job = ledger.get_job("J-AUTH")
    res = sess.auth_submit("J-AUTH", "#submit")
    assert res["state"] == "verification_required" and res["captcha_visible"] is True
    assert page.clicked == 0
    job = ledger.get_job("J-AUTH")
    assert job["login_attempts"] == 0 and job["detail"]["auth_stage"] == "captcha_required"


def test_url_field_classification_avoids_false_positives_and_allows_brand_logo(tmp_path: Path) -> None:
    env, ledger, sess = _setup(tmp_path)
    page = _Page("https://dir.example.org/submit")
    page.metas = {
        "#category": {"tag": "SELECT", "type": "select", "id": "category", "name": "category", "placeholder": "", "aria_label": "", "label": "Select a category… App & site builders", "role": "", "editable": False, "readonly": False, "max": -1},
        "#description": {"tag": "TEXTAREA", "type": "textarea", "id": "description", "name": "description", "placeholder": "Optional. What it does rather than pasting your homepage text", "aria_label": "", "label": "Detailed Description *", "role": "", "editable": False, "readonly": False, "max": -1},
        "#logoUrl": {"tag": "INPUT", "type": "text", "id": "logourl", "name": "logo", "placeholder": "", "aria_label": "", "label": "Logo URL", "role": "", "editable": False, "readonly": False, "max": -1},
        "#websiteUrl": {"tag": "INPUT", "type": "text", "id": "websiteurl", "name": "", "placeholder": "", "aria_label": "", "label": "Website URL *", "role": "", "editable": False, "readonly": False, "max": -1},
        "#site": {"tag": "INPUT", "type": "text", "id": "website", "name": "", "placeholder": "Your Website", "aria_label": "", "label": "", "role": "", "editable": False, "readonly": False, "max": -1},
        "#name": {"tag": "INPUT", "type": "text", "id": "name", "name": "name", "placeholder": "", "aria_label": "", "label": "Website name *", "role": "", "editable": False, "readonly": False, "max": -1},
    }
    sess.page = page
    job = ledger.get_job("J-AUTH")
    plan, _, _ = sess._validate_fill_inputs(
        "J-AUTH", job, chosen_target="https://example.com/",
        fields_map={
            "#category": "App & site builders",
            "#description": "ExampleBrand turns text and reference images into short videos.",
            "#logoUrl": "https://example.com/logo.png",
            "#websiteUrl": "https://example.com/",
            "#name": "ExampleBrand",
        },
        checks=None, uploads=None, require_form_dest=False,
    )
    assert [p[0] for p in plan] == ["#category", "#description", "#logoUrl", "#websiteUrl", "#name"]
    with pytest.raises(ValueError, match="does not match job's frozen target_url"):
        sess._validate_fill_inputs("J-AUTH", job, chosen_target="https://example.com/", fields_map={"#websiteUrl": "https://other.example.org/"}, checks=None, uploads=None, require_form_dest=False)
    with pytest.raises(ValueError, match="Secret placeholders are not allowed in URL field"):
        sess._validate_fill_inputs("J-AUTH", job, chosen_target="https://example.com/", fields_map={"#site": "@secret:login_email"}, checks=None, uploads=None, require_form_dest=False)
    with pytest.raises(ValueError, match="Auxiliary URL field host"):
        sess._validate_fill_inputs("J-AUTH", job, chosen_target="https://example.com/", fields_map={"#logoUrl": "https://cdn.other.example/logo.png"}, checks=None, uploads=None, require_form_dest=False)


def _write_fake_skydive(path: Path, *, send_payload: str, send_rc: int = 0, wait_payload: str = '{"id":"ZK123456","state":"result","text":"cleared","source":"overlay_ocr"}') -> Path:
    log = path.with_suffix(".log")
    script = (
        "#!/bin/sh\n"
        f'echo "$1" >> "{log}"\n'
        'if [ "$1" = "status" ]; then echo \'{"state":"idle","screen_access":true,"composer":false}\'; exit 0; fi\n'
        f'if [ "$1" = "send" ]; then echo \'{send_payload}\'; exit {send_rc}; fi\n'
        f'if [ "$1" = "wait" ]; then echo \'{wait_payload}\'; exit 0; fi\n'
        "exit 0\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_skydive_cli_send_wait_protocol_and_unconfirmed_no_resend(tmp_path: Path) -> None:
    fake = _write_fake_skydive(tmp_path / "skydive", send_payload='{"id":"ZK123456","state":"working"}')
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["skydive_bin"] = str(fake)
    data["brands"]["ExampleBrand"]["public"]["home_url"] = "https://example.com/"
    env = EnvConfig.model_validate(data)
    assert ensure_skydive_ready(env) == str(fake)
    result = run_skydive_task(str(fake), "Complete the visible verification check only, then stop.", timeout_s=5)
    assert result["state"] == "result" and result["text"] == "cleared" and result["id"] == "ZK123456"
    calls = fake.with_suffix(".log").read_text(encoding="utf-8").splitlines()
    assert calls[-2:] == ["send", "wait"]
    with pytest.raises(ValueError, match="single-line"):
        run_skydive_task(str(fake), "line1\nline2")

    unconfirmed = _write_fake_skydive(tmp_path / "skydive-unconfirmed", send_payload='{"id":"ZK654321","state":"unconfirmed","warning":"do not resend"}', send_rc=2)
    res2 = run_skydive_task(str(unconfirmed), "Complete the visible verification check only, then stop.", timeout_s=5)
    assert res2["state"] == "unconfirmed" and res2["warning"] == "do not resend"
    calls2 = unconfirmed.with_suffix(".log").read_text(encoding="utf-8").splitlines()
    assert calls2 == ["send"]  # never auto-resends or waits on an unconfirmed dispatch

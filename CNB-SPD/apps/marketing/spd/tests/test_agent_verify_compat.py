"""Native-vision Agent Verify compatibility: DSH capability detection, RPC primitives, and guardrails."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.browser import (
    AV_MAX_ACTIONS,
    AV_OBSERVE_JS,
    AV_TARGET_JS,
    BrandBrowserSession,
    VISIBLE_CAPTCHA_JS,
)
from modules.config import EnvConfig
from modules.ledger import ExecutionNotAuthorizedError, Ledger, StateTransitionError
from modules.verification import dsh_vision_status, parse_dsh_vision_config, verification_capabilities

DUMP_CONFIG_WITH_IMAGE = """\
model: deepseek-v4.1-flash-261214
reasoningEffort: high
providers:
  deepseek:
    models:
      - id: deepseek-v4.1-flash-261214
        input:
          - text
          - image
        name: DeepSeek V4.1 Flash
"""

DUMP_CONFIG_TEXT_ONLY = """\
model: text-only-model
providers:
  deepseek:
    models:
      - id: text-only-model
        input:
          - text
"""


def _env(tmp_path: Path, **policies: bool) -> EnvConfig:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    data["brands"]["ExampleBrand"]["public"]["home_url"] = "https://example.com/"
    data["brands"]["ExampleBrand"]["policies"].update(policies)
    return EnvConfig.model_validate(data)


def _setup(tmp_path: Path, *, verification_mode: str = "deferred_av_then_skydive", stage: str = "verification"):
    env = _env(tmp_path, verification_ui=True)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch(
        "B-AVCOMPAT", brands=["ExampleBrand"], target=1, verification_mode=verification_mode,
        verification_ui_frozen=True, authorized=True, config={"stage": stage},
    )
    ledger.create_job(
        job_id="J-AVCOMPAT", batch_id="B-AVCOMPAT", brand="ExampleBrand",
        domain="dir.example.org", entry_url="https://dir.example.org/submit", target_url="https://example.com/",
    )
    ledger.transition_job("J-AVCOMPAT", actor="w1", new_status="verification")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-AVCOMPAT", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    return env, ledger, sess


def test_parse_and_detect_dsh_native_vision_capabilities(tmp_path: Path) -> None:
    parsed = parse_dsh_vision_config(DUMP_CONFIG_WITH_IMAGE)
    assert parsed["model"] == "deepseek-v4.1-flash-261214"
    assert parsed["image_input"] is True and "image" in parsed["declared_inputs"]
    text_only = parse_dsh_vision_config(DUMP_CONFIG_TEXT_ONLY)
    assert text_only["image_input"] is False and text_only["declared_inputs"] == ["text"]
    inline = parse_dsh_vision_config("model: m1\nmodels:\n  - id: m1\n    input: [text, image]\n")
    assert inline["image_input"] is True

    fake = tmp_path / "dsh"
    fake.write_text("#!/bin/sh\ncat <<'EOF'\n" + DUMP_CONFIG_WITH_IMAGE + "EOF\n", encoding="utf-8")
    os.chmod(fake, 0o755)
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["dsh_bin"] = str(fake)
    data["brands"]["ExampleBrand"]["public"]["home_url"] = "https://example.com/"
    env = EnvConfig.model_validate(data)
    status = dsh_vision_status(env)
    assert status["available"] is True and status["source"] == "dsh_dump_config"
    assert status["model"] == "deepseek-v4.1-flash-261214"
    caps = verification_capabilities(env)
    assert caps["agent_verify_compat"]["available"] is True
    assert caps["agent_verify_compat"]["backend"] == "dsh_native_vision"
    assert caps["ready_for_av_compat"] is True and caps["ready_for_av_dsh_vision"] is True
    assert "av_screenshot" in caps["agent_verify_compat"]["rpc_primitives"]


class _FakeMouse:
    def __init__(self, page: "_AvPage") -> None:
        self.page = page

    def click(self, x: float, y: float, **kwargs: Any) -> None:
        self.page.clicks.append((x, y, kwargs))
        if x <= 40 and y <= 40:
            self.page.captcha_visible = False

    def move(self, x: float, y: float, **kwargs: Any) -> None:
        self.page.mouse_moves.append((x, y, kwargs))

    def down(self) -> None:
        self.page.mouse_down += 1

    def up(self) -> None:
        self.page.mouse_up += 1

    def wheel(self, dx: float, dy: float) -> None:
        self.page.wheels.append((dx, dy))


class _FakeKeyboard:
    def __init__(self, page: "_AvPage") -> None:
        self.page = page

    def type(self, text: str, **kwargs: Any) -> None:
        self.page.typed.append(text)
        if self.page.focused_input is not None:
            self.page.focused_input["value"] += text

    def press(self, key: str) -> None:
        self.page.keys.append(key)


class _Loc:
    def __init__(self, page: "_AvPage", selector: str) -> None:
        self.page, self.selector = page, selector.removeprefix("css=")
        self.first = self

    def count(self) -> int:
        return 1

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def evaluate(self, script: str, *_a: Any) -> Any:
        if "tagName" in script:
            return self.page.input_meta.get(self.selector, {"tag": "input", "type": "text"})
        return {}

    def fill(self, value: str, **_kw: Any) -> None:
        self.page.inputs[self.selector] = value
        self.page.input_meta.setdefault(self.selector, {"tag": "input", "type": "text"})

    def focus(self) -> None:
        self.page.focused_input = self.page.inputs

    def input_value(self, **_kw: Any) -> str:
        return self.page.inputs.get(self.selector, "")

    def click(self, **_kw: Any) -> None:
        self.page.clicks.append((self.selector, None, _kw))

    def screenshot(self, *, path: str, **_kw: Any) -> None:
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake")


class _AvPage:
    def __init__(self) -> None:
        self.url = "https://dir.example.org/submit"
        self.captcha_visible = True
        self.title_text = "Submit Tool"
        self.clicks: list[tuple[Any, Any, Any]] = []
        self.mouse_moves: list[tuple[Any, Any, Any]] = []
        self.mouse_down = self.mouse_up = 0
        self.wheels: list[tuple[float, float]] = []
        self.typed: list[str] = []
        self.keys: list[str] = []
        self.inputs: dict[str, str] = {"#code": ""}
        self.focused_input: dict[str, str] | None = None
        self.input_meta: dict[str, dict[str, str]] = {"#code": {"tag": "input", "type": "text"}}
        self.screenshots: list[dict[str, Any]] = []
        self.mouse = _FakeMouse(self)
        self.keyboard = _FakeKeyboard(self)
        self.context = SimpleNamespace(
            new_cdp_session=lambda _p: _CDP(),
            browser=SimpleNamespace(new_browser_cdp_session=lambda: _CDP()),
        )

    def is_closed(self) -> bool:
        return False

    def title(self) -> str:
        return self.title_text

    def evaluate(self, script: str, arg: Any = None, *_a: Any) -> Any:
        if script == "performance.timeOrigin":
            return 42.0
        if script == AV_OBSERVE_JS:
            return {
                "title": self.title_text,
                "viewport": {"w": 1280, "h": 800},
                "device_scale_factor": 1,
                "challenge_boxes": [
                    {"tag": "iframe", "id": "", "cls": "cf-turnstile", "src_host": "challenges.cloudflare.com",
                     "x": 10, "y": 10, "w": 300, "h": 65, "text": "Verify you are human"},
                ] if self.captcha_visible else [],
                "focused": None,
                "visible_text": "Submit your tool",
            }
        if script == VISIBLE_CAPTCHA_JS or "grecaptcha-badge" in script:
            return self.captcha_visible
        if script == AV_TARGET_JS:
            if isinstance(arg, dict) and arg.get("selector"):
                sel = str(arg["selector"])
                meta = self.input_meta.get(sel, {"tag": "input", "type": "text"})
                return {"tag": meta["tag"], "type": meta.get("type", ""), "label": "", "disabled": False, "visible": True, "in_form": True, "form_action": ""}
            if isinstance(arg, dict) and arg.get("x") is not None:
                x = float(arg["x"])
                if x <= 40:
                    return {"tag": "iframe", "type": "", "label": "", "disabled": False, "visible": True, "in_form": False, "form_action": ""}
                return {"tag": "button", "type": "submit", "label": "Submit", "disabled": False, "visible": True, "in_form": True, "form_action": "/submit"}
            return None
        return {}

    def locator(self, selector: str) -> _Loc:
        return _Loc(self, selector)

    def screenshot(self, *, path: str, **kwargs: Any) -> None:
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self.screenshots.append({"path": path, **kwargs})

    def wait_for_timeout(self, _ms: int) -> None:
        return None


class _CDP:
    def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"targetId": "t-av-compat"}}
        if method == "Browser.getWindowForTarget":
            return {"windowId": 9}
        if method == "Browser.getWindowBounds":
            return {"bounds": {"left": 0, "top": 0, "width": 1280, "height": 800}}
        return {}

    def detach(self) -> None:
        return None


def test_native_read_image_agent_verify_workflow_and_metrics(tmp_path: Path) -> None:
    env, ledger, sess = _setup(tmp_path)
    page = _AvPage()
    sess.current_job = ledger.get_job("J-AVCOMPAT")
    sess.page = page

    with pytest.raises(StateTransitionError, match="call av_start first"):
        sess.av_screenshot("J-AVCOMPAT")

    started = sess.av_start("J-AVCOMPAT", note="turnstile visible")
    assert started["state"] == "av_running"
    turn_after_start = ledger.get_job("J-AVCOMPAT")["turn_count"]

    obs = sess.av_observe("J-AVCOMPAT")
    assert obs["captcha_visible"] is True
    assert obs["observation"]["viewport"]["w"] == 1280
    assert obs["observation"]["challenge_boxes"][0]["src_host"] == "challenges.cloudflare.com"
    assert ledger.get_job("J-AVCOMPAT")["turn_count"] == turn_after_start

    shot = sess.av_screenshot("J-AVCOMPAT", label="challenge")
    assert (tmp_path / shot["screenshot_path"]).is_file()
    assert Path(shot["screenshot_abs"]).is_file()
    assert page.screenshots[-1]["scale"] == "css"
    assert shot["captcha_visible"] is True and shot["label"] == "challenge"
    assert ledger.get_job("J-AVCOMPAT")["turn_count"] == turn_after_start

    clicked = sess.av_click("J-AVCOMPAT", x=20, y=20)
    assert clicked["state"] == "ok" and clicked["captcha_visible"] is False
    assert clicked["actions"] == 1
    assert page.clicks and page.clicks[0][:2] == (20.0, 20.0)

    # Final-submit controls stay blocked from visual interaction.
    with pytest.raises(ValueError, match="final-submit"):
        sess.av_click("J-AVCOMPAT", x=200, y=200)

    typed = sess.av_type("J-AVCOMPAT", "7J2B", selector="#code")
    assert typed["typed"] == {"selector": "#code", "chars": 4}
    assert page.inputs["#code"] == "7J2B" and "7J2B" not in json.dumps(typed["typed"])

    dragged = sess.av_drag("J-AVCOMPAT", from_x=5, from_y=5, to_x=50, to_y=5, steps=5)
    assert dragged["dragged"]["steps"] == 5 and page.mouse_down == 1 and page.mouse_up == 1

    keyed = sess.av_key("J-AVCOMPAT", "Enter")
    assert keyed["key"] == "Enter" and "Enter" in page.keys
    waited = sess.av_wait("J-AVCOMPAT", ms=10)
    assert waited["waited_ms"] == 10
    scrolled = sess.av_scroll("J-AVCOMPAT", dy=120)
    assert scrolled["scrolled_dy"] == 120.0

    job_mid = ledger.get_job("J-AVCOMPAT")
    assert job_mid["turn_count"] == turn_after_start
    assert job_mid["detail"]["av_action_count"] == 5
    assert job_mid["detail"]["av_interactions"] == 4
    assert job_mid["detail"]["av_screenshots"] == 1

    cleared = sess.av_result("J-AVCOMPAT", reason="challenge cleared")
    assert cleared["state"] == "cleared" and cleared["status"] == "in_progress"
    updated = ledger.get_job("J-AVCOMPAT")
    assert updated["status"] == "in_progress" and updated["detail"]["verification_cleared"] is True
    assert updated["detail"]["av_stage"] == "cleared" and updated["detail"]["av_outcome"] == "cleared"
    assert updated["detail"]["av_calls"] == 1 and updated["detail"]["av_detected"] == 1
    assert updated["detail"]["av_passed"] == 1
    assert updated["detail"]["av_interaction_attempts"] == 4
    assert updated["detail"]["av_interactions"] == 4
    assert (tmp_path / cleared["evidence_relpath"]).is_file()
    turn_after_result = updated["turn_count"]
    repeat = sess.av_result("J-AVCOMPAT", reason="challenge cleared")
    assert repeat.get("cached") is True and ledger.get_job("J-AVCOMPAT")["turn_count"] == turn_after_result


def test_native_av_guardrails_stage_domain_cap_and_password(tmp_path: Path) -> None:
    env, ledger, sess = _setup(tmp_path, stage="ordinary")
    page = _AvPage()
    sess.current_job = ledger.get_job("J-AVCOMPAT")
    sess.page = page
    with pytest.raises(ExecutionNotAuthorizedError, match="stage=ordinary"):
        sess.av_click("J-AVCOMPAT", x=20, y=20)

    env2, ledger2, sess2 = _setup(tmp_path / "escaped")
    page2 = _AvPage()
    sess2.current_job = ledger2.get_job("J-AVCOMPAT")
    sess2.page = page2
    sess2.av_start("J-AVCOMPAT")
    page2.url = "https://evil.example.net/phish"
    with pytest.raises(ValueError, match="escaped approved job domain"):
        sess2.av_screenshot("J-AVCOMPAT")
    with pytest.raises(ValueError, match="escaped approved job domain"):
        sess2.av_result("J-AVCOMPAT")
    page2.url = "https://dir.example.org/submit"
    ledger2.transition_job("J-AVCOMPAT", actor="w1", detail_patch={"av_action_count": AV_MAX_ACTIONS})
    with pytest.raises(StateTransitionError, match="action cap"):
        sess2.av_click("J-AVCOMPAT", x=20, y=20)

    env3, ledger3, sess3 = _setup(tmp_path / "password")
    page3 = _AvPage()
    page3.input_meta["#code"] = {"tag": "input", "type": "password"}
    sess3.current_job = ledger3.get_job("J-AVCOMPAT")
    sess3.page = page3
    sess3.av_start("J-AVCOMPAT")
    with pytest.raises(ValueError, match="not a text input"):
        sess3.av_type("J-AVCOMPAT", "secret", selector="#code")


def test_legacy_av_result_without_tool_actions_still_counts_interaction(tmp_path: Path) -> None:
    env, ledger, sess = _setup(tmp_path)
    page = _AvPage()
    page.captcha_visible = False
    sess.current_job = ledger.get_job("J-AVCOMPAT")
    sess.page = page
    sess.av_start("J-AVCOMPAT")
    cleared = sess.av_result("J-AVCOMPAT", reason="manual")
    assert cleared["state"] == "cleared"
    detail = ledger.get_job("J-AVCOMPAT")["detail"]
    assert detail["av_interaction_attempts"] == 1 and detail["av_interactions"] == 1


def test_visible_captcha_js_recognizes_solved_tokens() -> None:
    assert "grecaptcha-badge" in VISIBLE_CAPTCHA_JS
    for token in ("cf-turnstile-response", "g-recaptcha-response", "h-captcha-response", "altcha"):
        assert token in VISIBLE_CAPTCHA_JS

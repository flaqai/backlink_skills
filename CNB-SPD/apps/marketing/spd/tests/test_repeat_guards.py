"""Focused guards against repeated low-level operations (Phase-1 anti-repeat protections)."""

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

from modules.browser import BrandBrowserSession, VISIBLE_CAPTCHA_JS
from modules.closing import list_closing_candidates, run_desktop_closing
from modules.config import EnvConfig
from modules.ledger import Ledger, StateTransitionError


def _env(*, categories: list[str] | None = None) -> EnvConfig:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    data["brands"]["ExampleBrand"]["public"]["categories"] = categories or ["ai-tools", "saas"]
    data["brands"]["ExampleBrand"]["public"]["home_url"] = "https://example.com/"
    return EnvConfig.model_validate(data)


def _session(tmp_path: Path, *, env: EnvConfig | None = None, verification_mode: str = "none", frozen: bool = False):
    env = env or _env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch(
        "B-REP", brands=["ExampleBrand"], target=1,
        verification_mode=verification_mode, verification_ui_frozen=frozen, authorized=True,
    )
    ledger.create_job(
        job_id="J-REP", batch_id="B-REP", brand="ExampleBrand", domain="dir.example.org",
        entry_url="https://dir.example.org/submit", target_url="https://example.com/",
    )
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-REP", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    return env, ledger, sess


def test_form_submit_verification_state_early_return_without_turn_charge(tmp_path: Path) -> None:
    env, ledger, sess = _session(tmp_path)
    ledger.transition_job("J-REP", actor="w1", new_status="verification")
    sess.current_job = ledger.get_job("J-REP")
    # No locator methods exist: returning before touching the page proves the guard runs first.
    sess.page = SimpleNamespace(url="https://dir.example.org/submit")
    res = sess.form_submit("J-REP")
    assert res["status"] == "verification"
    assert res["waiting_verification"] is True
    assert ledger.get_job("J-REP")["turn_count"] == 0


def test_site_open_repeat_reuses_active_page_without_new_turn(tmp_path: Path) -> None:
    env, ledger, sess = _session(tmp_path)
    ledger.transition_job("J-REP", actor="w1", new_status="in_progress")
    sess.current_job = ledger.get_job("J-REP")

    class _Page:
        url = "https://dir.example.org/submit"
        def is_closed(self) -> bool: return False
        def evaluate(self, js: str, *_a: Any) -> Any:
            return False

    sess.context = SimpleNamespace(pages=[])
    sess.page = _Page()
    out = sess.site_open(job_id="J-REP")
    assert out["reused_active_page"] is True
    assert ledger.get_job("J-REP")["turn_count"] == 0


def test_check_duplicates_second_call_uses_cache_without_turn_charge(tmp_path: Path) -> None:
    env, ledger, sess = _session(tmp_path)
    ledger.transition_job("J-REP", actor="w1", new_status="in_progress")
    sess.current_job = ledger.get_job("J-REP")

    class _Loc:
        def count(self) -> int: return 1
        @property
        def first(self) -> Any: return self
        def locator(self, _sel: str) -> Any:
            return SimpleNamespace(evaluate_all=lambda _js: ["https://example.com/"])
        def inner_text(self, timeout: int = 2000) -> str:
            return "ExampleBrand listed"

    class _Page:
        url = "https://dir.example.org/submit"
        def locator(self, _sel: str) -> Any: return _Loc()
        def evaluate(self, js: str, *_a: Any) -> Any: return False

    sess.page = _Page()
    first = sess.check_duplicates("J-REP")
    second = sess.check_duplicates("J-REP")
    assert first["duplicate_found"] is True and "cached" not in first
    assert second["duplicate_found"] is True and second["cached"] is True
    assert ledger.get_job("J-REP")["turn_count"] == 1


def test_duplicate_cache_tracks_live_results_and_supports_refresh(tmp_path: Path) -> None:
    _, ledger, sess = _session(tmp_path)
    ledger.transition_job("J-REP", actor="w1", new_status="in_progress")
    sess.current_job = ledger.get_job("J-REP")
    links = ["https://other.example/"]
    loc = SimpleNamespace(count=lambda: 1, inner_text=lambda **kw: "Loading")
    loc.first = loc
    loc.locator = lambda _sel: SimpleNamespace(evaluate_all=lambda _js: links.copy())
    sess.page = SimpleNamespace(url="https://dir.example.org/search", locator=lambda _sel: loc)
    request = {"op": "check_duplicates", "job_id": "J-REP"}

    assert not sess.dispatch_rpc(request)["duplicate_found"]
    loc.inner_text = lambda **kw: "Updated 1 second ago"
    assert sess.dispatch_rpc(request)["cached"]
    assert ledger.get_job("J-REP")["turn_count"] == 1

    # The search results change in place, even the number of links stays the same.
    links[0] = "https://example.com/"
    result = sess.dispatch_rpc(request)
    assert result["duplicate_found"] and not result.get("cached")
    assert ledger.get_job("J-REP")["detail"]["duplicate_found"]
    assert ledger.get_job("J-REP")["turn_count"] == 2

    loc.inner_text = lambda **kw: "ExampleBrand"
    assert sess.dispatch_rpc(request)["name_mentioned"]
    assert sess.dispatch_rpc(request)["cached"]
    assert ledger.get_job("J-REP")["turn_count"] == 3
    forced = sess.dispatch_rpc({**request, "refresh": True})
    assert forced["duplicate_found"] and not forced.get("cached")
    assert ledger.get_job("J-REP")["turn_count"] == 4


def test_form_inspect_cache_and_explicit_refresh(tmp_path: Path) -> None:
    env, ledger, sess = _session(tmp_path)
    ledger.transition_job("J-REP", actor="w1", new_status="in_progress")
    sess.current_job = ledger.get_job("J-REP")

    class _Page:
        url = "https://dir.example.org/submit"
        def evaluate(self, script: str, *_args: Any) -> Any:
            return [] if _args else False

    sess.page = _Page()
    first = sess.form_inspect("J-REP")
    second = sess.form_inspect("J-REP")
    assert first["snapshot_id"] == second["snapshot_id"]
    assert second["cached"] is True
    assert ledger.get_job("J-REP")["turn_count"] == 1
    fresh = sess.form_inspect("J-REP", refresh=True)
    assert "cached" not in fresh and fresh["snapshot_id"] != first["snapshot_id"]
    assert ledger.get_job("J-REP")["turn_count"] == 2


def test_form_fill_identical_plan_is_unchanged_without_repeated_write(tmp_path: Path) -> None:
    env, ledger, sess = _session(tmp_path)
    ledger.transition_job("J-REP", actor="w1", new_status="in_progress")
    sess.current_job = ledger.get_job("J-REP")

    class _Field:
        def __init__(self) -> None:
            self.val = ""
            self.fills = 0
        def count(self) -> int: return 1
        def is_visible(self) -> bool: return True
        def is_disabled(self) -> bool: return False
        def evaluate(self, js: str, timeout: int = 2000) -> Any:
            if "new URL(raw" in js:
                return "https://dir.example.org/submit"
            return {"tag": "INPUT", "type": "text", "id": "tool_name", "name": "tool_name", "placeholder": "",
                    "aria_label": "", "label": "", "role": "", "editable": False, "readonly": False, "max": -1}
        def fill(self, val: str, timeout: int = 3000) -> None:
            self.val = val
            self.fills += 1
        def input_value(self, timeout: int = 2000) -> str:
            return self.val

    class _Page:
        url = "https://dir.example.org/submit"
        def __init__(self) -> None:
            self.field = _Field()
        def locator(self, _sel: str) -> Any:
            return self.field

    page = _Page()
    sess.page = page
    first = sess.form_fill("J-REP", fields_map={"#tool_name": "AlphaAI"})
    second = sess.form_fill("J-REP", fields_map={"#tool_name": "AlphaAI"})
    assert first["filled"] == 1 and "unchanged" not in first
    assert second["unchanged"] is True and second["filled"] == 1
    assert page.field.fills == 1
    assert ledger.get_job("J-REP")["turn_count"] == 1
    third = sess.form_fill("J-REP", fields_map={"#tool_name": "BetaAI"})
    assert third["filled"] == 1 and "unchanged" not in third
    assert page.field.fills == 2
    assert ledger.get_job("J-REP")["turn_count"] == 2


def test_av_start_repeat_blocked_and_av_result_cached(tmp_path: Path) -> None:
    env, ledger, sess = _session(tmp_path, verification_mode="av_then_skydive", frozen=True)
    sess.current_job = ledger.get_job("J-REP")

    class _CDP:
        def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"targetId": "t-rep"}}
            if method == "Browser.getWindowForTarget":
                return {"windowId": 7}
            if method == "Browser.getWindowBounds":
                return {"bounds": {"left": 0, "top": 0, "width": 1200, "height": 800}}
            return {}
        def detach(self) -> None: return None

    class _Page:
        url = "https://dir.example.org/submit"
        main_frame = object()
        captcha_visible = True
        def __init__(self) -> None:
            self.context = SimpleNamespace(
                new_cdp_session=lambda _p: _CDP(),
                browser=SimpleNamespace(new_browser_cdp_session=lambda: _CDP()),
            )
        def evaluate(self, script: str, *_a: Any) -> Any:
            if script == "performance.timeOrigin":
                return 42.0
            if "grecaptcha-badge" in script or script == VISIBLE_CAPTCHA_JS:
                return self.captcha_visible
            return []

    sess.page = _Page()
    started = sess.av_start("J-REP", note="turnstile")
    repeat_start = sess.av_start("J-REP", note="turnstile")
    assert started["state"] == "av_running"
    assert repeat_start.get("repeat_blocked") is True
    assert ledger.get_job("J-REP")["turn_count"] == 1
    esc = sess.av_result("J-REP", reason="recheck")
    repeat_res = sess.av_result("J-REP", reason="recheck")
    assert esc["state"] == "escalated_desktop" and "cached" not in esc
    assert repeat_res["state"] == "escalated_desktop" and repeat_res.get("cached") is True
    assert ledger.get_job("J-REP")["turn_count"] == 2
    assert ledger.get_job("J-REP")["status"] == "verification"
    assert esc["handover"]["target_id"] == "t-rep"


def test_playbook_category_mismatch_fails_closed_and_blocks_second_attempt(tmp_path: Path) -> None:
    (tmp_path / "extensions" / "playbooks").mkdir(parents=True)
    (tmp_path / "extensions" / "playbooks" / "cat.json").write_text(
        json.dumps({
            "id": "cat", "version": 1, "domain": "dir.example.org", "entry_path": "/submit",
            "eligibility": {"categories": ["Image to Video"], "require_free_listing": True},
            "steps": [{"action": "site.navigate"}, {"action": "form.submit"}],
        }),
        encoding="utf-8",
    )
    env, ledger, sess = _session(tmp_path)
    ledger.transition_job("J-REP", actor="w1", new_status="in_progress")
    sess.current_job = ledger.get_job("J-REP")
    sess.page = SimpleNamespace(url="https://dir.example.org/submit")
    with pytest.raises(ValueError, match="categories"):
        sess.execute_playbook("J-REP")
    assert ledger.get_job("J-REP")["detail"]["playbook_failed_attempts"] == 1
    with pytest.raises(StateTransitionError, match="already failed once"):
        sess.execute_playbook("J-REP")
    assert ledger.get_job("J-REP")["detail"]["playbook_failed_attempts"] == 1


def test_closing_next_skips_attempted_job_and_run_requires_explicit_retry(tmp_path: Path) -> None:
    env = _env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-CLOSE", brands=["ExampleBrand"], target=1, verification_mode="av_then_skydive", verification_ui_frozen=True, authorized=True)
    ledger.create_job(job_id="J-CLOSE", batch_id="B-CLOSE", brand="ExampleBrand", domain="dir.example.org", detail={"closing_attempts": 1})
    ledger.transition_job("J-CLOSE", actor="w1", new_status="verification")
    assert list_closing_candidates(ledger, "B-CLOSE") == []
    assert [j["id"] for j in list_closing_candidates(ledger, "B-CLOSE", include_attempted=True)] == ["J-CLOSE"]
    with pytest.raises(StateTransitionError, match="already attempted desktop closing"):
        run_desktop_closing(
            ledger, env, "B-CLOSE", "J-CLOSE",
            page=SimpleNamespace(url="https://dir.example.org/submit"),
            expected_identity={}, window_pid=1, window_bounds={},
            tool="skydive", prompt="verify only", tool_runner=lambda _p, _t: {}, window_runner=lambda _a: "ok",
            base=tmp_path,
        )


def test_site_hint_waits_for_receipt_and_filters_private_data(tmp_path: Path) -> None:
    _, db, session = _session(tmp_path)
    domain = "dir.example.org"
    db.create_batch("Prior", brands=["Other"], target=1, authorized=True)
    db.create_job(job_id="Past", batch_id="Prior", brand="Other", domain=domain,
                  entry_url=f"https://{domain}/account/private-path?key=ignore")
    shape = {"fields": {"title": 80, "secret_name": 15, "email": 10, "tags": "private"}, "upload": True}
    db.transition_job("Past", actor="w", new_status="outcome_unknown", submit_attempts=1, detail_patch={"form_shape": shape})
    assert db.site_hint(domain) is None
    db.transition_job("Past", actor="w", new_status="submitted", native_receipt=True, trusted_evidence=True)
    session.current_job = db.transition_job("J-REP", actor="w1", new_status="in_progress")
    session.context = SimpleNamespace(pages=[])
    session.page = SimpleNamespace(url=f"https://{domain}/submit", is_closed=lambda: False, evaluate=lambda *_: False)
    response = session.site_open(job_id="J-REP")
    assert response["site_hint"] == {"as_of": db.get_job("Past")["updated_at"][:10],
                                     "fields": {"title": 80, "tags": None}, "upload": True}
    assert db.get_job("J-REP")["submit_attempts"] == 0
    for excluded in ("wait", "no"):
        db.transition_job("Past", actor="w", reusable=excluded)
        assert db.site_hint(domain) is None

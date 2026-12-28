"""Regression tests covering all 6 end-to-end wired flows (Orca, closing, AV, readbacks, cooldown, curated lists)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.browser import BrandBrowserSession
from modules.closing import run_desktop_closing
from modules.config import EnvConfig
from modules.ledger import Ledger
from modules.orchestrator import dispatch_orca_session, recover_cooldowns, stop_orca_sessions
from modules.recon import harvest_curated_lists, parse_bestof_markdown, parse_curated_html, parse_freeai_table


def _sample_env() -> EnvConfig:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    return EnvConfig.model_validate(data)


# ---- 1. Orca dispatch, timeout reconciliation, and stop notification ----
def test_orca_dispatch_reconciles_timeout_and_notifies_stop(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.create_batch("B-ORCA", brands=["ExampleBrand"], target=2, authorized=True)

    calls: list[tuple[str, ...]] = []
    launched_tag = {"tag": ""}

    def fake_orca(_bin: str, *args: str, timeout: int = 45) -> dict[str, Any]:
        calls.append(args)
        if args[:2] == ("worktree", "ps"):
            return {"worktrees": [{"path": str(tmp_path.resolve()), "isArchived": False, "address": {"environment": "local", "worktree": "id:wt-1"}}]}
        if args[:2] == ("agent", "models"):
            return [{"agent": "dsh", "models": [{"id": "deepseek-v4.1-flash", "efforts": [{"value": "medium"}, {"value": "max"}]}]}]
        if args[:2] == ("agent", "list"):
            if launched_tag["tag"]:
                return {"agents": [{"agent": "dsh", "worktreeId": "wt-1", "orcaSessionId": "sess-reconciled", "state": "working", "prompt": launched_tag["tag"]}]}
            return {"agents": []}
        if args[:2] == ("agent", "launch"):
            assert "--effort" in args and args[args.index("--effort") + 1] == "medium"
            launched_tag["tag"] = args[args.index("--prompt") + 1].split()[0]
            raise TimeoutError("simulated CLI timeout after session creation")
        if args[:2] == ("agent", "show"):
            return {"places": [{"state": "working", "agent": "dsh", "worktreeId": "wt-1"}]}
        if args[:2] == ("agent", "send"):
            return {"status": "accepted"}
        return {}

    res = dispatch_orca_session(ledger, env, "B-ORCA", role="master", base=tmp_path, orca_call=fake_orca)
    assert res["session_id"] == "sess-reconciled"
    assert res["action"] == "reconciled_after_timeout"

    # Second call detects already_working and avoids duplicate launch
    res2 = dispatch_orca_session(ledger, env, "B-ORCA", role="master", base=tmp_path, orca_call=fake_orca)
    assert res2["action"] == "already_working"

    # Stop notifies active session with --now
    notified = stop_orca_sessions(ledger, env, "B-ORCA", orca_call=fake_orca)
    assert notified == [{"role": "master", "session_id": "sess-reconciled", "notified": True}]
    assert any(c[:2] == ("agent", "send") and "--now" in c for c in calls)


# ---- 2. Stage-2 desktop closing loop with mocked window chrome & tool runner ----
class _FakeCDP:
    def __init__(self, target_id: str, win_id: int) -> None:
        self._tid = target_id
        self._wid = win_id

    def send(self, method: str, params: dict | None = None) -> dict:
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"targetId": self._tid}}
        if method == "Browser.getWindowForTarget":
            return {"windowId": self._wid}
        return {}

    def detach(self) -> None:
        return None


class _FakePage:
    def __init__(self, url: str = "https://dir.example.org/submit") -> None:
        self.url = url
        self.main_frame = object()
        self.closed = False
        self.scan_items: list[dict[str, str]] = []
        self.captcha_visible = False
        self.listeners: dict[str, list] = {}
        self.context = SimpleNamespace(
            new_cdp_session=lambda _p: _FakeCDP("tgt-1", 42),
            browser=SimpleNamespace(new_browser_cdp_session=lambda: _FakeCDP("tgt-1", 42)),
        )

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def expose_binding(self, _name: str, _fn: Any) -> None:
        return None

    def add_init_script(self, script: str = "") -> None:
        return None

    def on(self, ev: str, fn: Any) -> None:
        self.listeners.setdefault(ev, []).append(fn)

    def remove_listener(self, ev: str, fn: Any) -> None:
        if ev in self.listeners and fn in self.listeners[ev]:
            self.listeners[ev].remove(fn)

    def wait_for_timeout(self, _ms: int) -> None:
        return None

    def evaluate(self, script: str, *_args: Any) -> Any:
        if script == "performance.timeOrigin":
            return 123456.78
        if "grecaptcha-badge" in script:
            return self.captcha_visible
        if "TreeWalker" in script:
            return list(self.scan_items)
        return None


def test_desktop_closing_full_loop_and_restore(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-CLOSE", brands=["ExampleBrand"], target=1, verification_mode="av_then_skydive", verification_ui_frozen=True, authorized=True)
    ledger.create_job(job_id="J-CLOSE", batch_id="B-CLOSE", brand="ExampleBrand", domain="dir.example.org", entry_url="https://dir.example.org/submit")
    ledger.transition_job("J-CLOSE", actor="w1", new_status="verification")

    page = _FakePage()
    window_actions: list[str] = []

    def fake_tool(_prompt: str, _timeout: float) -> dict[str, Any]:
        # Simulate a POST request + late confirmation banner appearing on the page
        req = SimpleNamespace(
            method="POST",
            url="https://dir.example.org/api/submit",
            headers={"content-type": "application/json"},
            post_data='{"website":"https://example.com/","name":"ExampleBrand"}',
        )
        for fn in list(page.listeners.get("request", [])):
            fn(req)
        resp = SimpleNamespace(request=req, status=200, url=req.url, headers={"content-type": "application/json"}, text=lambda: '{"ok": true}')
        for fn in list(page.listeners.get("response", [])):
            fn(resp)
        page.scan_items = [{"kind": "submitted", "text": "Your tool was successfully submitted"}]
        return {"accepted": True}

    from modules.browser import capture_page_identity
    res = run_desktop_closing(
        ledger,
        env,
        "B-CLOSE",
        "J-CLOSE",
        page=page,
        expected_identity=capture_page_identity(page),
        window_pid=100,
        window_bounds={"left": 0, "top": 0, "width": 1280, "height": 800},
        tool="skydive",
        prompt="Verify visible widget only",
        base=tmp_path,
        tool_runner=fake_tool,
        window_runner=lambda act: (window_actions.append(act) or "ok"),
    )
    assert window_actions == ["select", "enter", "restore"]
    assert res["matched"] is True
    assert res["status"] == "submitted"
    assert res["restored"] is True
    assert (tmp_path / res["evidence_relpath"]).is_file()


# ---- 3 & 4. Stage-1 AV handoff, delayed readback, and backend row verification ----
def test_av_handoff_readback_and_backend_evidence(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-AV", brands=["ExampleBrand"], target=1, verification_mode="av_then_skydive", verification_ui_frozen=True, authorized=True)
    ledger.create_job(job_id="J-AV", batch_id="B-AV", brand="ExampleBrand", domain="dir.example.org", entry_url="https://dir.example.org/submit", target_url="https://example.com/")

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-AV", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    page = _FakePage()
    page.captcha_visible = True
    sess.current_job = ledger.get_job("J-AV")
    sess.page = page

    started = sess.av_start("J-AV", note="turnstile visible")
    assert started["state"] == "av_running"

    # Still gated -> escalates to Stage-2 desktop
    esc = sess.av_result("J-AV", reason="recheck")
    assert esc["state"] == "escalated_desktop"
    assert ledger.get_job("J-AV")["status"] == "verification"

    # Delayed readback resolves outcome_unknown without clicking
    ledger.transition_job("J-AV", actor="w1", new_status="outcome_unknown", submit_attempts=1)
    sess._enqueue_readback(
        job_id="J-AV",
        run_id="r1",
        page=page,
        before_url="https://dir.example.org/submit",
        baseline=set(),
        matched_requests=1,
        matcher=None,
    )
    page.scan_items = [{"kind": "review", "text": "Your tool is in the review queue"}]
    rb = sess.poll_readbacks(settle_ms=10, max_wait_ms=100)
    assert rb[0]["state"] == "resolved"
    assert ledger.get_job("J-AV")["status"] == "awaiting_approval"
    assert page.closed is True

    # Backend evidence verification on dashboard table row
    ledger.upsert_site("dash.example.org", entry_url="https://dash.example.org/submit", decision="candidate")
    ledger.create_job(job_id="J-BE", batch_id="B-AV", brand="ExampleBrand", domain="dash.example.org", target_url="https://example.com/")
    ledger.transition_job("J-BE", actor="w1", new_status="outcome_unknown", submit_attempts=1)

    class _FakeRow:
        def __init__(self, txt: str, hrefs: list[str]) -> None:
            self._txt = txt
            self._hrefs = hrefs

        def is_visible(self) -> bool:
            return True

        def inner_text(self, timeout: int = 1500) -> str:
            return self._txt

        def locator(self, _sel: str) -> Any:
            return SimpleNamespace(evaluate_all=lambda _js: self._hrefs)

    dash_page = _FakePage(url="https://dash.example.org/dashboard")
    dash_page.locator = lambda _sel: SimpleNamespace(  # type: ignore[attr-defined]
        all=lambda: [
            _FakeRow("ExampleBrand — Pending Review", ["https://example.com/"]),
            _FakeRow("OtherTool — Rejected", ["https://other.io/"]),
        ]
    )
    sess.current_job = ledger.get_job("J-BE")
    sess.page = dash_page
    be = sess.backend_evidence("J-BE", "table tr")
    assert be["matched"] is True and be["status"] == "awaiting_approval"
    assert ledger.get_job("J-BE")["native_receipt"] is True


# ---- 5. Cooldown network recovery ----
def test_cooldown_recovery_restores_or_exhausts(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("ok.example.org", entry_url="https://ok.example.org/submit", decision="candidate")
    ledger.upsert_site("bad.example.org", entry_url="https://bad.example.org/submit", decision="candidate")
    ledger.create_batch("B-REC", brands=["ExampleBrand"], target=2)
    ledger.create_job(job_id="J-OK", batch_id="B-REC", brand="ExampleBrand", domain="ok.example.org", entry_url="https://ok.example.org/submit")
    ledger.create_job(job_id="J-BAD", batch_id="B-REC", brand="ExampleBrand", domain="bad.example.org", entry_url="https://bad.example.org/submit")

    # Put both into due cooldown
    ledger.schedule_cooldown("J-OK", minutes=-1, reason="timeout")
    ledger.schedule_cooldown("J-BAD", minutes=-1, reason="timeout")

    def fake_probe(targets: list[tuple[str, str]]) -> list[dict[str, Any]]:
        out = []
        for dom, _ in targets:
            if dom == "ok.example.org":
                out.append({"domain": dom, "decision": "candidate", "transient": False, "probe_ok": True, "reason": "ok"})
            else:
                out.append({"domain": dom, "decision": "retry", "transient": True, "probe_ok": False, "reason": "still timeout"})
        return out

    res = recover_cooldowns(ledger, env, "B-REC", probe_fn=fake_probe)
    assert res["restored"] == ["J-OK"]
    assert res["still_retry"] == ["J-BAD"]
    assert ledger.get_job("J-OK")["status"] == "queued"


# ---- 6. Curated GitHub Markdown & HTML directory list harvesting ----
def test_curated_list_parsers_and_async_harvester(tmp_path: Path) -> None:
    md_table = "| Name | Site | Submit |\n|---|---|---|\n| AI Hub | [AI Hub](https://aihub.example.org) | [Submit](https://aihub.example.org/submit) |\n"
    md_bullets = "- [ToolList](https://toollist.example.org/)\n- [GitHub](https://github.com/ignore)\n"
    html_page = "<html><body><a href='https://dirhtml.example.org/add'>DirHTML</a><a href='https://github.com/x'>GH</a></body></html>"

    assert parse_freeai_table(md_table)[0]["entry_url"] == "https://aihub.example.org/submit"
    assert [r["domain"] for r in parse_bestof_markdown(md_bullets)] == ["toollist.example.org"]
    assert [r["domain"] for r in parse_curated_html(html_page, "https://aisotools.com/ai-directories")] == ["dirhtml.example.org"]

    async def _handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "Free-AI-Directories" in u:
            return httpx.Response(200, text=md_table + (" " * 80))
        if "ai-directories/main" in u:
            return httpx.Response(200, text=md_bullets + (" " * 80))
        return httpx.Response(200, headers={"content-type": "text/html"}, text=html_page + (" " * 250))

    collected = asyncio.run(harvest_curated_lists(batch_id="B-CUR", transport=httpx.MockTransport(_handler), ssrf_check=False, base=tmp_path))
    domains = {c["domain"] for c in collected}
    assert {"aihub.example.org", "toollist.example.org", "dirhtml.example.org"} <= domains
    assert all(not c["evidence_rel"].startswith("/") for c in collected)


# ---- Review regression guards ----
def test_claim_skips_retry_cooldown_until_recovered(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("cool.example.org", entry_url="https://cool.example.org/submit", decision="candidate")
    ledger.create_batch("B-COOL", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-COOL", batch_id="B-COOL", brand="ExampleBrand", domain="cool.example.org")

    claimed = ledger.claim_next_job("B-COOL", "ExampleBrand", "w1")
    assert claimed is not None
    ledger.schedule_cooldown("J-COOL", minutes=30, reason="network timeout")
    # Must NOT re-claim while in retry cooldown
    assert ledger.claim_next_job("B-COOL", "ExampleBrand", "w2") is None

    # After transition back to queued, owner & cooldown_due are cleared and claimable by w2
    restored = ledger.transition_job("J-COOL", actor="recovery", new_status="queued")
    assert restored["owner"] == ""
    assert restored["cooldown_due"] == ""
    reclaimed = ledger.claim_next_job("B-COOL", "ExampleBrand", "w2")
    assert reclaimed is not None and reclaimed["owner"] == "w2"


def test_managed_page_cleanup_preserves_pending_readback_pages(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.create_batch("B-PG", brands=["ExampleBrand"], target=2)
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-PG", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    retained_page = _FakePage(url="https://a.example.org/submit")
    finished_page = _FakePage(url="https://b.example.org/submit")
    sess._managed_pages = [retained_page, finished_page]
    sess._readbacks["J-A--1"] = {"id": "J-A--1", "state": "pending", "_page": retained_page}

    sess._close_managed_pages(keep_retained=True)
    assert retained_page.closed is False
    assert finished_page.closed is True

    sess._readbacks.clear()
    sess._close_managed_pages(keep_retained=False)
    assert retained_page.closed is True


def test_submit_links_sorted_by_product_submit_quality() -> None:
    from modules.recon import inspect_html

    html = """
    <html><body>
      <a href="/suggest">Suggest</a>
      <a href="/submit">Submit your AI Tool</a>
    </body></html>
    """
    screen = inspect_html(html, "https://dir.example.org/")
    assert screen["submit_links"][0] == "https://dir.example.org/submit"


def test_batch_start_empty_db_returns_clean_error_in_non_interactive(tmp_path: Path) -> None:
    import os
    from modules.orchestrator import run_batch

    env_file = tmp_path / "env.json"
    env_file.write_text((SPD_DIR / "env.example.json").read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(env_file, 0o600)
    rc = run_batch(["start", "--non-interactive", "--env", str(env_file)], base=tmp_path)
    assert rc == 2

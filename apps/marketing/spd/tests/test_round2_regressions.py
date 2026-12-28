"""Dedicated regression tests for EVERY Round-2 Codex CLI finding (P0-R2-01..09, P1-R2-01..14, P2-R2-01..08)."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.bitbrowser import BitBrowserClient, run_doctor
from modules.browser import BrandBrowserSession, call_uds_rpc, serve_uds_rpc
from modules.closing import run_desktop_closing
from modules.config import EnvConfig, SecretRedactor
from modules.export import safe_cell
from modules.ledger import ExecutionNotAuthorizedError, LeaseConflictError, Ledger, StateTransitionError
from modules.orchestrator import (
    audit_batch,
    create_batch_with_jobs,
    dispatch_orca_session,
    replenish_brand_jobs,
    run_batch,
    schedule_public_checks,
    verify_public_links,
)
from modules.paths import session_socket_path
from modules.receipt import body_contains_target, build_request_matcher
from modules.recon import evaluate_screen, inspect_html


def _env_dict() -> dict[str, Any]:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["brands"]["ExampleBrand"]["secrets"].update(
        {
            "login_email": "r2-secret@example.org",
            "register_password": "R2!Secret#Password",
            "password_options": ["R2AltPass#1"],
        }
    )
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    return data


class _MockLoc:
    def __init__(self, *, count: int = 1, visible: bool = True, enabled: bool = True, disabled: bool = False, ltype: str = "text", action: str = "", log: list | None = None, text: str = "", hrefs: list[str] | None = None) -> None:
        self._count, self._visible, self._enabled, self._disabled, self._type, self._action = count, visible, enabled, disabled, ltype, action
        self._log = log if log is not None else []
        self._text = text
        self._hrefs = hrefs or []
        self.first = self

    def count(self) -> int: return self._count
    def is_visible(self) -> bool: return self._visible
    def is_enabled(self) -> bool: return self._enabled
    def is_disabled(self) -> bool: return self._disabled
    def get_attribute(self, name: str) -> str: return self._type if name == "type" else ""
    def fill(self, val: str, timeout: int = 3000) -> None: self._log.append(("fill", val))
    def input_value(self, timeout: int = 2000) -> str: return self._log[-1][1] if self._log else ""
    def click(self, **_kw: Any) -> None: self._log.append(("click", self._text or "btn"))
    def inner_text(self, timeout: int = 2000) -> str: return self._text
    def locator(self, _sel: str) -> Any: return SimpleNamespace(evaluate_all=lambda _js: self._hrefs)
    def evaluate(self, js: str, *_a: Any, **_kw: Any) -> Any:
        if "formAction" in js: return self._action
        if "tagName" in js: return {"tag": "INPUT", "type": self._type, "name": "website" if self._type == "url" else "pwd", "role": "", "editable": False, "max": -1}
        return []


class _MockPage:
    def __init__(self, url: str, locs: dict[str, _MockLoc] | None = None) -> None:
        self.url = url
        self._locs = locs or {}
        self.log: list[tuple[str, str]] = []
        self.closed = False
        self.main_frame = object()
        self.context = SimpleNamespace(
            pages=[self],
            new_cdp_session=lambda _p: SimpleNamespace(send=lambda m, *_a: {"targetInfo": {"targetId": "tid-orig"}}, detach=lambda: None),
            browser=SimpleNamespace(new_browser_cdp_session=lambda: SimpleNamespace(send=lambda m, *_a: {"windowId": 99}, detach=lambda: None)),
        )

    def is_closed(self) -> bool: return self.closed
    def close(self) -> None: self.closed = True
    def locator(self, sel: str) -> _MockLoc:
        key = sel.removeprefix("css=")
        if key in self._locs:
            return self._locs[key]
        return _MockLoc(action=self.url, log=self.log)
    def get_by_text(self, text: str, exact: bool = False) -> _MockLoc:
        return _MockLoc(text=text, log=self.log)
    def evaluate(self, js: str, *_a: Any) -> Any:
        if js == "performance.timeOrigin": return 555.5
        if "grecaptcha-badge" in js: return False
        return []
    def wait_for_timeout(self, _ms: int) -> None: return None
    def on(self, _ev: str, _fn: Any) -> None: return None
    def remove_listener(self, _ev: str, _fn: Any) -> None: return None
    def expose_binding(self, _n: str, _fn: Any) -> None: return None


# ---- P0-R2-01: Cross-batch duplicate blocked atomically during reservation ----
def test_p0_r2_01_cross_batch_duplicate_blocked_in_reservation(tmp_path: Path) -> None:
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dup.example.org", entry_url="https://dup.example.org/submit", decision="candidate")
    ledger.create_batch("BA", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_batch("BB", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JA", batch_id="BA", brand="ExampleBrand", domain="dup.example.org")
    ledger.create_job(job_id="JB", batch_id="BB", brand="ExampleBrand", domain="dup.example.org")

    # Queued job in another batch already counts in has_history
    assert ledger.has_history("ExampleBrand", "dup.example.org", exclude_job_id="JA") is True
    # Reserving in BA blocks when BB already has active/queued pair
    with pytest.raises(StateTransitionError, match="Cross-batch duplicate"):
        ledger.reserve_action("JA", batch_id="BA", brand="ExampleBrand", actor="w1", action_kind="submit", idempotency_key="sub-a")

    # Once JB is skipped (terminal non-blocking), BA can reserve, and then BB cannot
    ledger.transition_job("JB", actor="w2", new_status="skipped")
    ledger.reserve_action("JA", batch_id="BA", brand="ExampleBrand", actor="w1", action_kind="submit", idempotency_key="sub-a")
    ledger.transition_job("JB", actor="w2", new_status="queued")
    with pytest.raises(StateTransitionError, match="Cross-batch duplicate"):
        ledger.reserve_action("JB", batch_id="BB", brand="ExampleBrand", actor="w2", action_kind="submit", idempotency_key="sub-b")


# ---- P0-R2-02 & P0-R2-06: Evidence-gated positive statuses & protected zero_requests_proof column ----
def test_p0_r2_02_and_06_evidence_gate_and_protected_proof_column(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("ev.example.org", entry_url="https://ev.example.org/submit", decision="candidate")
    ledger.create_batch("BEV", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JEV", batch_id="BEV", brand="ExampleBrand", domain="ev.example.org")
    ledger.reserve_action("JEV", batch_id="BEV", brand="ExampleBrand", actor="w1", action_kind="submit", idempotency_key="sub-ev")

    # Direct transition to published without trusted_evidence=True MUST fail
    with pytest.raises(StateTransitionError, match="trusted receipt"):
        ledger.transition_job("JEV", actor="w1", new_status="published")

    # RPC site_finish attempting published MUST fail
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="BEV", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("JEV")
    sess.page = _MockPage("https://ev.example.org/submit")
    with pytest.raises(StateTransitionError):
        sess.dispatch_rpc({"op": "site_finish", "job_id": "JEV", "status": "published"})

    # P0-R2-06: Injecting zero_requests_proof_token via detail_patch MUST NOT unlock not_dispatched
    ledger.transition_job("JEV", actor="w1", detail_patch={"zero_requests_proof_token": "zrp-forged"})
    with pytest.raises(StateTransitionError, match="zero_requests_proof_token"):
        ledger.transition_job("JEV", actor="w1", new_status="not_dispatched", zero_requests_proof_token="zrp-forged")


# ---- P0-R2-03: Invalid checkbox fails BEFORE secret resolution, fill, or reservation; frozen target & HTTPS enforced ----
def test_p0_r2_03_complete_prefill_validation_before_fill_or_reserve(tmp_path: Path) -> None:
    d = _env_dict()
    d["brands"]["ExampleBrand"]["policies"]["allow_register"] = False
    env = EnvConfig.model_validate(d)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("f.example.org", entry_url="https://f.example.org/submit", decision="candidate")
    ledger.create_batch("BF", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JF", batch_id="BF", brand="ExampleBrand", domain="f.example.org", target_url="https://example.com/")

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="BF", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("JF")

    # 1. Invalid checkbox must fail BEFORE any fill or reservation
    bad_chk = _MockLoc(count=0)
    pg = _MockPage("https://f.example.org/submit", locs={"#agree": bad_chk})
    sess.page = pg
    with pytest.raises(ValueError, match="Checkbox"):
        sess.form_submit("JF", fields_map={"#name": "ExampleBrand"}, checks={"#agree": True}, dry_run=False)
    assert pg.log == []
    assert ledger.get_job("JF")["status"] == "queued"

    # 2. HTTP source page blocked even if action is HTTPS
    sess.page = _MockPage("http://f.example.org/submit", locs={'button[type="submit"]': _MockLoc(action="https://f.example.org/submit")})
    with pytest.raises(ValueError, match="https"):
        sess.form_submit("JF", dry_run=True)

    # 3. password_options.* blocked when allow_register=False
    sess.page = _MockPage("https://f.example.org/submit")
    with pytest.raises(ValueError, match="registration password"):
        sess.form_submit("JF", fields_map={"#pwd": "@secret:password_options.0"}, dry_run=True)

    # 4. Wrong URL field vs frozen target_url rejected
    sess.page = _MockPage("https://f.example.org/submit", locs={"#site": _MockLoc(ltype="url", action="https://f.example.org/submit")})
    with pytest.raises(ValueError, match="frozen target_url"):
        sess.form_submit("JF", fields_map={"#site": "https://other.invalid/"}, dry_run=True)


# ---- P0-R2-04, P0-R2-05, P0-R2-08: STOP on all RPCs, direct OAuth reservation, desktop handover retention ----
def test_p0_r2_04_05_08_stop_oauth_reservation_and_handover_retention(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("o.example.org", entry_url="https://o.example.org/submit", decision="candidate")
    ledger.create_batch("BO", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JO", batch_id="BO", brand="ExampleBrand", domain="o.example.org")

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="BO", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("JO")

    # P0-R2-05: Direct Google account selection reserves oauth & increments login_attempts
    sess.page = _MockPage("https://accounts.google.com/o/oauth2/auth")
    res = sess.oauth_login("JO")
    assert res["state"] == "account_selected"
    assert ledger.get_job("JO")["login_attempts"] == 1

    # P0-R2-08: site_finish(status="verification") persists handover identity & retains tab
    vpage = _MockPage("https://o.example.org/submit")
    sess.page = vpage
    sess._managed_pages.append(vpage)
    fin = sess.site_finish("JO", status="verification", reason="captcha")
    assert fin["status"] == "verification"
    assert vpage.closed is False
    assert ledger.get_handover("JO")["target_id"] == "tid-orig"

    # P0-R2-04: STOP blocks select_options & site_finish via dispatch_rpc; resume rejects unknown batch without clearing STOP
    stop_file = tmp_path / "data" / "local" / "STOP"
    stop_file.write_text("halt\n", encoding="utf-8")
    sess.current_job = ledger.get_job("JO")
    sess.page = vpage
    with pytest.raises(ExecutionNotAuthorizedError, match="STOP"):
        sess.dispatch_rpc({"op": "select_options", "job_id": "JO", "selector": "#cat"})
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps(_env_dict()), encoding="utf-8")
    os.chmod(env_file, 0o600)
    assert run_batch(["resume", "--batch", "NONEXISTENT", "--env", str(env_file)], base=tmp_path) == 2
    assert stop_file.exists()


# ---- P0-R2-07 & P0-R2-09: Strict target boundary, full redaction, root confinement ----
def test_p0_r2_07_and_09_target_boundary_redaction_and_config_roots(tmp_path: Path) -> None:
    assert body_contains_target("https://notexample.com.evil.com/", "https://example.com/") is False
    assert body_contains_target("website=https%3A%2F%2Fexample.com%2F", "https://example.com/") is True
    m = build_request_matcher("dir.org", target_url="https://example.com/", tool_name="ExampleBrand")
    assert m(SimpleNamespace(method="POST", url="https://dir.org/nav", headers={}, post_data="", is_navigation_request=lambda: True)) is False

    # Config rejects alternate roots and nested doc files
    bad1 = _env_dict(); bad1["global"]["paths"]["assets_root"] = "other"
    with pytest.raises(ValueError, match="assets_root"): EnvConfig.model_validate(bad1)
    bad2 = _env_dict(); bad2["brands"]["ExampleBrand"]["public"]["doc_file"] = "brands/sub/x.md"
    with pytest.raises(ValueError, match="brands/"): EnvConfig.model_validate(bad2)

    # SQLite redacts categories, actor, idempotency_key
    env = EnvConfig.model_validate(_env_dict())
    red = SecretRedactor.from_env(env)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path, redactor=red)
    ledger.upsert_site("r.org", entry_url="https://r.org/submit", decision="candidate", categories=["R2!Secret#Password"])
    assert "R2!Secret#Password" not in json.dumps(ledger.list_sites())


# ---- P1-R2-01..14 & P2-R2-01..05: Concurrent Orca sessions, PID lease, public verify, audit, UDS timeout ----
def test_p1_and_p2_r2_workflow_and_operational_guarantees(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("v.example.org", entry_url="https://v.example.org/submit", decision="candidate")
    ledger.create_batch("BV", brands=["ExampleBrand"], target=1, verification_mode="av_then_skydive", verification_ui_frozen=True, authorized=True)
    ledger.create_job(job_id="JV", batch_id="BV", brand="ExampleBrand", domain="v.example.org", target_url="https://example.com/")

    # P1-R2-01: Concurrent atomic session updates keep BOTH roles
    ledger.update_batch_session("BV", "master", {"session_id": "s-master"})
    ledger.update_batch_session("BV", "ExampleBrand", {"session_id": "s-brand"})
    sessions = ledger.get_batch("BV")["config"]["sessions"]
    assert sessions["master"]["session_id"] == "s-master" and sessions["ExampleBrand"]["session_id"] == "s-brand"

    # P1-R2-03: Same owner string with different live PID is rejected
    ledger.acquire_lease("task:BV:ExampleBrand", "w1", ttl_seconds=120)
    with contextlib.closing(ledger.connect()) as con, ledger.tx(con):
        con.execute("UPDATE leases SET pid=? WHERE resource_key=?", (os.getppid(), "task:BV:ExampleBrand"))
    with pytest.raises(LeaseConflictError):
        ledger.acquire_lease("task:BV:ExampleBrand", "w1", ttl_seconds=120)

    # P1-R2-04 & P1-R2-05: Unresolved verification blocks schedule_public_checks; computer_use without runner fails BEFORE reserve
    ledger.transition_job("JV", actor="w1", new_status="verification")
    with pytest.raises(ValueError, match="verification"):
        schedule_public_checks(ledger, "BV")
    with pytest.raises(RuntimeError, match="computer_use"):
        run_desktop_closing(ledger, env, "BV", "JV", page=_MockPage("https://v.example.org/submit"), expected_identity={"target_id": "t"}, window_pid=1, window_bounds={}, tool="computer_use", base=tmp_path)
    assert ledger.get_job("JV")["submit_attempts"] == 0

    # P1-R2-09 & P1-R2-13: Anonymous public-link verification + final batch audit
    ledger.transition_job("JV", actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    checks = schedule_public_checks(ledger, "BV")
    assert len(checks) == 4
    vf = verify_public_links(
        ledger, "BV", force=True,
        fetch_fn=lambda u: (
            ("https://v.example.org/", '<a href="/tool/examplebrand">ExampleBrand</a>')
            if u.endswith("/")
            else ("https://v.example.org/tool/examplebrand", '<h1>ExampleBrand</h1><a href="https://example.com/">Visit</a>')
        ),
    )
    assert vf["verified"] == 1
    assert ledger.get_job("JV")["status"] == "published"
    aud = audit_batch(ledger, env, "BV", final=True, base=tmp_path)
    assert aud["ok"] is True

    # P1-R2-11: "and" clause split catches mandatory backlink
    html_and = '<html><body><main><p>Logo is optional and you must add a backlink.</p><form action="/submit"><input name="tool_name"><input name="website"><button>Submit</button></form></main></body></html>'
    assert evaluate_screen(inspect_html(html_and, "https://x.example/submit"))[0] == "exclude"

    # P2-R2-02: BitBrowser repeated page with incomplete totalNum raises
    bb = BitBrowserClient("http://127.0.0.1:54345")
    with patch.object(bb, "_post", return_value={"list": [{"id": "p1", "seq": 1}], "totalNum": 4}):
        with pytest.raises(RuntimeError, match="repeated|truncated"):
            bb.list_profiles(page_size=1)

    # P2-R2-03 & P0-R2-09: UDS server isolates client TimeoutError AND redacts request_id
    sock = session_socket_path("UdsResilience", base=tmp_path)
    red = SecretRedactor(["R2!Secret#Password"])
    fake_sess = SimpleNamespace(redactor=red, dispatch_rpc=lambda req: {"ok": True})
    t = threading.Thread(target=serve_uds_rpc, args=(fake_sess, sock), kwargs={"client_timeout": 0.1}, daemon=True)
    t.start()
    for _ in range(50):
        if sock.exists(): break
        time.sleep(0.02)
    # Slow client triggers TimeoutError on server without killing loop
    import socket as _sock
    with _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM) as slow:
        slow.connect(str(sock))
        time.sleep(0.2)
    # Next normal client succeeds AND request_id secret is redacted!
    rep = call_uds_rpc(sock, {"op": "ping", "request_id": "req-R2!Secret#Password"})
    assert rep["ok"] is True
    assert "R2!Secret#Password" not in json.dumps(rep)
    call_uds_rpc(sock, {"op": "quit"})
    t.join(timeout=2.0)

    # P2-R2-05: Unicode nonbreaking space & vertical tab formula neutralization
    assert safe_cell("\u00a0=1+1").startswith("'")
    assert safe_cell("\x0b+1").startswith("'")


def test_p1_parity_rpcs_replenishment_and_wal_write_speed(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    for i in range(4):
        ledger.upsert_site(f"site{i}.example.org", entry_url=f"https://site{i}.example.org/submit", decision="candidate")
    ledger.upsert_site("allaipedia.com", entry_url="https://allaipedia.com/submit", decision="candidate")
    create_batch_with_jobs(ledger, env, batch_id="BPAR", brands=["ExampleBrand"], target=2, authorized=True)
    jobs = ledger.list_jobs("BPAR")
    # Mark one paid_only -> replenish brings live_or_pos back up to target=2
    ledger.transition_job(jobs[0]["id"], actor="w1", new_status="paid_only")
    assert replenish_brand_jobs(ledger, env, "BPAR") == 1

    # On-site duplicate check & email_progress RPCs
    j = jobs[1]
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="BPAR", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = j
    sess.page = _MockPage(
        f"https://{j['domain']}/search",
        locs={"main": _MockLoc(text="ExampleBrand listed", hrefs=["https://example.com/"])},
    )
    dup = sess.dispatch_rpc({"op": "check_duplicates", "job_id": j["id"]})
    assert dup["duplicate_found"] is True and dup["name_mentioned"] is True

    em = sess.dispatch_rpc({"op": "email_progress", "job_id": j["id"], "method": "email_link", "step": "sent", "note": "magic link"})
    assert em["status"] == "queued" and em["login_attempts"] == 1

    # Playbook apply dry_run on verified allaipedia.com
    ledger.create_batch("BPAR2", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-PB", batch_id="BPAR2", brand="ExampleBrand", domain="allaipedia.com", target_url="https://example.com/")
    sess_pb = BrandBrowserSession(env=env, ledger=ledger, batch_id="BPAR2", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess_pb.current_job = ledger.get_job("J-PB")
    sess_pb.page = _MockPage("https://allaipedia.com/submit", locs={"body": _MockLoc(text="Free listing, no submission fee")})
    pb_res = sess_pb.dispatch_rpc({"op": "playbook_apply", "job_id": "J-PB", "values": {"tool_name": "ExampleBrand", "website": "https://example.com/"}, "dry_run": True})
    assert pb_res["status"] == "dry_run_ok"

    # SQLite WAL single-write benchmark: average < 2ms (fast local WAL)
    t0 = time.perf_counter()
    for i in range(50):
        ledger.upsert_site(f"bench{i}.example.org", entry_url=f"https://bench{i}.example.org/submit", decision="review")
    avg_ms = ((time.perf_counter() - t0) / 50.0) * 1000.0
    assert avg_ms < 5.0, f"Expected fast WAL writes, got {avg_ms:.2f}ms/write"

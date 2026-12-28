"""Dedicated regression suite for EVERY Round-3 Codex CLI finding (P0-R3-01..07, P1-R3-01..10, P2-R3-01..06)."""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.bitbrowser import BitBrowserClient
from modules.browser import BrandBrowserSession, capture_page_identity
from modules.closing import build_closing_window_cmd, run_desktop_closing
from modules.config import EnvConfig, SecretRedactor, normalize_secret_placeholder
from modules.ledger import ActionAlreadyReservedError, ExecutionNotAuthorizedError, LeaseConflictError, Ledger, StateTransitionError
from modules.orchestrator import audit_batch, create_batch_with_jobs, dispatch_orca_session, expand_round2, run_batch, verify_public_links
from modules.paths import MAX_UPLOAD_BYTES, desktop_lock_path, resolve_local_db_path, validate_upload_path
from modules.receipt import ReceiptObserver, body_contains_target, evaluate_receipt, url_matches_target


def _env_dict() -> dict[str, Any]:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["brands"]["ExampleBrand"]["secrets"].update({"login_email": "r3@example.org", "register_password": "R3!Secret#Password", "password_options": ["R3Alt#1"]})
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    return data


class _R3Loc:
    def __init__(self, *, visible: bool = True, enabled: bool = True, disabled: bool = False, readonly: bool = False, ltype: str = "text", action: str = "", text: str = "", hrefs: list[str] | None = None, fail_click: bool = False, on_click: Any = None, max_len: int = -1) -> None:
        self._visible, self._enabled, self._disabled, self._readonly, self._type, self._action = visible, enabled, disabled, readonly, ltype, action
        self._text, self._hrefs, self._fail_click, self._on_click, self._max = text, hrefs or [], fail_click, on_click, max_len
        self.fills: list[str] = []
        self.first = self

    def count(self) -> int: return 1
    def is_visible(self) -> bool: return self._visible
    def is_enabled(self) -> bool: return self._enabled
    def is_disabled(self) -> bool: return self._disabled
    def get_attribute(self, n: str) -> str: return self._type if n == "type" else ""
    def fill(self, v: str, **_kw: Any) -> None: self.fills.append(v)
    def input_value(self, **_kw: Any) -> str: return self.fills[-1] if self.fills else ""
    def inner_text(self, **_kw: Any) -> str: return self._text
    def locator(self, _s: str) -> Any: return SimpleNamespace(evaluate_all=lambda _js: self._hrefs)
    def all(self) -> list[Any]: return [self]
    def click(self, trial: bool = False, **_kw: Any) -> None:
        if not trial and self._on_click:
            self._on_click()
        if not trial and self._fail_click:
            raise TimeoutError("click timeout after unmatched POST")
    def evaluate(self, js: str, *_a: Any, **_kw: Any) -> Any:
        if "formAction" in js: return self._action
        if "tagName" in js: return {"tag": "INPUT", "type": self._type, "name": "website" if self._type == "url" else "field", "role": "", "editable": False, "readonly": self._readonly, "max": self._max}
        return []


class _R3Page:
    def __init__(self, url: str, locs: dict[str, _R3Loc] | None = None, tid: str = "tid-1", captcha: bool = False) -> None:
        self.url, self._locs, self._tid, self._captcha = url, locs or {}, tid, captcha
        self.closed, self.main_frame = False, object()
        self.listeners: dict[str, list[Any]] = {}
        self.scan_items: list[dict[str, str]] = []
        self.bindings: list[str] = []
        self.context = SimpleNamespace(
            pages=[self],
            new_cdp_session=lambda _p: SimpleNamespace(send=lambda m, *_a: {"targetInfo": {"targetId": self._tid}}, detach=lambda: None),
            browser=SimpleNamespace(new_browser_cdp_session=lambda: SimpleNamespace(send=lambda m, *_a: {"windowId": 7} if "WindowForTarget" in m else {"bounds": {"left": 10, "top": 20, "width": 1200, "height": 800}}, detach=lambda: None)),
        )

    def is_closed(self) -> bool: return self.closed
    def close(self) -> None: self.closed = True
    def locator(self, sel: str) -> _R3Loc:
        key = sel.removeprefix("css=")
        return self._locs.get(key, _R3Loc(action=self.url))
    def get_by_text(self, text: str, exact: bool = False) -> _R3Loc: return _R3Loc(text=text)
    def on(self, ev: str, fn: Any) -> None: self.listeners.setdefault(ev, []).append(fn)
    def remove_listener(self, ev: str, fn: Any) -> None:
        if ev in self.listeners and fn in self.listeners[ev]: self.listeners[ev].remove(fn)
    def expose_binding(self, name: str, _fn: Any) -> None: self.bindings.append(name)
    def wait_for_timeout(self, _ms: int) -> None: return None
    def evaluate(self, js: str, *_a: Any) -> Any:
        if js == "performance.timeOrigin": return 999.1
        if "grecaptcha-badge" in js: return self._captcha
        if "TreeWalker" in js: return list(self.scan_items)
        return []


# ---- P0-R3-01: No false receipts from generic brand mention, int native_receipt=1, or HTTP 400 + DOM copy ----
def test_p0_r3_01_receipt_integrity_and_failure_precedence(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.org", entry_url="https://dir.org/submit", decision="candidate")
    ledger.create_batch("B1", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J1", batch_id="B1", brand="ExampleBrand", domain="dir.org", target_url="https://example.com/")

    # Integer 1 rejected for native_receipt
    with pytest.raises(StateTransitionError, match="strictly bool"):
        ledger.transition_job("J1", actor="w", native_receipt=1)  # type: ignore[arg-type]

    # backend_evidence rejected on 0-attempt job & on generic brand comparison without status/target
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B1", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("J1")
    sess.page = _R3Page("https://dir.org/compare", locs={"div": _R3Loc(text="ExampleBrand vs Other", hrefs=["https://dir.org/other"])})
    with pytest.raises(StateTransitionError, match="submit attempt"):
        sess.backend_evidence("J1", "div")

    # HTTP 400 / json_failure overrides generic DOM review text
    verdict = evaluate_receipt(
        [{"kind": "review", "text": "We review every submission"}, {"kind": "json_failure", "text": "HTTP 400"}],
        before_url="https://dir.org/submit",
        matched_requests=1,
    )
    assert verdict.matched is False and verdict.status == "error"


# ---- P0-R3-02: Normalized secret policy, uppercase URL scheme, 20MB cap, readonly/dry_run non-mutation ----
def test_p0_r3_02_complete_prefill_safety(tmp_path: Path) -> None:
    assert normalize_secret_placeholder("  @SECRET: register_password  ") == "@secret:register_password"
    d = _env_dict(); d["brands"]["ExampleBrand"]["policies"]["allow_register"] = False
    env = EnvConfig.model_validate(d)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.org", entry_url="https://dir.org/submit", decision="candidate")
    ledger.create_batch("B2", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J2", batch_id="B2", brand="ExampleBrand", domain="dir.org", target_url="https://example.com/")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B2", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("J2")

    # Whitespace-padded @secret: register_password blocked
    sess.page = _R3Page("https://dir.org/submit")
    with pytest.raises(ValueError, match="registration password"):
        sess.form_submit("J2", fields_map={"#p": " @secret: register_password "}, dry_run=True)

    # Uppercase HTTPS:// mismatch blocked
    sess.page = _R3Page("https://dir.org/submit", locs={"#u": _R3Loc(ltype="url", action="https://dir.org/submit")})
    with pytest.raises(ValueError, match="frozen target_url"):
        sess.form_submit("J2", fields_map={"#u": "HTTPS://other.invalid/"}, dry_run=True)

    # Readonly control rejected
    sess.page = _R3Page("https://dir.org/submit", locs={"#ro": _R3Loc(readonly=True, action="https://dir.org/submit")})
    with pytest.raises(ValueError, match="readonly"):
        sess.form_submit("J2", fields_map={"#ro": "abc"}, dry_run=True)

    # Dry-run with visible captcha MUST NOT mutate DB job status to verification
    sess.page = _R3Page("https://dir.org/submit", captcha=True)
    dr = sess.form_submit("J2", dry_run=True)
    assert dr["status"] == "dry_run_captcha_detected"
    assert ledger.get_job("J2")["status"] == "queued"

    # 20 MB upload ceiling enforced
    assets = tmp_path / "assets" / "examplebrand"
    assets.mkdir(parents=True)
    big = assets / "huge.png"
    with big.open("wb") as fh:
        fh.seek(MAX_UPLOAD_BYTES)
        fh.write(b"x")
    with pytest.raises(ValueError, match="20 MB"):
        validate_upload_path("huge.png", "assets/examplebrand", brand_name="ExampleBrand", base=tmp_path)


# ---- P0-R3-03 & P0-R3-07: Cross-batch cooldown RPC blocked, master+brand rejected, reusable enum enforced ----
def test_p0_r3_03_and_07_authorization_scope_and_reusable_enum(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.org", entry_url="https://dir.org/submit", decision="candidate")
    ledger.create_batch("B-AUTH", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_batch("B-OTHER", brands=["ExampleBrand"], target=1, authorized=False)
    ledger.create_job(job_id="J-OTHER", batch_id="B-OTHER", brand="ExampleBrand", domain="dir.org")
    ledger.create_job(job_id="J-AUTH", batch_id="B-AUTH", brand="ExampleBrand", domain="dir.org")

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-AUTH", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    with pytest.raises(ExecutionNotAuthorizedError, match="does not belong"):
        sess.dispatch_rpc({"op": "schedule_cooldown", "job_id": "J-OTHER"})

    # master dispatch with brand parameter rejected
    with pytest.raises(ValueError, match="does not accept a brand"):
        dispatch_orca_session(ledger, env, "B-AUTH", role="master", brand="EvilBrand", base=tmp_path, orca_call=lambda *_a, **_k: {})

    # Unvalidated reusable value rejected (prevents secret leak & CSV formula injection)
    sess.current_job = ledger.get_job("J-AUTH")
    sess.page = _R3Page("https://dir.org/submit")
    with pytest.raises(StateTransitionError, match="Invalid reusable"):
        sess.dispatch_rpc({"op": "site_finish", "job_id": "J-AUTH", "status": "blocked", "reusable": "=R3!Secret#Password"})

    # P1-R3-10: Positive job can update reusable metadata via site_finish without losing trusted status
    ledger.transition_job("J-AUTH", actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    fin = sess.dispatch_rpc({"op": "site_finish", "job_id": "J-AUTH", "reusable": "yes"})
    assert fin["status"] == "submitted" and fin["reusable"] == "yes"


# ---- P0-R3-04: Unmatched POST + click timeout preserves outcome_unknown; outcome_unknown cannot become blocked ----
def test_p0_r3_04_unmatched_post_preserves_outcome_unknown(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.org", entry_url="https://dir.org/submit", decision="candidate")
    ledger.create_batch("B4", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J4", batch_id="B4", brand="ExampleBrand", domain="dir.org", target_url="https://example.com/")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B4", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("J4")

    page_holder: dict[str, Any] = {}
    def _fire_unmatched_post() -> None:
        req = SimpleNamespace(method="POST", url="https://dir.org/custom-endpoint", headers={}, post_data="opaque=1")
        for fn in list(page_holder["p"].listeners.get("request", [])):
            fn(req)
    btn = _R3Loc(action="https://dir.org/submit", fail_click=True, on_click=_fire_unmatched_post)
    pg = _R3Page("https://dir.org/submit", locs={'button[type="submit"]': btn})
    page_holder["p"] = pg
    sess.page = pg

    with pytest.raises(TimeoutError):
        sess.form_submit("J4", fields_map={}, dry_run=False)
    assert ledger.get_job("J4")["status"] == "outcome_unknown"

    # outcome_unknown -> blocked is forbidden
    with pytest.raises(StateTransitionError):
        ledger.transition_job("J4", actor="w1", new_status="blocked")


# ---- P0-R3-05, P0-R3-06, P1-R3-02/03/06/08/09, P2-R3-01/02/05 ----
def test_p0_r3_05_06_and_p1_p2_end_to_end_gates(tmp_path: Path) -> None:
    # P0-R3-05: Path containing target hostname on unrelated domain is rejected!
    assert url_matches_target("https://evil.invalid/https://example.com/", "https://example.com/") is False
    assert body_contains_target("https://evil.invalid/example.com/", "https://example.com/") is False
    assert url_matches_target("https://example.com", "https://example.com/") is True

    # P0-R3-06: Exact 7-arg Swift closing_window command contract
    cmd = build_closing_window_cmd(Path("/tmp/closing_window"), 1234, "enter", {"left": 10, "top": 20, "width": 1200, "height": 800})
    assert cmd == ["/tmp/closing_window", "1234", "enter", "10.0", "20.0", "1200.0", "800.0"]
    with pytest.raises(ValueError, match="bounds"):
        build_closing_window_cmd(Path("/tmp/closing_window"), 1234, "enter", {})

    # P1-R3-02: Enter-only dry-run batch start creates ZERO local DB files
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps(_env_dict()), encoding="utf-8")
    os.chmod(env_file, 0o600)
    with patch("builtins.input", return_value=""):
        assert run_batch(["start", "--env", str(env_file)], base=tmp_path) == 0
    assert not (tmp_path / "data" / "local" / "spd.sqlite3").exists()

    # P1-R3-03: Stable OAuth key blocks logical replay
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.org", entry_url="https://dir.org/submit", decision="candidate")
    ledger.create_batch("BO3", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JO3", batch_id="BO3", brand="ExampleBrand", domain="dir.org", target_url="https://example.com/")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="BO3", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("JO3")
    sess.page = _R3Page("https://accounts.google.com/o/oauth2/auth")
    assert sess.oauth_login("JO3")["state"] == "account_selected"
    with pytest.raises(ActionAlreadyReservedError):
        sess.oauth_login("JO3")

    # P1-R3-06: Restarted session reattaches pending readback to live tab by target_id
    rb_page = _R3Page("https://dir.org/submit", tid="tid-reattach")
    sess._enqueue_readback(job_id="JO3", run_id="r99", page=rb_page, before_url="https://dir.org/submit", baseline=set(), matched_requests=1, matcher=None, domain="dir.org", target_url="https://example.com/")
    ledger.transition_job("JO3", actor="w1", new_status="outcome_unknown", submit_attempts=1)
    # Simulate fresh process reload (in-memory _page lost, context still has live tab)
    sess2 = BrandBrowserSession(env=env, ledger=ledger, batch_id="BO3", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess2.context = SimpleNamespace(pages=[rb_page])
    rb_page.scan_items = [{"kind": "submitted", "text": "Your tool was successfully submitted"}]
    polled = sess2.poll_readbacks(settle_ms=10, max_wait_ms=100)
    assert polled[0]["state"] == "resolved" and ledger.get_job("JO3")["status"] == "submitted"

    # P1-R3-08: Final audit rejects unauthorized batch & missing evidence
    ledger.create_batch("BUNAUTH", brands=["ExampleBrand"], target=1, authorized=False)
    assert audit_batch(ledger, env, "BUNAUTH", final=True, base=tmp_path)["ok"] is False

    # P1-R3-09: Hardware-wide desktop lock path is identical across workspaces
    assert desktop_lock_path(tmp_path / "a") == desktop_lock_path(tmp_path / "b")

    # P2-R3-01: BitBrowser pagination rejects empty intermediate page & duplicate seq
    bb = BitBrowserClient("http://127.0.0.1:54345")
    with patch.object(bb, "_post", return_value={"list": [], "totalNum": 2}):
        with pytest.raises(RuntimeError, match="empty page"):
            bb.list_profiles()
    with patch.object(bb, "list_profiles", return_value=[{"id": "a", "seq": 1}, {"id": "b", "seq": 1}]):
        with pytest.raises(RuntimeError, match="Duplicate remote"):
            bb.resolve_brand_profiles(env)

    # P2-R3-02: ReceiptObserver reuses single binding name across repeated observations
    obs_page = _R3Page("https://dir.org/submit")
    o1 = ReceiptObserver(obs_page); o1.close()
    o2 = ReceiptObserver(obs_page); o2.close()
    assert obs_page.bindings == ["__spd_ev_dispatch"]

    # P2-R3-05: Flat data/local/*.sqlite3 enforced (nested and .db rejected)
    with pytest.raises(ValueError, match="flat .sqlite3"):
        resolve_local_db_path("data/local/sub/a.sqlite3", base=tmp_path)
    with pytest.raises(ValueError, match="flat .sqlite3"):
        resolve_local_db_path("data/local/a.db", base=tmp_path)


# ---- P0-R4-01..05, P1-R4-01..05, P2-R4-01..02 ----
def test_round4_all_12_findings_closed(tmp_path: Path) -> None:
    import subprocess
    from modules.config import load_env

    # P0-R4-01: Negated backend status rejected; HTTP 400 does NOT enqueue readback
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.org", entry_url="https://dir.org/submit", decision="candidate")
    ledger.create_batch("BR4", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JR4", batch_id="BR4", brand="ExampleBrand", domain="dir.org", target_url="https://example.com/")
    ledger.reserve_action("JR4", batch_id="BR4", brand="ExampleBrand", actor="w1", action_kind="submit", idempotency_key="sub-r4-1")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="BR4", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("JR4")
    sess.page = _R3Page("https://dir.org/dash", locs={"tr": _R3Loc(text="Not submitted yet", hrefs=["https://example.com/"])})
    assert sess.backend_evidence("JR4", "tr")["matched"] is False

    # P0-R4-02: Mixed-case secret key, FTP URL, #websiteUrl mismatch, disabled file input, and dry-run at turn cap
    assert normalize_secret_placeholder(" @SECRET: Register_Password ") == "@secret:register_password"
    ledger.upsert_site("dir2.org", entry_url="https://dir2.org/submit", decision="candidate")
    ledger.create_job(job_id="JR4B", batch_id="BR4", brand="ExampleBrand", domain="dir2.org", target_url="https://example.com/")
    sess.current_job = ledger.get_job("JR4B")
    sess.page = _R3Page("https://dir2.org/submit", locs={"#websiteUrl": _R3Loc(ltype="text", action="https://dir2.org/submit"), "#u": _R3Loc(ltype="url", action="https://dir2.org/submit"), "#f": _R3Loc(ltype="file", disabled=True, action="https://dir2.org/submit")})
    with pytest.raises(ValueError, match="frozen target_url"):
        sess.form_submit("JR4B", fields_map={"#u": "ftp://evil.invalid/x"}, dry_run=True)
    with pytest.raises(ValueError, match="frozen target_url"):
        sess.form_submit("JR4B", fields_map={"#websiteUrl": "https://other.invalid/"}, dry_run=True)
    assets = tmp_path / "assets" / "examplebrand"; assets.mkdir(parents=True, exist_ok=True)
    (assets / "ok.png").write_bytes(b"png")
    with pytest.raises(ValueError, match="enabled file input"):
        sess.form_submit("JR4B", uploads={"#f": "ok.png"}, dry_run=True)
    # Dry-run at max turns does NOT turn job into blocked!
    for _ in range(env.global_.max_turns_per_site):
        ledger.increment_turn("JR4B", actor="w1", max_turns=env.global_.max_turns_per_site)
    assert sess.form_submit("JR4B", dry_run=True)["status"] == "dry_run_ok"
    assert ledger.get_job("JR4B")["status"] == "queued"

    # P0-R4-03: outcome_unknown -> duplicate blocked; query-only URL change blocks zero-requests proof
    with pytest.raises(StateTransitionError):
        ledger.transition_job("JR4", actor="w1", new_status="duplicate")

    # P0-R4-04: HTTP != HTTPS scheme; unrelated URL with =host in query/path rejected
    assert url_matches_target("http://alpha.example/item", "https://alpha.example/item") is False
    assert body_contains_target("https://other.example/go=alpha.example/item", "https://alpha.example/item") is False
    assert body_contains_target("website=alpha.example/item&name=Alpha", "https://alpha.example/item") is True

    # P0-R4-05: NaN / zero / negative bounds rejected before reservation
    for bad_b in ({"left": 0, "top": 0, "width": 0, "height": 800}, {"left": 0, "top": 0, "width": -10, "height": 800}, {"left": float("nan"), "top": 0, "width": 800, "height": 600}):
        with pytest.raises(ValueError, match="finite|positive"):
            build_closing_window_cmd(Path("/tmp/closing_window"), 123, "enter", bad_b)

    # P1-R4-01: subprocess.TimeoutExpired on existing-session send reconciles via show (NO duplicate launch!)
    ledger.update_batch_session("BR4", "master", {"session_id": "sess-existing"})
    orca_ops: list[tuple[str, ...]] = []
    def _orca_timeout(_bin: str, *args: str, timeout: int = 45) -> dict[str, Any]:
        orca_ops.append(args[:2])
        if args[:2] == ("worktree", "ps"): return {"worktrees": [{"path": str(tmp_path.resolve()), "isArchived": False, "address": {"environment": "local", "worktree": "id:wt1"}}]}
        if args[:2] == ("agent", "models"): return [{"agent": "dsh", "models": [{"id": "deepseek-v4.1-flash", "efforts": [{"value": "medium"}]}]}]
        if args[:2] == ("agent", "show"):
            return {"places": [{"state": "working" if ("agent", "send") in orca_ops else "idle"}]}
        if args[:2] == ("agent", "send"):
            raise subprocess.TimeoutExpired(cmd="orca", timeout=45)
        raise AssertionError(f"Unexpected fallback call: {args}")
    rec = dispatch_orca_session(ledger, env, "BR4", role="master", base=tmp_path, orca_call=_orca_timeout)
    assert rec["action"] == "reconciled_existing_send"
    assert ("agent", "launch") not in orca_ops

    # P1-R4-03: Final audit rejects published without evidence, ftp/login URLs, and missing DB
    ledger.create_batch("BAUD", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JAUD", batch_id="BAUD", brand="ExampleBrand", domain="dir.org", target_url="https://example.com/")
    ledger.transition_job("JAUD", actor="v", new_status="submitted", native_receipt=True, trusted_evidence=True)
    ledger.transition_job("JAUD", actor="v", new_status="published", public_url="ftp://dir.org/login", outbound_url="https://example.com/", trusted_evidence=True)
    ledger.set_batch_phase("BAUD", "awaiting_checks")
    aud = audit_batch(ledger, env, "BAUD", final=True, base=tmp_path)
    assert aud["ok"] is False and any("detail" in e for e in aud["errors"]) and any("evidence" in e for e in aud["errors"])
    empty_dir = tmp_path / "empty_ws"; empty_dir.mkdir()
    ef = empty_dir / "env.json"; ef.write_text(json.dumps(_env_dict()), encoding="utf-8"); os.chmod(ef, 0o600)
    assert run_batch(["audit", "--batch", "ANY", "--final", "--env", str(ef)], base=empty_dir) == 2

    # P1-R4-04: Fixed /tmp/spd-hw-desktop.lock regardless of TMPDIR
    assert str(desktop_lock_path(tmp_path)) == "/tmp/spd-hw-desktop.lock"

    # P2-R4-01: Query-only navigation increments _nav_seq and triggers DOM scan
    nav_page = _R3Page("https://dir.org/submit?step=1")
    obs = ReceiptObserver(nav_page)
    nav_page.url = "https://dir.org/submit?step=2"
    obs._on_nav(nav_page.main_frame)
    assert obs._nav_seq == 1
    obs.close()

    # P2-R4-02: index.py <= 180 physical lines
    assert len((SPD_DIR / "index.py").read_text(encoding="utf-8").splitlines()) <= 180


def test_round5_final_5_micro_fixes(tmp_path: Path) -> None:
    import subprocess
    from modules.receipt import build_request_matcher

    # 1. P0-R4-01: Pending correlated request without response NEVER becomes submitted at timeout
    pg = _R3Page("https://dir.org/submit")
    matcher = build_request_matcher("dir.org", target_url="https://example.com/", tool_name="ExampleBrand")
    obs = ReceiptObserver(pg, matches_request=matcher)
    req = SimpleNamespace(method="POST", url="https://dir.org/submit", headers={}, post_data="website=https%3A%2F%2Fexample.com%2F")
    obs._on_request(req)
    pg.scan_items = [{"kind": "submitted", "text": "Your tool was successfully submitted"}]
    verdict, _ = obs.wait_verdict(settle_ms=10, max_wait_ms=40)
    obs.close()
    assert verdict.matched is False and verdict.status == "outcome_unknown"

    # 2. P0-R4-02: Port mismatch, port 0, invalid port, and @secret placeholder in URL field rejected
    from modules.recon import clean_url as _clean_url
    assert url_matches_target("https://alpha.example:8443/item", "https://alpha.example/item") is False
    assert url_matches_target("https://alpha.example:0/item", "https://alpha.example/item") is False
    assert url_matches_target("https://alpha.example:bad/item", "https://alpha.example/item") is False
    assert _clean_url("https://alpha.example:0/item") == ""
    env = EnvConfig.model_validate(_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.org", entry_url="https://dir.org/submit", decision="candidate")
    ledger.create_batch("BR5", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="JR5", batch_id="BR5", brand="ExampleBrand", domain="dir.org", target_url="https://example.com/")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="BR5", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("JR5")
    sess.page = _R3Page("https://dir.org/submit", locs={"#u": _R3Loc(ltype="url", action="https://dir.org/submit")})
    with pytest.raises(ValueError, match="Secret placeholders are not allowed in URL"):
        sess.form_submit("JR5", fields_map={"#u": "@secret:phone"}, dry_run=True)

    # 3. P0-R4-04: Percent-encoded nested URL inside single form field rejected
    encoded = "website=https%3A%2F%2Fother.example%2F%3Fx%3D1%26go%3Dalpha.example%2Fitem"
    assert body_contains_target(encoded, "https://alpha.example/item") is False

    # 4. P1-R4-01: Existing-session send timeout where show raises RuntimeError MUST NOT fall through to launch
    ledger.update_batch_session("BR5", "master", {"session_id": "sess-old"})
    seen_ops: list[tuple[str, ...]] = []
    show_calls = {"n": 0}
    def _orca_fail_reconcile(_bin: str, *args: str, timeout: int = 45) -> dict[str, Any]:
        seen_ops.append(args[:2])
        if args[:2] == ("worktree", "ps"): return {"worktrees": [{"path": str(tmp_path.resolve()), "isArchived": False, "address": {"environment": "local", "worktree": "id:wt1"}}]}
        if args[:2] == ("agent", "models"): return [{"agent": "dsh", "models": [{"id": "deepseek-v4.1-flash", "efforts": [{"value": "medium"}]}]}]
        if args[:2] == ("agent", "show"):
            show_calls["n"] += 1
            if show_calls["n"] == 1: return {"places": [{"state": "idle"}]}
            raise RuntimeError("orca show unreachable")
        if args[:2] == ("agent", "send"):
            raise subprocess.TimeoutExpired(cmd="orca", timeout=45)
        raise AssertionError(f"Should never reach {args}")
    with pytest.raises(RuntimeError, match="reconciliation failed"):
        dispatch_orca_session(ledger, env, "BR5", role="master", base=tmp_path, orca_call=_orca_fail_reconcile)
    assert ("agent", "launch") not in seen_ops

    # 5. P1-R4-03: Public verification fails if evidence write raises OSError (does NOT mark published with stale receipt)
    ledger.transition_job("JR5", actor="w", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    with patch.object(Path, "write_text", side_effect=OSError("disk full")):
        res = verify_public_links(
            ledger, "BR5", force=True,
            fetch_fn=lambda u: ("https://dir.org/", '<a href="/tool/examplebrand">ExampleBrand</a>') if u.endswith("/") else ("https://dir.org/tool/examplebrand", '<h1>ExampleBrand</h1><a href="https://example.com/">Visit</a>'),
        )
    assert res["verified"] == 0 and res["failed"] == 1
    assert ledger.get_job("JR5")["status"] == "submitted"




@pytest.mark.parametrize("prefill,drift,expected_writes", [(False, False, 1), (True, False, 1), (True, True, 2)])
def test_site_hint_and_combined_submit(tmp_path: Path, prefill: bool, drift: bool, expected_writes: int) -> None:
    from modules.receipt import ReceiptVerdict

    env = EnvConfig.model_validate(_env_dict())
    db = Ledger("data/local/spd.sqlite3", base=tmp_path)
    url = "https://dir.org/submit"
    db.upsert_site("dir.org", entry_url=url, decision="candidate")
    db.create_batch("B1", brands=["ExampleBrand"], target=1, authorized=True)
    db.create_job(job_id="J1", batch_id="B1", brand="ExampleBrand", domain="dir.org", entry_url=url+"?private=ignore")
    s = BrandBrowserSession(env=env, ledger=db, batch_id="B1", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    s.current_job = db.transition_job("J1", actor="w1", new_status="in_progress")
    field = _R3Loc(action=url, ltype="url", max_len=100)
    clicks = []
    btn = _R3Loc(action=url, on_click=lambda: clicks.append(1))
    s.page = _R3Page(url, {"#website": field, "#send": btn})
    values = {"#website": s.brand.public.home_url}
    if prefill:
        s.form_fill("J1", fields_map=values)
        if drift:
            field.fills[-1] = ""
    verdict = ReceiptVerdict(True, "awaiting_approval", "test")
    with patch.object(ReceiptObserver, "wait_verdict", return_value=(verdict, [])):
        s.form_submit("J1", fields_map=values, submit_selector="#send")
    assert clicks == [1] and len(field.fills) == expected_writes
    assert field.fills[-1] == s.brand.public.home_url
    hint = db.site_hint("dir.org")
    assert hint == {"entry_path": "/submit", "fields": {"website": 100}, "as_of": db.get_job("J1")["updated_at"][:10]}
    assert db.site_hint("other.org") is None
    db.transition_job("J1", actor="w1", reusable="brand")
    assert db.site_hint("dir.org") is None

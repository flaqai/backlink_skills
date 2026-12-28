"""Regression tests for SPD Harness Gate, P0 security fixes, RPC 24KB hard cap, ref snapshots, and offline gates."""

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

from modules.browser import BrandBrowserSession, MAX_RPC_RESULT_BYTES, _cap_rpc_payload, resolve_control_selector
from modules.config import EnvConfig, SecretRedactor
from modules.export import export_batch
from modules.harness import (
    check_ast_hygiene,
    check_doc_cli_parity,
    check_frozen_core_guard,
    check_golden_replay,
    check_root_hygiene,
    check_token_budget,
    compute_batch_metrics,
    create_redacted_ticket,
    run_harness_checks,
)
from modules.ledger import Ledger, StateTransitionError


def _sample_env() -> EnvConfig:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    return EnvConfig.model_validate(data)


def test_resolve_control_selector_supports_ref_handles_and_snapshot() -> None:
    assert resolve_control_selector("@ref:1") == '[data-spd-ref="1"]'
    assert resolve_control_selector("@ref:42", snapshot_id="snap9") == '[data-spd-ref="42"][data-spd-snap="snap9"]'
    assert resolve_control_selector("#tool_name") == "#tool_name"
    with pytest.raises(ValueError):
        resolve_control_selector("   ")


def test_rpc_payload_byte_cap_enforces_verified_24kb_ceiling_even_for_nested_chinese() -> None:
    # Reproduces Codex P1-04: nested Chinese strings previously escaped 24KB cap
    nested = {
        "ok": True,
        "request_id": "r" * 200,
        "result": {
            "controls": [{"label": "中文下拉分类测试" * 40, "options_preview": ["选项" * 80 for _ in range(10)]} for _ in range(40)],
        },
    }
    capped = _cap_rpc_payload(nested)
    raw_bytes = len((json.dumps(capped, ensure_ascii=False) + "\n").encode("utf-8"))
    assert raw_bytes <= MAX_RPC_RESULT_BYTES, f"Expected wire frame <= {MAX_RPC_RESULT_BYTES}B, got {raw_bytes}B"
    assert len(str(capped.get("request_id") or "")) <= 64

    # Resolved readbacks are preserved ahead of pending items when trimming
    rb_payload = {
        "ok": True,
        "request_id": "rb1",
        "result": {
            "readbacks": [
                *[{"id": f"p-{i}", "state": "pending", "note": "x" * 1200} for i in range(30)],
                {"id": "confirmed-1", "state": "resolved", "status": "submitted"},
            ]
        },
    }
    capped_rb = _cap_rpc_payload(rb_payload)
    assert len(json.dumps(capped_rb, ensure_ascii=False).encode("utf-8")) <= MAX_RPC_RESULT_BYTES
    assert any(x.get("id") == "confirmed-1" for x in capped_rb["result"]["readbacks"])


def test_sec_p0_01_02_interact_step_blocks_non_in_progress_captcha_and_implicit_form_submit(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("wizard.example.org", entry_url="https://wizard.example.org/submit", decision="candidate")
    ledger.create_batch("B-STEP", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-STEP", batch_id="B-STEP", brand="ExampleBrand", domain="wizard.example.org", entry_url="https://wizard.example.org/submit")

    clicked: list[str] = []

    class _FakeLoc:
        def __init__(self, meta: dict[str, Any]) -> None:
            self._meta = meta

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return True

        def is_disabled(self) -> bool:
            return False

        def evaluate(self, _js: str) -> dict[str, Any]:
            return dict(self._meta)

        def click(self, timeout: int = 4500) -> None:
            clicked.append(str(self._meta.get("label")))

    class _FakePage:
        url = "https://wizard.example.org/submit?step=1"
        captcha_visible = False

        def __init__(self, mapping: dict[str, _FakeLoc]) -> None:
            self._mapping = mapping

        def locator(self, sel: str) -> _FakeLoc:
            return self._mapping[sel]

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def evaluate(self, _js: str) -> bool:
            return self.captcha_visible

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-STEP", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    page = _FakePage({
        'css=[data-spd-ref="2"][data-spd-snap="snap1"]': _FakeLoc({"tag": "BUTTON", "attr_type": "button", "prop_type": "button", "role": "BUTTON", "in_form": True, "form_action": "", "href": "", "label": "Next Step"}),
        'css=[data-spd-ref="3"][data-spd-snap="snap1"]': _FakeLoc({"tag": "BUTTON", "attr_type": "", "prop_type": "submit", "role": "BUTTON", "in_form": True, "form_action": "", "href": "", "label": "Next"}),
        'css=[data-spd-ref="4"][data-spd-snap="snap1"]': _FakeLoc({"tag": "A", "attr_type": "", "prop_type": "", "role": "LINK", "in_form": False, "form_action": "", "href": "https://evil.other.org/next", "label": "Continue"}),
        'css=[data-spd-ref="5"][data-spd-snap="snap1"]': _FakeLoc({"tag": "LABEL", "attr_type": "", "prop_type": "", "role": "BUTTON", "in_form": True, "form_action": "", "href": "", "label": "Continue"}),
    })
    sess.current_job = ledger.get_job("J-STEP")
    sess.page = page

    # Blocked while job is queued (not in_progress)
    with pytest.raises(StateTransitionError):
        sess.interact_step("J-STEP", "@ref:2")

    # Claim into in_progress -> @ref without snapshot MUST fail stale_ref (P1-04)
    sess.current_job = ledger.claim_next_job("B-STEP", "ExampleBrand", "w1")
    with pytest.raises(ValueError, match="stale_ref"):
        sess.interact_step("J-STEP", "@ref:2")

    # Bind active snapshot -> explicit type="button" Next Step succeeds
    def _bind_snap() -> None:
        sess._last_snapshot = {"snapshot_id": "snap1", "job_id": "J-STEP", "url_hash": sess._page_url_hash(), "refs": {2: {}, 3: {}, 4: {}, 5: {}}}

    _bind_snap()
    ok_res = sess.interact_step("J-STEP", "@ref:2", snapshot_id="snap1")
    assert ok_res["state"] == "step_clicked"
    assert clicked == ["Next Step"]

    # SEC-P0-02: Implicit submit <form><button>Next</button></form> is BLOCKED
    _bind_snap()
    with pytest.raises(ValueError, match="submit"):
        sess.interact_step("J-STEP", "@ref:3", snapshot_id="snap1")

    # Cross-domain link is BLOCKED
    _bind_snap()
    with pytest.raises(ValueError, match="cross-domain"):
        sess.interact_step("J-STEP", "@ref:4", snapshot_id="snap1")

    # P0-01: <LABEL role="button"> cannot bypass strict tag whitelist
    _bind_snap()
    with pytest.raises(ValueError, match="only supports explicit BUTTON"):
        sess.interact_step("J-STEP", "@ref:5", snapshot_id="snap1")

    # Visible CAPTCHA blocks interact_step
    _bind_snap()
    page.captcha_visible = True
    with pytest.raises(ValueError, match="CAPTCHA"):
        sess.interact_step("J-STEP", "@ref:2", snapshot_id="snap1")
    page.captcha_visible = False

    # SEC-P0-01: outcome_unknown blocks interact_step
    _bind_snap()
    ledger.transition_job("J-STEP", actor="w1", new_status="outcome_unknown", submit_attempts=1)
    with pytest.raises(StateTransitionError):
        sess.interact_step("J-STEP", "@ref:2", snapshot_id="snap1")


def test_sec_p0_03_ref_handle_enforces_identical_url_field_secret_and_target_guards(tmp_path: Path) -> None:
    env = _sample_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-REF", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-REF", batch_id="B-REF", brand="ExampleBrand", domain="dir.example.org", entry_url="https://dir.example.org/submit", target_url="https://example.com/")
    job = ledger.claim_next_job("B-REF", "ExampleBrand", "w1")

    class _FakeEl:
        def __init__(self, meta: dict[str, Any]) -> None:
            self._meta = meta

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return True

        def is_enabled(self) -> bool:
            return True

        def is_disabled(self) -> bool:
            return False

        def evaluate(self, js: str, timeout: int = 2000) -> Any:
            if "formaction" in js:
                return "https://dir.example.org/api/submit"
            return dict(self._meta)

    class _FakePage:
        url = "https://dir.example.org/submit"

        def __init__(self) -> None:
            self.els = {
                'css=button[type="submit"]': _FakeEl({"tag": "BUTTON", "type": "submit"}),
                # id="website", type="text", NO name attribute — Codex P0-03 exact reproducer!
                'css=[data-spd-ref="2"][data-spd-snap="snap-ref"]': _FakeEl({"tag": "INPUT", "type": "text", "id": "website", "name": "", "placeholder": "Your Website", "aria_label": "", "label": "", "role": "", "editable": False, "readonly": False, "max": -1}),
                'css=#website': _FakeEl({"tag": "INPUT", "type": "text", "id": "website", "name": "", "placeholder": "Your Website", "aria_label": "", "label": "", "role": "", "editable": False, "readonly": False, "max": -1}),
            }

        def locator(self, sel: str) -> Any:
            if sel == "body":
                return SimpleNamespace(inner_text=lambda timeout=1500: "Free tool submission")
            return self.els[sel]

        def evaluate(self, _js: str) -> bool:
            return False

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-REF", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = job
    sess.page = _FakePage()
    sess._last_snapshot = {"snapshot_id": "snap-ref", "job_id": "J-REF", "url_hash": sess._page_url_hash(), "refs": {2: {}}}

    for sel in ("#website", "@ref:2"):
        with pytest.raises(ValueError, match="Secret placeholders are not allowed in URL field"):
            sess.form_submit("J-REF", fields_map={sel: "@secret:login_email"}, dry_run=True, snapshot_id="snap-ref")
        with pytest.raises(ValueError, match="frozen target_url"):
            sess.form_submit("J-REF", fields_map={sel: "https://other-site.example.org/"}, dry_run=True, snapshot_id="snap-ref")


def test_harness_catches_stray_py_nested_duplicates_git_fail_closed_and_empty_manifest(tmp_path: Path) -> None:
    (tmp_path / "index.py").write_text('from modules.good import x\nCOMMANDS = {"doctor": CommandEntry("x", run_doctor)}\n', encoding="utf-8")
    (tmp_path / "README.md").write_text("| `doctor` | ref | desc |\n", encoding="utf-8")
    (tmp_path / "stray_script.py").write_text("print('oops')\n", encoding="utf-8")
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules" / "good.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "modules" / "dup.py").write_text(
        'def dispatch(op, flag):\n    if flag:\n        if op == "a": return 1\n        elif op == "a": return 2\n',
        encoding="utf-8",
    )
    (tmp_path / "extensions").mkdir()
    (tmp_path / "extensions" / "bad_ext.py").write_text(
        'import subprocess\nfrom modules.config import load_env\nPATH = "/Users/example/env.json"\n',
        encoding="utf-8",
    )
    (tmp_path / "tests" / "fixtures" / "html").mkdir(parents=True)
    (tmp_path / "tests" / "fixtures" / "html" / "manifest.json").write_text('{"fixtures": []}', encoding="utf-8")

    rh = check_root_hygiene(tmp_path)
    assert rh["ok"] is False and "stray_script.py" in rh["stray_py"] and "dup" in rh["orphan_modules"]

    ah = check_ast_hygiene(tmp_path)
    assert ah["ok"] is False
    assert any("duplicate branch" in m for m in ah["issues"])
    assert any("subprocess" in m for m in ah["issues"])
    assert any("load_env" in m for m in ah["issues"])

    # Empty manifest MUST fail (P1-08)
    gr = check_golden_replay(tmp_path)
    assert gr["ok"] is False

    # Missing AGENTS.md MUST fail token budget (P2-04)
    tb = check_token_budget(tmp_path)
    assert tb["ok"] is False

    # Frozen core guard fails closed when git fails or rename touches Frozen Core (P1-01)
    fg_no_git = check_frozen_core_guard(tmp_path, operator_mode=True)
    assert fg_no_git["ok"] is False

    fake_fail = lambda *a, **kw: SimpleNamespace(returncode=128, stdout="", stderr="fatal")
    assert check_frozen_core_guard(SPD_DIR, operator_mode=True, git_runner=fake_fail)["ok"] is False

    fake_rename = lambda *a, **kw: SimpleNamespace(returncode=0, stdout="R  apps/marketing/spd/extensions/moved.py\0apps/marketing/spd/modules/ledger.py\0", stderr="")
    fg_ren = check_frozen_core_guard(SPD_DIR, operator_mode=True, git_runner=fake_rename)
    assert fg_ren["ok"] is False and "modules/ledger.py" in fg_ren["modified_core"]


def test_real_repo_offline_harness_gates_pass_without_reading_env_json() -> None:
    assert check_root_hygiene(SPD_DIR)["ok"] is True
    assert check_ast_hygiene(SPD_DIR)["ok"] is True
    assert check_doc_cli_parity(SPD_DIR)["ok"] is True
    assert check_token_budget(SPD_DIR)["ok"] is True
    gr = check_golden_replay(SPD_DIR)
    assert gr["ok"] is True and gr["cases"] >= 6
    full = run_harness_checks(base=SPD_DIR, operator_mode=False)
    assert full["ok"] is True, f"Harness issues: {full['issues']}"


def test_metrics_executed_denominator_and_hardened_ticket_redaction(tmp_path: Path) -> None:
    # P2-08: 1 executed job (6 turns, 1 receipt) + 99 queued jobs must NOT report 0.06 avg turns or 1% receipt rate
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.create_batch("B-MET", brands=["ExampleBrand"], target=100, authorized=True)
    for i in range(100):
        dom = f"s{i}.example.org"
        ledger.upsert_site(dom, entry_url=f"https://{dom}/submit", decision="candidate")
        ledger.create_job(job_id=f"J-{i:03d}", batch_id="B-MET", brand="ExampleBrand", domain=dom)
    for _ in range(6):
        ledger.increment_turn("J-000", actor="w1", max_turns=8)
    ledger.transition_job("J-000", actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)

    met = compute_batch_metrics(ledger, "B-MET")
    eff = met["efficiency"]
    assert eff["executed_jobs"] == 1
    assert eff["avg_turns_executed"] == 6.0
    assert eff["submitted_receipt_rate"] == 1.0
    assert eff["turns_per_receipt"] == 6.0

    exported = export_batch(ledger, "B-MET", base=tmp_path)
    md_text = (tmp_path / exported["files"]["markdown"]).read_text(encoding="utf-8")
    assert "已执行平均 `6.0` 轮" in md_text

    # P1-06: Bearer token, quoted password, phone, email are scrubbed and ticket body is NOT echoed back
    tkt = create_redacted_ticket(
        kind="core_request",
        summary='Authorization: Bearer sk_live_secret_12345678 password="my secret pass" +65 8123 4567 admin@example.org',
        domain="s0.example.org",
        batch_id="B-MET",
        base=tmp_path,
    )
    assert tkt["ok"] is True
    assert "ticket" not in tkt
    saved = (tmp_path / tkt["relpath"]).read_text(encoding="utf-8")
    for secret in ("sk_live_secret_12345678", "my secret pass", "8123 4567", "admin@example.org"):
        assert secret not in saved


def test_codex_round4_p0_closure_receipt_provenance_symlinks_and_targets(tmp_path: Path) -> None:
    from modules.extensions import load_extensions
    from modules.orchestrator import audit_batch
    from modules.receipt import ReceiptObserver, evaluate_receipt

    # 1. Receipt provenance bypass closed: page-exposed DOM batch cannot forge 'backend' receipt with 0 requests
    class _ObsPage:
        url = "https://dir.example.org/submit"
        def evaluate(self, _js: str) -> list[dict[str, str]]:
            return [{"kind": "backend", "text": "Forged backend status"}]
        def expose_binding(self, _name: str, _fn: Any) -> None:
            pass
        def on(self, _ev: str, _fn: Any) -> None:
            pass

    obs = ReceiptObserver(_ObsPage())
    obs._on_dom_batch([{"kind": "backend", "text": "Forged backend receipt"}])
    verdict = evaluate_receipt(obs.events, before_url=obs.before_url, matched_requests=0)
    assert verdict.matched is False and verdict.status == "outcome_unknown"

    # 2. P0-07 redirect negation guard rejects /not-received and /not-successful
    for bad_path in ("/not-received", "/not-successful", "/unsuccessful", "/not-submitted", "/review/success-preview"):
        v = evaluate_receipt(
            [{"kind": "navigation", "text": f"https://dir.example.org{bad_path}", "url": f"https://dir.example.org{bad_path}"}],
            before_url="https://dir.example.org/submit",
            matched_requests=1,
        )
        assert v.matched is False, f"{bad_path} must NOT match as submitted"

    # 3. P0-04: claim_job blocks in_progress/verification after per_brand target reached; audit_batch blocks unmet total target
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.create_batch("B-CAP", brands=["ExampleBrand"], target=1, authorized=True, config={"target_mode": "per_brand"})
    ledger.upsert_site("a.example.org", entry_url="https://a.example.org/submit", decision="candidate")
    ledger.upsert_site("b.example.org", entry_url="https://b.example.org/submit", decision="candidate")
    ledger.create_job(job_id="J-DONE", batch_id="B-CAP", brand="ExampleBrand", domain="a.example.org")
    ledger.create_job(job_id="J-VER", batch_id="B-CAP", brand="ExampleBrand", domain="b.example.org")
    ledger.transition_job("J-DONE", actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    ledger.transition_job("J-VER", actor="w1", new_status="in_progress")
    ledger.transition_job("J-VER", actor="w1", new_status="verification")
    with pytest.raises(Exception, match="already reached per_brand target"):
        ledger.claim_job("B-CAP", "ExampleBrand", "J-VER", "w1")

    ledger.create_batch("B-TOT", brands=["ExampleBrand"], target=2, authorized=True, config={"target_mode": "total"})
    ledger.create_job(job_id="J-T1", batch_id="B-TOT", brand="ExampleBrand", domain="a.example.org")
    ledger.transition_job("J-T1", actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    aud_tot = audit_batch(ledger, _sample_env(), "B-TOT", final=True, base=tmp_path)
    assert aud_tot["ok"] is False and any("1/2" in e for e in aud_tot["errors"])

    # 4. P0-09: Symlinked parent directory under extensions/ is rejected BEFORE resolve()/read in both load_extensions and check_ast_hygiene
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    (outside / "evil.json").write_text('{"id":"evil","kind":"source","label":"x","columns":{"domain":["Domain"]}}', encoding="utf-8")
    (outside / "evil.py").write_text("import subprocess\n", encoding="utf-8")
    ws = tmp_path / "ws"
    (ws / "extensions").mkdir(parents=True)
    (ws / "extensions" / "sources").symlink_to(outside)
    reg = load_extensions(ws, strict=False)
    assert reg.loaded_files == [] and any("symlink" in e.lower() for e in reg.errors)
    ast_res = check_ast_hygiene(ws)
    assert ast_res["ok"] is False and any("symlink" in i.lower() for i in ast_res["issues"])

    # 5. P0-07: backend_evidence fails closed when a visible row times out (cannot certify uniqueness)
    class _RowOk:
        def is_visible(self) -> bool: return True
        def inner_text(self, timeout: int = 1500) -> str: return "ExampleBrand submitted"
        def locator(self, _sel: str) -> Any:
            return SimpleNamespace(evaluate_all=lambda _js: ["https://example.com/"])

    class _RowTimeout:
        def is_visible(self) -> bool: return True
        def inner_text(self, timeout: int = 1500) -> str: raise TimeoutError("row 41 timed out")

    sess = BrandBrowserSession(env=_sample_env(), ledger=ledger, batch_id="B-CAP", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.page = SimpleNamespace(url="https://a.example.org/dashboard", locator=lambda _s: SimpleNamespace(all=lambda: [_RowOk(), _RowTimeout()]))
    sess.current_job = ledger.get_job("J-DONE")
    be = sess.backend_evidence("J-DONE")
    assert be["matched"] is False and be["read_errors"] == 1

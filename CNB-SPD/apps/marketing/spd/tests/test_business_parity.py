"""Business Parity regression tests covering BP-01 through BP-12 (per HARNESS-AND-OPERATOR-PARITY.md)."""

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

from modules.browser import BrandBrowserSession, capture_page_identity
from modules.closing import run_desktop_closing
from modules.config import EnvConfig
from modules.extensions import explain_domain, load_extensions
from modules.ledger import ExecutionNotAuthorizedError, Ledger
from modules.orchestrator import (
    audit_batch,
    create_batch_with_jobs,
    replenish_brand_jobs,
    schedule_public_checks,
)
from modules.recon import evaluate_screen, import_csv_candidates, import_history_csv, inspect_html


def _multi_brand_env() -> EnvConfig:
    raw = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    base_b = raw["brands"]["ExampleBrand"]
    raw["brands"] = {}
    for idx, name in enumerate(("Alpha", "Beta", "Gamma"), start=1):
        cfg = json.loads(json.dumps(base_b))
        cfg["bitbrowser_seq"] = idx
        cfg["public"]["display_name"] = f"{name}AI"
        cfg["public"]["home_url"] = f"https://{name.lower()}.example.com/"
        cfg["public"]["assets_dir"] = f"assets/{name.lower()}"
        cfg["public"]["doc_file"] = ""
        raw["brands"][name] = cfg
    return EnvConfig.model_validate(raw)


def test_bp01_bp02_per_brand_targets_stop_on_goal_and_zero_job_audit_blocked(tmp_path: Path) -> None:
    env = _multi_brand_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)

    # BP-02: Zero-candidate batch cannot pass final audit or masquerade as completed
    create_batch_with_jobs(ledger, env, batch_id="B-EMPTY", brands=["Alpha"], target=3, target_mode="per_brand", authorized=True)
    schedule_public_checks(ledger, "B-EMPTY")
    assert ledger.get_batch("B-EMPTY")["phase"] == "exhausted"
    assert audit_batch(ledger, env, "B-EMPTY", final=True, base=tmp_path)["ok"] is False

    # BP-01: 3 brands x target 2 each = 6 Round-1 jobs assigned independently
    for i in range(10):
        dom = f"dir{i}.example.org"
        ledger.upsert_site(dom, entry_url=f"https://{dom}/submit", decision="candidate", free_signal="free")
    res = create_batch_with_jobs(ledger, env, batch_id="B-PER", brands=["Alpha", "Beta", "Gamma"], target=2, target_mode="per_brand", authorized=True)
    assert res["assigned_jobs"] == 6
    for b in ("Alpha", "Beta", "Gamma"):
        assert len(ledger.list_jobs("B-PER", brand=b)) == 2

    # Once Alpha reaches 2 native receipts, BOTH claim_next_job AND explicit claim_job stop claiming extra queued jobs (P0-04)
    alpha_jobs = ledger.list_jobs("B-PER", brand="Alpha")
    for j in alpha_jobs:
        ledger.transition_job(j["id"], actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    ledger.create_job(job_id="B-PER-Alpha-EXTRA", batch_id="B-PER", brand="Alpha", domain="dir9.example.org", round_num=1)
    assert ledger.claim_next_job("B-PER", "Alpha", "w1") is None
    with pytest.raises(ExecutionNotAuthorizedError, match="per_brand target"):
        ledger.claim_job("B-PER", "Alpha", "B-PER-Alpha-EXTRA", "w1")

    # P0-04: A per_brand batch with 1 paid_only job and 0 native receipts MUST fail final audit
    create_batch_with_jobs(ledger, env, batch_id="B-PAID", brands=["Gamma"], target=1, target_mode="per_brand", authorized=True)
    pj = ledger.list_jobs("B-PAID", brand="Gamma")[0]
    ledger.transition_job(pj["id"], actor="w1", new_status="paid_only")
    schedule_public_checks(ledger, "B-PAID")
    assert audit_batch(ledger, env, "B-PAID", final=True, base=tmp_path)["ok"] is False

    # Blocking one Beta job triggers per-brand replenishment for Beta only
    beta_job = ledger.list_jobs("B-PER", brand="Beta")[0]
    ledger.transition_job(beta_job["id"], actor="w2", new_status="paid_only")
    added = replenish_brand_jobs(ledger, env, "B-PER")
    assert added == 1
    assert len(ledger.list_jobs("B-PER", brand="Beta")) == 3


def test_bp03_semrush_csv_history_dedup_and_source_meta_preserved_after_probe(tmp_path: Path) -> None:
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox" / "semrush.csv").write_text(
        "Root domain,Authority Score,Categories\nfreehub.example.org,48,AI Image\noldsite.example.org,55,SaaS\n",
        encoding="utf-8",
    )
    (tmp_path / "inbox" / "history.csv").write_text("Domain\noldsite.example.org\n", encoding="utf-8")

    imp = import_csv_candidates(ledger, "inbox/semrush.csv", base=tmp_path)
    assert imp["imported"] == 2
    hist = import_history_csv(ledger, "Alpha", "inbox/history.csv", base=tmp_path)
    assert hist["imported_history"] == 1
    assert ledger.has_history("Alpha", "oldsite.example.org") is True

    # Simulating subsequent recon probe update MUST merge source_meta instead of overwriting provenance
    ledger.upsert_site("freehub.example.org", entry_url="https://freehub.example.org/submit", decision="candidate", source_meta={"probe_ok": True})
    site = next(s for s in ledger.list_sites() if s["domain"] == "freehub.example.org")
    assert site["source_meta"]["file"] == "inbox/semrush.csv"
    assert site["source_meta"]["row_no"] == 2
    assert site["source_meta"]["authority_score"] == "48"
    assert site["source_meta"]["probe_ok"] is True


def test_bp05_bp08_bp11_oauth_continue_verify_only_closing_and_batch_scoped_stop(tmp_path: Path) -> None:
    env = _multi_brand_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("v.example.org", entry_url="https://v.example.org/submit", decision="candidate")
    ledger.create_batch("B-A", brands=["Alpha"], target=1, verification_mode="av_then_skydive", verification_ui_frozen=True, authorized=True)
    ledger.create_batch("B-B", brands=["Beta"], target=1, authorized=True)
    ledger.create_job(job_id="J-V", batch_id="B-A", brand="Alpha", domain="v.example.org", entry_url="https://v.example.org/submit", target_url="https://alpha.example.com/")

    # BP-11: Batch-scoped STOP for B-A does NOT stop B-B; archived/completed batches reject execution
    (tmp_path / "data" / "local" / "STOP-B-A").write_text("stopped\n", encoding="utf-8")
    assert ledger.is_stopped("B-A") is True
    assert ledger.is_stopped("B-B") is False
    (tmp_path / "data" / "local" / "STOP-B-A").unlink()

    # P0-08: Archived batch CANNOT be reopened via expand_round2 or set_batch_phase
    from modules.orchestrator import expand_round2
    from modules.ledger import StateTransitionError as LedgerStateErr
    ledger.set_batch_phase("B-B", "archived")
    with pytest.raises(ExecutionNotAuthorizedError, match="archived"):
        ledger.assert_batch_authorized("B-B")
    with pytest.raises(ValueError, match="terminal"):
        expand_round2(ledger, env, "B-B")
    with pytest.raises(LedgerStateErr, match="terminal"):
        ledger.set_batch_phase("B-B", "ready_to_schedule")

    # P0-07: Negated/preview redirect URLs MUST NOT be treated as submitted
    from modules.receipt import evaluate_receipt
    for bad_url in ("https://d.org/unsuccessful", "https://d.org/not-submitted", "https://d.org/review/success-preview"):
        v = evaluate_receipt([{"kind": "navigation", "text": bad_url, "url": bad_url}], before_url="https://d.org/submit", matched_requests=1)
        assert v.matched is False, f"Expected {bad_url} to be rejected"

    # BP-08: Stage-2 verify_only clears CAPTCHA with 0 submit requests -> returns to in_progress with submit_attempts == 0
    ledger.transition_job("J-V", actor="w1", new_status="verification")

    class _FakeCDP:
        def send(self, method: str, params: dict | None = None) -> dict:
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"targetId": "t-bp08"}}
            if method == "Browser.getWindowForTarget":
                return {"windowId": 9}
            return {}

        def detach(self) -> None:
            return None

    class _FakePage:
        url = "https://v.example.org/submit"
        main_frame = object()
        captcha_visible = True

        def __init__(self) -> None:
            self.context = SimpleNamespace(
                new_cdp_session=lambda _p: _FakeCDP(),
                browser=SimpleNamespace(new_browser_cdp_session=lambda: _FakeCDP()),
            )

        def expose_binding(self, _n: str, _fn: Any) -> None:
            return None

        def on(self, _ev: str, _fn: Any) -> None:
            return None

        def remove_listener(self, _ev: str, _fn: Any) -> None:
            return None

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def evaluate(self, script: str, *_a: Any) -> Any:
            if script == "performance.timeOrigin":
                return 999.0
            if "grecaptcha-badge" in script:
                return self.captcha_visible
            return []

    page = _FakePage()

    def _clear_captcha_only(_prompt: str, _timeout: float) -> dict[str, Any]:
        page.captcha_visible = False
        return {"cleared": True}

    res = run_desktop_closing(
        ledger, env, "B-A", "J-V",
        page=page, expected_identity=capture_page_identity(page),
        window_pid=101, window_bounds={"left": 0, "top": 0, "width": 1280, "height": 800},
        tool="skydive", mode="verify_only", prompt="Verify only", base=tmp_path,
        tool_runner=_clear_captcha_only, window_runner=lambda _act: "ok",
    )
    assert res["verification_cleared"] is True
    assert res["status"] == "in_progress"
    assert res["submit_attempts"] == 0


def test_bp12_operator_adds_spanish_two_step_directory_via_extensions_only_zero_core_edits(tmp_path: Path) -> None:
    """BP-12: Operator adds screening + two-step declarative Spanish playbook under extensions/ with ZERO Core edits."""
    env = _multi_brand_env()
    # 1. Operator drops declarative JSON files into extensions/
    (tmp_path / "extensions" / "screening").mkdir(parents=True)
    (tmp_path / "extensions" / "screening" / "es-free.json").write_text(
        json.dumps({"id": "es-free", "free_patterns": [r"env[ií]o gratuito"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "extensions" / "playbooks").mkdir(parents=True)
    (tmp_path / "extensions" / "playbooks" / "directorio-es.json").write_text(
        json.dumps({
            "id": "directorio-es",
            "version": 1,
            "domain": "directorio.example.es",
            "entry_path": "/submit",
            "steps": [
                {"action": "form.fill", "fields": {"#name": "brand.display_name", "#url": "campaign.target_url"}},
                {"action": "form.advance", "selector": "#next-step"},
                {"action": "form.submit", "submit_selector": "#final-submit"},
            ],
            "receipt": {
                "awaiting_approval_patterns": [r"tu herramienta ha sido recibida para revisi[oó]n"],
            },
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    # Verify extension loader & screening work without any Core changes
    reg = load_extensions(tmp_path, strict=True)
    assert explain_domain(reg, "directorio.example.es")["has_playbook"] is True
    es_html = "<main><p>Envío gratuito para herramientas de IA</p><form action='/submit'><input name='tool_name'/><input name='website' type='url'/><button type='submit'>Enviar</button></form></main>"
    dec, _why, free_sig = evaluate_screen(inspect_html(es_html, "https://directorio.example.es/submit"), base=tmp_path)
    assert dec == "candidate" and "Envío gratuito" in free_sig

    # 2. Execute declarative two-step playbook deterministically (0 LLM calls per step!)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("directorio.example.es", entry_url="https://directorio.example.es/submit", decision="candidate")
    ledger.create_batch("B-BP12", brands=["Alpha"], target=1, authorized=True)
    ledger.create_job(job_id="J-BP12", batch_id="B-BP12", brand="Alpha", domain="directorio.example.es", entry_url="https://directorio.example.es/submit", target_url="https://alpha.example.com/")
    job = ledger.claim_next_job("B-BP12", "Alpha", "w1")

    state: dict[str, Any] = {"step": 1, "values": {}, "listeners": {}, "dom": []}

    class _FakeEl:
        def __init__(self, key: str, meta: dict[str, Any], *, on_click: Any = None) -> None:
            self._key = key
            self._meta = meta
            self._on_click = on_click

        def count(self) -> int:
            return 1

        def is_visible(self) -> bool:
            return True

        def is_enabled(self) -> bool:
            return (self._key != "#final-submit") or (state["step"] == 2)

        def is_disabled(self) -> bool:
            return not self.is_enabled()

        def evaluate(self, js: str, timeout: int = 2000) -> Any:
            if "new URL(raw" in js:
                return "https://directorio.example.es/api/submit"
            return dict(self._meta)

        def fill(self, val: str, timeout: int = 3000) -> None:
            state["values"][self._key] = val

        def input_value(self, timeout: int = 2000) -> str:
            return str(state["values"].get(self._key, ""))

        def click(self, timeout: int = 4500, trial: bool = False) -> None:
            if not trial and self._on_click:
                self._on_click()

    class _TwoStepPage:
        url = "https://directorio.example.es/submit"
        main_frame = object()

        def __init__(self) -> None:
            def _advance() -> None:
                state["step"] = 2

            def _submit() -> None:
                req = SimpleNamespace(method="POST", url="https://directorio.example.es/api/submit", headers={"content-type": "application/json"}, post_data='{"url":"https://alpha.example.com/","name":"AlphaAI"}')
                for fn in list(state["listeners"].get("request", [])):
                    fn(req)
                resp = SimpleNamespace(request=req, status=200, url=req.url, headers={"content-type": "text/html"}, text=lambda: "")
                for fn in list(state["listeners"].get("response", [])):
                    fn(resp)
                state["dom"] = [{"kind": "notice", "text": "Tu herramienta ha sido recibida para revisión"}]

            self._els = {
                "css=#name": _FakeEl("#name", {"tag": "INPUT", "type": "text", "id": "name", "name": "name", "placeholder": "", "aria_label": "", "label": "", "role": "", "editable": False, "readonly": False, "max": -1}),
                "css=#url": _FakeEl("#url", {"tag": "INPUT", "type": "url", "id": "url", "name": "url", "placeholder": "", "aria_label": "", "label": "", "role": "", "editable": False, "readonly": False, "max": -1}),
                "css=#next-step": _FakeEl("#next-step", {"tag": "BUTTON", "attr_type": "button", "prop_type": "button", "role": "BUTTON", "in_form": True, "form_action": "", "href": "", "label": "Next"}, on_click=_advance),
                "css=#final-submit": _FakeEl("#final-submit", {"tag": "BUTTON", "type": "submit"}, on_click=_submit),
            }

        def locator(self, sel: str) -> Any:
            if sel == "body":
                return SimpleNamespace(inner_text=lambda timeout=1500: "Envío gratuito")
            if sel in ("css=main", "css=body"):
                return SimpleNamespace(
                    count=lambda: 1,
                    first=SimpleNamespace(
                        locator=lambda _a: SimpleNamespace(evaluate_all=lambda _js: []),
                        inner_text=lambda timeout=2000: "Envío gratuito",
                    ),
                )
            return self._els[sel]

        def expose_binding(self, _n: str, _fn: Any) -> None:
            return None

        def on(self, ev: str, fn: Any) -> None:
            state["listeners"].setdefault(ev, []).append(fn)

        def remove_listener(self, ev: str, fn: Any) -> None:
            if ev in state["listeners"] and fn in state["listeners"][ev]:
                state["listeners"][ev].remove(fn)

        def wait_for_timeout(self, _ms: int) -> None:
            return None

        def evaluate(self, js: str, *_a: Any) -> Any:
            if "grecaptcha-badge" in js:
                return False
            if "TreeWalker" in js:
                return list(state["dom"])
            return None

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-BP12", brand_name="Alpha", owner="w1", base=tmp_path)
    sess.current_job = job
    sess.page = _TwoStepPage()

    # P0-03: Playbook dry_run MUST perform zero fills, zero clicks, zero status mutations
    dry = sess.execute_playbook("J-BP12", dry_run=True)
    assert dry["dry_run"] is True and dry["status"] == "dry_run_ok"
    assert state["values"] == {} and state["step"] == 1

    # Submit button is disabled on Step 1; deterministic playbook fills Step 1 -> clicks Next -> unlocks & submits Step 2 -> matches Spanish receipt!
    out = sess.execute_playbook("J-BP12")
    assert out["status"] == "awaiting_approval"
    assert state["values"] == {"#name": "AlphaAI", "#url": "https://alpha.example.com/"}
    assert ledger.get_job("J-BP12")["native_receipt"] is True

    # P0-02: Duplicate hit from check_duplicates (`duplicate_found=True`) MUST halt playbook before submit!
    (tmp_path / "extensions" / "playbooks" / "dup-es.json").write_text(
        json.dumps({
            "id": "dup-es", "version": 1, "domain": "dup.example.es", "entry_path": "/submit",
            "steps": [{"action": "site.check_duplicate"}, {"action": "form.submit", "submit_selector": "#final-submit"}],
        }),
        encoding="utf-8",
    )
    ledger.upsert_site("dup.example.es", entry_url="https://dup.example.es/submit", decision="candidate")
    ledger.create_job(job_id="J-DUP", batch_id="B-BP12", brand="Alpha", domain="dup.example.es", entry_url="https://dup.example.es/submit", target_url="https://alpha.example.com/")
    sess.current_job = ledger.claim_job("B-BP12", "Alpha", "J-DUP", "w1")
    sess.check_duplicates = lambda _jid, container_selector="main": {"duplicate_found": True}  # type: ignore[method-assign]
    dup_out = sess.execute_playbook("J-DUP")
    assert dup_out["status"] == "duplicate"
    assert ledger.get_job("J-DUP")["submit_attempts"] == 0


def _write_minimal_xlsx(path: Path, sheets: dict[str, list[list[str]]]) -> None:
    import zipfile
    from xml.sax.saxutils import escape

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for idx, (_name, rows) in enumerate(sheets.items(), start=1):
            xml_rows = []
            for r_i, row in enumerate(rows, start=1):
                cells = []
                for c_i, val in enumerate(row):
                    col = chr(ord("A") + c_i)
                    cells.append(f'<c r="{col}{r_i}" t="inlineStr"><is><t>{escape(val)}</t></is></c>')
                xml_rows.append(f'<row r="{r_i}">{"".join(cells)}</row>')
            zf.writestr(
                f"xl/worksheets/sheet{idx}.xml",
                f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{"".join(xml_rows)}</sheetData></worksheet>',
            )


def test_legacy_p0_01_02_06_replenish_r2_cap_excess_release_and_safe_finish_archive(tmp_path: Path) -> None:
    """Verify P0-01 (outcome_unknown not counted as done + auto-discover + exhaust), P0-02 (R2 cap + auto-release queued), and P0-06 (audit before lock + archive + no fake start)."""
    import os
    from unittest.mock import patch
    from modules.orchestrator import expand_round2, replenish_brand_jobs, run_batch

    env = _multi_brand_env()
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps(env.model_dump(by_alias=True)), encoding="utf-8")
    os.chmod(env_file, 0o600)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)

    # P0-01: outcome_unknown MUST NOT reduce replenishment deficit
    for i in range(6):
        ledger.upsert_site(f"p01-{i}.example.org", entry_url=f"https://p01-{i}.example.org/submit", decision="candidate")
    ledger.create_batch("B-P01", brands=["Alpha"], target=3, authorized=True, config={"target_mode": "per_brand"})
    ledger.create_job(job_id="J-NAT", batch_id="B-P01", brand="Alpha", domain="p01-0.example.org")
    ledger.create_job(job_id="J-UNK", batch_id="B-P01", brand="Alpha", domain="p01-1.example.org")
    ledger.transition_job("J-NAT", actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    ledger.transition_job("J-UNK", actor="w1", new_status="outcome_unknown", submit_attempts=1)
    # 1 native + 1 outcome_unknown out of target 3 => real deficit is 2 (NOT 1!)
    added = replenish_brand_jobs(ledger, env, "B-P01")
    assert added == 2

    # Auto-discover callback runs when pool cannot cover deficit
    discovered_called = {"n": 0}
    def _disc() -> int:
        discovered_called["n"] += 1
        ledger.upsert_site("p01-new.example.org", entry_url="https://p01-new.example.org/submit", decision="candidate")
        return 1
    ledger.create_batch("B-DISC", brands=["Alpha"], target=10, authorized=True, config={"target_mode": "per_brand"})
    replenish_brand_jobs(ledger, env, "B-DISC", discover_fn=_disc)
    assert discovered_called["n"] == 1

    # P0-02: R2 caps per-brand creation to remaining deficit (need 1, 4 reusable R1 sites => only 1 R2 job created!)
    ledger.create_batch("B-R2CAP", brands=["Alpha", "Beta"], target=1, authorized=True, config={"target_mode": "per_brand"})
    for i in range(4):
        dom = f"r2site-{i}.example.org"
        ledger.upsert_site(dom, entry_url=f"https://{dom}/submit", decision="candidate")
        jid = f"J-R1-{i}"
        ledger.create_job(job_id=jid, batch_id="B-R2CAP", brand="Alpha", domain=dom, round_num=1)
        ledger.transition_job(jid, actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, reusable="yes", trusted_evidence=True)
    r2_added = expand_round2(ledger, env, "B-R2CAP")
    assert r2_added == 1, f"Beta only needs 1 receipt; expected 1 R2 job, got {r2_added}"

    # Excess queued jobs auto-release to 'skipped' when brand hits target so final audit succeeds
    ledger.create_batch("B-REL", brands=["Alpha"], target=1, authorized=True, config={"target_mode": "per_brand"})
    ledger.create_job(job_id="JR-1", batch_id="B-REL", brand="Alpha", domain="p01-0.example.org", target_url="https://alpha.example.com/")
    ledger.create_job(job_id="JR-2", batch_id="B-REL", brand="Alpha", domain="p01-1.example.org", target_url="https://alpha.example.com/")
    ev = tmp_path / "data" / "local" / "evidence" / "B-REL" / "Alpha" / "ok.json"
    ev.parent.mkdir(parents=True, exist_ok=True)
    ev.write_text('{"ok": true}\n', encoding="utf-8")
    ledger.transition_job("JR-1", actor="w1", new_status="submitted", submit_attempts=1, native_receipt=True, evidence_relpath="data/local/evidence/B-REL/Alpha/ok.json", trusted_evidence=True)
    assert ledger.claim_next_job("B-REL", "Alpha", "w1") is None
    assert ledger.get_job("JR-2")["status"] == "skipped"
    assert run_batch(["finish", "--batch", "B-REL", "--env", str(env_file)], base=tmp_path) == 0
    assert run_batch(["archive", "--batch", "B-REL", "--env", str(env_file)], base=tmp_path) == 0
    assert ledger.get_batch("B-REL")["phase"] == "archived"

    # P0-06: Failing finish on all-paid batch MUST NOT lock batch into terminal 'completed'; exhaust + finish succeeds
    ledger.create_batch("B-FAIL", brands=["Alpha"], target=1, authorized=True, config={"target_mode": "per_brand"})
    ledger.create_job(job_id="JF-1", batch_id="B-FAIL", brand="Alpha", domain="p01-2.example.org")
    ledger.transition_job("JF-1", actor="w1", new_status="paid_only")
    assert run_batch(["finish", "--batch", "B-FAIL", "--env", str(env_file)], base=tmp_path) == 2
    assert ledger.get_batch("B-FAIL")["phase"] not in ("completed", "archived")
    assert run_batch(["exhaust", "--batch", "B-FAIL", "--reason", "Pool exhausted after probing", "--env", str(env_file)], base=tmp_path) == 0
    assert run_batch(["finish", "--batch", "B-FAIL", "--env", str(env_file)], base=tmp_path) == 0
    assert ledger.get_batch("B-FAIL")["phase"] == "completed"

    # P0-06: batch start without Orca and without --no-dispatch MUST fail closed (exit 2) WITHOUT authorizing batch!
    ledger.create_batch("B-NOORCA", brands=["Alpha"], target=1, authorized=False, config={"target_mode": "per_brand"})
    with patch("shutil.which", return_value=None):
        rc = run_batch(["start", "--batch", "B-NOORCA", "--non-interactive", "--confirm-start", "--env", str(env_file)], base=tmp_path)
        assert rc == 2
    assert ledger.get_batch("B-NOORCA")["authorized"] is False

    # P0-06: archive_batch MUST NOT delete leases of sibling batches matching SQLite LIKE '_' wildcard or case differences
    ledger.create_batch("B_A", brands=["Alpha"], target=1, authorized=True, config={"target_mode": "per_brand"})
    ledger.create_batch("B2A", brands=["Alpha"], target=1, authorized=True, config={"target_mode": "per_brand"})
    ledger.set_batch_phase("B_A", "completed")
    ledger.create_job(job_id="J-B2A", batch_id="B2A", brand="Alpha", domain="p01-3.example.org")
    ledger.claim_next_job("B2A", "Alpha", "w2")
    ledger.archive_batch("B_A")
    with ledger.connect(readonly=True) as con:
        assert con.execute("SELECT 1 FROM leases WHERE resource_key='task:B2A:Alpha'").fetchone() is not None


def test_legacy_p0_03_04_05_and_flow_regressions(tmp_path: Path) -> None:
    """Verify P0-03 (dup gate + screening + unknown token), P0-04 (xlsx + root domain + workspace), P0-05 (backend historical + export label), and 5 flow fixes."""
    from modules.export import STATUS_LABELS
    from modules.extensions import _resolve_brand_token
    from modules.orchestrator import _select_target_url
    from modules.recon import evaluate_screen, import_csv_candidates, import_history_csv, import_history_workspace, inspect_html, root_domain

    env = _multi_brand_env()
    assert env.global_.max_turns_per_site == 16  # 16 turns default so 9-step OAuth+2-page directory never blocks early
    assert STATUS_LABELS["published"] == "已公开展示"

    # P0-04: Multi-sheet XLSX import, workspace scan, root-domain dedup, and multi-source provenance
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    xlsx_hist = tmp_path / "data" / "legacy.xlsx"
    _write_minimal_xlsx(
        xlsx_hist,
        {
            "Sheet1": [["Domain", "Notes"], ["toolify.ai", "old"]],
            "Sheet2": [["Website"], ["https://app.dirlist.co.uk/submit"]],
        },
    )
    hres = import_history_csv(ledger, "Alpha", "data/legacy.xlsx", base=tmp_path)
    assert hres["imported_history"] == 2
    assert root_domain("submit.toolify.ai") == "toolify.ai"
    assert root_domain("app.dirlist.co.uk") == "dirlist.co.uk"
    assert ledger.has_history("Alpha", "submit.toolify.ai") is True
    assert ledger.has_history("Alpha", "dirlist.co.uk") is True
    # Multi-tenant test domains stay isolated
    ledger.add_history("Alpha", "a.example.org")
    assert ledger.has_history("Alpha", "b.example.org") is False

    ws_dir = tmp_path / "data" / "old_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "log.md").write_text("Submitted to https://submit.futuretools.io/add\n", encoding="utf-8")
    wres = import_history_workspace(ledger, "Alpha", "data/old_ws", base=tmp_path)
    assert wres["imported_history"] >= 1
    assert ledger.has_history("Alpha", "futuretools.io") is True

    xlsx_cand = tmp_path / "data" / "cands.xlsx"
    _write_minimal_xlsx(xlsx_cand, {"S1": [["URL", "Categories"], ["https://freshdir.io/submit", "video,ai"]]})
    assert import_csv_candidates(ledger, "data/cands.xlsx", base=tmp_path)["imported"] == 1
    csv2 = tmp_path / "data" / "cands2.csv"
    csv2.write_text("url\nhttps://freshdir.io/submit\n", encoding="utf-8")
    import_csv_candidates(ledger, "data/cands2.csv", base=tmp_path)
    site_rec = [s for s in ledger.list_sites(limit=50) if s["domain"] == "freshdir.io"][0]
    assert len(site_rec["source_meta"].get("sources") or []) == 2

    # P0-03: Screening routes ambiguous/missing-free forms to review and excludes mandatory affiliate / text-only
    no_free_html = '<html><body><main><form action="/submit"><input name="tool_name"><input name="website"><button>Submit</button></form></main></body></html>'
    assert evaluate_screen(inspect_html(no_free_html, "https://nofree.example.org/submit"))[0] == "review"
    mixed_html = '<html><body><main><p>Free listing or paid listing only payment is required.</p><form action="/submit"><input name="tool_name"><input name="website"><button>Submit</button></form></main></body></html>'
    assert evaluate_screen(inspect_html(mixed_html, "https://mixed.example.org/submit"))[0] == "review"
    nolink_html = '<html><body><main><p>Free submission. Text-only listing with no clickable link included.</p><form action="/submit"><input name="tool_name"><input name="website"><button>Submit</button></form></main></body></html>'
    assert evaluate_screen(inspect_html(nolink_html, "https://nolink.example.org/submit"))[0] == "exclude"

    # P1-02: Site-aware target_url selection matches subpage slug
    env.brands["Beta"].public.target_pages = ["https://beta.example.com/image-editor", "https://beta.example.com/video-generator"]
    assert _select_target_url({"categories": ["ai-video", "video"], "domain": "viddir.io", "entry_url": "https://viddir.io/submit"}, env.brands["Beta"]) == "https://beta.example.com/video-generator"

    # P0-03/P0-05/P1-09: Unknown playbook token blocked, persisted duplicate gate blocks submit, backend_evidence rejects historical live & substring brand, site_open reattaches handover tab
    ledger.upsert_site("flow.example.org", entry_url="https://flow.example.org/submit", decision="candidate")
    ledger.create_batch("B-FLOW", brands=["Alpha"], target=1, authorized=True, config={"target_mode": "per_brand"})
    job = ledger.create_job(job_id="J-FLOW", batch_id="B-FLOW", brand="Alpha", domain="flow.example.org", entry_url="https://flow.example.org/submit", target_url="https://alpha.example.com/")
    ledger.transition_job("J-FLOW", actor="w1", new_status="in_progress")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-FLOW", brand_name="Alpha", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("J-FLOW")

    with pytest.raises(ValueError, match="Unresolved"):
        _resolve_brand_token(sess, job, "{{brand.long_desc}}")
    with pytest.raises(ValueError, match="Unresolved"):
        _resolve_brand_token(sess, job, "brand.nonexistent_field")

    # site_open reattaches to live handover page instead of creating a blank tab
    class _FakeCdp:
        def send(self, _m: str) -> dict[str, Any]: return {"targetInfo": {"targetId": "tid-handover-1"}}
        def detach(self) -> None: return None

    class _HandoverPage:
        url = "https://flow.example.org/submit?step=2"
        def is_closed(self) -> bool: return False
        def evaluate(self, js: str) -> Any:
            if "performance.timeOrigin" in js: return 42.0
            if "grecaptcha-badge" in js: return False
            return None
        def title(self) -> str: return "Submit Step 2"
        @property
        def context(self) -> Any:
            return SimpleNamespace(new_cdp_session=lambda _p: _FakeCdp())

    hp = _HandoverPage()
    from modules.browser import capture_page_identity
    ledger.save_handover("J-FLOW", capture_page_identity(hp))
    new_page_calls = {"n": 0}
    sess.context = SimpleNamespace(pages=[hp], new_page=lambda: (new_page_calls.__setitem__("n", new_page_calls["n"] + 1) or hp))
    resumed = sess.site_open(job_id="J-FLOW")
    assert resumed.get("resumed_handover_page") is True and new_page_calls["n"] == 0

    # form_submit with require_duplicate_check=True blocks before check_duplicates, and blocks if duplicate_found=True
    with pytest.raises(Exception, match="check_duplicates must run"):
        sess.form_submit("J-FLOW", require_duplicate_check=True)
    sess.page = SimpleNamespace(
        url="https://flow.example.org/submit",
        locator=lambda _s: SimpleNamespace(
            count=lambda: 1,
            first=SimpleNamespace(
                locator=lambda _a: SimpleNamespace(evaluate_all=lambda _js: ["https://alpha.example.com/"]),
                inner_text=lambda timeout=2000: "AlphaAI listing",
            ),
        ),
    )
    dup_chk = sess.check_duplicates("J-FLOW")
    assert dup_chk["duplicate_found"] is True
    assert ledger.get_job("J-FLOW")["detail"]["duplicate_checked"] is True
    with pytest.raises(Exception, match="duplicate already detected"):
        sess.form_submit("J-FLOW")

    # P0-03: Mixed 'Free listing. Submission fee: $10' MUST route to review (not candidate!)
    fee_colon_html = '<html><body><main><p>Free listing. Submission fee: $10</p><form action="/submit"><input name="tool_name"><input name="website"><button>Submit</button></form></main></body></html>'
    assert evaluate_screen(inspect_html(fee_colon_html, "https://feecolon.example.org/submit"))[0] == "review"

    # P0-04: assign_round1 deduplicates same root_domain (toolify.ai + submit.toolify.ai) within the same batch
    ledger.upsert_site("samedir.io", entry_url="https://samedir.io/submit", decision="candidate")
    ledger.upsert_site("submit.samedir.io", entry_url="https://submit.samedir.io/submit", decision="candidate")
    from modules.orchestrator import assign_round1
    r1_dedup = assign_round1(ledger, env, ["Beta"], target=2, target_mode="per_brand")
    samedir_picks = [p for p in r1_dedup if p["domain"].endswith("samedir.io")]
    assert len(samedir_picks) == 1

    # P0-05: backend_evidence rejects substring brand ('AlphaAIPro') AND mixed historical 'Submitted 2021 Published Live' rows
    ledger.upsert_site("p01-5.example.org", entry_url="https://p01-5.example.org/submit", decision="candidate")
    ledger.create_job(job_id="J-BE2", batch_id="B-FLOW", brand="Alpha", domain="p01-5.example.org", target_url="https://alpha.example.com/")
    ledger.transition_job("J-BE2", actor="w1", new_status="outcome_unknown", submit_attempts=1)
    sess.current_job = ledger.get_job("J-BE2")
    class _Row:
        def __init__(self, txt: str) -> None: self._t = txt
        def is_visible(self) -> bool: return True
        def inner_text(self, timeout: int = 1500) -> str: return self._t
        def locator(self, _s: str) -> Any: return SimpleNamespace(evaluate_all=lambda _js: ["https://alpha.example.com/"])
    sess.page = SimpleNamespace(
        url="https://p01-5.example.org/dashboard",
        locator=lambda _s: SimpleNamespace(all=lambda: [_Row("AlphaAIPro pending review"), _Row("AlphaAI Submitted 2021 Published Live")]),
    )
    be2 = sess.backend_evidence("J-BE2")
    assert be2["matched"] is False and be2["historical_hits"] == 1
    assert ledger.get_job("J-BE2")["native_receipt"] is False

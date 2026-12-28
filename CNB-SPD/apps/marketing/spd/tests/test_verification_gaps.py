"""Phase-3 capabilities/metrics plus Phase-5 core business-gap coverage."""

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

from modules.browser import BrandBrowserSession, _has_unnegated_clause, validate_submit_destination
from modules.closing import _resume_worker_once
from modules.config import EnvConfig
from modules.export import export_batch
from modules.ledger import ExecutionNotAuthorizedError, LeaseConflictError, Ledger
from modules.orchestrator import advance_batch, audit_batch, create_batch_with_jobs, dispatch_orca_session
from modules.recon import evaluate_screen, extension_source_settings, import_history_csv, inspect_html, root_domain
from modules.recon import HARD_BACKLINK_RE, HARD_NOLINK_OR_AFFILIATE_RE
from modules.verification import (
    ensure_skydive_ready, encountered_patch, verification_capabilities,
    verification_metrics_patch, verification_summary,
)


def _env(*, verification_ui: bool = True, dispatch_agent: str = "dsh", dispatch_model: str = "") -> EnvConfig:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    data["global"]["dispatch_agent"] = dispatch_agent
    data["global"]["dispatch_model"] = dispatch_model
    data["brands"]["ExampleBrand"]["public"]["home_url"] = "https://example.com/"
    data["brands"]["ExampleBrand"]["policies"]["verification_ui"] = verification_ui
    return EnvConfig.model_validate(data)


def test_deferred_av_requires_brand_policy(tmp_path: Path) -> None:
    env = _env(verification_ui=False)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    create_batch_with_jobs(ledger, env, batch_id="B-POL", brands=["ExampleBrand"], target=1, verification_mode="deferred_av_then_skydive", verification_ui_frozen=True, authorized=True)
    job = ledger.list_jobs("B-POL")[0]
    ledger.transition_job(job["id"], actor="w1", new_status="verification")
    ledger.set_batch_stage("B-POL", "verification", actor="test")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-POL", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job(job["id"])
    sess.page = SimpleNamespace(url="https://dir.example.org/submit")
    with pytest.raises(ExecutionNotAuthorizedError, match="verification_ui is disabled"):
        sess.av_start(job["id"])


def test_verification_metrics_and_export_summary(tmp_path: Path) -> None:
    job = {"detail": {}}
    patch = encountered_patch(job)
    assert patch["av_detected"] == 1 and patch["verification_encountered"] is True
    assert encountered_patch({**job, "detail": patch}) == {}
    metric_patch = verification_metrics_patch({"detail": patch}, av_calls=1, av_interactions=1, av_seconds=1.25, av_passed=1)
    assert metric_patch["av_calls"] == 1 and metric_patch["av_seconds"] == 1.25 and metric_patch["av_passed"] == 1
    detail = {**patch, **metric_patch, "skydive_dispatches": 1, "skydive_passes": 1, "skydive_seconds": 2.5}
    summary = verification_summary([{"detail": detail}])
    assert summary["av_calls"] == 1 and summary["av_passed"] == 1 and summary["skydive_passes"] == 1 and summary["skydive_seconds"] == 2.5

    env = _env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-EXP", brands=["ExampleBrand"], target=1, verification_mode="deferred_av_then_skydive", verification_ui_frozen=True, authorized=True, config={"stage": "verification"})
    ledger.create_job(job_id="J-EXP", batch_id="B-EXP", brand="ExampleBrand", domain="dir.example.org", detail=detail)
    exported = export_batch(ledger, "B-EXP", base=tmp_path)
    summary_json = json.loads((tmp_path / exported["files"]["summary"]).read_text(encoding="utf-8"))
    assert summary_json["stage"] == "verification"
    assert summary_json["verification"]["av_calls"] == 1 and summary_json["verification"]["skydive_passes"] == 1
    aud = audit_batch(ledger, env, "B-EXP", final=False, base=tmp_path)
    assert "verification" in aud and aud["stage"] == "verification"


def test_recon_temporary_closed_suffixes_history_filters_and_source_extensions(tmp_path: Path) -> None:
    html = "<html><body><main><p>Free listing is temporarily closed; reopening soon.</p><form action='/submit'><input name='tool_name'><input name='website'><button>Submit</button></form></main></body></html>"
    dec, reason, _free = evaluate_screen(inspect_html(html, "https://dir.example.org/submit"))
    assert dec == "retry" and "Temporary" in reason
    assert root_domain("a.com.pl") == "a.com.pl"
    assert root_domain("one.readthedocs.io") == "one.readthedocs.io"
    assert root_domain("two.wixsite.com") == "two.wixsite.com"

    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    (tmp_path / "history.csv").write_text(
        "Brand,Status,URL\nAlpha,submitted,https://kept.example.org/submit\nBeta,submitted,https://other.example.org/submit\nAlpha,尚未开始,https://candidate.example.org/submit\nAlpha,queued,https://queued.example.org/submit\n",
        encoding="utf-8",
    )
    res = import_history_csv(ledger, "Alpha", "history.csv", base=tmp_path)
    assert res["imported_history"] == 1 and res["skipped_other_brand"] == 1 and res["skipped_status"] == 2
    assert ledger.has_history("Alpha", "kept.example.org") is True
    assert ledger.has_history("Alpha", "other.example.org") is False
    assert ledger.has_history("Alpha", "candidate.example.org") is False

    (tmp_path / "extensions" / "sources").mkdir(parents=True)
    (tmp_path / "extensions" / "sources" / "custom.json").write_text(
        json.dumps({"id": "custom", "queries": ["custom directory query"], "exclude_hosts": ["skip.example.org"], "curated_html": {"custom-list": "https://list.example.org/dirs"}}),
        encoding="utf-8",
    )
    settings = extension_source_settings(tmp_path)
    assert settings["queries"] == ["custom directory query"]
    assert settings["curated_html"] == {"custom-list": "https://list.example.org/dirs"}
    assert "skip.example.org" in settings["exclude_hosts"]


def test_dispatch_supports_selectable_agent_model(tmp_path: Path) -> None:
    env = _env(dispatch_agent="codex", dispatch_model="gpt-5")
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.create_batch("B-AG", brands=["ExampleBrand"], target=1, authorized=True)
    launched: list[tuple[str, ...]] = []

    def fake_orca(_bin: str, *args: str, timeout: int = 45) -> dict[str, Any]:
        launched.append(args)
        if args[:2] == ("worktree", "ps"):
            return {"worktrees": [{"path": str(tmp_path.resolve()), "isArchived": False, "address": {"environment": "local", "worktree": "id:wt-9"}}]}
        if args[:2] == ("agent", "models"):
            return [{"agent": "codex", "models": [{"id": "gpt-5", "efforts": [{"value": "high"}]}]}]
        if args[:2] == ("agent", "list"):
            return {"agents": []}
        if args[:2] == ("agent", "launch"):
            return {"orcaSessionId": "sess-codex"}
        return {}

    res = dispatch_orca_session(ledger, env, "B-AG", role="master", base=tmp_path, orca_call=fake_orca)
    assert res["agent"] == "codex" and res["model"] == "gpt-5" and res["session_id"] == "sess-codex"
    launch = next(c for c in launched if c[:2] == ("agent", "launch"))
    assert launch[launch.index("--agent") + 1] == "codex"
    assert launch[launch.index("--model") + 1] == "gpt-5"
    assert launch[launch.index("--effort") + 1] == "high"


def test_skydive_preflight_uses_configured_binary_and_reports_readiness(tmp_path: Path) -> None:
    fake = tmp_path / "skydive"
    fake.write_text("#!/bin/sh\necho '{\"state\":\"idle\",\"screen_access\":true,\"composer\":true}'\n", encoding="utf-8")
    fake.chmod(0o755)
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["skydive_bin"] = str(fake)
    env = EnvConfig.model_validate(data)
    assert ensure_skydive_ready(env) == str(fake)
    caps = verification_capabilities(env)
    assert caps["ready_for_skydive"] is True and caps["skydive"]["composer"] is True
    # A hidden composer is auto-opened by the Skydive CLI `send`; still ready.
    fake.write_text("#!/bin/sh\necho '{\"state\":\"idle\",\"screen_access\":true,\"composer\":false}'\n", encoding="utf-8")
    assert ensure_skydive_ready(env) == str(fake)
    assert verification_capabilities(env)["ready_for_skydive"] is True
    fake.write_text("#!/bin/sh\necho '{\"state\":\"active\",\"screen_access\":true,\"composer\":false}'\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Skydive not ready"):
        ensure_skydive_ready(env)


def test_verify_only_resume_marks_pending_when_no_brand_session(tmp_path: Path) -> None:
    env = _env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-RES", brands=["ExampleBrand"], target=1, verification_mode="deferred_av_then_skydive", verification_ui_frozen=True, authorized=True, config={"stage": "verification"})
    ledger.create_job(job_id="J-RES", batch_id="B-RES", brand="ExampleBrand", domain="dir.example.org")
    ledger.transition_job("J-RES", actor="w1", new_status="in_progress", detail_patch={"verification_cleared": True})
    out = _resume_worker_once(ledger, env, "B-RES", "J-RES", base=tmp_path)
    assert out["attempted"] is False and out["next_action"] == "batch dispatch"
    assert ledger.get_job("J-RES")["detail"]["verification_resume_pending"] is True


def test_desktop_lock_blocks_new_site_open(tmp_path: Path) -> None:
    env = _env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-LOCK", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-LOCK", batch_id="B-LOCK", brand="ExampleBrand", domain="dir.example.org")
    ledger.transition_job("J-LOCK", actor="w1", new_status="in_progress")
    lease = ledger.acquire_lease("hardware:desktop", "closing:test", ttl_seconds=60)
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-LOCK", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("J-LOCK")
    sess.context = SimpleNamespace(pages=[])
    sess.page = SimpleNamespace(url="https://dir.example.org/submit", is_closed=lambda: False)
    with pytest.raises(LeaseConflictError):
        sess.site_open(job_id="J-LOCK")
    ledger.release_lease("hardware:desktop", "closing:test", epoch=lease["epoch"])


def test_free_plan_gate_respects_negated_backlink_statements() -> None:
    body = "The listing is free. No backlink is required. Affiliate link is optional."
    assert _has_unnegated_clause(body, HARD_BACKLINK_RE) is False
    assert _has_unnegated_clause(body, HARD_NOLINK_OR_AFFILIATE_RE) is False
    assert _has_unnegated_clause("A backlink is required on your footer.", HARD_BACKLINK_RE) is True
    assert _has_unnegated_clause("Affiliate enrollment is mandatory.", HARD_NOLINK_OR_AFFILIATE_RE) is True


def test_react_placeholder_form_action_allowed_but_arbitrary_javascript_blocked() -> None:
    page_url = "https://dir.example.org/submit"
    assert validate_submit_destination("javascript:throw new Error('React form unexpectedly submitted.')", page_url, expected_domain="dir.example.org") == "dir.example.org"
    assert validate_submit_destination("javascript:void(0)", page_url, expected_domain="dir.example.org") == "dir.example.org"
    with pytest.raises(ValueError, match="Unsafe form destination"):
        validate_submit_destination("javascript:fetch('https://evil.example/steal')", page_url, expected_domain="dir.example.org")
    with pytest.raises(ValueError, match="Unsafe form destination"):
        validate_submit_destination("javascript:alert(1)", page_url, expected_domain="dir.example.org")

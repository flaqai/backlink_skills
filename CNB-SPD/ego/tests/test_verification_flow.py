from types import SimpleNamespace

import pytest

from brand import BrandGateway
from runtime import Run, Stopped, write_json
from test_workflow import candidate, live_config
from workflow import Campaign
import verification_flow as vf


def setup_job(tmp_path, monkeypatch, *, two=False, enabled=True):
    monkeypatch.setattr("workflow.assert_public_host", lambda host, port: host.endswith(".test"))
    cfg = live_config(tmp_path)
    for brand in cfg["cnb"]["brands"].values():
        brand["policies"] = {"verification_ui": enabled}
    c = Campaign.initialize(Run(tmp_path / "run"), cfg, confirm_start=True)
    c.add_candidates([candidate("one", ["ExampleA"])] +
                     ([candidate("second", ["ExampleB"])] if two else []), "fixture")
    batch = c.tick()["batch"]
    engine = BrandGateway(c, "ExampleA", None)
    sess = engine._session(batch)
    j = c.ledger.claim_next_job(batch, "ExampleA", sess.owner)
    ident = dict(target_id="test", window_id="1", time_origin="10", url_hash="12345")
    page = SimpleNamespace(url="https://one.test/submit", is_closed=lambda: False, gated=True)
    page.evaluate = lambda js: page.gated if js == vf.VISIBLE_CAPTCHA_JS else True
    sess.page, sess.current_job = page, j
    monkeypatch.setattr("modules.browser.capture_page_identity", lambda p: ident.copy())
    monkeypatch.setattr(vf, "capture_page_identity", lambda p: ident.copy())
    ret = engine.dispatch_rpc({"op": "site_finish", "status": "verification", "job_id": j["id"]})
    assert ret["state"] == "verification_queued"
    return c, engine, page, j["id"], ident


def test_delayed_review_preserves_page_and_waits_for_other_brand(tmp_path, monkeypatch):
    c, engine, page, jid, _ = setup_job(tmp_path, monkeypatch, two=True)
    batch = c.run.current()
    assert c.tick()["stage"] == "ordinary"
    assert vf.next_review(c.ledger, batch, "ExampleA") is None
    other = c.ledger.list_jobs(batch, brand="ExampleB")[0]
    c.ledger.transition_job(other["id"], actor="fixture", new_status="blocked")
    assert c.tick()["stage"] == "verification"
    page.gated = False
    out = engine.dispatch_rpc({"op": "site_open"})
    assert out["state"] == "verification_cleared", out
    assert engine._session(batch).page is page
    job = c.ledger.get_job(jid)
    assert job["status"] == "in_progress" and job["submit_attempts"] == 0 and not job["native_receipt"]
    assert job["detail"]["av_calls"] == 1


@pytest.mark.parametrize("case", ["disabled", "changed", "busy", "stopped", "review", "no_focus"])
def test_readonly_fallback(tmp_path, monkeypatch, case):
    c, engine, page, jid, ident = setup_job(tmp_path, monkeypatch, enabled=case != "disabled")
    calls = []
    monkeypatch.setattr(vf, "skydive_status", lambda _: {"state": "busy" if case == "busy" else "idle", "screen_access": True})
    def send(exe, prompt, **kw):
        calls.append(prompt)
        return {"rc": 0, "text": "FORM"}
    monkeypatch.setattr(vf, "run_skydive_task", send)
    if case == "changed":
        ident["target_id"] = "other"
    if case == "no_focus":
        page.evaluate = lambda js: js == vf.VISIBLE_CAPTCHA_JS
    first = engine.dispatch_rpc({"op": "site_open"})
    assert not calls
    if case not in ("changed", "disabled"):
        assert first.get("next") == "desktop", first
        if case == "stopped":
            c.run.mark_stopped()
            with pytest.raises(Stopped):
                engine.dispatch_rpc({"op": "site_open"})
            assert not calls
            return
        engine.dispatch_rpc({"op": "site_open"})
    assert len(calls) == int(case == "review")
    job = c.ledger.get_job(jid)
    assert job["status"] == "blocked" and not job["native_receipt"] and not job["submit_attempts"]
    assert c.tick()["state"] == "round2"


def test_no_old_authorization_upgrade(tmp_path):
    run = Run(tmp_path / "v1")
    run.initialize()
    cfg = live_config(tmp_path)
    cfg["startup_authorization"] = {"state": "confirmed", "profile": "free-directory-v1"}
    write_json(run.local / "config.json", cfg)
    c = Campaign(run)
    assert not c.review and not c.brands["ExampleA"].policies.verification_ui


def test_no_review_after_submission_or_user_stop(tmp_path, monkeypatch):
    campaign, engine, page, jid, _ = setup_job(tmp_path, monkeypatch)
    job = campaign.ledger.get_job(jid)
    campaign.ledger.reserve_action(jid, batch_id=job["batch_id"], brand=job["brand"],
                                   actor="ego-ExampleA", action_kind="submit", idempotency_key="fixture")
    with pytest.raises(ValueError, match="状态"):
        vf.review(engine._session(job["batch_id"]), job, page, campaign.run, simulation=True)
    assert campaign.ledger.get_job(jid)["status"] == "outcome_unknown"


def test_worker_brief_and_simulation_do_not_trigger_desktop(tmp_path, monkeypatch):
    from authorization import EGO_FLOW
    from workers import Workers
    c, engine, page, jid, _ = setup_job(tmp_path, monkeypatch)
    briefs = {}
    worker = Workers(c)
    monkeypatch.setattr(worker, "start", briefs.__setitem__)
    worker.brand("ExampleA", "fixture")
    assert EGO_FLOW in briefs["brand-ExampleA"]
    job = c.ledger.get_job(jid)
    session = engine._session(job["batch_id"])
    monkeypatch.setattr(vf, "visual_review", lambda *a: pytest.fail("unexpected live desktop"))
    assert vf.review(session, job, page, c.run, simulation=True)["next"] == "desktop"
    assert vf.review(session, job, page, c.run, simulation=True)["reason"] == "simulation_no_desktop"
    job = c.ledger.get_job(jid)
    assert job["detail"]["av_interactions"] == 0 and job["detail"]["av_passed"] == 0

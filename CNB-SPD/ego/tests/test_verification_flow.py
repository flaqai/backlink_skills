from types import SimpleNamespace

import pytest

from brand import BrandGateway
from runtime import Run, Stopped, write_json
from test_workflow import candidate, live_config
from workflow import Campaign


def setup_job(tmp_path, monkeypatch):
    monkeypatch.setattr("workflow.assert_public_host", lambda host, port: host.endswith(".test"))
    cfg = live_config(tmp_path)
    cfg["cnb"]["brands"]["ExampleA"]["policies"]["allow_email_verification"] = True
    c = Campaign.initialize(Run(tmp_path / "run"), cfg, confirm_start=True)
    c.add_candidates([candidate("one", ["ExampleA"])], "fixture")
    batch = c.tick()["batch"]
    engine = BrandGateway(c, "ExampleA", None)
    session = engine._session(batch)
    job = c.ledger.claim_next_job(batch, "ExampleA", session.owner)
    session.page = SimpleNamespace(url="https://one.test/submit")
    session.current_job = job
    monkeypatch.setattr(session, "_close_managed_pages", lambda **kw: None)
    return c, engine, session, job["id"]


@pytest.mark.parametrize("op", ["site_finish", "auth_submit", "form_submit"])
def test_human_check_ends_only_this_site(tmp_path, monkeypatch, op):
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    assert c.ledger.get_batch(c.run.current())["verification_mode"] == "none"
    assert not c.brands["ExampleA"].policies.verification_ui
    def reply(request):
        if op == "auth_submit":
            return {"state": "verification_required", "captcha_visible": True}
        c.ledger.transition_job(jid, actor=session.owner, new_status="verification")
        session._retained_pages.add(id(session.page))
        return {"status": "verification", "submitted": False}
    monkeypatch.setattr(session, "dispatch_rpc", reply)
    out = gateway.dispatch_rpc({"op": op, "job_id": jid, "status": "verification"})
    assert out["finished"] and not out["submitted"] and out["status"] == "blocked"
    assert not session._retained_pages and session.current_job is None
    job = c.ledger.get_job(jid)
    assert job["submit_attempts"] == 0 and not job["native_receipt"]
    assert c.status()["batches"][0]["verification_unresolved"][0]["job_id"] == jid
    c.add_candidates([candidate("other", ["ExampleB"])], "fixture")
    second = c.tick()
    assert second["state"] == "round2" and second["reuse"] == 0 and second["reserve"] == 1


def test_pending_from_previous_version_is_not_reopened(tmp_path, monkeypatch):
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    c.ledger.transition_job(jid, actor=session.owner, new_status="verification")
    session.current_job = session.page = None
    assert gateway.dispatch_rpc({"op": "site_open"})["status"] == "blocked"
    assert c.tick()["state"] == "round2"


def test_login_email_confirmation_is_unaffected(tmp_path, monkeypatch):
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    assert c.brands["ExampleA"].policies.allow_email_verification
    reply = {"state": "verification_required", "captcha_visible": False}
    monkeypatch.setattr(session, "dispatch_rpc", lambda _: reply)
    assert gateway.dispatch_rpc({"op": "auth_submit", "job_id": jid}) == reply
    assert c.ledger.get_job(jid)["status"] == "in_progress"


def test_unknown_cannot_be_reclassified(tmp_path, monkeypatch):
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    c.ledger.reserve_action(jid, batch_id=c.run.current(), brand="ExampleA",
                            actor=session.owner, action_kind="submit", idempotency_key="fixture")
    with pytest.raises(ValueError):
        gateway.dispatch_rpc({"op": "site_finish", "job_id": jid, "status": "verification"})
    assert c.ledger.get_job(jid)["status"] == "outcome_unknown"


def test_old_config_does_not_enable_automation(tmp_path):
    run = Run(tmp_path / "old")
    run.initialize()
    cfg = live_config(tmp_path)
    cfg["startup_authorization"] = {"state": "confirmed", "profile": "free-directory-v1"}
    write_json(run.local / "config.json", cfg)
    assert not Campaign(run).brands["ExampleA"].policies.verification_ui


def test_stop_before_reporting(tmp_path, monkeypatch):
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    c.run.mark_stopped()
    with pytest.raises(Stopped):
        gateway.dispatch_rpc({"op": "site_finish", "job_id": jid, "status": "verification"})
    assert c.ledger.get_job(jid)["status"] == "in_progress"


def test_no_external_calls_on_human_check_or_stop(tmp_path, monkeypatch):
    import subprocess
    from driver import stop
    def unexpected(*a, **kw):
        pytest.fail("unexpected external process")
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    with monkeypatch.context() as p:
        p.setattr(subprocess, "Popen", unexpected)
        assert gateway.dispatch_rpc({"op": "site_finish", "job_id": jid, "status": "verification"})["finished"]
        p.setattr(c.run, "stop_browsers", lambda: [])
        assert stop(c)["stopped_confirmed"]


def test_dry_run_does_not_close_form(tmp_path, monkeypatch):
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    monkeypatch.setattr(session, "dispatch_rpc", lambda _: {"status": "verification", "submitted": False})
    result = gateway.dispatch_rpc({"op": "form_submit", "job_id": jid, "dry_run": True})
    assert not result.get("finished") and session.current_job["id"] == jid
    assert c.ledger.get_job(jid)["status"] == "in_progress"


def test_late_human_check_cannot_replace_receipt(tmp_path, monkeypatch):
    c, gateway, session, jid = setup_job(tmp_path, monkeypatch)
    c.ledger.transition_job(jid, actor=session.owner, new_status="submitted",
                            trusted_evidence=True, native_receipt=True)
    with pytest.raises(ValueError):
        gateway.dispatch_rpc({"op": "site_finish", "job_id": jid, "status": "verification"})
    assert c.status()["batches"][0]["confirmed"] == 1
    assert not c.status()["batches"][0]["verification_unresolved"]

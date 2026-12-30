import json
import runpy
import sys
import subprocess
from pathlib import Path

import pytest

from authorization import EGO_FLOW, StartConfirmationRequired
from driver import stop
from runtime import Run, Stopped, read_json, write_json
from workers import Workers
from workflow import Campaign


def config():
    return {
        "simulation": True, "sites_per_brand": 1,
        "ego": {
            "ExampleA": {"profile_id": "Test Profile A", "profile_name": "SPD-Ego-ExampleA"},
            "ExampleB": {"profile_id": "Test Profile B", "profile_name": "SPD-Ego-ExampleB"},
        },
        "cnb": {"brands": {
            "ExampleA": {"bitbrowser_seq": 101, "public": {"display_name": "Fixture M", "home_url": "https://brand-m.test/"}},
            "ExampleB": {"bitbrowser_seq": 102, "public": {"display_name": "Fixture O", "home_url": "https://brand-o.test/"}},
        }},
    }


def candidate(name, brands=None):
    row = {"entry_url": f"https://{name}.test/submit"}
    if brands:
        row["brands"] = brands
    return row


def finish_round(campaign, *, receipt=False):
    batch = campaign.run.current()
    for index, job in enumerate(campaign.ledger.list_jobs(batch)):
        if job["status"] != "queued":
            continue
        if receipt and index == 0:
            campaign.ledger.transition_job(
                job["id"], actor="fixture", new_status="submitted", native_receipt=True, trusted_evidence=True,
            )
        else:
            campaign.ledger.transition_job(job["id"], actor="fixture", new_status="blocked", detail_patch={"fixture": True})


@pytest.mark.parametrize("count", [4, 10])
def test_multibrand_reuse_one_confirmed_directory(tmp_path, count):
    names = [f"Brand{i}" for i in range(count)]
    settings = {
        "simulation": True,
        "sites_per_brand": 1,
        "ego": {b: {"profile_id": f"Test {b}", "profile_name": b} for b in names},
        "cnb": {"brands": {
            b: {"bitbrowser_seq": 101 + i,
                "public": {"display_name": b, "home_url": f"https://brand-{i}.test/"}}
            for i, b in enumerate(names)
        }},
    }
    campaign = Campaign.initialize(Run(tmp_path / "multibrand"), settings)
    campaign.add_candidates([candidate(f"directory-{i}") for i in range(count)], "fixture")
    batch = campaign.tick()["batch"]
    first = campaign.ledger.list_jobs(batch, round_num=1)
    assert len(first) == len({j["domain"] for j in first}) == count
    assert {j["brand"] for j in first} == set(names)

    finish_round(campaign, receipt=True)
    confirmed, = [j for j in campaign.ledger.list_jobs(batch) if j["native_receipt"]]
    transition = campaign.tick()
    assert transition["reuse"] == count - 1 and transition["reserve"] == 0
    second = campaign.ledger.list_jobs(batch, round_num=2)
    assert len(second) == count - 1
    assert {j["brand"] for j in second} == set(names) - {confirmed["brand"]}
    assert all(j["domain"] == confirmed["domain"] and
               j["detail"]["receipt_job"] == confirmed["id"] for j in second)
    assert campaign.status()["batches"][0]["confirmed"] == 1


def test_two_rounds_and_next_cycle(tmp_path):
    c = Campaign.initialize(Run(tmp_path / "loop"), config())
    assert c.tick()["state"] == "waiting_candidates"
    c.add_candidates([candidate("alpha", ["ExampleA", "ExampleB"]), candidate("bravo", ["ExampleB"])], "scout-1")
    assert c.tick()["state"] == "round1"
    first = c.run.current()
    assert len(c.ledger.list_jobs(first)) == 2
    c.add_candidates([candidate("charlie", ["ExampleA"]), candidate("delta", ["ExampleA"])], "scout-2")
    finish_round(c, receipt=True)
    transition = c.tick()
    assert transition["reuse"] == 1
    assert transition["reserve"] == 1
    rows = c.ledger.list_jobs(first, round_num=2)
    assert {j["detail"]["source"] for j in rows} == {"reuse", "reserve"}
    assert next(j for j in rows if j["detail"]["source"] == "reuse")["brand"] == "ExampleB"
    finish_round(c)
    assert c.tick()["state"] == "cycle_closed"
    assert c.tick()["state"] == "round1"
    assert c.run.current() != first
    assert len(c.ledger.list_jobs(c.run.current())) == 1


def test_no_receipt_falls_back_to_reserved_site(tmp_path):
    c = Campaign.initialize(Run(tmp_path / "fallback"), config())
    c.add_candidates([candidate("first", ["ExampleA"])], "scout-1")
    c.tick()
    c.add_candidates([candidate("reserve", ["ExampleA"])], "scout-2")
    finish_round(c)
    result = c.tick()
    assert result["reuse"] == 0 and result["reserve"] == 1
    assert c.ledger.list_jobs(c.run.current(), round_num=2)[0]["domain"] == "reserve.test"


def test_registration_gate_falls_back_and_assignment_does_not_limit_reuse(tmp_path):
    settings = config()
    settings["cnb"]["brands"]["ExampleB"]["secrets"] = {"login_email": "fixture-oc@example.test"}
    c = Campaign.initialize(Run(tmp_path / "handoff"), settings)
    c.add_candidates([
        {**candidate("account"), "eligible_brands": ["ExampleA", "ExampleB"], "assigned_brand": "ExampleA",
         "requires_registration_email": True},
        {**candidate("guest"), "eligible_brands": ["ExampleA", "ExampleB"], "assigned_brand": "ExampleA"},
    ], "scout-1")
    c.tick()
    batch = c.run.current()
    jobs = c.ledger.list_jobs(batch)
    assert [(j["domain"], j["brand"]) for j in jobs] == [("guest.test", "ExampleA")]
    assert not c.status()["brand_readiness"]["ExampleA"]["registration_email_available"]
    assert c.status()["brand_readiness"]["ExampleB"]["registration_email_available"]
    assert "fixture-oc@" not in str(c.status())
    finish_round(c, receipt=True)
    c.tick()
    jobs = c.ledger.list_jobs(batch, round_num=2)
    assert any(j["domain"] == "guest.test" and j["brand"] == "ExampleB" and j["detail"]["source"] == "reuse" for j in jobs)


def test_free_evidence_rejects_unrelated_source(tmp_path):
    c = Campaign.initialize(Run(tmp_path / "evidence"), config())
    with pytest.raises(ValueError, match="站方页面"):
        c.add_candidates([{
            **candidate("directory"), "free_evidence": {"url": "https://other.test/fees", "excerpt": "Free listing"},
        }], "scout-1")


def test_preflight_reuses_existing_brand_and_history_config_without_writing(tmp_path):
    settings = config()
    history = tmp_path / "previous.csv"
    history.write_text("domain,status\nexisting.test,awaiting_approval\n", encoding="utf-8")
    settings["history_csv"] = {"ExampleA": str(history)}
    initial = set(tmp_path.iterdir())
    assert set(Campaign.validate_setup(settings)) == set(settings["ego"])
    assert set(tmp_path.iterdir()) == initial
    history.write_text("website,status\nexisting.test,awaiting_approval\n", encoding="utf-8")
    with pytest.raises(ValueError, match="domain"):
        Campaign.validate_setup(settings)


def test_resume_partial_local_plan(tmp_path, monkeypatch):
    c = Campaign.initialize(Run(tmp_path / "persist"), config())
    c.add_candidates([candidate("first", ["ExampleA"]), candidate("second", ["ExampleB"])], "scout-1")
    original = c._insert

    def crash(batch, round_no, picks):
        original(batch, round_no, picks[:1])
        raise RuntimeError("simulated crash")

    with monkeypatch.context() as p:
        p.setattr(c, "_insert", crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            c.tick()
    assert c.tick()["state"] == "round1"
    assert len(c.ledger.list_jobs(c.run.current())) == 2


def test_stop_owned_process_and_preserve_outcome_unknown(tmp_path):
    c = Campaign.initialize(Run(tmp_path / "stopped"), config())
    c.add_candidates([candidate("send", ["ExampleA"])], "scout-1")
    c.tick()
    batch = c.run.current()
    job = c.ledger.claim_next_job(batch, "ExampleA", "test")
    c.ledger.reserve_action(
        job["id"], batch_id=batch, brand="ExampleA", actor="test", action_kind="submit", idempotency_key="fixture-reserve",
    )
    process = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)", "--run", str(c.run.path), "serve", "--brand", "ExampleA"],
        start_new_session=True,
    )
    try:
        c.run.register_process("ExampleA", process.pid)
        assert stop(c)["stopped_confirmed"]
        assert process.wait(timeout=3) == -15
        assert c.ledger.get_job(job["id"])["status"] == "outcome_unknown"
        with pytest.raises(Stopped):
            c.add_candidates([candidate("late")], "scout-2")
        with pytest.raises(Stopped):
            c.tick()
        assert stop(c)["stopped_confirmed"]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_simulation_rejects_external_candidate(tmp_path):
    c = Campaign.initialize(Run(tmp_path / "safe"), config())
    with pytest.raises(ValueError):
        c.add_candidates([{"entry_url": "https://example.com/submit"}], "scout-1")


def live_config(tmp_path):
    settings = config()
    settings["simulation"] = False
    history = tmp_path / "history.csv"
    history.write_text("domain,status\n", encoding="utf-8")
    settings["history_csv"] = dict.fromkeys(settings["ego"], str(history))
    for brand in settings["cnb"]["brands"].values():
        brand["policies"] = {
            "allow_login": False,
            "allow_register": False,
            "allow_email_verification": False,
            "allow_email_outreach": False,
            "verification_ui": True,
        }
    settings["cnb"]["brands"]["ExampleA"]["secrets"] = {
        "public_contact_email": "fixture-contact@example.test",
    }
    return settings


def test_live_start_checks_confirmation_and_reports_the_program_policy(tmp_path):
    settings = live_config(tmp_path)
    for row in settings["cnb"]["brands"].values():
        row["policies"] = {"verification_ui": True}  # inherit batch defaults
    run = Run(tmp_path / "live")
    entry = Path(__file__).resolve().parents[1] / "index.py"
    command = [sys.executable, "-B", str(entry)]
    preview = subprocess.run([*command, "authorization"], capture_output=True, text=True, check=True)
    policy = json.loads(preview.stdout)
    assert policy["state"] == "pending_confirmation"
    assert {"email_registration", "email_verification", "official_outreach", "directory_like", "directory_comment"} <= policy["allowed"].keys()
    assert "captcha" in policy["manual_only"]
    assert {"payment", "bind_card", "edit_official_site", "mandatory_backlink"} <= policy["blocked"].keys()

    # Copying the configuration of a previous run does not confirm a new one.
    settings["startup_authorization"] = {**policy, "state": "confirmed"}
    with pytest.raises(StartConfirmationRequired):
        Campaign.initialize(run, settings)
    assert not run.path.exists()
    path = tmp_path / "start.json"
    write_json(path, settings)
    preflight = subprocess.run(
        [
            sys.executable, "-B", "-c",
            "import index, json\n"
            "index.verify_profiles = lambda ego, **kwargs: dict.fromkeys(ego, True)\n"
            "print(json.dumps(index.main()))",
            "preflight", "--config", str(path),
        ],
        cwd=entry.parent, capture_output=True, text=True, check=True,
    )
    preview = json.loads(preflight.stdout)
    assert preview["ok"] and preview["authorization"] == policy
    assert preview["verification_mode"] == "none" and "verification_tools" not in preview
    assert preview["brands"]["ExampleA"]["contact_email_configured"]
    assert "fixture-contact@" not in preflight.stdout

    init = [*command, "--run", str(run.path), "init", "--config", str(path)]
    refused = subprocess.run(init, capture_output=True, text=True)
    assert refused.returncode == 2 and "--confirm-start" in refused.stderr
    assert not run.path.exists()

    started = subprocess.run([*init, "--confirm-start"], capture_output=True, text=True, check=True)
    reply = json.loads(started.stdout)
    assert reply["authorization"] == {**policy, "state": "confirmed"}
    readiness = reply["brand_readiness"]["ExampleA"]
    assert readiness["registration_authorized"] and readiness["contact_email_configured"]
    assert not readiness["registration_email_available"] and readiness["mailbox_access"] == "not_checked"
    assert "fixture-contact@" not in started.stdout
    persisted = read_json(run.local / "config.json")
    assert persisted["startup_authorization"] == reply["authorization"]
    assert persisted["cnb"]["brands"]["ExampleA"]["policies"]["allow_email_outreach"] is True
    assert read_json(path) == settings
    campaign = Campaign(run)
    assert campaign.status()["authorization"] == reply["authorization"]
    assert campaign.brands["ExampleA"].policies.model_dump() == {
        "allow_login": True,
        "allow_register": True,
        "allow_email_verification": True,
        "allow_email_outreach": True,
        "verification_ui": False,
    }


def test_worker_receives_the_confirmed_policy(tmp_path, monkeypatch):
    settings = live_config(tmp_path)
    settings["cnb"]["brands"]["ExampleA"].pop("policies")
    campaign = Campaign.initialize(Run(tmp_path / "worker"), settings, confirm_start=True)
    workers = Workers(campaign)
    briefs = {}
    monkeypatch.setattr(workers, "start", briefs.__setitem__)
    workers.brand("ExampleA", "fixture")
    brief = briefs["brand-ExampleA"]
    assert brief.count(EGO_FLOW) == 1
    assert "Ego 手册" in brief
    assert "verification_review" not in campaign.authorization["allowed"]
    for group in ("allowed", "manual_only", "blocked"):
        assert all(rule in brief for rule in campaign.authorization[group].values())


def test_project_goal_separate_from_vendor_guide(monkeypatch):
    main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "index.py"))["main"]
    monkeypatch.setattr(sys, "argv", ["index.py", "verification"])
    result = main()
    assert result == {"verification_mode": "none", "guide": EGO_FLOW}
    calls = []
    monkeypatch.setattr(sys, "argv", ["index.py", "guide"])
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append((cmd, kw)))
    assert main() is None
    assert calls[0][0] == ["ego-browser", "skill"]
    assert not calls[0][1].get("capture_output") and "stdout" not in calls[0][1]


def test_registration_candidate_uses_registration_readiness_only(tmp_path):
    settings = config()
    settings["cnb"]["brands"]["ExampleB"]["secrets"] = {"login_email": "fixture-login@example.test"}
    campaign = Campaign.initialize(Run(tmp_path / "registration"), settings)
    campaign.add_candidates([
        {**candidate("requires-account", ["ExampleB"]), "requires_registration_email": True},
    ], "scout")
    readiness = campaign.brand_readiness("ExampleB")
    assert not readiness["contact_email_configured"]
    assert not readiness["outreach_sender_configured"]
    assert campaign.authorization["state"] == "simulation"
    assert campaign.tick()["state"] == "round1"
    assert len(campaign.ledger.list_jobs(campaign.run.current(), brand="ExampleB")) == 1


def test_legacy_runtime_keeps_its_saved_permissions(tmp_path):
    settings = live_config(tmp_path)
    run = Run(tmp_path / "legacy")
    run.initialize()
    write_json(run.local / "config.json", settings)
    campaign = Campaign(run)
    assert campaign.status()["authorization"] == {"state": "legacy"}
    assert not campaign.brands["ExampleA"].policies.allow_register
    assert not campaign.brands["ExampleA"].policies.allow_email_outreach

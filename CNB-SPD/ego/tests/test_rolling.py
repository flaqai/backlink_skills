from types import SimpleNamespace
import pytest
from runtime import Run, Stopped, write_json
from test_workflow import config, candidate
from workflow import Campaign
from brand import BrandGateway
import rolling


def start(tmp_path, **kw):
    return Campaign.initialize(Run(tmp_path / "stream"), dict(config(), dispatch_mode="rolling", **kw))


def test_reuse_after_late_receipt_is_idempotent(tmp_path):
    c = start(tmp_path, target_confirmed_receipts_per_brand=1)
    c.add_candidates([dict(candidate("alpha"), assigned_brand="ExampleA")], "fixture")
    batch=c.tick()["batch"]
    job=c.ledger.claim_next_job(batch,"ExampleA","owner")
    c.ledger.transition_job(job["id"], actor="owner", new_status="outcome_unknown",submit_attempts=1)
    assert not c.tick()["active"]
    assert not c.status()["rolling"]["reuse_candidates"]
    c.ledger.transition_job(job["id"], actor="owner", new_status="submitted",
                            native_receipt=True, trusted_evidence=True)
    assert c.tick()["active"] == ["ExampleB"]
    c=Campaign(c.run)
    c.tick()
    second,=c.ledger.list_jobs(batch,round_num=2)
    assert second["brand"]=="ExampleB" and second["detail"]["receipt_job"]==job["id"]
    c.ledger.transition_job(second["id"], actor="fixture", new_status="submitted",
                            native_receipt=True,trusted_evidence=True)
    assert c.tick()["state"]=="goal_reached"
    assert len(c.ledger.list_checks(batch))>0


def test_stalled_brand_cannot_block_refill_or_steal_other_work(tmp_path):
    c=start(tmp_path)
    c.add_candidates([candidate("first",["ExampleA"])],"fixture")
    batch=c.tick()["batch"]
    for i in range(4):
        c.add_candidates([candidate(f"site{i}")],"fixture")
        state=c.tick()
        assert state["active"]==["ExampleA","ExampleB"]
        job=c.ledger.claim_next_job(batch,"ExampleB","B")
        c.ledger.transition_job(job["id"],actor="B",new_status="blocked")
    assert len(c.ledger.list_jobs(batch,brand="ExampleA"))==1
    assert len(c.ledger.list_batches())==1
    c.run.mark_stopped()
    with pytest.raises(Stopped):
        c.tick()


def test_disconnect_before_claim(tmp_path):
    c=start(tmp_path)
    c.add_candidates([candidate("alpha",["ExampleA"])],"fixture")
    batch=c.tick()["batch"]
    lost=SimpleNamespace(browser=SimpleNamespace(is_connected=lambda:False))
    gateway=BrandGateway(c,"ExampleA",lost)
    assert gateway.dispatch_rpc({"op":"site_open"})["state"]=="brand_paused"
    first,=c.ledger.list_jobs(batch)
    assert first["status"]=="queued" and first["submit_attempts"]==0
    c.add_candidates([candidate("bravo")],"fixture")
    assert c.tick()["active"]==["ExampleB"]
    assert c.status()["rolling"]["offline"]=={"ExampleA":"browser_disconnected"}


def test_no_repeat_when_root_is_blocked_or_already_used(tmp_path):
    c=start(tmp_path)
    c.ledger.add_history("ExampleB","alpha.test",route="fixture")
    assert c.add_candidates([candidate("alpha"),candidate("alpha")],"fixture")==1
    assert c.intake_skipped=={"in_pool":1}
    batch=c.tick()["batch"]
    first,=c.ledger.list_jobs(batch)
    c.ledger.transition_job(first["id"],actor="fixture",new_status="submitted",native_receipt=True,trusted_evidence=True)
    assert c.tick()["active"]==[]
    assert len(c.ledger.list_jobs(batch))==1


def test_history_routes_explicit_and_never_copy_old_results(tmp_path):
    old=start(tmp_path)
    old.add_candidates([dict(candidate("alpha"), assigned_brand="ExampleA")],"fixture")
    batch=old.tick()["batch"]
    first,=old.ledger.list_jobs(batch)
    old.ledger.transition_job(first["id"],actor="fixture",new_status="submitted",native_receipt=True,trusted_evidence=True)
    old.run.mark_stopped()
    write_json(old.run.local/"stop-result.json",{"stopped_confirmed":True})
    new=start(tmp_path/"new")
    new.config["new_only"]=True
    with pytest.raises(ValueError):
        rolling.import_routes(new,old)
    new.config["new_only"]=False
    assert rolling.import_routes(new,old)["imported"]==1
    assert rolling.import_routes(new,old)["imported"]==0
    assert new.tick()["active"]==["ExampleB"]
    second,=new.ledger.list_jobs(new.run.current())
    assert second["brand"]=="ExampleB" and second["detail"]["source"]=="prior_receipt"
    assert not second["native_receipt"] and second["submit_attempts"]==0


def test_real_browser_loopback_delayed(monkeypatch,tmp_path):
    """Exercise the CNB gateway without a live Ego profile or external requests."""
    from contextlib import contextmanager
    from playwright.sync_api import sync_playwright
    import test_mock_site as fixture
    import os
    shell = os.environ.get("CNB_LOOPBACK_CHROMIUM")
    if not shell:
        pytest.skip("set CNB_LOOPBACK_CHROMIUM to test the local form with a headless browser")

    @contextmanager
    def isolated(*args, **kwargs):
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True, executable_path=shell)
            context=browser.new_context()
            context.route("**/*", lambda route:route.continue_() if route.request.url.startswith("http://127.0.0.1:") else route.abort())
            context.new_page()
            yield context, {}
            browser.close()

    monkeypatch.setattr(fixture,"connect_ego", isolated)
    monkeypatch.setattr(fixture,"release_ego", lambda *a,**k:None)
    monkeypatch.setattr(fixture,"config",lambda:dict(config(),dispatch_mode="rolling"))
    fixture.test_cnb_submit_and_readback_on_ego(tmp_path,monkeypatch,"readback")


def test_driver_keeps_running_if_one_child_dies(tmp_path, monkeypatch):
    import driver
    c=start(tmp_path)
    c.add_candidates([candidate("a",["ExampleA"]),candidate("b",["ExampleB"])],"fixture")
    launches=[]
    def fake_spawn(campaign, brand=None):
        launches.append(brand)
        return SimpleNamespace(poll=lambda:1 if brand=="ExampleA" else None,wait=lambda timeout:0)
    monkeypatch.setattr(driver,"browser_process",fake_spawn)
    calls=[]
    def clock(_):
        calls.append(1)
        if len(calls)==2:
            assert rolling.offline(c)=={"ExampleA":"browser_service_exited"}
            assert c.tick()["active"]==["ExampleB"]
            c.run.mark_stopped()
        assert len(calls)<=2
    monkeypatch.setattr(driver.time,"sleep",clock)
    assert driver.coordinate(c)["stopped_confirmed"]
    assert launches==[None,"ExampleA","ExampleB"]


def test_post_stop_separates_unclaimed_from_unknown(tmp_path,monkeypatch):
    from test_workflow import live_config
    import driver
    cfg=live_config(tmp_path)
    cfg.update(dispatch_mode="rolling",history_dir=str(tmp_path/"library"))
    monkeypatch.setattr("workflow.assert_public_host",lambda *a:None)
    c=Campaign.initialize(Run(tmp_path/"first"),cfg,confirm_start=True)
    rows=[candidate("first",["ExampleA"]),candidate("second",["ExampleB"])]
    c.add_candidates(rows,"test")
    batch=c.tick()["batch"]
    j=c.ledger.claim_next_job(batch,"ExampleA","owner")
    c.ledger.transition_job(j["id"],actor="owner",new_status="outcome_unknown",submit_attempts=1)
    assert driver.stop(c)["stopped_confirmed"]
    other=Campaign.initialize(Run(tmp_path/"other"),cfg,confirm_start=True)
    assert other.ledger.has_history("ExampleA","first.test")
    assert not other.ledger.has_history("ExampleB","second.test")
    cfg.update(new_only=True,exclude_csv=[cfg["history_csv"]["ExampleA"]],sources=[{"brief":"x"}])
    strict=Campaign.initialize(Run(tmp_path/"strict"),cfg,confirm_start=True)
    assert strict.add_candidates(rows,"test")==0


def test_need_counts_inflight_and_shared_only_once(tmp_path):
    c=start(tmp_path,sites_per_brand=2,target_confirmed_receipts_per_brand=2)
    c.add_candidates([candidate("a",["ExampleA"]),candidate("b",["ExampleB"]),candidate("shared")],"scout-1")
    state=c.tick()
    assert sum(state["stock"].values())==3
    assert sum(state["gaps"].values())==1
    c.add_candidates([candidate("second")],"scout-2")
    assert c.tick()["need"]==[]


def test_carry_unused_separate_from_old_actions(tmp_path):
    import driver
    old=start(tmp_path)
    def lead(name):
        return dict(candidate(name, ["ExampleA"]),free_evidence={"url":f"https://{name}.test/", "excerpt":"Free"})
    old.add_candidates([lead("lead1"),lead("lead2")],"scout-1")
    j,=old.ledger.list_jobs(old.tick()["batch"])
    old.ledger.transition_job(j["id"],actor="fixture",new_status="outcome_unknown",submit_attempts=1)
    driver.stop(old)
    new=start(tmp_path/"new")
    rolling.protect_actions(new,old)
    assert new.ledger.has_history("ExampleA",j["domain"])
    assert rolling.import_routes(new,old,carry=True)["backlog"]==1
    assert rolling.import_routes(new,old,carry=True)["backlog"]==0
    assert new.tick()["need"]==["ExampleB"]
    assert rolling.report(new,None)["intake"]=={"backlog":1}
    summary=rolling.report(new,driver.stop(new))
    assert summary["stopped_confirmed"] and not summary["goal_met"]


def test_no_scout_when_supplied(tmp_path,monkeypatch):
    import driver
    c=start(tmp_path,sources=[{"fixture":"test"}])
    c.add_candidates([candidate("one"),candidate("two")],"fixture")
    monkeypatch.setattr(driver.Workers,"scouts",lambda *_a,**_k:pytest.fail("unneeded scout"))
    monkeypatch.setattr(driver,"browser_process",lambda *a:None)
    monkeypatch.setattr(driver.time,"sleep",lambda *_:c.run.mark_stopped())
    assert driver.coordinate(c,use_orca=True)["stopped_confirmed"]


def test_one_command_uses_new_run_only(tmp_path,monkeypatch):
    from test_workflow import live_config
    import driver, importlib.util
    from runtime import HERE
    spec=importlib.util.spec_from_file_location("ego_entry", HERE/"index.py")
    index=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(index)
    cfg=live_config(tmp_path)
    path=tmp_path/"base.json"
    write_json(path,cfg)
    args=SimpleNamespace(config=str(path),goal=5,confirm_start=False,previous=[],reserve=None)
    run=Run(tmp_path/"test")
    monkeypatch.setattr(index,"busy_profiles",lambda _:[])
    monkeypatch.setattr(index,"verify_profiles",lambda *a,**kw:{})
    with pytest.raises(index.PreparationError,match="确认"):
        index.launch_rolling(run,args)
    args.confirm_start=True
    args.reserve=tmp_path/"supply.json"
    write_json(args.reserve,[dict(candidate("unused"),eligible_brands=["ExampleA"])])
    monkeypatch.setattr("workflow.assert_public_host",lambda *a:None)
    with pytest.raises(index.PreparationError,match="档案"):
        index.launch_rolling(run,args)
    assert not run.local.exists()
    monkeypatch.setattr(index,"verify_profiles",lambda bindings,**kw:dict.fromkeys(bindings,True))
    def local(c,use_orca):
        assert use_orca and c.goal==5 and c.rolling
        driver.stop(c)
    monkeypatch.setattr(index,"coordinate",local)
    result=index.launch_rolling(run,args)
    assert result["stopped_confirmed"] and not result["goal_met"]
    assert result["intake"]=={"reserve_list":1} and result["attempts"]==0
    assert index.read_json(run.path/"report.json")==result
    assert index.read_json(path)==cfg
    with pytest.raises(index.PreparationError,match="空目录"):
        index.launch_rolling(run,args)

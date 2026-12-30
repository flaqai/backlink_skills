"""Synthetic brands only. No browser or outbound requests."""
import json
from pathlib import Path
import subprocess

import pytest

import driver
from brand import BrandGateway
from runtime import Run
from test_workflow import candidate, config, finish_round, live_config
from workflow import Campaign
from workers import Workers

GOAL = "target_confirmed_receipts_per_brand"
TARGETS = {"ExampleA": "https://brand-m.test/new", "ExampleB": "https://brand-o.test/model/new/"}


def test_new_only_cross_brand_and_stop(tmp_path, monkeypatch):
    old = tmp_path / "excluded.csv"
    old.write_text("url,source\nhttps://www.old.test/list,archive\n")
    history = tmp_path / "prior.csv"
    history.write_text("domain\nknown.test\n")
    cfg = dict(config(), sites_per_brand=25, new_only=True, exclude_csv=[str(old)],
               history_csv={"ExampleA": str(history)}, target_urls=TARGETS,
               sources=[{"brief":"discover"}], **{GOAL:1})
    c = Campaign.initialize(Run(tmp_path / "run"), cfg)
    assert c.add_candidates([candidate("www.old"), candidate("sub.known"), candidate("fresh", None)], "scout-1") == 1
    bid = c.tick()["batch"]
    first, = c.ledger.list_jobs(bid)
    assert first["target_url"] == TARGETS[first["brand"]]
    finish_round(c, receipt=True)
    c = Campaign(c.run)
    c.add_candidates([candidate("reserve")], "scout-1")
    assert c.tick()["reuse"] == 1
    second, = c.ledger.list_jobs(bid, round_num=2)
    assert second["brand"] != first["brand"] and second["target_url"] == TARGETS[second["brand"]]
    assert second["detail"]["receipt_job"] == first["id"]
    c.ledger.transition_job(second["id"], actor="fixture", new_status="awaiting_approval",
                            native_receipt=True, trusted_evidence=True)
    assert c.status()["goal_met"]
    monkeypatch.setattr(driver, "browser_process", lambda *args: None)
    assert driver.coordinate(c, cycles=1, tick_interval=0)["stopped_confirmed"]
    assert c.status()["last_stage"]["state"] == "goal_reached"
    assert len(c.ledger.list_jobs(bid)) == 2


def test_unknown_never_counts_and_replacement_does_not_repeat(tmp_path):
    cfg = {**config(), GOAL:1}
    c = Campaign.initialize(Run(tmp_path / "next"), cfg)
    c.add_candidates([candidate("x", ["ExampleA"]),candidate("y", ["ExampleB"])], "demo")
    batch = c.tick()["batch"]
    a, = c.ledger.list_jobs(batch, brand="ExampleA")
    c.ledger.transition_job(a["id"], actor="fixture", new_status="outcome_unknown")
    finish_round(c)
    c.tick()
    c.tick()
    c.add_candidates([candidate("sub.x", ["ExampleA"]),candidate("new", ["ExampleA"])],"demo")
    nxt = c.tick()["batch"]
    replacement, = c.ledger.list_jobs(nxt)
    assert replacement["domain"] == "new.test"
    assert c.status()["progress"]["ExampleA"]["remaining"] == 1
    c.ledger.transition_job(a["id"], actor="fixture", new_status="submitted", native_receipt=True, trusted_evidence=True)
    gateway = BrandGateway(c, "ExampleA", None)
    assert gateway.dispatch_rpc({"op":"site_open"})["state"] == "brand_goal_reached"
    assert c.ledger.get_job(replacement["id"])["status"] == "skipped"
    assert not c.status()["goal_met"]


@pytest.mark.parametrize("bad", [{GOAL:0},{GOAL:True},{"target_urls":{"ExampleA":TARGETS["ExampleA"]}},
                                 {"target_urls":dict.fromkeys(TARGETS,"https://brand-m.test.evil.test/")},
                                 {"new_only":True}, {"sources":[{"brief":" "}]},
                                 {"target_urls":{**TARGETS,"ExampleA":"https://user@brand-m.test/a"}}])
def test_bad_setup_does_not_create_ledger(tmp_path,bad):
    run = Run(tmp_path / "bad")
    with pytest.raises(ValueError):
        Campaign.initialize(run, {**config(), **bad})
    assert not run.path.exists()


def test_ego_entry_and_legacy_guard():
    cmd = str(Path(__file__).resolve().parents[2]/"spd")
    result = subprocess.run([cmd,"authorization"],capture_output=True,text=True,check=True)
    assert json.loads(result.stdout)["state"] == "pending_confirmation"
    for args in [["doctor"],["batch","create"],["recon","import"]]:
        r = subprocess.run([cmd,*args],capture_output=True,text=True)
        assert r.returncode and "Ego" in r.stderr


def test_no_silent_source_or_profile_fallback(tmp_path,monkeypatch):
    c = Campaign.initialize(Run(tmp_path / "run"), live_config(tmp_path), confirm_start=True)
    monkeypatch.setattr(driver, "browser_process",lambda *a: pytest.fail("unexpected browser"))
    monkeypatch.setattr(Workers, "scouts",lambda *a: pytest.fail("unexpected worker"))
    with pytest.raises(ValueError, match="sources"):
        driver.coordinate(c,use_orca=True)
    c.config["sources"] = [{"brief":"new"}]
    monkeypatch.setattr(driver,"verify_profiles",lambda bindings,**kw: dict.fromkeys(bindings, False))
    with pytest.raises(ValueError, match="Ego"):
        driver.coordinate(c,use_orca=True)
    assert not c.run.stop_file.exists()


def test_four_brands_fifty_receipts_each(tmp_path):
    brands = ["BrandA", "BrandB", "BrandC", "BrandD"]
    cfg = {"simulation":True, GOAL:50, "sites_per_brand":25,
           "ego":{b:{"profile_id":b,"profile_name":b} for b in brands},
           "cnb":{"brands":{b:{"bitbrowser_seq":i+1,"public":{
               "display_name":b, "home_url":f"https://{b.lower()}.test/"}} for i,b in enumerate(brands)}},
           "target_urls":{b:f"https://{b.lower()}.test/current/" for b in brands}}
    c = Campaign.initialize(Run(tmp_path / "four"), cfg)
    c.add_candidates([candidate(f"site{i}") for i in range(240)],"scout")
    seen = set()
    for i in range(15):
        state = c.tick()
        if state["state"] == "goal_reached":
            break
        if state["state"] == "cycle_closed":
            continue
        assert state["state"] in ("round1", "round2")
        for job in c.ledger.list_jobs(state["batch"],status="queued"):
            assert job["target_url"] == cfg["target_urls"][job["brand"]]
            pair = job["brand"],job["domain"]
            assert pair not in seen
            seen.add(pair)
            # Only A succeeds immediately. Others need second-round reuse and later cycles.
            accept = i > 0 or job["brand"] == "BrandA"
            c.ledger.transition_job(job["id"],actor="test",new_status="submitted" if accept else "blocked",
                                    native_receipt=accept,trusted_evidence=accept)
    assert state["state"] == "goal_reached"
    assert c.status()["progress"] == {b:{"confirmed":50,"remaining":0} for b in brands}
    assert len(seen) == 275


def test_cli_batch_preview_without_bitbrowser(tmp_path):
    cfg = config()
    cfg["target_urls"] = TARGETS
    cfg[GOAL] = 50
    for row in cfg["cnb"]["brands"].values():
        del row["bitbrowser_seq"]
        row["public"]["target_pages"] = [row["public"]["home_url"] + "obsolete/"]
    path = tmp_path / "safe.json"
    path.write_text(json.dumps(cfg))
    cmd = str(Path(__file__).resolve().parents[2]/"spd")
    def call(*args):
        return json.loads(subprocess.run([cmd, *args], capture_output=True, text=True, check=True).stdout)
    preview = call("preflight","--config", str(path))
    assert preview["browser"] == "ego" and preview["simulation"] and preview[GOAL] == 50
    assert preview["brands"]["ExampleA"]["ego_profile_matches"] is None
    run = tmp_path / "fixture"
    init = call("--run",str(run),"init","--config",str(path))
    status = call("--run",str(run),"status")
    assert preview["target_urls"] == init["target_urls"] == status["target_urls"] == TARGETS
    assert json.loads(path.read_text()) == cfg
    assert call("--run",str(run),"stop")["stopped_confirmed"]


def test_partial_late_receipt_and_non_native_success(tmp_path):
    cfg = {**config(), GOAL:2,"sites_per_brand":3}
    c = Campaign.initialize(Run(tmp_path / "late"), cfg)
    c.add_candidates([candidate(f"site{i}",["ExampleA"]) for i in range(8)],"demo")
    first = c.tick()["batch"]
    a,b = c.ledger.list_jobs(first)
    c.ledger.transition_job(a["id"],actor="fixture",new_status="outcome_unknown")
    c.ledger.transition_job(b["id"],actor="fixture",new_status="submitted",trusted_evidence=True)
    assert c.progress()["ExampleA"]["confirmed"] == 0
    c.tick()
    assert len(c.ledger.list_jobs(first,round_num=2)) == 2
    c.ledger.transition_job(a["id"],actor="fixture",new_status="submitted",native_receipt=True,trusted_evidence=True)
    one,two = c.ledger.list_jobs(first,round_num=2)
    c.ledger.transition_job(one["id"],actor="fixture",new_status="submitted",native_receipt=True,trusted_evidence=True)
    c.ledger.transition_job(two["id"],actor="fixture",new_status="in_progress")
    reply = BrandGateway(c, "ExampleA", None).dispatch_rpc({"op":"form_submit","job_id":two["id"]})
    assert reply["state"] == "brand_goal_reached"
    assert c.ledger.get_job(two["id"])["status"] == "skipped"


def test_preview_cannot_launch_scouts(tmp_path, monkeypatch):
    example = Path(__file__).resolve().parents[1] / "本批配置.json.example"
    c = Campaign.initialize(Run(tmp_path / "preview"), json.loads(example.read_text()))
    monkeypatch.setattr(driver, "browser_process", lambda *a: pytest.fail("unexpected browser"))
    with pytest.raises(ValueError, match="fixture"):
        driver.coordinate(c, use_orca=True)


def test_preflight_missing_instance_is_not_a_profile_mismatch(tmp_path):
    import os
    root = Path(__file__).resolve().parents[2]
    settings = live_config(tmp_path)
    history = Path(settings["history_csv"]["ExampleA"])
    history.write_text("domain\nold.test\n")
    settings.update(new_only=True, exclude_csv=[str(history)], sources=[{"brief":"test"}])
    path = tmp_path / "cfg.json"
    path.write_text(json.dumps(settings))
    env = {k:v for k,v in os.environ.items() if not k.startswith("CNB_EGO_")}
    env["HOME"] = str(tmp_path)
    result = subprocess.run([str(root/"spd"),"preflight","--config",str(path)],
                            env=env,text=True,capture_output=True)
    assert result.returncode == 2
    reply = json.loads(result.stdout)
    assert not reply["ok"] and "CNB_EGO_APP" in reply["ego_connection_error"]
    assert reply["brands"]["ExampleA"]["available_assets"] == {"logo":None,"screenshot":None}
    assert reply["history_coverage"] == "not_verified"
    assert reply["excluded_root_domains"] == 1
    assert all(b["history_domains"] == 1 and b["ego_profile_matches"] is None
               for b in reply["brands"].values())


def test_inventory_errors_are_not_profile_mismatches(monkeypatch):
    from ego import EgoUnavailable, verify_profiles
    cmd = "fixture-probe"
    output = subprocess.CompletedProcess([],0,'CNB_EGO_PROFILES=[["Test Profile A","SPD-Ego-ExampleA"]]')
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: output)
    assert verify_profiles(config()["ego"], ego_cli=cmd) == {"ExampleA":True, "ExampleB":False}
    for text in ("", "CNB_EGO_PROFILES=broken", 'CNB_EGO_PROFILES=[["x","1"],["x","2"]]'):
        output.stdout = text
        with pytest.raises(EgoUnavailable):
            verify_profiles(config()["ego"], ego_cli=cmd)


def test_uploads_staged_per_brand_in_cnb_run(tmp_path):
    from modules.paths import validate_upload_path
    a = tmp_path / "a.png"
    b = tmp_path / "b.jpg"
    a.write_bytes(b"\x89PNG\r\n\x1a\nbrand-a")
    b.write_bytes(b"\xff\xd8\xffbrand-b")
    other = tmp_path / "other.png"
    other.write_text("not an image")
    cfg = dict(config(), asset_files={
        "ExampleA":{"logo":str(a),"screenshot":str(other)},
        "ExampleB":{"screenshot":str(b),"logo":str(tmp_path/"missing.png")}})
    c = Campaign.initialize(Run(tmp_path/"run"),cfg)
    assert c.brand_readiness("ExampleA")["available_assets"] == {"logo":"logo.png","screenshot":None}
    assert c.brand_readiness("ExampleB")["available_assets"] == {"logo":None,"screenshot":"screenshot.jpg"}
    assert "asset_files" not in c.config
    for brand,source,filename in [("ExampleA",a,"logo.png"),("ExampleB",b,"screenshot.jpg")]:
        file = validate_upload_path(filename,"assets/"+brand.lower(),brand_name=brand,base=c.run.path)
        assert file.read_bytes() == source.read_bytes()
    with pytest.raises(ValueError):
        validate_upload_path("assets/examplea/logo.png","assets/exampleb",brand_name="ExampleB",base=c.run.path)

"""Offline: fake Orca, fake named instance and in-memory public HTML."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from runtime import Run, Stopped, read_json, write_json
from test_workflow import live_config, candidate
from workflow import Campaign
from workers import Workers
from preparation import PreparationError
from instance import EgoUnavailable
from ego import _config
import driver
import scout

BINDING = {"profile_id":"Profile 9","profile_name":"SPD-Ego-Scout"}


@pytest.fixture
def setup(tmp_path,monkeypatch):
    cfg = dict(live_config(tmp_path),sources=[{"brief":"public"}]*3,ego_device="fixture",
               scout_binding=BINDING)
    c = Campaign.initialize(Run(tmp_path/"run"),cfg,confirm_start=True)
    scout.publish_route(c,{"@scout":True})
    write_json(c.run.local/"orca.json",{"roles":{f"scout-{i}":{} for i in range(1,4)}})
    monkeypatch.setattr(scout,"check_device",lambda *_:None)
    monkeypatch.setattr(driver,"check_device",lambda *_:None)
    monkeypatch.setattr(scout,"settings",lambda:"named")
    monkeypatch.setattr(scout,"assert_public_host",lambda host,_: host=="public.test" or pytest.fail("wrong host"))
    monkeypatch.setattr(scout,"_call",lambda *_a,**_kw:pytest.fail("unexpected Ego"))
    monkeypatch.setattr(Workers,"stop",lambda *_:[])
    monkeypatch.setattr(driver,"release_ego",lambda *_a,**_kw:pytest.fail("unexpected live release"))
    return c


def test_scout_policy_and_instructions(setup,monkeypatch):
    c=setup
    assert "secrets" not in (c.run.local/"scout-route.json").read_text()
    briefs={}
    w=Workers(c)
    monkeypatch.setattr(w,"start",briefs.__setitem__)
    w.scouts("fixture")
    assert len(briefs)==3
    for role,brief in briefs.items():
        assert "fixture scout-read --source "+role in brief
        assert "Default" in brief and "禁止直接操作浏览器" in brief
    with pytest.raises(PreparationError):
        scout.publish_route(c,{"@scout":False})


@pytest.mark.parametrize("html",["<p>Free directory submissions available</p><a href='/submit'>Submit</a>",
                                  "<script src='bundle'></script><form><input name='title'></form>",
                                  "<script src='bundle'></script><div class='g-recaptcha'></div>"])
def test_static_or_challenge_no_browser(setup,monkeypatch,html):
    async def fetch(url,run):
        return url,html
    monkeypatch.setattr(scout,"fetch",fetch)
    assert scout.read(setup.run,"scout-1","https://public.test/")["via"]=="public"


def test_public_only_without_profile(setup,monkeypatch):
    setup.config.pop("scout_binding")
    scout.publish_route(setup,{})
    async def fetch(url,run):
        return url,"<script src='app.js'></script>"
    monkeypatch.setattr(scout,"fetch",fetch)
    assert scout.read(setup.run,"scout-2","https://public.test/")["via"]=="public"


def test_profile_is_shared_but_spaces_are_not(setup,monkeypatch):
    async def fetch(url,run):
        return url,"<script src='bundle'></script>"
    seen={}
    def render(target,op,**q):
        assert target=="named" and op=="scout_read" and q["profile"]=="Profile 9"
        if q["name"] in seen:
            assert q["spaceId"]==seen[q["name"]]
        else:
            assert not q.get("spaceId")
            seen[q["name"]]=len(seen)+1
        return dict(spaceId=seen[q["name"]],profileId=q["profile"],name=q["name"],text="Free",links=[])
    monkeypatch.setattr(scout,"fetch",fetch)
    monkeypatch.setattr(scout,"_call",render)
    for i in (1,2,3,1):
        assert scout.read(setup.run,f"scout-{i}","https://public.test/")["via"]=="scout_ego"
    assert len(seen)==3
    released=[]
    monkeypatch.setattr(driver,"release_ego",lambda run,role,*a,**kw:released.append(role))
    assert driver.stop(setup)["stopped_confirmed"]
    assert sorted(released)==["@scout-1","@scout-2","@scout-3"]
    with pytest.raises(Stopped):
        scout.read(setup.run,"scout-1","https://public.test/")


@pytest.mark.parametrize("role,url",[("scout-4","https://public.test"),("brand-A","https://public.test"),
    ("scout-1","http://public.test"),("scout-1","https://user@public.test"),("scout-1","https://public.test/?key=test")])
def test_reject_out_of_scope(setup,role,url):
    with pytest.raises(PreparationError):
        scout.read(setup.run,role,url)


def test_lost_ack_does_not_create_another_space(setup,monkeypatch):
    async def fetch(url,run):
        return url,"<script src='bundle'></script>"
    attempts=[]
    def fail(*a,**kw):
        attempts.append(1)
        raise EgoUnavailable("no acknowledge")
    monkeypatch.setattr(scout,"fetch",fetch)
    monkeypatch.setattr(scout,"_call",fail)
    for expected in [EgoUnavailable,PreparationError]:
        with pytest.raises(expected):
            scout.read(setup.run,"scout-1","https://public.test/")
    assert len(attempts)==1
    monkeypatch.setattr(driver,"release_ego",scout_release)
    result=driver.stop(setup)
    assert not result["stopped_confirmed"] and result["space_pending"]==["@scout-1"]


def scout_release(run,role,binding,**kw):
    if not read_json(run.local/f"space-{role}.json").get("spaceId"):
        raise RuntimeError("unverified")


def test_stop_interleaved_with_public_read(setup,monkeypatch):
    async def fetch(url,run):
        result=driver.stop(setup)
        assert result["space_pending"]==["scout-1"] and not result["stopped_confirmed"]
        return url,"<script></script>"
    monkeypatch.setattr(scout,"fetch",fetch)
    with pytest.raises(Stopped):
        scout.read(setup.run,"scout-1","https://public.test/")
    assert driver.stop(setup)["stopped_confirmed"]


def test_stop_preserves_unknown_and_requires_release_evidence(setup,monkeypatch):
    c=setup
    monkeypatch.setattr("workflow.assert_public_host",lambda *a:None)
    c.add_candidates([candidate("directory",["ExampleA"])],"fixture")
    batch=c.tick()["batch"]
    job,=c.ledger.list_jobs(batch)
    c.ledger.transition_job(job["id"],actor="fixture",new_status="outcome_unknown",trusted_evidence=True)
    write_json(c.run.local/"space-ExampleA.json",{"spaceId":1})
    def release(*a,**kw):
        assert kw["preserve"]
        raise RuntimeError("still open")
    monkeypatch.setattr(driver,"release_ego",release)
    r=driver.stop(c)
    assert not r["stopped_confirmed"] and r["space_pending"]==["ExampleA"]


@pytest.mark.skipif(not shutil.which("node"),reason="optional JS fixture")
def test_native_space_scope_without_browser(setup):
    root=Path(__file__).parents[1]
    q=_config(setup.run,"@scout-1",BINDING)
    q["url"]="https://public.test/"
    fixture="""
    const q=CONFIG;
    const profiles=async()=>[{id:"Profile 9",name:"SPD-Ego-Scout"}];
    let spaces=[],visits=0,kept=0;
    const listTaskSpaces=async()=>spaces;
    const task={spaceId:17, tabs:async()=>[{label:'p1',openedBy:'agent'}],
      finish:async()=>{spaces=[];kept++},page:()=>({
        goto:async()=>{visits++},url:async()=>q.url,evaluate:async()=>({text:'FREE',links:[]})})};
    const createTaskSpace=async(name,args)=>{
      if(args.profileId!=='Profile 9'||spaces.length) throw Error('wrong profile');
      spaces.push({id:17,ownership:'agent',profileId:args.profileId,profileName:q.profileName,name});return task;
    };
    const useTaskSpace=async id=>{if(id!==17) throw Error('wrong space');return task};
    async function read(){READ}
    async function cleanup(config){CLEAN}
    q.profile="Default";await read();if(spaces.length)throw Error("Default used");
    q.profile="Profile 9";await read();q.spaceId=17;await read();
    spaces[0].ownership='user';await read();
    if(visits!==2)throw Error('wrong number of visits');
    await cleanup({...q,cleanup:true}).then(()=>{throw Error('closed user space')},()=>{});
    spaces[0].ownership='agent';
    await cleanup({...q,cleanup:true,preserve:true}).then(()=>{throw Error('closed uncertain')},()=>{});
    await cleanup({...q,cleanup:true});
    if(kept!==1||spaces.length)throw Error('cleanup');
    """.replace("CONFIG",json.dumps(q)).replace("READ",(root/"scout-read.mjs").read_text()).replace("CLEAN",(root/"ego-relay.mjs").read_text())
    result=subprocess.run(["node","--input-type=module"],input=fixture,text=True,capture_output=True,timeout=5)
    assert result.returncode==0,result.stderr
    assert result.stdout.count("FREE")==2 and 'CNB_SPACE_RELEASED' in result.stdout


def test_http_reader_does_not_use_browser_or_forward_cookies(setup,monkeypatch):
    import httpx
    import modules.recon as recon
    urls=[]
    def respond(request):
        urls.append(request.url.path)
        assert request.method=="GET" and not request.headers.get("Cookie")
        if len(urls)==1:
            return httpx.Response(302,headers={"Location":"/submit","Set-Cookie":"temp=fixture"})
        return httpx.Response(200,headers={"Content-Type":"text/html"},text="<p>Submit your tool for free</p>")
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,"AsyncClient",lambda **kwargs:original(transport=httpx.MockTransport(respond),**kwargs))
    monkeypatch.setattr(recon,"assert_public_host",lambda *a:None)
    result=scout.read(setup.run,"scout-1","https://public.test/")
    assert result["via"]=="public" and "free" in result["text"]
    assert urls==["/","/submit"]


def test_preflight_includes_scout_and_rejects_missing_profile(setup,monkeypatch,tmp_path):
    import runpy
    import sys
    main=runpy.run_path(str(Path(__file__).parents[1]/"index.py"))["main"]
    cfg=live_config(tmp_path)
    cfg["sources"]=[{"brief":"public"}]
    write_json(tmp_path/"fixture.json",cfg)
    monkeypatch.setattr(sys,"argv",["index","preflight","--config",str(tmp_path/"fixture.json")])
    monkeypatch.setitem(main.__globals__,"resolve_config",lambda x:{**x,"scout_binding":BINDING,"ego_device":"fixture"})
    monkeypatch.setitem(main.__globals__,"busy_profiles",lambda x:[])
    monkeypatch.setitem(main.__globals__,"check_device",lambda x:None)
    def verify(profiles,**kw):
        assert profiles["@scout"]==BINDING
        return {k:k!="@scout" for k in profiles}
    monkeypatch.setitem(main.__globals__,"verify_profiles",verify)
    result=main()
    assert not result["live_preflight_passed"] and not result["ok"]
    assert result["scout"]["profile_matches"] is False
    assert all(r["ego_profile_matches"] for r in result["brands"].values())


def test_instance_file_does_not_accept_cli(tmp_path,monkeypatch):
    from instance import settings
    file=tmp_path/"instance.env"
    file.write_text("CNB_EGO_APP=/fake\nCNB_EGO_SERVER=mock\nCNB_EGO_DATA=/not-real\nCNB_EGO_CLI=/fixture\n")
    monkeypatch.setenv("CNB_EGO_INSTANCE_FILE",str(file))
    with pytest.raises(EgoUnavailable,match="移除 CNB_EGO_CLI"):
        settings()

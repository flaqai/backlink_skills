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
        assert "fixture scout-batch --source "+role in brief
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
    monkeypatch.setattr(scout, "PublicTransport", lambda run: httpx.MockTransport(respond))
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


def test_skip_before_scout_network_and_idle(setup, monkeypatch):
    run=setup.run
    write_json(run.local/"excluded.json",["past.test"])
    write_json(run.local/"scout-pool.json",["seen.test"])
    monkeypatch.setattr(scout,"public_url",lambda url:pytest.fail("unneeded network"))
    result=scout.filter_candidates(run,"scout-1",["https://past.test/", "https://seen.test/",
                                       "https://new.test/submit","https://new.test/about"])
    assert result["urls"]==["https://new.test/submit"] and result["skipped"]==3
    assert scout.read(run,"scout-1","https://past.test/form")["via"]=="not_fetched"
    with pytest.raises(PreparationError):
        scout.filter_candidates(run,"scout-99",["https://new.test/"])
    route=read_json(run.local/"scout-route.json")
    write_json(run.local/"scout-route.json",{**route,"rolling":True})
    write_json(run.local/"scout-demand.json",{"generation":42,"brands":[]})
    assert scout.read(run,"scout-1","https://new.test/")["state"]=="waiting_demand"


def test_batch_input_allows_public_entry_paths_only():
    from scout_batch import extract

    text = """
    [URL](https://www.one.test/en/tools/submit-ai-tool/?utm_source=test)
    https://one.test/submit https://two.test/submit/free
    https://unrelated.test/article https://ignored.test/blog/submit-product
    http://bad.test/submit https://x:y@hidden.test/submit https://unsafe.test:3000/submit
    https://track.test/submit?key=value https://bad.test:port/submit https://other.test/submit-a-tool
    """
    assert extract(text) == [
        "https://www.one.test/en/tools/submit-ai-tool/",
        "https://two.test/submit/free",
        "https://other.test/submit-a-tool",
    ]


def test_batch_query_once_and_no_auto_receipt(setup, monkeypatch):
    import scout_batch as sb

    run = setup.run
    calls = []
    queries = []

    async def lookup(run, role, query):
        queries.append(query)
        return " ".join(
            f"https://{name}.test/submit"
            for name in ("past", "seen", "good", "broken", "host", "paid", "mixed")
        )

    async def fetch(url, run):
        calls.append(url)
        if "broken." in url:
            raise TimeoutError
        if "host." in url:
            return "https://different.test/submit", "<p>Free listing</p>"
        if "paid." in url:
            return url, "<p>All submissions require payment</p>"
        if "mixed." in url:
            return url, "<p>Free listing</p><p>Pro $20</p><p>Verified email required</p>"
        return (
            url,
            "<p>Free listing</p><form><input name='productName'><input name='website' type='url'></form>",
        )

    monkeypatch.setattr(sb, "search", lookup)
    monkeypatch.setattr(scout, "fetch", fetch)
    write_json(run.local / "excluded.json", ["past.test"])
    write_json(run.local / "scout-pool.json", ["seen.test"])
    data = sb.batch(run, "scout-1", query="new tools")
    assert data["skipped"] == 2 and len(calls) == 5
    assert data["counts"]["unavailable"] == data["counts"]["redirect"] == 1
    assert {x["url"] for x in data["items"]} == {"https://good.test/submit", "https://mixed.test/submit"}
    assert all(row["free_evidence"]["excerpt"] == "Free listing" for row in data["items"])
    assert setup.ledger.list_sites(decision="candidate") == []
    assert sb.batch(run, "scout-2", query="NEW  TOOLS")["seen"] == 5
    assert sb.batch(run, "scout-3", query="other")["seen"] == 5
    assert len(calls) == 5 and len(queries) == 2
    assert run.current() is None


def test_batch_small_pages_and_stop(setup, monkeypatch, tmp_path):
    import scout_batch as sb

    run = setup.run
    f = tmp_path / "results.txt"
    f.write_text(" ".join(f"https://d{i}.test/submit" for i in range(10)))
    calls = []

    async def fetch(url, run):
        calls.append(url)
        return url, "<p>Submit a tool</p>"

    monkeypatch.setattr(scout, "fetch", fetch)
    with pytest.raises(PreparationError):
        sb.batch(run, "scout-9", file=f)
    assert sb.batch(run, "scout-2", file=f)["pending"] == 2
    assert len(calls) == 8
    assert sb.batch(run, "scout-2")["pending"] == 0
    assert len(set(calls)) == len(calls) == 10
    run.mark_stopped()
    with pytest.raises(Stopped):
        sb.batch(run, "scout-2", file=f)


def test_batch_pauses_between_groups(setup, monkeypatch, tmp_path):
    import scout_batch as sb

    run = setup.run
    path = run.local / "scout-route.json"
    write_json(path, {**read_json(path), "rolling": True})
    f = tmp_path / "r"
    f.write_text(" ".join(f"https://d{i}.test/submit" for i in range(8)))
    calls = []

    async def fetch(url, run):
        calls.append(url)
        if len(calls) == 4:
            write_json(run.local / "scout-demand.json", {"generation": 2, "brands": []})
        return url, ""

    monkeypatch.setattr(scout, "fetch", fetch)
    assert sb.batch(run, "scout-1", file=f)["state"] == "waiting_demand"
    assert len(calls) == 4
    assert sb.batch(run, "scout-3", query="new")["state"] == "waiting_demand"
    write_json(run.local / "scout-demand.json", {"generation": 3, "brands": ["ExampleA"]})

    async def stop(url, run):
        run.mark_stopped()
        return url, ""

    monkeypatch.setattr(scout, "fetch", stop)
    with pytest.raises(Stopped):
        sb.batch(run, "scout-1")


def test_simultaneous_scout_batches(setup, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import scout_batch as sb

    queries = []
    reads = []

    async def lookup(run, role, query):
        queries.append(query)
        return "https://same.test/submit"

    async def fetch(url, run):
        reads.append(url)
        return url, "<p>Free listing</p>"

    monkeypatch.setattr(sb, "search", lookup)
    monkeypatch.setattr(scout, "fetch", fetch)

    def query(i):
        return sb.batch(setup.run, f"scout-{i}", query="same public phrase")

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(query, [1, 2, 3]))
    assert len(queries) == len(reads) == 1
    assert sum(r["new"] for r in results) == 1
    assert sum(r["seen"] for r in results) == 2


def test_query_privacy_and_disabled_mode(setup):
    import scout_batch as sb

    run = setup.run
    with pytest.raises(PreparationError):
        sb.batch(run, "scout-1", query="user@example.test")
    write_json(run.local / "scout-route.json", dict(mode="disabled", count=3))
    with pytest.raises(PreparationError):
        sb.batch(run, "scout-2", query="public terms")


@pytest.mark.parametrize("case", [
    "success", "eof", "timeout", "bypass", "no_proxy", "cert", "proxy_down",
    "403", "404", "436", "stop", "blocked_dns",
])
def test_public_transport_fallback(setup, monkeypatch, case):
    import asyncio
    import ssl
    import httpx
    import scout_batch

    routes = []
    proxy = "http://127.0.0.1:9999"
    run = setup.run
    monkeypatch.setattr(scout, "getproxies", lambda: {} if case == "no_proxy" else {"https": proxy})
    monkeypatch.setattr(scout, "proxy_bypass", lambda host: case == "bypass")

    def factory(**kwargs):
        assert kwargs["trust_env"] is False and kwargs.get("verify", True)
        fallback = "proxy" in kwargs
        if fallback:
            assert kwargs["proxy"] == proxy
        else:
            assert kwargs["local_address"] == "0.0.0.0"

        async def reply(request):
            routes.append("proxy" if fallback else "ipv4")
            assert request.method == "GET" and not request.headers.get("cookie")
            if case.isdigit():
                return httpx.Response(int(case))
            if case == "cert":
                raise httpx.ConnectError("tls") from ssl.SSLCertVerificationError("invalid cert")
            if case == "stop":
                run.mark_stopped()
            if case == "blocked_dns":
                def reject(*args):
                    raise ValueError("SSRF blocked resolved non-public IP")
                monkeypatch.setattr(scout, "assert_public_host", reject)
            if not fallback and case == "timeout":
                raise httpx.ConnectTimeout("connect timeout")
            if case == "proxy_down" or (not fallback and case != "success"):
                raise httpx.ConnectError("") from ssl.SSLEOFError("unexpected eof")
            return httpx.Response(200, headers={"content-type": "text/html"}, text="<p>Free listing</p>")

        return httpx.MockTransport(reply)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    monkeypatch.setattr("modules.recon.assert_public_host", lambda *args: None)
    probe = scout_batch.probe(run, "scout-1", "https://public.test/submit")
    if case == "stop":
        with pytest.raises(Stopped):
            asyncio.run(probe)
    else:
        result = asyncio.run(probe)
        if case in ("success", "eof", "timeout"):
            assert result["state"] == "review"
        else:
            expected = {"cert": "certificate", "blocked_dns": "non_public_address"}
            assert result["state"] == "unavailable"
            assert result["reason"] == expected.get(case, case if case.isdigit() else "tls_eof")
    assert routes == (["ipv4", "proxy"] if case in ("eof", "timeout", "proxy_down") else ["ipv4"])

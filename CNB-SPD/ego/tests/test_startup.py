"""No real accounts, browser, network or worker dispatch."""
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from runtime import Run, Stopped, write_json
from brand import BrandGateway
from workflow import Campaign
from preparation import prepare, PreparationError
from workers import Workers
from startup import busy_profiles, reserve_profiles
from test_workflow import candidate, config, finish_round, live_config
import runpy
import preview


def card_cfg(tmp_path):
    cfg = live_config(tmp_path)
    card = tmp_path/"card.md"
    card.write_text("""| 官网首页 | https://brand-m.test/ |
**登录身份**：login@brand-m.test
必填商务邮箱：biz@brand-m.test
公开联系邮箱：contact@brand-m.test
飞书发件身份：out@brand-m.test
联系电话：+1 231 222 3333
密码选项1：*TEST_FAKE_ONLY*
产品子页：https://brand-m.test/past
子页功能：previous
""",encoding="utf-8")
    brand = cfg["cnb"]["brands"]["ExampleA"]
    brand.pop("secrets")
    brand.pop("policies")
    brand["public"]["target_pages"] = ["https://brand-m.test/new"]
    cfg["brand_sources"] = {"ExampleA":{"card":str(card),"workspace":str(tmp_path),
        "logo":"logo.png","screenshots":{"https://brand-m.test/past":"past.png"},
        "descriptions":{"https://brand-m.test/new/":"current"}}}
    (tmp_path/"logo.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    return cfg


def test_card_to_worker(tmp_path,monkeypatch):
    cfg = prepare(card_cfg(tmp_path))
    c = Campaign.initialize(Run(tmp_path/"one"),cfg,confirm_start=True)
    row = c.brands["ExampleA"]
    assert row.public.short_description == "current"
    assert row.secrets.register_password == "*TEST_FAKE_ONLY*"
    assert row.secrets.login_email.startswith("login@")
    assert row.secrets.business_email.startswith("biz@")
    assert row.secrets.public_contact_email.startswith("contact@")
    assert row.secrets.feishu_sender_email.startswith("out@")
    assert c.brand_readiness("ExampleA")["available_assets"] == {"logo":"logo.png","screenshot":None}
    briefs = {}
    w = Workers(c)
    monkeypatch.setattr(w,"start",briefs.__setitem__)
    w.brand("ExampleA","fake")
    brief = briefs["brand-ExampleA"]
    assert "current" in brief and "@secret:login_email" in brief
    assert "previous" not in brief and "TEST_FAKE_ONLY" not in brief and "@brand-m.test" not in brief
    assert (c.run.local/"config.json").stat().st_mode & 0o777 == 0o600


def test_docx_table_and_paragraph(tmp_path):
    cfg = card_cfg(tmp_path)
    docx = tmp_path/"brand.docx"
    with zipfile.ZipFile(docx,"w") as z:
        z.writestr("word/document.xml", """<w:document xmlns:w="urn:word"><w:body>
        <w:p><w:r><w:t>官网首页</w:t><w:tab/><w:t>https://brand-m.test/</w:t></w:r></w:p>
        <w:tbl><w:tr><w:tc><w:p><w:r><w:t>联系电话</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>+1 234 567 8901</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
        </w:body></w:document>""")
    cfg["brand_sources"]["ExampleA"]["card"] = str(docx)
    assert prepare(cfg)["cnb"]["brands"]["ExampleA"]["secrets"]["phone"].startswith("+1")


@pytest.mark.parametrize("conflict",["mail","home","path","conflicting_field"])
def test_identity_conflicts(tmp_path,conflict):
    cfg = card_cfg(tmp_path)
    row = cfg["cnb"]["brands"]["ExampleA"]
    if conflict=="mail":
        row["secrets"]={"login_email":"other@wrong.test"}
    if conflict=="home":
        row["public"]["home_url"]="https://brand-o.test"
    if conflict=="path":
        cfg["brand_sources"]["ExampleA"]["logo"]="../other.png"
    if conflict=="conflicting_field":
        with (tmp_path/"card.md").open("a") as f:
            f.write("登录身份：another@wrong.test\n")
    with pytest.raises(PreparationError) as error:
        prepare(cfg)
    assert "@" not in str(error.value)


def test_explicit_denial_survives_restart(tmp_path,monkeypatch):
    cfg = live_config(tmp_path)
    c = Campaign.initialize(Run(tmp_path/"off"),cfg,confirm_start=True)
    c = Campaign(c.run)
    p = c.brands["ExampleA"].policies
    assert not any([p.allow_login,p.allow_register,p.allow_email_outreach,p.allow_email_verification])
    w = Workers(c)
    d = {}
    monkeypatch.setattr(w,"start",d.__setitem__)
    w.brand("ExampleA","fake")
    for key in ("login","email_registration","email_verification","official_outreach"):
        assert c.authorization["allowed"][key] not in d["brand-ExampleA"]


def test_history_merged_without_receipts(tmp_path,monkeypatch):
    cfg = live_config(tmp_path)
    extra = tmp_path/"supplement.csv"
    extra.write_text("品牌,域名,状态\nA,submit.former.test,unknown\nExampleB,prior.test,submitted\n")
    older = Run(tmp_path/"earlier")
    older.initialize()
    write_json(older.local/"origins-ExampleA.json",["https://different.test"])
    cfg.update(new_only=True,exclude_csv=[cfg["history_csv"]["ExampleA"]],
               history_sources=[{"file":str(extra),"aliases":{"A":"ExampleA"}}],
               sources=[{"brief":"fixture"}],past_runs=[str(older.path)],history_dir=str(tmp_path/"library"))
    monkeypatch.setattr("workflow.assert_public_host",lambda *a:None)
    c = Campaign.initialize(Run(tmp_path/"first"),cfg,confirm_start=True)
    assert c.add_candidates([candidate(b) for b in ("former","sub.prior","different","novel")],"test")==1
    c.tick()
    assert c.status()["progress"]["ExampleA"]["confirmed"]==0
    assert len(list((tmp_path/"library").glob("seen-*.json")))==1
    c2 = Campaign.initialize(Run(tmp_path/"second"),cfg,confirm_start=True)
    assert c2.add_candidates([candidate("novel")],"test")==0
    assert not c2.status()["batches"]


def test_first_pick_balances_across_cycles(tmp_path):
    c = Campaign.initialize(Run(tmp_path/"loop"),config())
    for i in range(4):
        c.add_candidates([candidate(f"new{i}")],"test")
        assert c.tick()["state"]=="round1"
        finish_round(c)
        assert c.tick()["state"]=="round2"
        assert c.tick()["state"]=="cycle_closed"
    assert [r["assigned"] for r in c.status()["dispatch"].values()]==[2,2]


def test_offline_secrets_and_live_collision(tmp_path,monkeypatch):
    cfg=card_cfg(tmp_path)
    other=Run(tmp_path/"other run")
    other.initialize()
    write_json(other.local/"config.json",cfg)
    path=tmp_path/"run.json"
    write_json(path,cfg)
    monkeypatch.setenv("CNB_EGO_HOME",str(tmp_path/"home"))
    monkeypatch.setattr("startup.subprocess.check_output",lambda *a,**k:f"python -B /repo/ego/index.py --run {other.path} coordinate --orca")
    main=runpy.run_path(str(Path(__file__).resolve().parents[1]/"index.py"))["main"]
    monkeypatch.setitem(main.__globals__,"verify_profiles",lambda *a,**k:pytest.fail("must not contact Ego"))
    for op in ("prepare","preflight"):
        monkeypatch.setattr("sys.argv",["index",op,"--config",str(path)])
        report=main()
        assert report["startup_state"]=="occupied" and len(report["busy_brands"])==2
        assert report["ok"]==(op=="prepare")
        assert "TEST_FAKE_ONLY" not in json.dumps(report) and "@brand-m.test" not in json.dumps(report)
    monkeypatch.setattr("sys.argv",["index","--run",str(tmp_path/"new"),"init","--config",str(path),"--confirm-start"])
    with pytest.raises(PreparationError):
        main()
    assert not (tmp_path/"new").exists()


def test_racing_coordinators(tmp_path,monkeypatch):
    cfg=live_config(tmp_path)
    monkeypatch.setenv("CNB_EGO_HOME",str(tmp_path/"local"))
    monkeypatch.setattr("startup.subprocess.check_output",lambda *a,**kw:"")
    c=SimpleNamespace(config=cfg,run=Run(tmp_path/"new"))
    with reserve_profiles(c):
        with pytest.raises(PreparationError):
            with reserve_profiles(c):
                pytest.fail("double acquisition")
    with reserve_profiles(c):
        pass


@pytest.mark.parametrize("scenario",["ok","redirect","private","stop","tamper"])
def test_staged_screenshot(tmp_path,monkeypatch,scenario):
    cfg=card_cfg(tmp_path)
    cfg["capture_missing"]=True
    c=Campaign.initialize(Run(tmp_path/"run"),prepare(cfg),confirm_start=True)
    target=preview.capture_url(c,"ExampleA")
    assert target=="https://brand-m.test/new"
    monkeypatch.setattr(preview,"assert_public_host",lambda *a:None)
    closed=[]
    tab=SimpleNamespace(goto=lambda *a,**kw:SimpleNamespace(ok=True),
        url=target if scenario!="redirect" else "https://other.test",
        evaluate=lambda _:None if scenario=="private" else {"title":"product"},
        screenshot=lambda **kw:b"\x89PNG\r\n\x1a\nfixture", close=lambda:closed.append(1))
    if scenario=="stop":
        c.run.mark_stopped()
        with pytest.raises(Stopped):
            preview.capture(c,"ExampleA",None,target)
        return
    ctx=SimpleNamespace(new_page=lambda:tab)
    pending=preview.capture(c,"ExampleA",ctx,target)
    assert closed and not (c.run.path/"assets/examplea/screenshot.png").exists()
    if scenario in ("private","redirect"):
        assert pending=={"state":"missing"}
        return
    gateway=BrandGateway(c,"ExampleA",ctx)
    gateway.preview=pending
    request={"op":"approve_screenshot","sha256":pending["sha256"],"reviewed":True}
    if scenario=="tamper":
        Path(pending["image"]).write_bytes(b"different")
        with pytest.raises(ValueError):
            gateway.dispatch_rpc(request)
        return
    assert gateway.dispatch_rpc(request)["state"]=="reviewed"
    assert (c.run.path/"assets/examplea/screenshot.png").exists()

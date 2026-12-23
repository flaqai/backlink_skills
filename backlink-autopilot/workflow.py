"""单机主控。平台、品牌与轮次分开登记。SPD 原始记录保留所有动作证据。"""
import tempfile
import av_scope
import dispatch,routing,discover,round_flow
from round_flow import enabled as round_mode
import argparse, sqlite3, json, re, sys, os, collections, contextlib, html, hashlib
from datetime import date,datetime,timedelta
from urllib.parse import urlsplit,urlunsplit,parse_qsl,urlencode
from pathlib import Path
from budget import DATA,BASE,atomic,guard,credit,halt,read,now
from discover import clean,results,same
SPD=Path(__file__).resolve().parents[0]/'skill/spd-idp/scripts'
sys.path.insert(0,str(SPD))
from audit_submission_record import parse_record,audit
import control_assist
from batch_record import record_lock,find_site,save_site,replace_text
STORE=DATA/'control.sqlite3'
ROOT=Path.home()/'Documents/GitHub/backlink_work/外链提交工作区'
LUT={'verification test completed':'skipped','not attempted':'queued','form in progress':'active','draft saved':'blocked','submitted':'accepted','awaiting approval':'pending','published':'published','submitted — user reported':'reported','submission outcome unknown':'unknown','email send outcome unknown':'unknown','email sent — awaiting reply':'email_sent','duplicate — no action':'duplicate','blocked — manual verification':'verification','awaiting email verification':'blocked','ineligible':'ineligible','unavailable':'blocked','paid-only':'ineligible','terminated by user':'skipped','blocked — missing verified data':'blocked','blocked — account or email policy':'blocked'}
POSITIVE={'accepted','pending','scheduled','published'}
def db(readonly=False):
    if readonly:
        con=sqlite3.connect(STORE.resolve().as_uri()+'?mode=ro',timeout=12,isolation_level=None,uri=True)
        con.row_factory=sqlite3.Row
        return con
    con=sqlite3.connect(STORE,timeout=12,isolation_level=None);con.row_factory=sqlite3.Row
    con.executescript("""PRAGMA journal_mode=WAL; PRAGMA foreign_keys=on;
    CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,created TEXT,target INT,brands TEXT,phase TEXT,source TEXT);
    CREATE TABLE IF NOT EXISTS sites(batch TEXT,domain TEXT,entry TEXT,route TEXT,source TEXT,row INT,score REAL,reason TEXT,scope TEXT,fit TEXT,PRIMARY KEY(batch,domain),UNIQUE(batch,route));
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,batch TEXT,domain TEXT,brand TEXT,round INT,owner TEXT DEFAULT '',detail TEXT,updated TEXT,UNIQUE(batch,domain,brand),FOREIGN KEY(batch,domain) REFERENCES sites(batch,domain));
    CREATE UNIQUE INDEX IF NOT EXISTS first_round ON jobs(batch,domain) WHERE round=1;
    CREATE TABLE IF NOT EXISTS events(batch TEXT,at TEXT,message TEXT);
    CREATE TABLE IF NOT EXISTS checks(batch TEXT,due TEXT,kind TEXT,status TEXT,detail TEXT,PRIMARY KEY(batch,due,kind));
    CREATE TABLE IF NOT EXISTS inspected(batch TEXT,job TEXT,at TEXT,listing TEXT,outbound TEXT,ok INT,details TEXT);
    """+dispatch.SCHEMA+round_flow.SCHEMA);return con
@contextlib.contextmanager
def tx(c):
    c.execute('BEGIN IMMEDIATE')
    try:yield;c.commit()
    except BaseException:c.rollback();raise
def log(c,b,msg):
    c.execute('INSERT INTO events VALUES(?,?,?)',(b,now(),msg))
def batch(c,b=None):
    t=c.execute('SELECT * FROM batches WHERE id=?',(b,)).fetchone() if b else c.execute('SELECT * FROM batches ORDER BY rowid DESC LIMIT 1').fetchone()
    if not t:raise ValueError('没有当前批次')
    t=dict(t);t['brands']=json.loads(t['brands']);t['source']=json.loads(t['source'])
    config=DATA/t['id']/'config.json'
    cfg=read(config)
    if config.exists() and not isinstance(cfg,dict):raise ValueError('批次配置无法读取，停止选择收尾方式')
    cfg=cfg or {}
    t['verification_ui_source']=cfg.get('verification_ui_source')
    t['round_workflow']=cfg.get('round_workflow')
    t['discovery_source']=cfg.get('discovery_source','legacy')
    t['verification_test']=cfg.get('verification_test') is True
    t['closing_mode']=cfg.get('closing_mode') if not cfg.get('verification_test') else None
    t['verification_mode']=cfg.get('verification_mode','default')
    if t['verification_mode'] not in ('default','av_first','av_then_skydive'):
        raise ValueError('验证策略无效')
    t['resolution_protocol']=cfg.get('resolution_protocol', 1)
    if dispatch.table(c,'round_runs') and c.execute("SELECT 1 FROM round_runs WHERE batch=? LIMIT 1",(t['id'],)).fetchone() and not round_mode(t):
        raise ValueError('逐轮执行配置缺失或已改变，保留现有进度')
    round_flow.decorate(c,t)
    return t

def desktop_mode(t):
    """Only explicitly configured normal batches use the desktop closer."""
    return bool(t and t.get('closing_mode')=='desktop' and not t.get('verification_test'))

def desktop_record(p):
    config=Path(p).parent/'config.json';cfg=read(config)
    if config.exists() and not isinstance(cfg,dict):raise ValueError('批次配置无法读取，停止选择收尾方式')
    cfg=cfg or {}
    return cfg.get('closing_mode')=='desktop' and not cfg.get('verification_test')
def scrub(text):
    text=re.sub(r'[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}','[邮箱已隐藏]',str(text))
    text=re.sub(r'https?://[^\s，。；]+',lambda m:clean(m[0]).split('?')[0] or '[受保护链接]',text)
    return re.sub(r'(?i)(password|passcode|token|cookie|密码|验证码)\s*[=:：]\s*\S+',r'\1 已隐藏',text)[:1100]
def route(url):
    u=urlsplit(clean(url))
    if not u.hostname:raise ValueError('无效入口')
    return u.hostname.removeprefix('www.')+u.path.rstrip('/')+('?' + urlencode(sorted(parse_qsl(u.query))) if u.query else '')
def path(b,brand,r):
    return DATA/b/f'{brand}-R{r}.md'
def rows(c,b):
    for j in c.execute('SELECT * FROM jobs WHERE batch=? ORDER BY round,rowid',(b,)):
        x=dict(j);x.update(json.loads(x.pop('detail')));yield x
def init(c,cfg):
    guard();b=cfg['id'];brands=cfg['brands'];target=cfg['target']
    if not str(cfg.get('authorization','')).strip():raise ValueError('缺少本批任务授权引用')
    if not re.fullmatch('[a-zA-Z0-9_-]{1,60}',b) or not brands or not isinstance(target,int) or not 1<=target<=2000:raise ValueError('批次编号、品牌或数量有误')
    profiles=set()
    for name,detail in brands.items():
        if not re.fullmatch('[A-Za-z0-9_-]+',name) or not clean(detail['home']) or not detail.get('profile') or detail['profile'] in profiles:raise ValueError('品牌名、目标或独立浏览器有误')
        profiles.add(detail['profile'])
    # 新批次在落盘前解析本批授权，避免调用方携带旧的派生 verification_ui 造成权限扩大。
    if not c.execute('SELECT 1 FROM batches WHERE id=?',(b,)).fetchone():
        cfg=av_scope.resolve(dict(cfg))
    if not cfg.get('verification_test') and cfg.get('round_workflow',2)==2:
        frozen=read(DATA/b/'config.json') if c.execute('SELECT 1 FROM batches WHERE id=?',(b,)).fetchone() else None
        if frozen is None or frozen.get('round_workflow')==2:
            cfg=dict(cfg,round_workflow=2,closing_mode='desktop')
            if frozen is None or 'verification_ui_batch' in frozen:
                cfg=av_scope.resolve(cfg)
    with tx(c):
        existing_config = read(DATA/b/'config.json') if c.execute('SELECT 1 FROM batches WHERE id=?',(b,)).fetchone() else None
        if existing_config is not None:
            expected = dict(cfg)
            # 旧批次没有作用域字段时继续沿用旧编号，避免恢复旧批次时被新默认值挡住。
            expected.setdefault('queue_id_scope', existing_config.get('queue_id_scope', 'legacy'))
            if existing_config != expected:raise ValueError('已存在同名批次，目标、品牌或授权不一致，不能覆盖')
            return
        d=DATA/b;d.mkdir(exist_ok=True,mode=0o700)
        # 新批次使用品牌作用域编号，旧批次保持原编号以便安全恢复。
        cfg=dict(cfg)
        cfg.setdefault('queue_id_scope','brand')
        atomic(d/'config.json',cfg)
        c.execute('INSERT INTO batches VALUES(?,?,?,?,?,?)',(b,now(),target,json.dumps(brands),'挖掘与核验','{}'))
        log(c,b,f'单机任务已创建 · {target} 个新平台 · {len(brands)} 个品牌')
def add(c,b,s,brand,r,i):
    cfg=read(DATA/b/'config.json',{}) or {}
    legacy_qid=cfg.get('queue_id_scope') != 'brand'
    q=f'{b}-R{r}-{i:03d}' if legacy_qid else f'{b}-{brand}-R{r}-{i:03d}'
    brand_cfg=cfg.get('brands',{}).get(brand,{})
    pages=brand_cfg.get('pages') or []
    default_target=s.get('target') or (pages[0] if pages else brand_cfg.get('home',''))
    detail=dict(scoped_queue_id=f'{brand}:{q}',routing_reason=s.get('routing_reason',''),access=s.get('access',[]),status='queued',entry=s['entry'],target=default_target,reason='等待执行',evidence='',next='核实入口、品牌去重及免费条件',attempts=0,expected='',public_url='',outbound='',verified=False,indexed=False,channel='',reuse='',dedup='not checked')
    c.execute('INSERT INTO jobs(id,batch,domain,brand,round,detail,updated) VALUES(?,?,?,?,?,?,?)',(q,b,s['domain'],brand,r,json.dumps(detail,ensure_ascii=False),now()))
def write_records(c,t,r,append=False):
    b=t['id']
    jobs=list(rows(c,b))
    for brand,conf in t['brands'].items():
        tasks=[x for x in jobs if x['brand']==brand and x['round']==r]
        if not tasks:continue
        p=path(b,brand,r)
        if p.exists() and not append:
            _,rec=parse_record(p.read_text())
            if [(v['fields']['Queue ID'],v['fields']['Website']) for v in rec]!=[(j['id'],j['entry']) for j in tasks]:raise ValueError('已有记录与队列不符，拒绝覆盖')
            continue
        config=read(DATA/b/'config.json',{})
        granted=av_scope.approved(config,b,brand)
        if r==2 and round_mode(t) and path(b,brand,1).is_file():
            # 首轮若单独收紧本品牌权限，下一轮不得重新放宽。
            earlier,_=parse_record(path(b,brand,1).read_text())
            granted=granted and earlier.get('Verification UI')=='approved'
        verify_ui='approved' if granted else 'observe'
        origin=config.get('verification_ui_source','explicit' if granted else 'observe')
        source=origin if granted else 'restricted' if origin!='observe' else 'observe'
        check_only=config.get('verification_test') is True
        md=f"""# {b} · {brand} · 第 {r} 轮

## Campaign controls

- Record format: SPD lean 1
- Campaign ID: {b}-{brand}-R{r}
- Canonical URL: {conf['home']}
- Batch authorization reference: {b}/config.json
- Automation authorization: authorized
- Verification UI: {verify_ui}
- Verification UI source: {source}
- Verification test: {'yes' if check_only else 'no'}
- Form authorization: {'prefill only' if check_only else 'submit allowed'}
- Maximum active tabs: current only
- Peak active task tabs: 0
- Record scope: shareable
"""
        previous=None
        if append and p.exists():
            previous=p.read_text()
            _,records=parse_record(previous)
            before=[r['fields']['Queue ID'] for r in records]
            if before!=[j['id'] for j in tasks[:len(records)]]:raise ValueError('已归档的二轮记录不能更改')
            tasks=tasks[len(records):]
            if not tasks:continue
            md=previous.rstrip()+'\n'
        for j in tasks:
            target=j.get('target') or (conf.get('pages') or [conf['home']])[0]
            md+=f"""
## {j['id']} — {j['domain']}

- Queue ID: {j['id']}
- Scoped Queue ID: {j.get('scoped_queue_id', f"{j['brand']}:{j['id']}")}
- Website: {j['entry']}
- Status: not attempted
- Target URL: {target}
- Duplicate check: not checked
- Exact result: 尚未操作
- Evidence reference: not applicable
- Last checked: {j['updated']}
"""
        if audit(md).get('errors'):raise ValueError(audit(md)['errors'][:2])
        if previous is not None:
            with record_lock(p):
                if p.read_text()!=previous:raise ValueError('品牌记录已变化，需重新读档')
                replace_text(p,md)
        else:
            with p.open('x') as f:f.write(md)
def rank(c, rejected=None, source=None):
    pool={}
    if source=='web_search':
        # 新批只读公开网络搜索核验记录；旧 Semrush 文件仅保留为历史资料。
        records=discover.results('web_discovery.jsonl')
        for i,x in enumerate(read(DATA/'web_candidates.json',[]) or []):
            if x.get('domain'):
                pool[x['domain']]=dict(x,source='public-web-search',row=i+1,score=0,
                                       rank_score=float(x.get('rank_score',0)))
    else:
        records=results()
        # 避免为几百个已扫描站点将数十万条候选反复装入内存。
        local=DATA/'sources.sqlite3'
        if local.exists():
            with contextlib.closing(sqlite3.connect(local.resolve().as_uri()+'?mode=ro',uri=True)) as sc:
                for d in records:
                    row=sc.execute("""SELECT f.name,p.line,p.score,p.rank_score FROM profiles p JOIN files f ON f.id=p.file_id
                                      WHERE p.root=? AND p.reason=''""",(d,)).fetchone()
                    if row:pool[d]=dict(domain=d,source=row[0],row=row[1],score=row[2],rank_score=row[3])
        else:
            pool={x['domain']:x for x in read(DATA/'sources_ranked.json',[]) if x['domain'] in records}
    past={x['route'] for x in c.execute('SELECT route FROM sites')}
    used={x['domain'] for x in c.execute('SELECT domain FROM sites')}
    hist=read(DATA/'sources_history.json',{}) or {}
    if isinstance(hist,dict):hist=hist.get('urls',[])
    past.update(route(u) for u in hist if isinstance(u,str) and clean(u))
    choices=[]
    for d,r in records.items():
        if d not in pool or d in used:continue
        note=discover.assess(r)
        if note['decision'] in ('exclude','retry') or not clean(r.get('entry','')):
            if rejected is not None:rejected[d]=dict(decision=note['decision'],reason=scrub(note['reason']))
            continue
        dest=clean(r.get('resolved') or r['entry'])
        if not dest:continue
        u=urlsplit(dest)
        if not same(u.hostname,d) and u.hostname not in ('tally.so','forms.gle','docs.google.com','form.jotform.com','airtable.com','www.fillout.com'):continue
        if re.search(r'reddit|facebook|twitter|linkedin|mailto:|/glossary/|/api/auth/|/share\b|/intent/',dest,re.I):continue
        if route(dest) in past or route(r['entry']) in past:continue
        hint=(100 if note['decision']=='candidate' else 0)+6*bool(r.get('fields'))+3*bool(r.get('resolved'))
        past.add(route(dest));past.add(route(r['entry']))
        choices.append(dict(pool[d],entry=clean(r['entry']),resolved=dest,hint=hint,decision=note['decision'],
            access=note['access'],categories=r.get('categories',[]),reason=scrub(note['reason']),evidence=scrub(note.get('evidence',''))))
    return sorted(choices,key=lambda x:(-x['hint'],-float(x.get('rank_score',x['score'])),x['domain']))

def freeze(c,t,selected=None):
    guard();b=t['id'];options={r['domain']:r for r in rank(c,source=t.get('discovery_source'))}
    if selected is None:selected=[{'domain':d} for d in list(options)[:t['target']]]
    if len(selected)!=t['target'] or len(set(x['domain'] for x in selected))!=t['target']:raise ValueError(f'有效候选不足或重复，当前可分配 {len(options)} 站')
    sites=[]
    for item in selected:
        if item['domain'] not in options:raise ValueError('入口未通过本轮核验或已分配 '+item['domain'])
        site=dict(options[item['domain']])
        site['fit']=item.get('fit',list(t['brands']))
        if 'categories' in item:site['categories']=item['categories']
        sites.append(site)
    plans=routing.assign(t['brands'],sites)
    cnt=collections.Counter()
    with tx(c):
        if c.execute('SELECT count(*) FROM sites WHERE batch=?',(b,)).fetchone()[0]:raise ValueError('该批已分配')
        for i,(s,(brand,why)) in enumerate(zip(sites,plans),1):
            if c.execute('SELECT 1 FROM sites WHERE domain=? OR route=?',(s['domain'],route(s['resolved']))).fetchone():raise ValueError('平台已被其它批次占用')
            cnt[brand]+=1
            s['routing_reason']=why
            c.execute('INSERT INTO routes VALUES(?,?,?,?)',(b,s['domain'],json.dumps(s['access']),json.dumps(s['categories'])))
            c.execute('INSERT INTO sites VALUES(?,?,?,?,?,?,?,?,?,?)',(b,s['domain'],s['entry'],route(s['resolved']),s['source'],s['row'],s['score'],s['reason'],'待核实',json.dumps(s['fit'])))
            add(c,b,s,brand,1,i)
        summary_source=read(DATA/'web_sources.json',{}) if t.get('discovery_source')=='web_search' else read(DATA/'sources.json',{})
        c.execute('UPDATE batches SET phase=?,source=? WHERE id=?',('首轮投递',json.dumps(summary_source),b))
        if round_mode(t):round_flow.begin(c,b,1)
        write_records(c,t,1)
        msg='首轮分配完成 · '+' / '.join(f'{k} {v}站' for k,v in cnt.items())
        log(c,b,msg);dispatch.signal(c,b,'完成派单',msg,'assigned')
def match_target(target,out):
    if not clean(target) or not clean(out):return False
    a,b=map(urlsplit,(target,out))
    return a.hostname.removeprefix('www.')==b.hostname.removeprefix('www.') and a.path.rstrip('/')==b.path.rstrip('/') and all(p in parse_qsl(b.query) for p in parse_qsl(a.query))
def parsejob(t,j,f):
    from visual_queue import metadata
    from round_metrics import fields as metric_fields
    status=LUT.get(f['Status'],'blocked')
    if round_mode(t) and f.get('AV stage') in ('offered','running') and status in ('verification','blocked','queued','active'):
        status='active'
    if f.get('Closing owner')=='lead' and status in ('active','queued','verification'):
        # 交付使用已有状态，原始进度由 closing_owner/state 单独展示。
        status='blocked'
    proof=f.get('Evidence reference','')
    if f.get('Expected public'):date.fromisoformat(f['Expected public'])
    if f.get('Expected public') and status in ('pending','accepted'):status='scheduled'
    attempts=lambda k:int(f.get(k,'0').split('/')[0])
    form=attempts('Form submit attempts');email=attempts('Email send attempts')
    target=clean(f.get('Target URL','') or (t['brands'][j['brand']]['home'] if form or email or status in POSITIVE else ''))
    if target and target not in [t['brands'][j['brand']]['home'],*t['brands'][j['brand']].get('pages',[])]:raise ValueError('实际目标不在本品牌启动卡内')
    public=clean(f.get('Public listing URL',''))
    if public and not same(urlsplit(public).hostname,j['domain']):raise ValueError('公开页不在任务平台')
    if form>t['brands'][j['brand']].get('form_limit',4):raise ValueError('表单次数超出品牌限制')
    outbound=clean(f.get('Verified outbound',''))
    verified=bool(public and urlsplit(public).path.strip('/') and status=='published' and match_target(target,outbound) and f.get('Link evidence'))
    if status=='published' and not verified:status='pending'
    if j.get('verified') and j.get('public_url')==public and match_target(target,j.get('outbound','')):
        verified=True;outbound=j['outbound'];status='published'
    if j.get('check_at') and j.get('public_url')==public and not j.get('verified'):
        verified=False
        if status=='published':status='pending'
    if j.get('check_at') and not public and target==j.get('target'):
        public=j.get('public_url','');outbound=j.get('outbound','')
        if j.get('verified') and match_target(target,outbound):verified=True;status='published'
    result=f['Exact result']
    if status=='unknown' and result.startswith('dispatch uncertain'):result='动作是否发出待核实。'+result.split('。',1)[-1]
    if status=='unknown' and result.startswith('request observed'):result='已观察到提交请求，尚无明确回执。'+result.split('。',1)[-1]
    return dict(stage_evidence=metric_fields(f),control_cases=control_assist.read_log(f),visual=metadata(f),status=status,closing_owner=f.get('Closing owner',''),closing_state=f.get('Closing state',''),entry=clean(f['Website']),target=target,reason=scrub(result),
                evidence='' if proof=='not applicable' else scrub(proof),next=scrub(f.get('Follow-up','')),
                attempts=form+email,form=form,email=email,login=attempts('Login-link requests'),registration=attempts('Registration attempts'),
                expected=f.get('Expected public',''),public_url=public,outbound=outbound,verified=verified,
                indexed=bool(f.get('Search index evidence') and verified),channel='邮件' if email or 'email' in f.get('Action channel','') else '表单' if form or status=='unknown' else '',
                reuse=f.get('Platform reuse',''),dedup=f.get('Duplicate check',''),original=f['Status'],last_action=f.get('Last checked',j['updated']),
                check_at=j.get('check_at',''),check_note=j.get('check_note',''),check_state=j.get('check_state',''),last_verified=j.get('last_verified',''),
                barrier=f.get('Barrier kind',''),pending_action=f.get('Action pending',''),
                verification_pending=f.get('Verification handoff')!='verified' and bool(f.get('Verification queued at') or f.get('Verification handoff')),
                fields_entered=bool(f.get('Fields entered')),submission_run=f.get('Submission run',''),observation=f.get('Submit observation',''),
                native_receipt=bool(f['Status'] in ('submitted','awaiting approval') or f.get('Submit observation')=='receipt matched' or f.get('Directory evidence')),
                handover=clean(f.get('Handover page','')),outcome_checks=scrub(f.get('Outcome checks','')))
def sync(c,t,strict=False,brand_only=None,full=False):
    b=t['id'];issues=[]
    with tx(c):
        groups=collections.defaultdict(dict)
        for j in rows(c,b):groups[(j['brand'],j['round'])][j['id']]=j
        for (brand,r),js in groups.items():
            if brand_only and brand!=brand_only:continue
            p=path(b,brand,r);txt=p.read_text()
            digest=hashlib.sha256(txt.encode()).hexdigest()
            if not full and c.execute('SELECT 1 FROM imported_records WHERE batch=? AND brand=? AND round=? AND digest=?',(b,brand,r,digest)).fetchone():
                continue
            ctrl,ss=parse_record(txt)
            if round_mode(t):
                config=read(DATA/b/'config.json',{})
                expected='approved' if av_scope.approved(config,b,brand) else 'observe'
                narrowed=(ctrl.get('Verification UI')=='approved' and expected=='observe'
                          and config.get('verification_ui') is False
                          and config.get('verification_ui_batch')==b
                          and config.get('verification_ui_source') in ('batch_text','explicit'))
                if (not narrowed and ctrl.get('Verification UI') not in ('observe',expected)) or ctrl.get('Verification test')!='no':
                    raise ValueError(f'{brand} 记录试图扩大本批验证授权或更改运行方式')
            seen=[s['fields'].get('Queue ID') for s in ss]
            if sorted(js)!=sorted(seen) or ctrl.get('Canonical URL')!=t['brands'][brand]['home']:raise ValueError(f'{brand} 记录范围与分配不符')
            errors=audit(txt).get('errors',[])
            if errors:issues+=errors;continue
            for item in ss:
                f=item['fields'];q=f['Queue ID'];j=js[q]
                if f['Status']=='not attempted' and f.get('Verification handoff')!='verified' and not f.get('AV stage'):
                    if j['status']!='queued':raise ValueError(q+' 已操作，拒绝重置为未尝试')
                    if control_assist.FIELD in f:
                        c.execute("UPDATE jobs SET detail=json_set(detail,'$.control_cases',json(?)) WHERE id=?",
                                  (json.dumps(control_assist.read_log(f)),q))
                    continue
                detail=parsejob(t,j,f)
                if f['Status']=='not attempted' and f.get('Verification handoff')=='verified':
                    detail['status']='active'
                detail['routing_reason']=j.get('routing_reason','')
                detail['access']=j.get('access',[])
                if any(j.get(k)!=v for k,v in detail.items()):
                    if j.get('verification_pending') and detail['status'] in ('active','queued') and not (
                        ((f.get('Verification handoff')=='verified' and f.get('Verification evidence')) or
                         (f.get('Verification handoff')=='joint check' and f.get('Verification input evidence') and
                          f.get('Verification observed change')=='joint_check' and f.get('Visual stage')=='joint_check')) and
                        not j.get('attempts') and not j.get('observation')):
                        raise ValueError(q+' 尚未取得站方验证通过证据')
                    clarified=bool(j.get('submission_run') and detail['submission_run']==j['submission_run'] and detail['observation'] in ('client validation blocked','rejected without effect') and ' / ' in detail['evidence'])
                    if j['status']=='unknown' and detail.get('closing_owner')=='lead' and f['Status']=='form in progress':
                        raise ValueError(q+' 上次结果未确认，不能转为桌面待提交')
                    if j['status']=='unknown' and detail['status'] in ('queued','active') and not clarified:raise ValueError(q+' 上次结果未确认，禁止重新领取')
                    if any(detail[k]<j.get(k,0) for k in ('form','email','login','registration')) or (j.get('native_receipt') and not detail['native_receipt'] and detail['status']!='published'):raise ValueError(f'{q} 证据或动作次数倒退')
                    c.execute('UPDATE jobs SET detail=?,updated=? WHERE id=?',(json.dumps(detail,ensure_ascii=False),now(),q))
                    dispatch.changed(c,b,j,detail)
                    if r==1:
                        scope={'yes':'可复用','brand':'限品牌','no':'不适用','wait':'待核实'}.get(detail['reuse'],'待核实')
                        c.execute('UPDATE sites SET scope=? WHERE batch=? AND domain=?',(scope,b,j['domain']))
                    if any(j.get(k)!=detail[k] for k in ('status','reason','attempts','reuse','expected','target')):
                        log(c,b,f"{brand} · {j['domain']} · {f['Status']} · {detail['reason'][:90]}")
            c.execute('INSERT OR REPLACE INTO imported_records VALUES(?,?,?,?)',(b,brand,r,digest))
    if strict and issues:raise ValueError(issues)
    return issues
def claim(c,t,brand,owner):
    guard()
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,40}',owner):raise ValueError('执行人标识有误')
    if brand not in t['brands']:raise ValueError('批次没有这个品牌')
    sync(c,t,True,brand)
    with tx(c):
        b=t['id'];current=batch(c,b)
        if round_mode(current) and current['current_stage']!='ordinary':return None
        choices=[j for j in rows(c,b) if (not round_mode(current) or j['round']==current['current_round']) and j['brand']==brand and j['status'] in ('active','queued') and j.get('closing_owner')!='lead']
        choices.sort(key=lambda j:(not bool(j['owner']), j['round']))
        if not choices:return None
        if c.execute("SELECT 1 FROM jobs WHERE batch=? AND brand=? AND owner NOT IN ('',?) AND json_extract(detail,'$.status') IN ('active','queued')",(b,brand,owner)).fetchone():raise ValueError('本品牌已有执行人')
        j=choices[0];q=j['id']
        if j.get('pending_action'):
            raise ValueError('本站有未决账号动作，需先保存为单站待办')
        prior=c.execute('SELECT kind,ended FROM job_spans WHERE batch=? AND job=? ORDER BY rowid DESC LIMIT 1',(b,q)).fetchone()
        if not prior or prior['ended'] or prior['kind']=='wait':
            dispatch.span(c,b,q,'initial' if not prior else 'recheck')
        if not j['owner']:
            c.execute('UPDATE jobs SET owner=?,updated=? WHERE id=?',(owner,now(),q))
            log(c,b,f"{owner} 接办 {brand} · {j['domain']}")
        context={}
        if round_mode(current) and j['round']==2:
            from experience import for_second_round
            context['platform_experience']=for_second_round(b,j['domain'])
        return dict(id=q,domain=j['domain'],entry=j['entry'],brand=brand,record=str(path(b,brand,j['round'])),owner=owner,**context,
                    routing_reason=j.get('routing_reason',''),access=j.get('access',[]),round=j['round'])
def update(c,t,q,owner,fields):
    guard()
    j=next(x for x in rows(c,t['id']) if x['id']==q)
    current=batch(c,t['id'])
    if round_mode(current) and (j['round']!=current['current_round'] or current['current_stage']!='ordinary'):
        raise ValueError('本轮常规投递已结束，普通执行者不得改写')
    if not owner or owner!=j['owner']:raise ValueError('仅当前执行者能更新')
    if 'Queue ID' in fields:raise ValueError('不可更换队列')
    p=path(t['id'],j['brand'],j['round'])
    with record_lock(p):
        text,site=find_site(p,q)
        fields['Last checked']=now()
        old=site['fields']
        if round_mode(current) and fields.get('Status')=='blocked — manual verification':
            raise ValueError('本轮验证由品牌会话先执行 AV 检查，不能直接跳过')
        if old.get('Closing owner')=='lead' or any(k.startswith('Closing ') for k in fields):
            raise ValueError('桌面收尾由主控处理，普通执行者不能更新')
        if any(k.startswith(('Visual ', 'Skydive ', 'SC ', 'AV ', 'Verification ')) or k=='Handover mode' for k in fields):
            raise ValueError('请通过原页的验证交接入口更新验证状态')
        if ((old.get('Verification queued at') or old.get('Handover mode')=='live takeover')
            and fields.get('Status') in ('not attempted','form in progress','draft saved')):
            raise ValueError('先回读原页的站方验证通过证据')
        if old['Status'] in ('submission outcome unknown','email send outcome unknown') and fields.get('Status',old['Status']) not in ('submitted','awaiting approval','published','email sent — awaiting reply',old['Status']):raise ValueError('结果不明只核验')
        if old['Status'] in ('submitted','awaiting approval','published','submitted — user reported','email sent — awaiting reply','duplicate — no action') and fields.get('Status',old['Status']) not in ('submitted','awaiting approval','published',old['Status']):
            raise ValueError('不得退回已有提交或重复记录')
        for name in ('Form submit attempts','Email send attempts','Login-link requests','Registration attempts'):
            if name in fields and int((fields[name] or '0').split('/')[0])<int(old.get(name,'0').split('/')[0]):raise ValueError('操作次数不能减少')
        parsejob(t,j,{k:v for k,v in dict(old,**fields).items() if v is not None})
        # 先在同一文件系统内生成暂存稿。整份记录通过 SPD 校验才原子替换。
        with tempfile.TemporaryDirectory(dir=p.parent) as tempdir:
            stage=Path(tempdir)/'candidate.md'
            stage.write_text(text)
            save_site(stage,text,site,fields)
            result=audit(stage.read_text())
            if not result['valid']:raise ValueError(result['errors'])
            guard();stage.chmod(0o600);stage.replace(p)
    return sync(c,t,True,j['brand'])
def expand(c,t,late=False):
    guard();sync(c,t,True);b=t['id']
    with tx(c):
        jobs=list(rows(c,b));seen={(j['domain'],j['brand']) for j in jobs}
        if len([j for j in jobs if j['round']==1])!=t['target'] or any(j['status'] in ('queued','active') for j in jobs if j['round']==1):raise ValueError('首轮尚未逐站完成')
        current=batch(c,b)
        if round_mode(current):
            if late:raise ValueError('逐轮模式已冻结二轮分配，不追加跨轮任务')
            round_flow.require_done(c,current,1,jobs)
        phase=current['phase']
        already=sum(j['round']==2 for j in jobs)
        if late:
            if phase not in ('跨品牌复用','集中验收') or any(j['status'] in ('queued','active') for j in jobs):raise ValueError('尚有未完成的任务或已结批')
        elif phase!='首轮投递':raise ValueError('首轮已汇总')
        count=0
        loads=collections.Counter(j['brand'] for j in jobs if j['round']==2)
        for j in jobs:
            if j['round']!=1:continue
            s=dict(c.execute('SELECT * FROM sites WHERE batch=? AND domain=?',(b,j['domain'])).fetchone())
            s['fit']=json.loads(s['fit'])
            profile=c.execute('SELECT * FROM routes WHERE batch=? AND domain=?',(b,j['domain'])).fetchone()
            for key in ('access','categories'):s[key]=json.loads(profile[key]) if profile else []
            for name in routing.alternatives(j,s,t['brands'],seen,loads):
                s['routing_reason']=('首轮仅本品牌受限，改由条件匹配的品牌核对' if routing.fallback_allowed(j) else '首轮已核实平台可用，按新品牌重新查重')
                count+=1;add(c,b,s,name,2,already+count)
                loads[name]+=1;seen.add((j['domain'],name))
        if late and not count:return 0
        write_records(c,t,2,append=late)
        if round_mode(current):round_flow.begin(c,b,2)
        c.execute('UPDATE batches SET phase=? WHERE id=?',('跨品牌复用' if count else '集中验收',b))
        log(c,b,f'首轮已核对 {len(jobs)-already} 站 · 新增 {count} 个品牌任务')
        dispatch.signal(c,b,'轮次汇总',f'新增 {count} 个跨品牌任务',f'expand/{already+count}')
        return count
def schedule(c,t):
    guard();sync(c,t,True,full=True);b=t['id'];jobs=list(rows(c,b))
    if batch(c,b)['phase'] not in ('跨品牌复用','集中验收') or not jobs or any(j['status'] in ('queued','active') for j in jobs):raise ValueError('尚未汇总首轮或有未处理任务')
    expected=[];unknown=0
    for j in jobs:
        if j['status'] not in POSITIVE|{'email_sent','reported','unknown'}:continue
        if j['expected']:expected.append(date.fromisoformat(j['expected']))
        elif j['verified']:expected.append(date.fromisoformat(j['last_action'][:10]))
        else:unknown+=1;expected.append(date.fromisoformat(j['last_action'][:10])+timedelta(days=30))
    with tx(c):
        current=batch(c,b)
        if round_mode(current):
            if current['current_round']!=2:raise ValueError('尚未完成第二轮验收')
            for n in (1,2):round_flow.require_done(c,current,n,list(rows(c,b)))
        if c.execute("SELECT 1 FROM cooldowns WHERE batch=? AND state IN ('waiting','checking') LIMIT 1",(b,)).fetchone():
            raise ValueError('网络补查未结束，不得提前关闭')
        if expected:
            anchor=max(expected)
            for delta in (1,7,30,90):
                when=(anchor+timedelta(days=delta)).isoformat()
                c.execute('INSERT OR IGNORE INTO checks VALUES(?,?,?,?,?)',(b,when,'公开外链复查' if delta<90 else '链接存续复查','待执行',json.dumps({'anchor':str(anchor),'estimated':unknown})))
            log(c,b,f'最晚预计公开日 {anchor} · {unknown} 项无排期以 30 天暂估')
        else:log(c,b,'没有需要等待公开的提交，未安排空复查')
        c.execute('UPDATE batches SET phase=? WHERE id=?',('投递已核对 · 等待复查' if expected else '本轮已核对',b))
        dispatch.signal(c,b,'投递验收',f'投递已核对，{len(expected)} 项等待公开复查','final')
    return len(expected)
def summary(c,t):
    b=t['id'];t=batch(c,b) if round_mode(t) else t;issues=[];paused=halt(batch_id=t['id'],readonly=True)
    jobs=list(rows(c,b));sites=[dict(r) for r in c.execute('SELECT * FROM sites WHERE batch=? ORDER BY rowid',(b,))]
    for j in jobs:
        if j['owner'] and j['status']=='queued':j.update(status='active',reason='已接办，正在核对页面')
    from timing import enrich
    enrich(c,t,jobs)
    if dispatch.table(c,'cooldowns'):
        waiting={r['job']:r for r in c.execute("SELECT * FROM cooldowns WHERE batch=? AND state IN ('waiting','checking')",(b,))}
        for j in jobs:
            if j['id'] in waiting and j['status']=='blocked':
                j['status']='retry'
                j['retry_at']=waiting[j['id']]['due']
                j['next']='等待只读复查入口，最早 '+j['retry_at']
    checks=[dict(v) for v in c.execute('SELECT * FROM checks WHERE batch=? ORDER BY due',(b,))]
    todo=sorted(json.loads(x['detail']).get('retry_on',x['due']) if x['status']=='待补查' else x['due'] for x in checks if x['status'] in ('待执行','待补查'))
    events=[dict(x) for x in c.execute('SELECT at,message FROM events WHERE batch=? ORDER BY rowid DESC LIMIT 100',(b,))]
    if issues:events.insert(0,dict(at=now(),message='记录待核对 · '+' / '.join(issues[:2])))
    source=t['source'] or read(DATA/'sources.json',{})
    source={k:source.get(k,0) for k in ('raw_rows','roots','excluded','remaining','files')}
    if isinstance(source['files'],list):source['files']=len(source['files'])
    ds=results()
    source.update(checked=len(ds),found=sum(bool(v.get('entry')) for v in ds.values()))
    inventory=read(DATA/b/'本批来源.json',{}) or {}
    if inventory.get('screened') is not None:
        source.update(checked=inventory['screened'],found=inventory['entry_count'])
    current={k:t[k] for k in ('id','phase','target','created')}
    if round_mode(t):
        current.update({k:t[k] for k in ('current_round','current_stage','round_reviews','round_workflow')})
    idle=t['phase'].startswith(('投递已核对','本轮已核对','已完成')) and (DATA/'END_MONITOR').exists() and not (DATA/'STOP').exists() and not (DATA/'PAUSE').exists()
    if idle:paused=''
    current.update(finished=idle,brands=list(t['brands']),paused=bool(paused),pause_reason=paused,updated=events[0]['at'] if events else t['created'],next_check=todo[0] if todo else '',latest=json.loads(checks[-1]['detail']).get('anchor','') if checks else '')
    current['signals']=dispatch.recent(c,b)
    buckets=collections.Counter()
    for j in jobs:
        if j['status'] in ('unknown','blocked','verification','ineligible','duplicate','reported','email_sent'):
            what=j['status']
            if j.get('closing_owner')=='lead' and j.get('closing_state') in ('ready','running','uncertain'):what='desktop'
            elif j['status'] in ('unknown','verification','duplicate','reported','email_sent'):pass
            elif 'placeholder' in j['reason'] or '未保存' in j['reason']:what='endpoint'
            elif '联盟' in j['reason']:what='partner'
            elif '自动审批' in j['reason']:what='approval'
            elif '没有可点击' in j['reason'] or '文字展示' in j['reason']:what='text_only'
            elif j['original']=='blocked — account or email policy':what='account'
            elif '长文' in j['reason']:what='editorial'
            elif j.get('original')=='paid-only' or re.search('仅付费|需付费|必须付费|强制付费|收费|美[元金]|付款|支付',j['reason']):what='paid'
            elif re.search('互链|徽章|回链',j['reason']):what='reciprocal'
            elif re.search('超时|连接|网络|访问|ERR_',j['reason']):what='network'
            buckets[what]+=1
    advice={'approval':('操作审批受限','只保留具体受限步骤，其他站继续。'),'text_only':('免费档无链接','仅有文字展示，避免重复填表。'),'account':('登录或注册未完成','核对原品牌会话、可用登录方式和启动卡指定资料。'),'editorial':('仅支持长文','从目录投递中排除长篇评测。'),'endpoint':('表单未配置','填表前检查实际提交地址，跳过占位地址。'),'partner':('要求联盟合作','先识别必填的联盟合作条件。'),'network':('访问异常','另时复查可用性，保留入口。'),'duplicate':('已有条目','按品牌保留命中证据，避免重投。'),'paid':('需要付费','保留收费依据，复用时检查免费方案是否恢复。'),'verification':('验证未解决','保留本轮结果，已提交的仅核验。'),'unknown':('结果不明','仅查原动作的站内状态、回执或相关邮件。'),'blocked':('其它阻塞','查看逐站下一步，解决具体缺项。'),'ineligible':('条件不符','区分品牌不适合与整个平台不可用。'),'reciprocal':('强制互链','保留原因，不自动更改官网。'),'reported':('用户报告','与站方回执分开统计。'),'email_sent':('邮件已发','等站方答复，不重复联系。')}
    advice['desktop']=('主控桌面收尾','查看原品牌的收尾进度，结果不明时只核验。')
    review=[dict(reason=advice[k][0],count=v,advice=advice[k][1]) for k,v in buckets.most_common()]
    pinned=read(DATA/b/'交付快照.json',{}) or {}
    if pinned:
        source=pinned['source']
        current.update(finished=True,paused=False,pause_reason='')
    from visual_queue import view
    visual_items=view(jobs)
    if pinned:
        for item in visual_items:
            if item['stage']=='queued' and not item.get('bound'):
                item.update(stage='historical_queued',label='历史记录，当时已入队',next='历史记录缺少原标签页标识，不自动打开或重投。')
    from unattended import stats as verification_stats
    from round_metrics import summarize
    return dict(round_metrics=summarize(jobs,t) if round_mode(t) else None,verification_stats=verification_stats(jobs),control_assist=control_assist.summary(jobs),batch=current,credit=pinned.get('credit') or credit(batch_id=b),sites=sites,jobs=jobs,verifications=visual_items,checks=checks,events=events,source=source,review=review,issues=issues)
def main():
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['init','rank','freeze','claim','update','sync','expand','schedule','state','audit','report'])
    p.add_argument('args',nargs='*');p.add_argument('--batch');o=p.parse_args();a=o.args
    c=db(readonly=o.action=='state')
    if o.action=='init':init(c,read(a[0]));return
    if o.action=='rank':
        for x in rank(c):print(x['domain'],x['hint'],x['entry'],x['reason'][:48])
        return
    t=batch(c,o.batch);b=t['id']
    if o.action=='freeze':
        if a and not read(a[0]):raise ValueError('指定清单不存在或为空')
        freeze(c,t,read(a[0]) if a else None)
    if o.action=='claim':print(json.dumps(claim(c,t,*a),ensure_ascii=False));return
    if o.action=='update':update(c,t,a[0],a[1],json.loads(a[2]))
    if o.action=='expand':print('新增任务',expand(c,t))
    if o.action=='schedule':print('需要验收',schedule(c,t))
    if o.action in ('sync','audit'):guard();sync(c,t,o.action=='audit',full=o.action=='audit')
    s=summary(c,batch(c,b))
    if o.action=='state':print(json.dumps(s,ensure_ascii=False,indent=2));return
    if o.action=='report':
        from delivery import build
        build(c,t)
    print(b,s['batch']['phase'],dict(collections.Counter(j['status'] for j in s['jobs'])),s['issues'])
if __name__=='__main__':main()

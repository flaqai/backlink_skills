"""本机批次启动、增量筛选、品牌接办与快照交付。实际站点交互由本机 SPD 执行。"""
from workflow import *
from discover import run as probe
import subprocess,time
from brand_card import load_card,capabilities
from recovery import recover,next_due
from collections import defaultdict
from urllib.request import Request,urlopen,build_opener,ProxyHandler
CARDS=BASE/'启动卡'
def validate_card(name,conf):
    f=CARDS/conf['card']
    if f.parent.resolve()!=CARDS.resolve() or not f.is_file():raise ValueError(name+' 未定位到品牌启动卡')
    card=load_card(f)
    known={clean(u) for u in re.findall(r"https?://[A-Za-z0-9_./%-]+",' '.join(card.field('官网首页','产品子页','候选子页')))}
    if any(clean(url) not in known for url in [conf['home'],*conf.get('pages',[])]):raise ValueError(name+' 目标与启动卡不符')
    profile=re.search(r'BitBrowser\s*(\d+)',' '.join(card.field('品牌浏览器')),re.I)
    if profile and int(profile[1])!=int(conf['profile']):raise ValueError(name+' 浏览器编号不符')
    return str(f)
def verify_profiles(cfg):
    if os.environ.get('SPD_OFFLINE')=='1':raise ValueError('离线回归不访问真实浏览器、站点或归档')
    guard()
    # 仅访问官方本机两个只读端点，过滤后只保留品牌序号和本机端口。
    local=build_opener(ProxyHandler({}))
    def call(route,payload):
        guard()
        req=Request('http://127.0.0.1:54345/browser/'+route,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
        with local.open(req,timeout=26) as r:
            v=json.load(r)
            if not v.get('success'):raise ValueError('本机浏览器未返回可用资料')
            return v['data']
    requested={int(x['profile']):k for k,x in cfg['brands'].items()}
    profiles={}
    listing=call('list',{'page':0,'pageSize':50})
    for item in listing['list']:
        num=int(item.get('seq') or 0)
        if num in requested:
            k=requested[num]
            if k.lower() not in re.sub('[^a-z0-9]','',item.get('name','').lower()):raise ValueError(k+' 浏览器名称不符，需复核')
            profiles[item['id']]=(k,num)
    if len(profiles)!=len(requested):raise ValueError('指定品牌浏览器不齐')
    ports=call('ports',{})
    result={}
    for pid,(k,num) in profiles.items():
        if not ports.get(pid):continue
        port=int(ports[pid])
        guard()
        with local.open(f'http://127.0.0.1:{port}/json/version',timeout=3) as r:
            v=json.load(r)
            if v.get('Browser') and v.get('webSocketDebuggerUrl'):result[k]=dict(profile=num,port=port)
    if not result:raise ValueError('当前没有已打开且可连接的品牌浏览器')
    atomic(DATA/'profiles.json',result)
    print('浏览器核对完成',list(result),'暂不可用',list(set(requested.values())-set(result)))
def local_history(t,domains):
    guard();hits=defaultdict(set)
    matcher=re.compile(r'(?i)(?<![a-z0-9_-])('+'|'.join(re.escape(d) for d in domains)+r')(?![.a-z0-9_-])')
    for k,conf in t['brands'].items():
        folder=ROOT/'品牌工作区'/(urlsplit(conf['home']).hostname+'工作区')/'投递记录'
        if not folder.exists():raise ValueError(k+' 的投递记录路径需核对')
        for i,p in enumerate(folder.rglob('*')):
            if i%80==0:guard()
            if p.suffix.lower() not in ('.md','.csv','.txt','.json','.jsonl') or p.name.startswith('.'):continue
            with p.open(errors='ignore') as f:
                tail=''
                for part in iter(lambda:f.read(2097152),''):
                    for v in matcher.finditer(tail+part):hits[v[1].lower()].add(k)
                    tail=part[-300:]
    return {k:sorted(v) for k,v in hits.items()}
def candidates(c,t,limit):
    guard();muted={};pool=rank(c,muted,source=t.get('discovery_source'))
    hits=local_history(t,[s['domain'] for s in pool]) if pool else {}
    out=[]
    for s in pool:
        fit=[k for k,v in t['brands'].items() if k not in hits.get(s['domain'],[]) and routing.grade(v,s)[0]>=0]
        if fit:
            out.append({key:s[key] for key in ('domain','entry','decision','reason','access','evidence','categories')}|{'fit':fit})
    atomic(DATA/t['id']/'excluded-review.json',dict(history=hits,conditional=muted))
    atomic(DATA/t['id']/'new-sites.json',out[:limit])
    return out[:limit]

def prepare(c,cfg,waves):
    guard()
    for k,v in cfg['brands'].items():
        card=load_card(validate_card(k,v))
        v['capabilities']={**capabilities(card),**v.get('capabilities',{})}
    init(c,cfg);t=batch(c,cfg['id'])
    if any(rows(c,t['id'])):raise ValueError('本批次已分配，请按原记录续跑')
    if cfg.get('discovery_source')=='web_search':
        import websearch
        if not read(DATA/'web_candidates.json'):
            raise ValueError('缺少公开网络搜索候选，请先运行 websearch.py collect 保存搜索证据')
        for i in range(waves+1):
            guard();picks=candidates(c,t,t['target']*3)
            if len(picks)>=t['target']:
                freeze(c,t,picks[:t['target']]);return
            if i<waves:
                websearch.probe_pending(limit=max(30,t['target']*3),workers=4)
                discover.retry_due(limit=max(4,t['target']//3),workers=3,store=websearch.STORE)
        print('当前有',len(picks),'个有入口的公开搜索候选，未强行补入不合格站点')
        return
    subprocess.run([sys.executable,str(BASE/'sources.py')],check=True)
    for i in range(waves+1):
        guard();picks=candidates(c,t,t['target']*3)
        if len(picks)>=t['target']:
            freeze(c,t,picks[:t['target']]);return
        if i<waves:
            probe('sources_ranked.json',max(30,t['target']*3),4,pattern=r'(?i)(?:ai.*(?:tool|list|directory)|tool.*ai|saas|submit|launch|startup|directory)')
            discover.retry_due(limit=max(4,t['target']//3),workers=3)
    print('当前有',len(picks),'个有入口的候选，未强行补入不合格站点')

def watch(c,t,cursor,timeout):
    end=time.monotonic()+max(0,timeout)
    visual_checked=False
    while True:
        guard()
        due=next_due(c,t['id'])
        # 桌面忙时在本进程等状态变化。空闲后只执行一次接回，不重发原任务。
        pending=False
        if not desktop_mode(t) and not visual_checked and os.environ.get('SPD_OFFLINE')!='1':
            pending=bool(c.execute('''SELECT 1 FROM jobs WHERE batch=? AND
                json_extract(detail,'$.visual.stage') IN ('busy','pending') LIMIT 1''',(t['id'],)).fetchone())
            if pending and not any(j['status'] in ('queued','active') for j in rows(c,t['id'])):
                # 新验证只走原页交接。仅有历史在途任务时，队列本身才会查询原任务。
                visual_checked=True
                close_visual_queue(c,t)
        seconds=max(0,end-time.monotonic())
        if pending and not visual_checked:seconds=min(seconds,10)
        if due and due<=now():
            recover(c,t)
            continue
        if due:seconds=min(seconds,max(0,(datetime.fromisoformat(due)-datetime.now().astimezone()).total_seconds()))
        result=dispatch.wait_for(c,t['id'],cursor,seconds)
        if result['signals'] or result['pause'] or time.monotonic()>=end:return result
def snapshot(c,t):
    s=summary(c,t)
    page=(BASE/'public/index.html').read_text()
    page=page.replace('<link rel="stylesheet" href="/style.css">','<style>'+(BASE/'public/style.css').read_text()+'</style>')
    js=(BASE/'public/app.js').read_text()
    raw=json.dumps(s,ensure_ascii=False).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
    page=page.replace('<script src="/app.js" defer></script>','').replace('</body>','<script>window.SPD_SNAPSHOT='+raw+';window.SPD_SNAPSHOT_AT='+json.dumps(now())+';</script><script>'+js+'</script></body>')
    dest=DATA/t['id']/'看板快照.html';dest.write_text(page);return dest
def close_visual_queue(c,t,*,details=False):
    """Use the Playwright runtime only when this batch has a live verification queue."""
    if desktop_mode(t):raise ValueError('本批由主控处理桌面收尾，禁止调用旧验证队列')
    from visual_queue import view
    jobs=list(rows(c,t['id']));pending=view(jobs)
    result={'state':'checked','processed':0,'items':pending}
    if any(j['status'] in ('active','queued') for j in jobs):
        result.update(state='deferred',items=[])
    elif any(j['status'] in ('verification','unknown') and (j.get('visual') or {}).get('handoff')!='verified' for j in jobs) and pending and not (DATA/t['id']/'交付快照.json').exists():
        if os.environ.get('SPD_OFFLINE')=='1' or os.environ.get('SPD_VERIFY_ONLY')=='1':
            result['state']='isolated'
        else:
            try:
                proc=subprocess.run([str(BASE/'.venv/bin/python'),'-B',str(BASE/'visual_queue.py'),
                         '--batch',t['id'],'--mode','close'],capture_output=True,text=True,
                         timeout=105*len(pending)+25)
                guard()
                if proc.returncode:raise RuntimeError('核对进程未正常结束')
                result=json.loads(proc.stdout)
                if not isinstance(result,dict) or not result.get('state'):raise ValueError('无效回报')
            except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired) as err:
                guard()
                result={'state':'interrupted','error':type(err).__name__}
            sync(c,t,True)
            result['items']=view(list(rows(c,t['id'])))
    return result if details else result['items']

def work_items(c,b):
    return [dict(id=j['id'],brand=j['brand'],owner=j['owner'],round=j['round'],
                 restored=bool(j.get('visual',{}).get('resumed')))
            for j in rows(c,b) if j['status'] in ('active','queued') and j.get('closing_owner')!='lead']

def _wait_until(due):
    while True:
        guard()
        seconds=(datetime.fromisoformat(due)-datetime.now().astimezone()).total_seconds()
        if seconds<=0:return
        time.sleep(min(5,seconds))

def finish(c,t,*,queue=None,network=None,wait_due=None,execute=None,archive=None,
           pause=time.sleep,max_polls=3):
    """Drain available work. With no in-process worker, return a machine action to the active host."""
    import audit_batch,delivery,experience,unattended
    b=t['id'];dest=DATA/b;guard()
    if (dest/'交付快照.json').is_file():return dict(state='archived',batch=b)
    if os.environ.get('SPD_VERIFY_ONLY')=='1':raise ValueError('定期复查不可恢复投递')
    if not any(rows(c,b)):return dict(state='no_sites',batch=b)
    polls=0
    while True:
        guard();t=batch(c,b);sync(c,t,True)
        if t['phase'] not in ('首轮投递','跨品牌复用','集中验收'):break
        if round_mode(t):
            step=round_flow.advance(c,t,network=network,wait_due=wait_due or _wait_until)
            if step is None:continue
            if step['state']!='execute' or execute is None:return step
            before=[(r['id'],r['status'],r['updated'],r.get('visual')) for r in rows(c,b)]
            execute(step['work'])
            guard();sync(c,t,True)
            if before==[(r['id'],r['status'],r['updated'],r.get('visual')) for r in rows(c,b)]:
                raise RuntimeError('执行端未回写，保留原任务，不空转或重复派发')
            continue
        recover(c,t,probe=network)
        work=work_items(c,b)
        if work:
            if execute is None:return dict(state='execute',batch=b,work=work)
            before=[(r['id'],r['status'],r['updated']) for r in rows(c,b)]
            execute(work)
            sync(c,t,True)
            if before==[(r['id'],r['status'],r['updated']) for r in rows(c,b)]:
                raise RuntimeError('执行端未回写，保留原任务，不空转或重复派发')
            continue
        if t['phase']=='首轮投递':
            experience.shared(c,t);expand(c,t);continue
        if expand(c,t,late=True):
            experience.shared(c,t);continue
        due=next_due(c,b)
        if due:
            (wait_due or _wait_until)(due)
            continue
        if desktop_mode(t):
            import desktop_closing
            result=desktop_closing.next_case(c,t)
            guard();sync(c,t,True)
            lease=read(DATA/'desktop-control.json',{}) or {}
            if lease.get('batch')==b and lease.get('kind') in ('desktop-sc','desktop-cu'):
                return dict(state='coordinator_busy',batch=b,job=lease['job'])
            if result is not None:
                if not isinstance(result,dict) or result.get('state')!='desktop_close' or not result.get('request'):
                    raise ValueError('桌面收尾返回无效，未提前归档')
                return dict(result,batch=b)
            # 仍在前台执行时不能归档，也不能再次派发。
            if any(j.get('closing_owner')=='lead' and j.get('closing_state')=='running' for j in rows(c,b)):
                return dict(state='coordinator_busy',batch=b)
            # 没有可接办项时保留主控记录，不回落旧验证队列。
        else:
            result=queue(c,t) if queue else close_visual_queue(c,t,details=True)
            guard();sync(c,t,True)
            if work_items(c,b):continue
            state=result.get('state')
            if state=='verify_ui':return dict(state='verify_ui',batch=b,request=result['request'])
            if state=='busy':
                if polls<max_polls:
                    polls+=1;pause(2);continue
                return dict(state='coordinator_busy',batch=b)
            if state=='isolated':
                raise RuntimeError('离线验收必须提供隔离的验证执行端')
            if state in ('pending','interrupted') and polls<max_polls:
                polls+=1;pause(4);continue
            if state not in ('checked','reserved','pending','interrupted'):
                raise ValueError('无法识别收尾状态，未提前归档')
            unattended.close_unresolved(c,t,state)
        guard();sync(c,t,True)
        if work_items(c,b) or next_due(c,b):continue
        if expand(c,t,late=True):continue
        schedule(c,t);t=batch(c,b);break
    guard();t=batch(c,b)
    report=audit_batch.check(c,t,True)
    atomic(dest/'批次验收.json',report)
    if not report['valid']:return dict(state='audit_failed',batch=b,errors=report['errors'])
    if os.environ.get('SPD_OFFLINE')=='1' and archive is None:
        raise RuntimeError('离线验收须指向临时归档')
    guard()
    meta=delivery.build(c,t)
    (archive or delivery.archive)(c,t)
    guard()
    reviewed=read(dest/'review.json')
    atomic(dest/'交付快照.json',dict(source=reviewed['source'],credit=reviewed['credit'],at=now()))
    # Stop only the monitor belonging to this batch. The end marker never cancels a user pause.
    if (read(DATA/'credit.json',{}) or {}).get('batch')==b:(DATA/'END_MONITOR').touch()
    return dict(state='archived',batch=b,counts=meta['counts'],verification_stats=meta['verification_stats'])


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=('profiles','prepare','review','snapshot','handoff','finalize','watch','recover'))
    parser.add_argument('--config',type=Path);parser.add_argument('--waves',type=int,default=3);parser.add_argument('--batch')
    parser.add_argument('--after',type=int,default=0);parser.add_argument('--timeout',type=float,default=180)
    o=parser.parse_args();guard();c=db()
    if o.action=='prepare':
        if not o.config:parser.error('新任务需要本批配置')
        prepare(c,read(o.config),o.waves);return
    if o.action=='profiles':verify_profiles(batch(c,o.batch) if not o.config else read(o.config));return
    t=batch(c,o.batch)
    if o.action=='watch':print(json.dumps(watch(c,t,o.after,o.timeout),ensure_ascii=False));return
    if o.action=='recover':print('恢复任务',recover(c,t));return
    if o.action=='review':print('可派发候选',len(candidates(c,t,t['target']*3)));return
    if o.action=='snapshot':print(snapshot(c,t));return
    sync(c,t,True)
    js=list(rows(c,t['id']))
    if o.action=='handoff':
        for k,conf in t['brands'].items():
            active=[j['id'] for j in js if j['brand']==k and j['status'] in ('queued','active')]
            print(k,validate_card(k,conf),'品牌浏览器',conf['profile'],'待执行',active)
        for j in js:
            if j['status'] in ('blocked','unknown','verification'):print(j['brand'],j['id'],j['entry'],j['reason'],j['next'])
    if o.action=='finalize':
        result=finish(c,t)
        print(json.dumps(result,ensure_ascii=False))
        if result['state']=='audit_failed':raise SystemExit(1)
if __name__=='__main__':main()

"""每轮独立执行、收尾、核验。只在批次数据库内保存进度，历史批次不补写。"""
import hashlib
import contextlib, fcntl
import json
import dispatch
from budget import guard, now, atomic

SCHEMA = """
CREATE TABLE IF NOT EXISTS round_runs(
 batch TEXT NOT NULL, round INTEGER NOT NULL CHECK(round IN (1,2)),
 stage TEXT NOT NULL CHECK(stage IN ('ordinary','closing','review','done')),
 started_at TEXT NOT NULL, closing_at TEXT, review TEXT, PRIMARY KEY(batch,round)
);
"""

def enabled(t):
    return bool(t and t.get('round_workflow') == 2 and t.get('closing_mode') == 'desktop'
                and not t.get('verification_test'))

def decorate(c,t):
    if not enabled(t):return
    rows = list(c.execute('SELECT * FROM round_runs WHERE batch=? ORDER BY round',(t['id'],))) if dispatch.table(c,'round_runs') else []
    t.update(current_round=0,current_stage='setup',round_reviews=[])
    for row in rows:
        review=json.loads(row['review']) if row['review'] else {}
        t['round_reviews'].append(dict(round=row['round'],stage=row['stage'],started_at=row['started_at'],
                                       closing_at=row['closing_at'],**review))
        t.update(current_round=row['round'],current_stage=row['stage'])
    if t['phase'].startswith(('投递已核对','本轮已核对','已完成')):
        t.update(current_round=0,current_stage='done')

def begin(c,b,r):
    c.execute("INSERT INTO round_runs(batch,round,stage,started_at) VALUES(?,?,'ordinary',?)",(b,r,now()))
    dispatch.signal(c,b,'常规投递',f'第 {r} 轮开始，按品牌执行。',f'ordinary/{r}')

@contextlib.contextmanager
def active_slot(directory,r,*,transition=False):
    """普通执行共享锁，汇总独占锁。进程中断由操作系统释放，不依赖时间推断。"""
    with (directory/f'.R{r}-ordinary.lock').open('a') as handle:
        try:
            fcntl.flock(handle,(fcntl.LOCK_EX if transition else fcntl.LOCK_SH)|fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True

def eligible(j):
    return j.get('reuse')=='yes' and j.get('status') in {'accepted','pending','scheduled','published','duplicate'}

def decision_fingerprint(jobs,r):
    fields=('id','brand','domain','status','reuse','target','attempts','observation','submission_run','closing_state','evidence','dedup','barrier','reason')
    values=[[j.get(k) for k in fields] for j in jobs if j['round']==r]
    return hashlib.sha256(json.dumps(values,separators=(',',':')).encode()).hexdigest()

def pending_checks(c,b,r):
    return c.execute("""SELECT 1 FROM cooldowns cd JOIN jobs j ON j.id=cd.job AND cd.batch=j.batch
      WHERE cd.batch=? AND j.round=? AND cd.state IN ('waiting','checking') LIMIT 1""",(b,r)).fetchone()

def require_done(c,t,r,jobs):
    """Inside the expansion or scheduling transaction. No independent CLI can skip a stage."""
    b=t['id']
    row=c.execute("SELECT review FROM round_runs WHERE batch=? AND round=? AND stage='done'",(b,r)).fetchone()
    if not row or not row[0]:raise ValueError(f'第 {r} 轮尚未完成收尾和验收')
    if pending_checks(c,b,r) or json.loads(row[0])['fingerprint']!=decision_fingerprint(jobs,r):
        raise ValueError(f'第 {r} 轮验收后记录已变更，须重新核对')

def advance(c,t,*,network=None,wait_due=None):
    """One call advances through empty stages, or returns the next host action."""
    import workflow as w, recovery, audit_batch, experience, desktop_closing as desktop
    b=t['id'];r=t['current_round'];stage=t['current_stage']
    if r not in (1,2):raise ValueError('缺少批次轮次进度')
    def reply(state,**kw):return dict(batch=b,round=r,stage=stage,state=state,**kw)
    if stage=='ordinary':
        recovery.recover(c,t,probe=network)
        work=[dict(id=j['id'],brand=j['brand'],owner=j['owner'],round=r,
                   restored=bool(j.get('visual',{}).get('resumed')))
              for j in w.rows(c,b) if j['round']==r and j['status'] in ('active','queued') and j.get('closing_owner')!='lead']
        if work:return reply('execute',work=work)
        due=recovery.next_due(c,b)
        if due:
            wait_due(due)
            return
        guard()
        with active_slot(w.DATA/b,r,transition=True) as free:
            if not free:return reply('coordinator_busy',reason='本轮仍在核对提交结果')
            w.sync(c,t,True)
            with w.tx(c):
                if pending_checks(c,b,r):return
                if any(j['round']==r and j['status'] in ('active','queued') for j in w.rows(c,b)):return
                cur=c.execute("UPDATE round_runs SET stage='closing',closing_at=? WHERE batch=? AND round=? AND stage='ordinary'",(now(),b,r))
                if cur.rowcount:
                    w.log(c,b,f'第 {r} 轮常规处理结束，开始主控收尾。')
                    dispatch.signal(c,b,'集中收尾',f'第 {r} 轮，主控按品牌逐站接办。',f'closing/{r}')
        return
    if stage=='closing':
        case=desktop.next_case(c,t)
        guard();w.sync(c,t,True)
        lease=w.read(w.DATA/'desktop-control.json',{}) or {}
        if lease.get('kind')=='sc-ended':
            with desktop.v.coordinator() as held:
                if not held:return reply('coordinator_busy')
                lease=desktop.v.desktop_reserved()
        if lease and (case or lease.get('batch')==b):return reply('coordinator_busy')
        if case:
            req=case['request']
            if req.get('round')!=r:raise ValueError('收尾任务不属于当前轮次')
            return reply('desktop_close',request=req)
        with w.tx(c):
            if any(j.get('closing_state')=='running' for j in w.rows(c,b) if j['round']==r):
                return reply('coordinator_busy')
            c.execute("UPDATE round_runs SET stage='review' WHERE batch=? AND round=? AND stage='closing'",(b,r))
        return
    if stage=='review':
        report=audit_batch.check(c,t)
        guard()
        jobs=[j for j in w.rows(c,b) if j['round']==r]
        errors=report['errors']
        if pending_checks(c,b,r):errors.append('本轮尚有网络补查')
        for j in jobs:
            if j['status'] in ('queued','active') or j.get('closing_state') in ('ready','running'):
                errors.append(j['id']+' 尚未结束')
            if j.get('visual',{}).get('stage')=='desktop_verification':
                errors.append(j['id']+' 仍在等待收尾')
        report.update(valid=not errors,round=r)
        if errors:
            atomic(w.DATA/b/f'R{r}-验收.json',report)
            return reply('audit_failed',errors=errors)
        if r==1:experience.shared(c,t)
        digest=decision_fingerprint(jobs,r)
        summary=dict(at=now(),total=len(jobs),reusable=sum(eligible(j) for j in jobs),
                     blocked=sum(j['status'] in ('blocked','verification') for j in jobs),
                     confirmed=sum(bool(j.get('native_receipt')) for j in jobs),fingerprint=digest)
        guard()
        with w.tx(c):
            if digest!=decision_fingerprint(w.rows(c,b),r):return
            done=c.execute("UPDATE round_runs SET stage='done',review=? WHERE batch=? AND round=? AND stage='review'",
                           (json.dumps(summary),b,r))
            if not done.rowcount:return
            msg=f"第 {r} 轮验收完成，{len(jobs)} 项，已核实可复用 {summary['reusable']} 站。"
            w.log(c,b,msg);dispatch.signal(c,b,'本轮验收',msg,f'review/{r}')
            atomic(w.DATA/b/f'R{r}-验收.json',dict(report,summary=summary))
        return
    if stage=='done':
        if r==1:w.expand(c,t)
        else:w.schedule(c,t)
        return
    raise ValueError('未知的轮次阶段')

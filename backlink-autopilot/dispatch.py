"""执行端直接写入事件和时间段；主控只等批次节点或确实需要干预的事件。"""
import time
from datetime import datetime,timedelta
import re,json
from budget import now,halt

SCHEMA = """
CREATE TABLE IF NOT EXISTS job_spans(batch TEXT NOT NULL,job TEXT NOT NULL,kind TEXT NOT NULL,started TEXT NOT NULL,ended TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_span ON job_spans(batch,job) WHERE ended IS NULL;
CREATE TABLE IF NOT EXISTS signals(id INTEGER PRIMARY KEY,batch TEXT NOT NULL,kind TEXT NOT NULL,message TEXT NOT NULL,at TEXT NOT NULL,identity TEXT NOT NULL,UNIQUE(batch,identity));
CREATE INDEX IF NOT EXISTS signals_batch ON signals(batch,id);
CREATE TABLE IF NOT EXISTS imported_records(batch TEXT,brand TEXT,round INT,digest TEXT,PRIMARY KEY(batch,brand,round));
CREATE TABLE IF NOT EXISTS routes(batch TEXT,domain TEXT,access TEXT,categories TEXT,PRIMARY KEY(batch,domain));
CREATE TABLE IF NOT EXISTS cooldowns(batch TEXT,job TEXT,due TEXT,checks INT,state TEXT,note TEXT,PRIMARY KEY(batch,job));
"""
def table(c,name):
    return c.execute("select 1 from sqlite_master where type='table' and name=?",(name,)).fetchone() is not None

def signal(c,b,kind,msg,key):
    c.execute('INSERT OR IGNORE INTO signals(batch,kind,message,at,identity) VALUES(?,?,?,?,?)',(b,kind,msg,now(),key))

def recent(c,b,after=0,limit=10):
    if not table(c,'signals'):return []
    return [dict(r) for r in c.execute('SELECT id,kind,message,at FROM signals WHERE batch=? AND id>? ORDER BY id DESC LIMIT ?',(b,after,limit))]

def wait_for(c,b,after,seconds):
    # 没有活动时只在本进程里等，既不读取工作簿，也不触发审计。
    until=time.monotonic()+seconds
    while True:
        stopped=halt()
        items=[dict(r) for r in c.execute(
            'SELECT id,kind,message,at FROM signals WHERE batch=? AND id>? ORDER BY id LIMIT 50',(b,after))]
        if items or stopped or time.monotonic()>=until:
            return {'cursor':items[-1]['id'] if items else after,'signals':items,'pause':stopped}
        time.sleep(min(1,max(0,until-time.monotonic())))

def span(c,b,q,kind,stamp=None):
    last=c.execute('SELECT kind,started FROM job_spans WHERE batch=? AND job=? AND ended IS NULL',(b,q)).fetchone()
    if last and last['kind']==kind:return
    stamp=stamp or now()
    if last:
        if datetime.fromisoformat(stamp)<datetime.fromisoformat(last['started']):stamp=last['started']
        c.execute('UPDATE job_spans SET ended=? WHERE batch=? AND job=? AND ended IS NULL',(stamp,b,q))
    if kind:
        c.execute('INSERT INTO job_spans VALUES(?,?,?,?,NULL)',(b,q,kind,stamp))

def pause_active(c,b):
    for row in list(c.execute("SELECT job FROM job_spans WHERE batch=? AND ended IS NULL AND kind!='wait'",(b,))):
        span(c,b,row['job'],'wait')

def network_only(j):
    if (j.get('closing_owner') or j.get('original')!='unavailable' or j.get('reuse') in ('no','brand')
        or any(j.get(k) for k in ('attempts','registration','login','observation','pending_action','verification_pending','submission_run','native_receipt','fields_entered'))):
        return False
    s=j.get('reason','')
    if re.search('403|429|禁止|验证|拒绝|审批|限流|安全检查|浏览器检查|付费|待审|已提交|未保存|placeholder|captcha',s,re.I):return False
    return (j.get('barrier')=='network' or bool(re.search('超时|连接失败|断网|网络异常|连接异常|SOCKS|ERR_CONNECTION|ERR_NAME_NOT_RESOLVED|TimeoutError',s,re.I)))

def changed(c,b,j,d):
    q=j['id']
    if not j.get('owner'):return
    state=d['status']
    rechecking=state=='active' and j['status'] not in ('active','queued')
    if rechecking:span(c,b,q,'recheck')
    if state not in ('queued','active'):
        span(c,b,q,None)
    if network_only(d):
        due=(datetime.now().astimezone()+timedelta(minutes=2)).isoformat(timespec='seconds')
        span(c,b,q,'wait')
        c.execute("INSERT INTO cooldowns VALUES(?,?,?,0,'waiting','原站连接失败') ON CONFLICT(batch,job) DO UPDATE SET due=excluded.due,state=CASE WHEN checks>=3 THEN 'finished' ELSE 'waiting' END WHERE state='restored'",(b,q,due))
    else:
        c.execute("UPDATE cooldowns SET state='closed' WHERE batch=? AND job=? AND state IN ('waiting','checking')",(b,q))
    if state in ('blocked','verification','unknown'):
        # 同类问题合并到一条消息，不逐站打断。
        if d.get('pending_action') or d.get('observation')=='dispatch uncertain' and d.get('attempts')==0:return
        if re.search('审批|接管|需用户|人工验证',d['reason']) or state=='verification':
            key='verification' if state=='verification' else 'handoff'
            signal(c,b,'待集中处理','存在单站阻塞，其它站继续，收尾由主控自动核查。',key)
        n=c.execute("SELECT count(*) FROM cooldowns WHERE batch=? AND state='waiting'",(b,)).fetchone()[0]
        if n>=3:signal(c,b,'连接异常','多个站点连接失败，已排入只读复查。','network')
    if state not in ('queued','active'):
        if state=='unknown' and not d.get('attempts') and not d.get('outcome_checks'):return
        row=c.execute("""SELECT count(*) FROM jobs WHERE batch=? AND round=? AND brand=? AND json_extract(detail,'$.status') IN ('queued','active')""",(b,j['round'],j['brand'])).fetchone()
        if row[0]==0:
            end=c.execute("SELECT max(rowid) FROM jobs WHERE batch=? AND brand=? AND round=?",(b,j['brand'],j['round'])).fetchone()[0]
            signal(c,b,'品牌队列完成',f"{j['brand']} 第 {j['round']} 轮已逐站记录，待汇总。",f"done/{end}")

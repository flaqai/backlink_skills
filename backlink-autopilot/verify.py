"""定期验收用匿名公开页面。只读，任何情况下都不调用提交端。"""
import argparse, json, sys, re, time, fcntl, os
from datetime import date
from urllib.parse import urlsplit,urljoin
from workflow import DATA,guard,db,batch,rows,log,sync,now,tx,POSITIVE,match_target,clean,same,halt,scrub,read,atomic
from discover import fetch
def valid_detail(link,domain):
    u=urlsplit(clean(link))
    return bool(u.hostname and same(u.hostname,domain) and u.path.strip('/') and not re.search(r'(^|/)(?:submit|add-tool|search|category|tag|login|register|dashboard|admin|account|api|oauth|auth|checkout)([/.-]|$)',u.path,re.I))
def shortlist(home,j):
    key=re.sub(r'[^a-z0-9]','',j['brand'].lower())
    out=[]
    for href,caption in home.links:
        dest=clean(urljoin(home.url,href))
        if not valid_detail(dest,j['domain']):continue
        words=re.findall(r'[a-z0-9]+',(caption+' '+urlsplit(dest).path).lower())
        if key and any(w==key or w==key+'ai' for w in words) and dest not in out:out.append(dest)
    return out[:3]
def proof(j,load=fetch):
    host=j['domain'];target=j.get('target','')
    if not target:return {'ok':False,'note':'缺少实际投递目标，保留待核'}
    listing=j.get('public_url','')
    if valid_detail(listing,host):urls=[listing]
    else:
        home=load('https://'+host+'/',host)
        urls=shortlist(home,j)
    if not urls:return {'ok':False,'note':'未找到可核验的详情页，需补查站内搜索或回执，未断定未收录'}
    found=''
    for u in urls:
        guard()
        pg=load(u,host)
        if not valid_detail(pg.url,host):continue
        identity=' '.join(getattr(pg,'heading',[])).strip() or pg.title
        if not re.search(r'(?<![a-z0-9])'+re.escape(j['brand'])+r'(?:ai)?(?![a-z0-9])',identity,re.I):continue
        for href,label in getattr(pg,'primary',pg.links):
            if re.search('recommended|related|sponsored|alternative|相关推荐|类似产品',label,re.I):continue
            link=clean(urljoin(pg.url,href))
            if match_target(target,link):
                return dict(ok=True,listing=pg.url,outbound=link,sha=pg.sha,note='已在公开详情页核实指向实投网址的链接')
            if link and urlsplit(link).hostname.removeprefix('www.')==urlsplit(target).hostname.removeprefix('www.'):found=link
    return {'ok':False,'note':('仅发现同域其它路径，待人工核实 '+found) if found else '未在可读详情中找到匹配链接，需补查动态内容或跳转'}
def store_result(c,b,j,p):
    at=now();ok=bool(p.get('ok'));note=scrub(p['note'])
    with tx(c):
        info=json.loads(c.execute('SELECT detail FROM jobs WHERE batch=? AND id=?',(b,j['id'])).fetchone()[0])
        if info['target']!=j['target']:raise ValueError('目标已变化，请重新核验')
        if ok and not (valid_detail(p['listing'],j['domain']) and match_target(j['target'],p['outbound'])):raise ValueError('平台或出站网址不符')
        c.execute('INSERT INTO inspected VALUES(?,?,?,?,?,?,?)',(b,j['id'],at,p.get('listing',''),p.get('outbound',''),int(ok),json.dumps(dict(p,note=note),ensure_ascii=False)))
        info.update(check_at=at,check_note=note,check_state='verified' if ok else ('unreachable' if p.get('error') else 'inconclusive'))
        if ok:
            info.update(status='published',last_verified=at,public_url=p['listing'],outbound=p['outbound'],verified=True,next='按计划复查链接是否仍然有效')
        elif not p.get('error'):
            info['verified']=False;info['indexed']=False
            if info['status']=='published':
                from workflow import LUT
                info['status']=LUT.get(info.get('original'),'pending')
                if info['status']=='published':info['status']='pending'
        c.execute('UPDATE jobs SET detail=?,updated=? WHERE id=?',(json.dumps(info,ensure_ascii=False),at,j['id']))
        log(c,b,j['brand']+' · '+j['domain']+' · '+note)
def active_checks(c,b=None):
    today=str(date.today())
    for row in c.execute("SELECT * FROM checks WHERE due<=? AND status IN ('待执行','待补查') ORDER BY due",(today,)):
        if b and row['batch']!=b:continue
        meta=json.loads(row['detail'])
        if meta.get('retry_on',today)<=today:yield row
def verify(c,t,force=False,load=fetch,unchecked=False):
    guard();sync(c,t,True);b=t['id'];today=str(date.today())
    due=list(active_checks(c,b))
    if not due and not force:return []
    out=[];failed=[]
    for j in list(rows(c,b)):
        if j['status'] not in POSITIVE|{'reported','email_sent','unknown'} or (unchecked and j.get('check_at')):continue
        if not force and not any(row['status']=='待执行' or j['id'] in json.loads(row['detail']).get('retry_jobs',[]) for row in due):continue
        guard()
        if not force and j.get('check_at','')[:10]==today:
            if j.get('check_state')=='unreachable':failed.append(j['id'])
            continue
        try:r=proof(j,load)
        except Exception as ex:r={'error':True,'note':'公开页暂时无法核验 · '+scrub(str(ex))[:120]}
        guard();store_result(c,b,j,r);out.append((j['id'],r['note']))
        if r.get('error'):failed.append(j['id'])
    with tx(c):
        for row in due:
            meta=json.loads(row['detail'])
            errors=failed if row['status']=='待执行' else [j for j in failed if j in meta.get('retry_jobs',[])]
            if errors:
                from datetime import timedelta
                count=meta.get('failure_count',0)+1
                meta.update(failure_count=count,retry_jobs=errors,retry_on=str(date.today()+timedelta(days=1)))
                status='待补查' if count<=3 else '待人工核对'
            else:
                status='已执行';meta.update(retry_jobs=[])
            c.execute('UPDATE checks SET status=?,detail=? WHERE batch=? AND due=? AND kind=?',(status,json.dumps(meta),b,row['due'],row['kind']))
        if due or out:log(c,b,f'公开核验 · 检查 {len(out)} 项，访问失败 {len(failed)} 项，逐站证据保留在原批次')
    return out
def due_batches(c):
    return sorted(set(x['batch'] for x in active_checks(c)))
def main():
    p=argparse.ArgumentParser();p.add_argument('--now',action='store_true');p.add_argument('--unchecked',action='store_true');p.add_argument('--batch');p.add_argument('--scheduled',action='store_true');a=p.parse_args()
    if (DATA/'STOP').exists() or (DATA/'PAUSE').exists():return
    with (DATA/'review.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        c=db();bs=due_batches(c) if a.scheduled else [batch(c,a.batch)['id']]
        if a.batch:bs=[b for b in bs if b==a.batch]
        if not bs:return
        for b in bs:
            if a.scheduled:
                # 复查沿用对应批次归档的额度设置，不能将当前会话的设置套给其它批次。
                from credit_watch import query
                import budget
                os.environ['SPD_VERIFY_ONLY']='1'
                closed=read(DATA/b/'交付快照.json',{}) or {}
                receipt=closed.get('credit',{})
                budget.review_observe=bool(budget.observe_only(receipt) and receipt.get('batch')==b)
                budget.review_balance=None
                budget.review_threshold=receipt.get('threshold') if receipt.get('threshold') is not None else budget.DEFAULT_THRESHOLD
                if not budget.review_observe:
                    try:bal=query()
                    except Exception:raise SystemExit('余额暂不可用，等下一轮只读复查')
                    if bal<=budget.review_threshold:
                        (DATA/b/'复查余额不足').touch()
                        continue
                    budget.review_balance=(bal,time.time())
            guard()
            print(b,verify(c,batch(c,b),a.now,unchecked=a.unchecked and not a.scheduled))
            if a.scheduled:
                if not c.execute("SELECT 1 FROM checks WHERE batch=? AND status IN ('待执行','待补查')",(b,)).fetchone():
                    c.execute('UPDATE batches SET phase=? WHERE id=?',('已完成定期复查',b))
                from delivery import build
                print(build(c,batch(c,b))['counts'])
if __name__=='__main__':main()

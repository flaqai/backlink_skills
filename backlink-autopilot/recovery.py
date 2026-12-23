"""延迟补查只读取公开入口。未发生任何外部动作且入口恢复后，交回原品牌。"""
from workflow import *
import time

def next_due(c,b):
    if not dispatch.table(c,'cooldowns'):return None
    return c.execute("SELECT MIN(due) FROM cooldowns WHERE batch=? AND state IN ('waiting','checking')",(b,)).fetchone()[0]

def inspect_entry(j):
    if not same(urlsplit(j['entry']).hostname or '',j['domain']):
        return False,'站外入口未能确认，不另行投递'
    page=discover.fetch(j['entry'],j['domain'])
    if not same(urlsplit(page.url).hostname or '',j['domain']):return False,'入口已变化'
    info=discover.assess({'domain':j['domain'],'entry':j['entry'],'resolved':page.url,'screen':getattr(page,'screen',None),
                          'fields':page.inputs,'excerpt':' '.join(page.chunks)[:1350]})
    if info['decision']=='exclude':return False,info['reason']
    if re.search('captcha|checking your browser|turnstile|人机验证',' '.join(page.chunks)[:500],re.I):
        return False,'进入验证页，保留原记录'
    return bool(info['decision']=='candidate' or (len(page.inputs)>1 and re.search('submit|提交|收录|listing',' '.join(page.chunks),re.I))),info['reason']

def recover(c,t,probe=None,limit=6):
    guard()
    b=t['id'];probe=probe or inspect_entry
    if batch(c,b)['phase'] not in ('首轮投递','跨品牌复用','集中验收'):return []
    sync(c,t,True)
    due=list(c.execute("""SELECT job,checks FROM cooldowns WHERE batch=? AND state IN ('waiting','checking') AND due<=?
                           ORDER BY due LIMIT ?""",(b,now(),limit)))
    restored=[]
    for row in due:
        guard();q=row['job'];attempt=row['checks']+1
        with tx(c):
            if batch(c,b)['phase'] not in ('首轮投递','跨品牌复用','集中验收'):break
            j=next(v for v in rows(c,b) if v['id']==q)
            if not dispatch.network_only(j) or attempt>3:
                c.execute("UPDATE cooldowns SET state='finished' WHERE batch=? AND job=?",(b,q));continue
            lease=(datetime.now().astimezone()+timedelta(minutes=3)).isoformat(timespec='seconds')
            n=c.execute("""UPDATE cooldowns SET state='checking',due=?,checks=checks+1
                           WHERE batch=? AND job=? AND state IN ('waiting','checking') AND due<=? AND checks=?""",(lease,b,q,now(),attempt-1))
            if not n.rowcount:continue
            dispatch.span(c,b,q,'recheck')
        try:
            ok,reason=probe(j)
        except (ValueError,OSError,TimeoutError) as exc:
            ok=False;reason=scrub(exc)
        except Exception as exc:
            ok=False;reason=type(exc).__name__
        guard()
        p=path(b,j['brand'],j['round'])
        with record_lock(p):
            raw,site=find_site(p,q)
            live=parsejob(t,j,site['fields'])
            with tx(c):
                dispatch.span(c,b,q,None)
                current=c.execute('SELECT state,checks FROM cooldowns WHERE batch=? AND job=?',(b,q)).fetchone()
                if not current or current['state']!='checking' or current['checks']!=attempt:continue
                if not dispatch.network_only(live) or live['entry']!=j['entry'] or batch(c,b)['phase'] not in ('首轮投递','跨品牌复用','集中验收'):
                    c.execute("UPDATE cooldowns SET state='closed' WHERE batch=? AND job=?",(b,q));continue
                if ok:
                    guard()
                    save_site(p,raw,site,{'Status':'not attempted','Last checked':now(),'Exact result':'公开入口已恢复，交回原品牌重新核实，尚未提交。',
                             'Previous network evidence':live['evidence'],'Follow-up':'先核实原品牌会话、表单和去重，不自动发送。'})
                    info=json.loads(c.execute('SELECT detail FROM jobs WHERE id=?',(q,)).fetchone()[0])
                    info.update(status='queued',original='not attempted',reason='入口已恢复，待原品牌核实',next='核实页面与品牌去重')
                    c.execute('UPDATE jobs SET owner=?,detail=?,updated=? WHERE id=?',('',json.dumps(info,ensure_ascii=False),now(),q))
                    c.execute("UPDATE cooldowns SET state='restored',note=? WHERE batch=? AND job=?",(scrub(reason),b,q))
                    dispatch.signal(c,b,'入口恢复',j['brand']+' · '+j['domain']+' 已可访问，交还原品牌',q+f'/restored/{attempt}')
                    restored.append(q)
                else:
                    retry=(datetime.now().astimezone()+timedelta(minutes=5*attempt)).isoformat(timespec='seconds')
                    terminal=attempt>=3 or re.search('验证|拒绝|403|429|付费|强制|站外入口|需人工',str(reason))
                    state='finished' if terminal else 'waiting'
                    if state=='waiting':dispatch.span(c,b,q,'wait')
                    c.execute('UPDATE cooldowns SET state=?,note=?,due=? WHERE batch=? AND job=?',(state,scrub(reason),retry,b,q))
                log(c,b,f"{j['brand']} · {j['domain']} · 第 {attempt} 次只读复查，"+('入口恢复' if ok else scrub(reason)[:120]))
    return restored

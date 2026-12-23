"""按品牌任务、轮次、执行阶段核对证据。只读账本，绝不从余额变化推算用量。"""
from __future__ import annotations
import json
import re
from pathlib import Path
from timing import _number, _timestamp, stage_times

_POSITIVE = {'accepted', 'pending', 'scheduled', 'published'}
_TERMINAL = {'resolved', 'stopped', 'uncertain', 'not_dispatched', 'blocked'}


def _date(value):
    dt = _timestamp(value)
    return dt.isoformat() if dt else None


def _elapsed(start, end):
    a, b = _timestamp(start), _timestamp(end)
    return round((b - a).total_seconds(), 3) if a and b and b >= a else None


def fields(f):
    """仅纳入有单位的数值与白名单状态。跳过任意文本、页面身份、原始截图。"""
    x = {}
    if (f.get('Verification encountered') == 'yes' or f.get('Verification queued at')
            or f.get('Verification proof kind') in {'challenge','widget','site','pass'}
            or f.get('Verification baseline') or f.get('Verification evidence') or f.get('AV stage')):
        x['verification'] = True
    if f.get('AV stage') in {'offered','running','verified','joint_check','desktop','blocked','readonly','unavailable'}:
        x['av_stage'] = f['AV stage']
    for key, source in [('av_attempts','AV attempts'),('av_actions','AV actions'),('av_passed','AV passed'),
                        ('av_detected','AV detected'),('av_calls','AV calls'),
                        ('av_interaction_attempts','AV interaction attempts'),('av_interactions','AV interactions'),
                        ('av_dispatch_seconds','AV dispatch seconds'),
                        ('skydive_dispatches','Skydive dispatches'),('skydive_passes','Skydive passes'),
                        ('skydive_seconds','Skydive seconds'),('skydive_dispatch_seconds','Skydive dispatch seconds'),
                        ('closing_requests','Closing requests'),('av_seconds','AV seconds'),
                        ('closing_seconds','Closing seconds'), ('ordinary_tokens','Ordinary tokens'),
                        ('ordinary_credits','Ordinary credits'), ('closing_tokens','Closing tokens'),
                        ('closing_credits','Closing credits')]:
        value = _number(f.get(source), integer=not key.endswith(('_seconds','_credits')))
        if value is not None:
            x[key] = value
    if f.get('AV passed') in ('yes','no'):
        x['av_passed'] = int(f['AV passed']=='yes')
    if f.get('Closing accepted') in ('yes','no'):
        x['closing_accepted'] = f['Closing accepted']=='yes'
    if f.get('Closing tool') in ('skydive','computer_use'):
        x['closing_tool'] = f['Closing tool']
    if f.get('Closing outcome') in ('not_dispatched','uncertain','receipt'):
        x['closing_outcome'] = f['Closing outcome']
    if f.get('Closing timing note') or f.get('First stage evidence'):
        x['partial_timing'] = True
    for key, name in (('closing_start','Closing started at'),('closing_end','Closing ended at')):
        stamp = _date(f.get(name))
        if stamp:
            x[key] = stamp
    return x


def _has_receipt(j):
    return j.get('status') in _POSITIVE and bool(j.get('native_receipt') and j.get('evidence'))


def facts(j):
    """区分交给工具、验证动作和业务回执。常规控件辅助不进入验证统计。"""
    v, e = j.get('visual') or {}, j.get('stage_evidence') or {}
    state = j.get('closing_state') or v.get('closing_state')
    tool = e.get('closing_tool') or v.get('tool')
    closing = bool(state or j.get('closing_owner')=='lead' or v.get('closing_owner')=='lead'
                   or v.get('stage','').startswith('desktop_'))
    av_attempt = bool(e.get('av_attempts') or e.get('av_calls') or v.get('av_attempts'))
    av_action = bool(e.get('av_actions') or e.get('av_interactions') or v.get('av_actions'))
    av_pass = bool(e.get('av_passed') or v.get('av_passed')) and not v.get('widget')
    av = bool(e.get('av_detected') or av_attempt or av_action or av_pass or v.get('agent_reviews'))
    gate = bool(e.get('verification') or v.get('queued_once') or v.get('verification_encountered')
                or v.get('av_stage') or av or v.get('sc_actions') or j.get('barrier')=='captcha'
                or j.get('original')=='blocked — manual verification' or j.get('status')=='verification')
    approved = av_pass or (v.get('handoff')=='verified' and not v.get('widget'))
    sc = bool(v.get('skydive_started') or (e.get('closing_accepted') and tool=='skydive'))
    cu = bool(e.get('closing_accepted') and tool=='computer_use')
    requests = _number(e.get('closing_requests') if 'stage_evidence' in j else v.get('closing_requests'), integer=True)
    receipt = _has_receipt(j)
    # 当前台只有历史结果核对或陈旧回执时，不给收尾增加收件。
    new = bool(closing and receipt and requests == 1 and
               (e.get('closing_outcome')=='receipt' or
                (state=='resolved' and j.get('observation')=='receipt matched')))
    return dict(gate=gate,closing=closing,closed=state in _TERMINAL,sc=sc,cu=cu,
                av=av,av_attempt=av_attempt,av_action=av_action,av_pass=av_pass,passed=approved,
                requests=requests,receipt=receipt,new=new,tool=tool)


def verification_stats(jobs):
    """兼容早期看板。queued 是验证或前台收尾任务的并集，gate 是确认遇到验证的子集。"""
    x = dict(queued=0,gate=0,desktop=0,av=0,av_detected=0,av_calls=0,av_attempts=0,
             av_passed=0,av_interactions=0,sc=0,cu=0,av_actions=0,skydive_dispatches=0,
             skydive_passes=0,sc_actions=0,joint=0,widget=0,passed=0,resumed=0,confirmed=0,unresolved=0)
    times = {'av_seconds':[],'av_dispatch_seconds':[],'sc_seconds':[],'skydive_seconds':[],
             'skydive_dispatch_seconds':[]}
    for j in jobs:
        v, e = j.get('visual') or {}, j.get('stage_evidence') or {}
        f = facts(j)
        if not (f['gate'] or f['closing']):
            continue
        x['queued'] += 1
        for key, metric in [('gate','gate'),('desktop','closing'),('av','av'),('av_detected','av'),
                            ('av_calls','av_attempt'),('av_attempts','av_attempt'),
                            ('av_actions','av_action'),('av_interactions','av_action'),
                            ('av_passed','av_pass'),('sc','sc'),('cu','cu'),('passed','passed')]:
            x[key] += int(f[metric])
        for key, source in (('skydive_dispatches','skydive_dispatches'),
                            ('skydive_passes','skydive_passes')):
            x[key] += int(_number(e.get(source),integer=True) or 0)
        for metric in ('joint','widget','resumed','sc_actions'):
            x[metric] += int(bool(v.get(metric)))
        recovered = v.get('resumed') and f['receipt'] and j.get('form')
        x['confirmed'] += int(bool(recovered or f['new']))
        x['unresolved'] += int(not f['receipt'] and
            j.get('status') not in ('active','queued','retry') and
            ((f['closing'] and f['closed']) or
             (not f['closing'] and v.get('handoff')!='verified' and not f['passed'])))
        for key, sec in [('av_seconds',e.get('av_seconds',v.get('av_seconds'))),
                         ('av_dispatch_seconds',e.get('av_dispatch_seconds')),
                         ('sc_seconds',v.get('skydive_seconds')),
                         ('skydive_seconds',e.get('skydive_seconds',v.get('skydive_seconds'))),
                         ('skydive_dispatch_seconds',e.get('skydive_dispatch_seconds'))]:
            n = _number(sec)
            if n is not None:
                times[key].append(n)
    for key, values in times.items():
        x[key] = round(sum(values),2) if values else None
    return x


def _recorded(values):
    """有任何样本缺失时整项留空，避免把部分记录误标为合计。"""
    if not values or any(n is None for n in values):
        return None
    return round(sum(values), 3)


def ratio(value, total, scale=1):
    return round(scale * value / total, 3) if total and value is not None else None


def _stage(items,kind):
    count = len(items)
    ev = [j.get('stage_evidence') or {} for j,_ in items]
    closing = kind=='closing'
    seconds = [j.get('closing_work_seconds' if closing else 'ordinary_work_seconds') for j,_ in items]
    out = dict(total=count,seconds=_recorded(seconds),timed=sum(n is not None for n in seconds),
               tokens=_recorded([e.get(kind+'_tokens') for e in ev]),
               credits=_recorded([e.get(kind+'_credits') for e in ev]))
    if closing:
        out.update(done=sum(f['closed'] for _,f in items),sc=sum(f['sc'] for _,f in items),
                   cu=sum(f['cu'] for _,f in items),
                   requests=_recorded([f['requests'] for _,f in items]),
                   receipts=sum(f['new'] for _,f in items),
                   unresolved=sum(f['closed'] and not f['receipt'] for _,f in items))
    else:
        out.update(done=sum(j.get('status') not in ('queued','active','retry') for j,_ in items),
                   wait_seconds=_recorded([j.get('wait_seconds') for j,_ in items]),
                   receipts=sum(f['receipt'] and not f['closing'] for _,f in items),
                   escalated=sum(f['closing'] for _,f in items),
                   verification=sum(f['gate'] for _,f in items),
                   av=sum(f['av'] for _,f in items),av_actions=sum(f['av_action'] for _,f in items),
                   av_passed=sum(f['av_pass'] for _,f in items),
                   unresolved=sum(not f['closing'] and j.get('status') in ('blocked','unknown','verification') for j,f in items))
        out['independent'] = sum(not f['closing'] and (f['receipt'] or j.get('status')=='duplicate'
                or bool(j.get('status')=='email_sent' and j.get('email') and j.get('evidence')))
                for j,f in items)
        attempts = [f for j,f in items if f['av_attempt'] and
                    (j.get('stage_evidence') or {}).get('av_stage') not in ('running','offered')]
        out.update(av_completed_attempts=len(attempts),av_confirmed=sum(f['av_pass'] for f in attempts))
        out['independent_rate'] = ratio(out['independent'],out['done'],100)
        out['av_rate'] = ratio(out['av_confirmed'],len(attempts),100)
    if closing:
        sc = [f for _,f in items if f['tool']=='skydive' and f['sc'] and f['closed']]
        out.update(sc_completed=len(sc), sc_receipts=sum(f['new'] for f in sc))
        out['sc_rate'] = ratio(out['sc_receipts'],len(sc),100)
        out['receipt_rate'] = ratio(out['receipts'],out['done'],100)
    out['credits_per_receipt'] = ratio(out['credits'],out['receipts'])
    return out


def summarize(jobs, t):
    """始终列出两轮。只有轮次验收记录才能使该轮显示已验收。"""
    reviews = {r['round']:r for r in t.get('round_reviews',[]) if isinstance(r,dict) and r.get('round') in (1,2)}
    rounds = []
    for n in (1,2):
        rows = [(j,facts(j)) for j in jobs if j.get('round') == n]
        physical = [(j,f) for j,f in rows if f['closing']]
        review = reviews.get(n,{})
        start, split, end = review.get('started_at'),review.get('closing_at'),review.get('at')
        regular = _stage(rows,'ordinary')
        desktop = _stage(physical,'closing')
        regular['span_seconds'] = _elapsed(start,split)
        desktop['span_seconds'] = _elapsed(split,end)
        rounds.append(dict(round=n, reviewed_at=_date(end), reusable=_number(review.get('reusable'),integer=True),
                           span_seconds=_elapsed(start,end),ordinary=regular,closing=desktop))
    active = [row[key] for row in rounds for key in ('ordinary','closing') if row[key]['total']]
    tokens = _recorded([a['tokens'] for a in active])
    credits = _recorded([a['credits'] for a in active])
    # 计入已核验公开页的同时，排除已失效、仅用户报告和未核实目标。
    links = sum(bool(j.get('verified') and j.get('status')=='published' and j.get('public_url')
                     and j.get('outbound') and j.get('target')) for j in jobs)
    receipts = sum(_has_receipt(j) for j in jobs)
    cost = dict(tokens=tokens,credits=credits,tokens_per_job=ratio(tokens,len(jobs)),
                credits_per_receipt=ratio(credits,receipts),credits_per_link=ratio(credits,links))
    return dict(current_round=t.get('current_round',0),current_stage=t.get('current_stage','setup'),rounds=rounds,cost=cost)


def replay(record_dir, job):
    """旧版双工具实测专用。只读同品牌、同站点、同次任务的本地证据，返回副本。"""
    brand, q, run = job.get('brand'), job.get('id'), job.get('submission_run')
    if not run or not all(isinstance(i,str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,115}', i) for i in (brand,q)):
        return job.copy()
    base = Path(record_dir).resolve()
    def read(suffix):
        path = (base / brand / (q + '-' + suffix + '.json')).resolve()
        try:
            if base not in path.parents or not path.is_file() or path.stat().st_size > 100000:
                return {}
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or data.get('brand')!=brand:
                return {}
            if data.get('domain')!=job.get('domain') and not (
                    suffix=='cu-finish' and not data.get('domain') and data.get('run')==run):
                return {}
            if data.get('queue',data.get('id'))!=q or data.get('run',data.get('previous_run',run))!=run:
                return {}
            return data
        except (OSError,ValueError):
            return {}
    first = read('desktop')
    if first.get('run')!=run:
        return job.copy()
    joint, other, last = read('joint'), read('cu-continuation'), read('cu-finish')
    e = dict(job.get('stage_evidence') or {})
    j = dict(job,stage_evidence=e)
    # Markdown 中的最后一次时长不能代替第一段和重接后的总耗时。
    begin = _date(first.get('at'))
    if begin:
        e['closing_start'] = begin
    seconds = _number(first.get('seconds'))
    end = _date(first.get('ended'))
    if last.get('run')==run and other.get('previous_run')==run:
        gap = _elapsed(end, last.get('at'))
        length = _elapsed(last.get('at'), last.get('ended'))
        final = _number(last.get('seconds'))
        if gap is not None and length is not None and seconds is not None and final is not None:
            seconds = round(seconds + final,3)
            end = _date(last.get('ended'))
            e['partial_timing'] = False
    if end and not e.get('partial_timing'):
        e['closing_end'] = end
        e['closing_seconds'] = seconds
    if (joint.get('sc_idle') and joint.get('sc_accepted') and _elapsed(begin,joint.get('cu_start')) is not None
            and _elapsed(joint.get('cu_start'), first.get('ended')) is not None):
        for segment in (joint,other):
            timeline = segment.get('timeline') or []
            if segment is other and other.get('previous_run')!=run:
                continue
            if isinstance(timeline,list) and any(isinstance(x,dict) and x.get('state') in ('checkbox','grid','checked')
                                                for x in timeline):
                e['verification'] = True
                if any(isinstance(x,dict) and x.get('state')=='checked' for x in timeline):
                    j['visual'] = dict(j.get('visual') or {}, widget=True)
        if first.get('operator_returned') and first.get('tool')=='computer_use':
            e['closing_accepted'] = True
    stage_times(j)
    return j

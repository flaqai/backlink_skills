"""从真实账本生成交接、复盘和可复用站点经验。默认不改品牌区，仅 --archive 时归档。"""
from workflow import *
from control import snapshot
from site_experience import append_site_experience
from verification_queue import pending_verifications
from batch_record import replace_text
from collections import defaultdict
from statistics import median
from timing import enrich
from round_metrics import facts
import csv
ZH={'queued':'尚未开始','active':'处理中','accepted':'站方已收件','pending':'待审核','published':'已公开','scheduled':'已排期','email_sent':'邮件已发送','reported':'用户报告','verification':'验证未通过','ineligible':'不符合条件','duplicate':'已有条目','unknown':'结果不明','blocked':'受阻','skipped':'跳过','retry':'延后只读复查'}
def public_verified(x):
    u=urlsplit(clean(x.get('public_url') or ''))
    return bool(x.get('verified') and u.hostname and same(u.hostname,x['domain']) and u.path.strip('/')
                and match_target(x.get('target') or '',x.get('outbound') or ''))
def stats(js):
    def receipt(x):
        return x['status']!='reported' and bool(x.get('native_receipt') and x.get('evidence'))
    return {'处理项':sum(x['status'] not in ('queued','active') for x in js),
            '表单操作站数':sum(bool(x.get('form')) for x in js),
            '实际点击':sum(x.get('form',0) for x in js),
            '注册动作':sum(x.get('registration',0) for x in js),
            '已发信':sum(bool(x.get('email') and x.get('channel')=='邮件' and x.get('evidence')
                              and (x['status']=='email_sent' or receipt(x))) for x in js),
            '站方回执':sum(receipt(x) for x in js),
            '结果不明':sum(x['status']=='unknown' for x in js),
            '待核实或受阻':sum(x['status'] in ('blocked','verification') for x in js),
            '不符合条件':sum(x['status']=='ineligible' for x in js),
            '已有条目':sum(x['status']=='duplicate' for x in js),
            '公开链接核实':sum(public_verified(x) for x in js),
            '搜索引擎已收录':sum(bool(x.get('indexed') and public_verified(x)) for x in js),
            '延后只读复查':sum(x['status']=='retry' for x in js)}
def safe_cell(v):
    v=str(v or '') if v!=0 else '0'
    return "'"+v if v.startswith(('=','+','-','@','\t','\r')) else v
def pace(c,t,jobs):
    """保留旧调用入口，改为分段计时。"""
    return enrich(c,t,jobs)

def duration(seconds):
    if seconds is None:return '未知'
    n=max(0,round(seconds));h,n=divmod(n,3600);m,n=divmod(n,60)
    return (f'{h} 小时 ' if h else '')+(f'{m} 分 ' if m else '')+f'{n} 秒'

def stage_history(c,t):
    """仅提取已记录的状态变化，不把接办或进度当成站方回执。"""
    stages=defaultdict(list)
    for at,msg in c.execute('SELECT at,message FROM events WHERE batch=? ORDER BY rowid',(t['id'],)):
        if ' 接办 ' in msg:
            parts=msg.split(' 接办 ',1)[1].split(' · ',1)
            if len(parts)==2 and not stages[tuple(parts)]:
                stages[tuple(parts)].append((at,'接办'))
            continue
        parts=msg.split(' · ',3)
        if len(parts)<3 or parts[2] not in LUT:continue
        key=(parts[0],parts[1]);label='记录称已发布' if parts[2]=='published' else ZH.get(LUT[parts[2]],parts[2])
        if not stages[key] or stages[key][-1][1]!=label:stages[key].append((at,label))
    return stages

def time_lines(j):
    return ' · '.join(f'{label} {duration(j.get(key))}' for key,label in (
        ('initial_seconds','首次处理'),('recheck_seconds','补查'),
        ('wait_seconds','等待'),('elapsed_seconds','整体跨度')))
import control_assist

def stage_lines(summary):
    if not summary:return []
    lines=['## 两轮执行与验收','',
           '| 轮次 | 阶段 | 已处理 / 任务 | 转收尾 | 收件 | 未解决 | 任务累计 | 补查等待 | 阶段跨度 | Token | Credits | 每次收件 Credits |',
           '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    def known(n):return '未知' if n is None else str(n)
    for row in summary['rounds']:
        for phase,label in (('ordinary','常规投递'),('closing','集中收尾')):
            item=row[phase]
            lines.append('| '+' | '.join(map(str,[
                row['round'],label,f"{item['done']} / {item['total']}",item.get('escalated','—'),item['receipts'],
                item['unresolved'],duration(item['seconds']),duration(item['wait_seconds']) if phase=='ordinary' else '含在收尾内',
                duration(item['span_seconds']),known(item['tokens']),known(item['credits']),known(item['credits_per_receipt'])]))+' |')
    lines += ['','常规任务数包含转收尾的站点，收尾只统计本阶段新增收件。并行任务累计耗时可能高于阶段跨度。未归属本阶段的用量不参与成本计算。','']
    def rate(v):return '无样本' if v is None else f'{v:g}%'
    for row in summary['rounds']:
        a,b=row['ordinary'],row['closing']
        review=(f"验收时间 {row['reviewed_at']}，可复用 {known(row['reusable'])} 项" if row['reviewed_at'] else '尚未验收')
        lines.append(f"- 第 {row['round']} 轮，{review}，整轮跨度 {duration(row['span_seconds'])}。")
        lines.append(f"  - 常规投递遇到验证 {a['verification']} 项。Agent Verify 参与 {a['av']} 项，实际操作 {a['av_actions']} 项，站方确认验证通过 {a['av_passed']} 项。")
        lines.append(f"  - 集中收尾中 Skydive 接单 {b['sc']} 项，Computer Use 接单 {b['cu']} 项，匹配请求 {known(b['requests'])} 次。")
        lines.append(f"  - 常规自主完成率 {rate(a['independent_rate'])}，AV 尝试后通过率 {rate(a['av_rate'])}，收尾新增收件率 {rate(b['receipt_rate'])}，Skydive 独立收尾收件率 {rate(b['sc_rate'])}。")
    costs=summary.get('cost',{})
    lines += ['', '常规自主完成包括站方收件、确认重复和官方邮件已发，除以本轮常规已处理数。AV 只统计已结束的验证尝试，需站方确认通过。收尾收件率以已结束的收尾任务为分母。Skydive 独立收尾只统计它接单并负责最终操作的任务。','',
              f"每个品牌任务平均 Token {known(costs.get('tokens_per_job'))}，每次收件 Credits {known(costs.get('credits_per_receipt'))}，每条已核验外链 Credits {known(costs.get('credits_per_link'))}。"]
    return lines + ['']


def stage_cells(j):
    e=j.get('stage_evidence') or {}
    v=j.get('visual') or {}
    f=facts(j)
    return ['是' if f['gate'] else '',e.get('av_stage'),e.get('av_attempts'),e.get('av_actions'),e.get('av_passed'),
            e.get('av_seconds'),j.get('closing_state'),e.get('closing_tool'),
            {True:'是',False:'否'}.get(e.get('closing_accepted')),v.get('skydive_started'),f['requests'],
            '是' if f['new'] else '',e.get('closing_outcome'),j.get('ordinary_work_seconds'),j.get('closing_work_seconds'),
            j.get('closing_partial_seconds'),j.get('closing_span_seconds'),e.get('ordinary_tokens'),e.get('ordinary_credits'),
            e.get('closing_tokens'),e.get('closing_credits')]


def build(c,t):
    guard();sync(c,t,True);s=summary(c,t);b=t['id'];folder=DATA/b;js=s['jobs'];source=s['source'];pace(c,t,js)
    indexes={x['domain']:x for x in s['sites']}
    summary_counts=stats(js)
    group=defaultdict(list)
    for j in js:group[(j['round'],j['brand'])].append(j)
    headings=['表单尝试次数' if k=='实际点击' else k for k in summary_counts]
    title=['# '+b+' 单机外链投递复盘','',now()+' · '+s['batch']['phase'],'',f"读取 {source['files']} 份 Semrush 原表，共 {source['raw_rows']:,} 行。归并出 {source['roots']:,} 个根域，排除 {source['excluded']:,} 个。剩余 {source['remaining']:,} 个仅为候选。",'',f"首轮 {len(s['sites'])} 个独立站点，后续轮次新增 {sum(j['round']>1 for j in js)} 个品牌任务。每个品牌的收件与公开证据独立统计。",'','## 按品牌和轮次统计','','| 轮次与品牌 | '+' | '.join(headings)+' |','|---|'+'---:|'*len(summary_counts)]
    for key,grouped in list(group.items())+[(('全部',''),js)]:
        title.append('| '+' '.join(map(str,key))+' | '+' | '.join(map(str,stats(grouped).values()))+' |')
    title+=['','注册与产品投递分别计数。表单点击、发信、站方收件和公开外链可发生在同一个任务中。不能把这些列相加当作站点总数。','']
    title+=stage_lines(s.get('round_metrics'))
    sc=s.get('control_assist') or control_assist.summary(js)
    rate=f"{sc['rate']:g}%" if sc['rate'] is not None else '暂无样本'
    avg=f"{sc['average_seconds']:g} 秒" if sc['average_seconds'] is not None else '—'
    title+=['## Skydive 表单控件辅助','',
        f"Playwright 未解决 {sc['eligible']} 项，调用 {sc['launched']} 项，客户端接单 {sc['accepted']} 项，有效观察 {sc['observed']} 项，原页核实解决 {sc['resolved']} 项，待核实 {sc['pending']} 项。",
        f"解决率 {rate}，累计耗时 {sc['total_seconds']:g} 秒，平均每个调用控件 {avg}。",
        '按同一品牌任务中的控件去重。解决率为原页核实解决数除以实际派发尝试数。只计辅助和接回用时，不计排队或人工等待。','']
    vs=s.get('verification_stats',{})
    if vs.get('queued'):
        title+=['## 验证收尾','',
            f"验证或前台收尾共 {vs['queued']} 项，其中 {vs.get('gate',vs['queued'])} 项有验证记录。Agent Verify 参与 {vs['av']} 项，耗时 {duration(vs['av_seconds'])}。Skydive 接单 {vs['sc']} 项，耗时 {duration(vs['sc_seconds'])}。Computer Use 接单 {vs.get('cu',0)} 项。",
            f"原页确认操作的站点中，AV {vs.get('av_actions',0)} 项，SC {vs.get('sc_actions',0)} 项。已填待随表单校验 {vs.get('joint',0)} 项。",
            f"仅组件勾选 {vs.get('widget',0)} 项，站方明确确认通过 {vs['passed']} 项，恢复表单 {vs['resumed']} 项，恢复后收到投稿回执 {vs['confirmed']} 项，本轮未解决 {vs['unresolved']} 项。",
            '验证通过和投稿收件分别记录，普通控件辅助另计。','']
    cd=s['credit']
    if cd.get('balance') is not None and cd.get('initial') is not None:
        change=cd['initial']-cd['balance']
        direction='净减少' if change>=0 else '净增加'
        reserve=f" 保留线 {cd['threshold']:,.1f}。" if cd.get('threshold') is not None else ''
        stale=' 余额数据可能已过期。' if cd.get('stale') else ''
        title += [f"监测开始时 {cd['initial']:,.1f} credits，最近一次 {cd['balance']:,.1f}。账户{direction} {abs(change):,.1f}，包含同账户其它用量。{reserve}{stale}",'']
    title+=['## 处理时间','']
    for key,label in [('initial_seconds','首次处理'),('recheck_seconds','补查'),('wait_seconds','等待'),('elapsed_seconds','整体跨度')]:
        measured=[x[key] for x in js if x.get(key) is not None]
        title.append(f"- {label}中位数 {duration(median(measured)) if measured else '未知'}，有记录 {len(measured)} / {len(js)} 项。")
    title+=['','整体跨度是每项任务的起止时间差。历史首次处理按首个明确结论或同品牌下一站估算，缺失的补查与等待不作推算。','']
    signals=s['batch'].get('signals') or []
    if signals:
        title+=['## 当前提示','']+[f"- {scrub(v.get('kind',''))} · {scrub(v.get('message',''))}" for v in signals if isinstance(v,dict)]+['']
    title+=['## 复盘与后续','']+[f"- {r['reason']} {r['count']} 项。{r['advice']}" for r in s['review']]
    title+=['','## 公开复查','']
    if (folder/'复查计划.json').exists():title+=['本机 Codex 已登记下列复查任务，按设备当地时间上午 10 点执行。','']
    if s['checks']:
        md=json.loads(s['checks'][0]['detail'])
        title+=[f"最晚预计公开日为 {md.get('anchor','未指定')}。其中 {md.get('estimated',0)} 项没有明确日期，按最后动作后 30 天暂估。",'']
        title+=[f"- {row['due']} · {row['kind']} · {row['status']}" for row in s['checks']]
    else:title+=['当前还没有到期计划。']
    pending=[]
    for j in js:
        if j['status'] in ('unknown','blocked','verification','retry'):
            pending.append(dict(id=j['id'],brand=j['brand'],reason=j['reason'],next=j['next'],entry=j.get('handover') or j['entry'],domain=j['domain'],status=ZH[j['status']]))
    title+=['','## 未完成原因与恢复入口','']
    for item in pending:
        if not item['next'] and item['status']!='结果不明':continue
        title.append(f"- {item['brand']} · [{item['domain']}]({item['entry']}) · {item['next'] or item['reason']}")
    title+=['','## 已有站方回执的目录','']
    for domain in sorted({j['domain'] for j in js if j.get('native_receipt') and j.get('evidence') and j['status']!='reported'}):
        related=[j for j in js if j['domain']==domain]
        title.append('- '+domain+' · '+'，'.join(j['brand']+' '+ZH[j['status']] for j in related))
    title+=['','## 逐站记录','']
    stages=stage_history(c,t)
    for j in js:
        label=f"第 {j['round']} 轮 · {j['brand']} · [{j['domain']}]({j['entry']})"
        title+=[f"- {label} · **{ZH[j['status']]}** · {j['reason']}"+(f" · {j['next']}" if j['next'] else '')+(f" · {j['check_note']}" if j.get('check_note') else '')]
        title.append('  - '+time_lines(j)+'。'+(j.get('timing_note') or ''))
        if j.get('closing_owner')=='lead':
            sec=j.get('closing_partial_seconds')
            active=('仅末段 '+duration(sec)) if sec is not None else duration(j.get('closing_work_seconds'))
            title.append(f"  - 收尾操作 {active}，首尾跨度 {duration(j.get('closing_span_seconds'))}。")
        if j.get('routing_reason'):title.append('  - 分配理由 '+scrub(j['routing_reason']))
        if j['status']=='reported' and j.get('evidence'):title.append('  - 用户报告 '+scrub(j['evidence']))
        elif j.get('native_receipt'):title.append('  - 站方原生回执 '+scrub(j.get('evidence') or '已标记有回执，详情未记录'))
        elif j.get('evidence'):title.append('  - 其它证据 '+scrub(j['evidence']))
        history=stages.get((j['brand'],j['domain']),[])
        if history:title.append('  - 阶段记录 '+' → '.join(f'{at} {label}' for at,label in history))
    with (folder/'控件辅助明细.csv').open('w',encoding='utf-8-sig',newline='') as fh:
        out=csv.writer(fh)
        out.writerow(['任务号','品牌','平台','控件','状态','辅助耗时（秒）'])
        for x in sc['details']:
            out.writerow([safe_cell(x[k]) for k in ('id','brand','domain','control','stage','seconds')])
    meta={'round_metrics':s.get('round_metrics'),'verification_stats':vs,'control_assist':sc,'counts':summary_counts,'current':s['batch'],'verifications':s.get('verifications',[]),'followup':pending,'recent_checks':s['checks']}
    atomic(folder/'review.json',s);atomic(folder/'待办.json',meta)
    (folder/'复盘.md').write_text('\n'.join(title)+'\n')
    with (folder/'逐站明细.csv').open('w',encoding='utf-8-sig',newline='') as f:
        out=csv.writer(f);out.writerow('任务号 轮次 品牌 平台 入口 实投目标 状态 表单动作 邮件动作 注册动作 登录链接请求 站方回执 最近核实公开 实际出站网址 搜索引擎收录 说明 证据 下一步 预计公开 复查时间 复查结果 原始文件 原行号 分配理由 首次处理秒 补查秒 等待秒 整体跨度秒 计时来源 计时说明 阶段记录 遇到验证 AV状态 AV尝试 AV动作 AV验证通过 AV耗时秒 收尾状态 收尾工具 收尾已接单 SC接单次数 收尾匹配请求 收尾新增收件 收尾结果 常规工作秒 收尾工作秒 收尾仅末段秒 收尾跨度秒 常规Token 常规Credits 收尾Token 收尾Credits'.split())
        for j in js:
            d=indexes[j['domain']]
            vals=[j['id'],j['round'],j['brand'],j['domain'],j['entry'],j['target'],ZH[j['status']],j.get('form',0),j.get('email',0),j.get('registration',0),j.get('login',0),'有' if j.get('native_receipt') and j.get('evidence') and j['status']!='reported' else '未确认',j['public_url'],j['outbound'],'已核验' if j['indexed'] and public_verified(j) else '未确认',j['reason'],j['evidence'],j['next'],j['expected'],j.get('check_at',''),j.get('check_note',''),d['source'],d['row']]
            vals += [j.get(k) for k in ('routing_reason','initial_seconds','recheck_seconds','wait_seconds','elapsed_seconds','timing_source','timing_note')]
            vals += [' → '.join(f'{at} {label}' for at,label in stages.get((j['brand'],j['domain']),[]))]
            out.writerow(map(safe_cell,vals+stage_cells(j)))
    snapshot(c,t)
    return meta
def archive(c,t):
    if os.environ.get('SPD_OFFLINE')=='1':raise ValueError('离线回归不访问真实浏览器、站点或归档')
    guard();sync(c,t,True);js=list(rows(c,t['id']));b=t['id']
    if round_mode(t):
        fresh=batch(c,b)
        if fresh.get('current_stage')!='done' or fresh.get('current_round')!=0:
            raise ValueError('两轮尚未验收，不能归档')
    if not js or any(j['status'] in ('active','queued') for j in js):raise ValueError('当前还有执行任务，暂不归档')
    for brand,r in sorted(set((j['brand'],j['round']) for j in js)):
        guard();domain=urlsplit(t['brands'][brand]['home']).hostname
        dest=ROOT/'品牌工作区'/(domain+'工作区')/'投递记录'
        if not dest.is_dir():raise ValueError('品牌归档位置不存在')
        rec=path(b,brand,r);target=dest/(b+'-'+rec.name)
        if target.exists() and not target.is_symlink():raise ValueError('已有同名记录，未覆盖')
        if not target.is_symlink():target.symlink_to(rec.resolve())
        if target.resolve()!=rec.resolve():raise ValueError('历史记录目标冲突')
    from experience import NOTES
    notes=ROOT/'共享资料/常投目录填表经验.md'
    for j in js:
        guard()
        if not j.get('native_receipt') or j['reuse']!='yes' or not j.get('form'):continue
        u=urlsplit(j['entry']);topic='本机实测免费表单取得收件确认。入口路径 '+u.path
        if not same(u.hostname,j['domain']) or u.query or len(u.path)>72:continue
        if re.search(r'[^A-Za-z0-9_./-]',u.path):continue
        append_site_experience(notes,j['domain'],'免费档',topic,observed_on=date.fromisoformat(j['last_action'][:10]),verified_public=True)
        if j['domain'] in NOTES:append_site_experience(notes,j['domain'],'字段',NOTES[j['domain']],observed_on=date.fromisoformat(j['last_action'][:10]),verified_public=True)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--batch');p.add_argument('--archive',action='store_true');o=p.parse_args()
    c=db();t=batch(c,o.batch);print(build(c,t)['counts'])
    if o.archive:archive(c,t)

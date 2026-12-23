"""交付前核对来源、队列、品牌、站点动作与证据文件，不读取任何私密字段。"""
from workflow import *
import csv
def check(c,t,final=False):
    guard();b=t['id']
    err=[];warnings=[]
    try:sync(c,t,True,full=True)
    except (ValueError,KeyError,OSError) as e:err.append(scrub(str(e)))
    js=list(rows(c,b))
    sites={v['domain']:dict(v) for v in c.execute('SELECT * FROM sites WHERE batch=?',(b,))}
    if len(sites)!=t['target']:err.append('首轮站点数量不符')
    if len({s['route'] for s in sites.values()})!=len(sites):err.append('相同入口重复')
    primary={j['domain']:j for j in js if j['round']==1}
    if set(primary)!=set(sites) or len(primary)!=sum(j['round']==1 for j in js):err.append('首轮站点覆盖不符')
    if len({(j['brand'],j['domain']) for j in js})!=len(js):err.append('分配包含重复品牌站点')
    frozen=read(DATA/b/'config.json')
    if not frozen or frozen.get('brands')!=t['brands'] or frozen.get('target')!=t['target']:err.append('配置与冻结记录不一致')
    source_map={f['name']:f for f in t.get('source',{}).get('files',[])}
    from sources import root
    grouped=collections.defaultdict(list)
    for site in sites.values():grouped[site['source']].append(site)
    verified_rows=0
    for source,group in grouped.items():
        guard()
        if source not in source_map:err.append(source+' 未登记');continue
        entry=source_map[source];path_=Path(entry['path'])
        if not path_.is_file() or hashlib.sha256(path_.read_bytes()).hexdigest()!=entry['sha256']:err.append(source+' 原始文件缺失或变化');continue
        needed={s['row']:s['domain'] for s in group}
        with path_.open(encoding='utf-8-sig',newline='') as f:
            for i,row in enumerate(csv.reader(f),1):
                if i not in needed:continue
                if any(root(v)==needed[i] for v in row[:5]):verified_rows+=1
                else:err.append(needed[i]+' 原始行不匹配')
                if i==max(needed):break
    if verified_rows!=len(sites):err.append('不是每一站都能追溯到原表')
    proof_count=0
    for j in js:
        if final and j['status'] in ('queued','active'):err.append(j['id']+' 尚未完成当前轮次')
        if j['status'] in ('queued','active'):continue
        if not j['owner']:err.append(j['id']+' 缺执行者')
        if j['brand'] not in json.loads(sites[j['domain']]['fit']):err.append(j['id']+' 不在适配品牌内')
        if j['round']==2:
            prior=primary[j['domain']]
            if not (prior.get('reuse')=='yes' and prior['status'] in POSITIVE|{'duplicate'} or routing.fallback_allowed(prior)):err.append(j['id']+' 二轮依据不足')
        if j.get('form') or j.get('email'):
            if not j['target']:err.append(j['id']+' 动作缺目标')
        if j['verified'] and not (match_target(j['target'],j['outbound']) and same(urlsplit(j['public_url']).hostname or '',j['domain'])):err.append(j['id']+' 公开链接不匹配')
        refs=re.findall(r'(?:^|\s)([a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+\.(?:json|md|txt|png))(?:\s|$)',j['evidence'])
        for ref in refs:
            f=DATA/b/ref
            if not f.is_file() or not f.stat().st_size:err.append(j['id']+' 缺少引用证据 '+ref)
            elif f.parent.name!=j['brand']:err.append(j['id']+' 引用了其它品牌的证据')
            else:proof_count+=1
        if j.get('native_receipt') and not refs:warnings.append(j['id']+' 需核对原生回执引用')
        if j.get('native_receipt') and j['reuse'] not in ('yes','no','brand','wait'):warnings.append(j['id']+' 未注明二轮复用条件')
    if round_mode(t):
        for j in js:
            av=j.get('visual') or {}
            ev=j.get('stage_evidence') or {}
            if (ev.get('verification') or j.get('original')=='blocked — manual verification') and not av.get('av_stage'):
                err.append(j['id']+' 缺第一阶段 AV 处理或停止依据')
            if av.get('av_stage')=='desktop' and not av.get('agent_reviews'):
                err.append(j['id']+' 无 AV 核对证据却已转入桌面')
            if j.get('closing_state')=='resolved' and (ev.get('closing_requests')!=1 or not j.get('native_receipt')):
                err.append(j['id']+' 前台收件缺匹配请求或回执')
        if final:
            progress=batch(c,b)
            if [r['round'] for r in progress.get('round_reviews',[]) if r.get('stage')=='done']!=[1,2]:
                err.append('两轮未分别验收')
    if final and t['phase'] in ('首轮投递','跨品牌复用','集中验收'):err.append('尚未生成最终复盘计划')
    if final and any(j['status'] in POSITIVE|{'reported','unknown','email_sent'} for j in js) and not c.execute('SELECT 1 FROM checks WHERE batch=?',(b,)).fetchone():err.append('未安排公开检查')
    return {'at':now(),'valid':not err,'phase':t['phase'],'sites':len(sites),'jobs':len(js),'verified_source_rows':verified_rows,'evidence_files':proof_count,'errors':err,'warnings':warnings}
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--batch');p.add_argument('--final',action='store_true')
    a=p.parse_args();c=db();t=batch(c,a.batch);result=check(c,t,a.final);print(result)
    atomic(DATA/t['id']/('批次验收.json' if a.final else '进度核对.json'),result)
    if not result['valid']:sys.exit(1)

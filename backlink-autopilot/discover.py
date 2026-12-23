"""公开入口筛选。仅读候选首页和站方自己链接的投递页，绝不发送表单。"""
import re, socket, ipaddress, subprocess, json, tempfile, argparse, hashlib, os, fcntl
from contextlib import contextmanager
from datetime import datetime, timedelta
import screening
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor,as_completed
from html.parser import HTMLParser
from urllib.parse import urljoin,urlsplit,urlunsplit,parse_qsl,urlencode
from budget import DATA,guard,read,now
MATCH=re.compile(r'\b(?:submit|suggest|list your|add (?:a |your )?(?:tool|site|link|product|app|business)|get listed|recommend a tool|propose|eintragen|einreichen|ajouter|soumettre|enviar|cadastrar|登録|掲載依頼)\b|投稿|提交|申请收录|推荐工具|免费收录|网站收录|添加工具|掲載申請|등록|툴 제안|/submit|/add[-_](?:url|site|tool|link)',re.I)
BAD=re.compile(r'guest post|article|blog post|submit a ticket|submit (?:a )?(?:review|request|feedback|comment|resume)|submit an? issue|contact support|/blog/',re.I)
FREE=re.compile(r'\b(?:free(?:ly)?|gratis|complimentary|no cost)\b|\$0(?:\D|$)|免费|免費|無料|gratuit',re.I)
PAY=re.compile(r'\$\s?[1-9]|[1-9]\d*\s?(?:USD|EUR)|one.time fee|pay to submit|paid only|payment required|付费|收费|費用',re.I)
REQUIRED=re.compile(r'(?:mandatory|required|must|need to).{0,35}(?:backlink|link back|badge)|(?:backlink|badge|link back).{0,20}(?:mandatory|required)|必须.{0,12}(?:回链|反链|友链)',re.I)
def clean(url):
    try:
        s=urlsplit(url)
        if s.scheme not in ('http','https') or not s.hostname or s.username or s.password or s.port not in (None,443,80) or not re.fullmatch('[a-zA-Z0-9.-]+',s.hostname):return ''
        if any(re.search('token|signature|password|secret|session|code$|email|auth|key$',k,re.I) for k,v in parse_qsl(s.query)):return ''
        return urlunsplit((s.scheme,s.hostname,s.path or '/',urlencode([(k,v) for k,v in parse_qsl(s.query) if not k.startswith('utm_') and k not in ('ref','gclid','fbclid')]),''))
    except ValueError:return ''
def same(host,d):return host==d or host.endswith('.'+d)
class Page(HTMLParser):
    def __init__(self):
        super().__init__();self.links=[];self.chunks=[];self.tag='';self.label=[];self.hide=0;self.inputs=[];self.title='';self.in_title=False;self.heading=[];self.primary=[];self.in_h1=False;self.areas=[];self.aux=False
    def handle_starttag(self,t,attrs):
        a=dict(attrs)
        if t in ('style','script','noscript','svg'):self.hide+=1
        if t=='title':self.in_title=True
        if t=='h1':self.in_h1=True
        if t in ('header','footer','nav','aside','section','div','ul','article','main','body'):
            aux=t in ('footer','nav','aside') or bool(re.search(r'(^|[ _-])(related|similar|sponsor(ed)?|recommend(ed|ations)?|alternatives|ads|sidebar|other-tools|more-tools|suggestions)([ _-]|$)',(a.get('class') or '')+' '+(a.get('id') or ''),re.I))
            self.areas.append((t,aux))
        if t=='a':self.aux=any(b for _,b in self.areas) or bool(re.search(r'sponsored|ugc',a.get('rel') or '',re.I))
        if t=='a':self.tag=a.get('href') or '';self.label=[a.get('aria-label') or '']
        if t in ('textarea','input','select') and a.get('type') not in ('hidden','password','submit'):self.inputs.append((a.get('name') or a.get('placeholder') or a.get('type') or '')[:60])
    def handle_endtag(self,t):
        if t in ('style','script','noscript','svg'):self.hide=max(0,self.hide-1)
        if t=='title':self.in_title=False
        if t=='h1':self.in_h1=False
        if self.areas and t==self.areas[-1][0]:self.areas.pop()
        if t=='a' and self.tag:
            link=(self.tag,' '.join(self.label).strip()[:160])
            self.links.append(link)
            if not self.aux:self.primary.append(link)
            self.tag=''
    def handle_data(self,d):
        if self.hide:return
        s=' '.join(d.split())
        if self.in_title:self.title+=s[:130]
        if self.in_h1:self.heading.append(s[:130])
        if s:
            self.chunks.append(s)
            if self.tag:self.label.append(s)
def fetch(url,domain):
    if os.environ.get('SPD_OFFLINE')=='1':raise ValueError('离线回归不访问真实浏览器、站点或归档')
    for step in range(4):
        guard();url=clean(url)
        if not url:raise ValueError('链接不合规')
        u=urlsplit(url);h=u.hostname;port=u.port or (443 if u.scheme=='https' else 80)
        if re.search(r'/(?:api/auth|oauth|logout|unsubscribe|delete|signout)(?:/|$)',u.path,re.I):raise ValueError('账号操作入口留待执行者核验')
        if not same(h,domain):raise ValueError('跨站跳转，待核实')
        ips=[x[4][0] for x in socket.getaddrinfo(h,port,socket.AF_INET,socket.SOCK_STREAM)]
        if not ips or any(not ipaddress.ip_address(i).is_global for i in ips):raise ValueError('无公网地址')
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'page'
            guard()
            cmd=['/usr/bin/curl','-q','--silent','--noproxy','*','--compressed','--proto','=https,http','--connect-timeout','14','--max-time','22','--max-filesize','3600000','--resolve',f'{h}:{port}:{ips[0]}','-o',str(path),'-w','%{http_code}\n%{redirect_url}\n%{content_type}',url]
            p=subprocess.run(cmd,capture_output=True,timeout=24)
            if p.returncode:raise ValueError('访问异常 '+str(p.returncode))
            code,dest,typ=p.stdout.decode(errors='replace').split('\n',2)
            if code.startswith('3') and dest:url=urljoin(url,dest);continue
            if code!='200' or ('html' not in typ and typ):raise ValueError('HTTP '+code)
            body=path.read_bytes()
            html=body.decode('utf8','replace')
            page=Page();page.feed(html);page.url=url;page.sha=hashlib.sha256(body).hexdigest()
            page.screen=screening.inspect_html(html,url)
            return page
    raise ValueError('多次重定向')
def sample(d,prior=None):
    guard();r={'domain':d,'at':now()}
    try:
        if prior and prior.get('entry'):
            r.update({k:v for k,v in prior.items() if k not in ('note','at','retry_state','screen')})
            return detail_of(r,d,prior['entry'])
        pg=fetch('https://'+d+'/',d)
        r.update(home=pg.url,title=screening.safe_text(pg.title,140))
        screen=getattr(pg,'screen',None)
        if screen and any(f.get('product') for f in screen.get('forms',[])):
            r.update(entry=pg.url,label='首页产品提交表单',alternatives=[])
            return store_detail(r,pg)
        links=[]
        for href,label in pg.links:
            dest=clean(urljoin(pg.url,href))
            if (dest and not re.search(r'reddit\.com/submit|/glossary/|/share[/?]',dest,re.I)
                and not BAD.search(label+' '+dest) and MATCH.search(label+' '+urlsplit(dest).path)
                and dest!=pg.url):
                if dest not in [x[0] for x in links]:links.append((dest,label))
        if not links:r['note']='首页未发现明确提交链接';return r
        # 产品提交入口优先，登录、新闻和无关表单入口留待复核。
        def quality(item):
            dest,label=item
            return (same(urlsplit(dest).hostname,d), bool(screening.PRODUCT.search(label)),
                    bool(screening.SUBMIT.search(label)), bool(re.search(r'/submit(?:/|$)',urlsplit(dest).path,re.I)))
        links.sort(key=quality,reverse=True)
        entry,label=links[0]
        r.update(entry=entry,label=screening.safe_text(label,160),alternatives=links[1:4])
        if not same(urlsplit(entry).hostname,d):r['note']='外部表单待核验';return r
        return detail_of(r,d,entry)
    except (ValueError,OSError,subprocess.SubprocessError) as e:r['note']=str(e)[:120]
    return r

def store_detail(r,detail):
    body=' '.join(detail.chunks)
    # 旧字段供旧调用方查看，筛选以表单和相邻说明为准。
    r.update(resolved=detail.url,sha=detail.sha,fields=detail.inputs[:22],
             screen=getattr(detail,'screen',None),excerpt=screening.safe_text(body,1350))
    if r['screen'] is not None:
        verdict=screening.evaluate(r['screen'])
        r['free']=verdict[0]=='candidate'
        r['paid']=verdict[1]=='提交必须付费'
        r['reciprocal']=verdict[1]=='提交要求强制回链'
    return r

def detail_of(r,d,entry):
    try:
        detail=fetch(entry,d)
        return store_detail(r,detail)
    except (ValueError,OSError,subprocess.SubprocessError) as e:
        r['note']=str(e)[:120]
    return r

def transient(record):
    note=str(record.get('note') or '')
    return bool(re.search(r'访问异常 (?:5|6|7|18|28|35|52|56)\b|HTTP (?:408|425|429|500|502|503|504)\b|timed? ?out|timeout|temporar(?:y|ily)|name or service not known|nodename nor servname|name resolution|connection (?:reset|refused|aborted)|network is unreachable|\[Errno (?:8|35|54|60|61|65|110|111|3001)\]',note,re.I))

def assess(record):
    """返回判断、中文原因、访问方式和页面证据，不将未知费用判成不合格。"""
    if transient(record):
        state=record.get('retry_state') or {}
        if state.get('attempts',1)>=MAX_ATTEMPTS:
            return dict(decision='review',reason='网络复查次数已用完，等待人工核对',access=['unknown'],evidence=screening.safe_text(record.get('note'),150))
        return dict(decision='retry',reason='网络暂时异常，等待延迟复查',access=['unknown'],evidence=screening.safe_text(record.get('note'),150))
    screen=record.get('screen')
    if not screen:
        # 只有明确的要求和对应必填意图同时出现才使用旧摘要排除。
        body=record.get('excerpt') or ''
        keys=set(x.lower() for x in record.get('fields',[]) if isinstance(x,str))
        if (keys >= {'affiliate_program_url','affiliate_agree'} and
            re.search(r'(?i)(?:require|need|ask) (?:each|every|all) (?:tools?|products?).{0,90}(?:as an? affiliate|affiliate partner)',body)):
            return dict(decision='exclude',reason='要求每个产品加入联盟计划',access=['unknown'],evidence='正文明确要求联盟合作，并包含联盟链接和同意字段')
        # 已有的付费标记有可能来自产品价格，不能直接排除。
        return dict(decision='review',reason='旧记录缺少完整表单和费用证据，需复核',
                    access=screening.access_from(record.get('excerpt') or '') or ['unknown'],
                    evidence='')
    decision,reason,access,evidence=screening.evaluate(screen)
    if record.get('note') and not record.get('resolved') and decision=='candidate':
        decision,reason='review','提交页面尚未核实'
    return dict(decision=decision,reason=reason,access=access or ['unknown'],evidence=evidence or '')

def results(store=None):
    out={}
    f=DATA/(store or 'discovery.jsonl')
    if f.exists():
        for x in f.read_text().splitlines():
            try:
                r=json.loads(x)
                if isinstance(r,dict) and r.get('domain'):out[r['domain']]=r
            except ValueError:continue
    return out

MAX_ATTEMPTS=4
DELAYS=(300,1800,7200)

def stamp(value):
    try:
        t=datetime.fromisoformat(value)
        return t if t.tzinfo else t.astimezone()
    except (ValueError,TypeError):return None

def retry_state(record):
    state=record.get('retry_state') or {}
    if state:return state
    if not transient(record):return {}
    at=stamp(record.get('at'))
    if not at:return {}
    return {'attempts':1,'due':(at+timedelta(seconds=DELAYS[0])).isoformat(timespec='seconds')}

def schedule_result(record, previous=None, clock=None):
    """失败次数包含首次访问。复查状态随最新发现记录一起落盘。"""
    clock=clock or datetime.now().astimezone()
    record.pop('retry_state',None)
    if transient(record):
        attempts=(retry_state(previous or {}).get('attempts',0) if previous else 0)+1
        record['retry_state']={'attempts':attempts}
        if attempts<MAX_ATTEMPTS:
            record['retry_state']['due']=(clock+timedelta(seconds=DELAYS[attempts-1])).isoformat(timespec='seconds')
    return record

@contextmanager
def discovery_lock():
    DATA.mkdir(parents=True,exist_ok=True)
    with (DATA/'discovery.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError('已有入口筛选正在运行')
        try:yield
        finally:fcntl.flock(lock,fcntl.LOCK_UN)

def _probe(domains, seen, workers, clock=None, store=None):
    stats=dict(checked=0,succeeded=0,retried=0,exhausted=0,deferred=0,new=0)
    if not domains:return stats
    with (DATA/(store or 'discovery.jsonl')).open('a') as f,ThreadPoolExecutor(max_workers=min(6,max(1,workers))) as ex:
        futures={ex.submit(sample,d,seen.get(d)):d for d in domains}
        for future in as_completed(futures):
            d=futures[future]
            r=schedule_result(future.result(),seen.get(d),clock)
            print(json.dumps(r,ensure_ascii=False),file=f,flush=True)
            stats['checked']+=1
            stats['retried' if d in seen else 'new']+=1
            if transient(r):
                if r['retry_state']['attempts']>=MAX_ATTEMPTS:stats['exhausted']+=1
                else:stats['deferred']+=1
            else:stats['succeeded']+=1
        os.fsync(f.fileno())
    return stats

def _due(seen, clock, allowed=None):
    due=[];waiting=0;exhausted=0
    for d,r in seen.items():
        if allowed is not None and d not in allowed:continue
        if not transient(r):continue
        state=retry_state(r)
        if not state:continue
        if state.get('attempts',1)>=MAX_ATTEMPTS:exhausted+=1;continue
        when=stamp(state.get('due'))
        if when and when<=clock:due.append((when,d))
        else:waiting+=1
    return [d for _,d in sorted(due)],waiting,exhausted

def retry_due(limit=60,workers=5,store=None):
    """仅复查已到期的临时网络失败。返回本次动作及剩余队列数量。"""
    guard()
    with discovery_lock():
        seen=results(store);clock=datetime.now().astimezone()
        due,_,_=_due(seen,clock)
        stats=_probe(due[:max(0,limit)],seen,workers,clock,store=store)
        due,waiting,exhausted=_due(results(store),clock)
        stats['deferred']=waiting+len(due)
        stats['exhausted']=exhausted
        return stats

def run(file,limit,workers,pattern='',retry=False,store=None):
    """先处理尚未访问的新站，余量用于到期复查。retry=True 仅处理到期复查。"""
    guard()
    with discovery_lock():
        items=read(DATA/file,[]) or [];seen=results(store)
        domains=list(dict.fromkeys(x['domain'] for x in items if isinstance(x,dict)
                     and isinstance(x.get('domain'),str)
                     and re.fullmatch(r'[a-z0-9.-]+\.[a-z]{2,}',x['domain'])
                     and re.search(pattern,x['domain'])))
        clock=datetime.now().astimezone()
        fresh=[] if retry else [d for d in domains if d not in seen][:max(0,limit)]
        a=_probe(fresh,seen,workers,clock,store=store)
        seen=results(store)
        due,_,_=_due(seen,clock,set(domains))
        # 本轮刚失败的站点尚未到期，下一轮才复查。
        b=_probe(due[:max(0,limit-len(fresh))],seen,workers,clock,store=store)
        stats={k:a[k]+b[k] for k in a}
        due,waiting,exhausted=_due(results(store),clock,set(domains))
        stats['deferred']=waiting+len(due)
        stats['exhausted']=exhausted
        print('只读核验',stats,flush=True)
        return stats
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--file',default='sources_ranked.json');p.add_argument('--limit',type=int,default=60);p.add_argument('--workers',type=int,default=5);p.add_argument('--pattern',default='');p.add_argument('--retry',action='store_true');a=p.parse_args()
    run(a.file,a.limit,min(6,max(1,a.workers)),a.pattern,a.retry)

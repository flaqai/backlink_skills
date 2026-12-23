"""回执证据：一次点击后并行观察请求、响应、跳转、原生提示和 DOM 变化。

只记录脱敏后的证据；HTTP 2xx 本身不等于成功。只有站方原生明确成功提示，或
匹配的业务响应里出现显式 success/ok/成功状态，才生成 receipt matched 证据。
"""
import json,re
import time
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
from uuid import uuid4
import sys
_SPD=str(Path(__file__).resolve().parents[0]/'skill/spd-idp/scripts')
if _SPD not in sys.path:sys.path.insert(0,_SPD)
from submit_with_evidence import SiteEvidence

SCAN=r"""() => {
  const rules=[
    ['review',/your (?:tool|submission|request|suggestion|listing|product|startup|app) (?:was|has been|is) (?:successfully )?submitted for (?:admin )?review|your (?:tool|submission|request) (?:is|has been) (?:now )?(?:pending|queued|awaiting) (?:admin )?review|your tool is in the review queue|you(?:'|’)re in the queue|we(?:'|’)ll review your tool|your submission goes to .{0,100}review|we review every submission|\bin review\b|automated review/i],
    ['submitted',/(?:your )?(?:tool|submission|request|suggestion|listing|product|startup|app) (?:was|has been|is) (?:successfully )?submitted|successfully submitted|submitted successfully|submission successful|submission was successful|submission received|submitted\s*[—-]\s*launchsignal|thank\s*you for your response|you(?:'|’)re in the (?:free |waiting )?queue|you(?:'|’)re in line for|thank\s*you!\s*your suggestion has been submitted|^submitted$/i],
    ['received',/your (?:tool|submission|request|suggestion|listing|product|startup|app) (?:was|has been|is) (?:successfully )?received\b|your request is with us|submission received|submission has been received|we (?:have )?received your (?:submission|request|tool)|thank\s*you for your response|(?:thank\s*you|thankyou|thanks) for (?:your )?(?:submission|submitting)|thanks\s*[-—]\s*we(?:'|’)ll review your tool/i],
    ['pending',/\b(?:pending(?: review| approval)?|awaiting approval|review queue|in the (?:free |waiting )?queue|queue.{0,20}#\d+|under review)\b/i],
    ['challenge',/(?:re[ -]?captcha|hcaptcha|turnstile|captcha).{0,45}(?:failed|invalid|expired|required|please try again)|(?:please|must).{0,20}(?:verify you are human|complete (?:the )?(?:verification|captcha))|verification needed|complete the cloudflare check|cloudflare check.{0,80}(?:submit|verify)|人机验证(?:失败|已过期)|请完成(?:人机|安全)验证/i],
    ['error',/submission failed|request failed|there was an error trying to send|error trying to send your message|failed to send your message|could not send your message|message could not be sent|please try again later|please (?:complete|fill|enter|select)|invalid (?:email|url)|required field|something went wrong/i],
    ['placeholder',/placeholder|form not configured|demo form|not saved|changes not saved/i]];
  const found=[], visible=e=>!!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden' && getComputedStyle(e).display!=='none';
  const visit=(s,role)=>{s=(s||'').trim().replace(/\s+/g,' ');if(!s || s.length>450)return;
    let matched=false;for(const [kind,rule] of rules){if(rule.test(s)){found.push({kind,text:s});matched=true;break;}}
    if(role&&!matched)found.push({kind:'notice',text:s});
  };
  if(!document.body)return [];
  const skip='script,style,textarea,input,select,option,template,noscript,iframe,[hidden],.advertisement,.ads,[data-ad]';
  const w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
  for(let n;(n=w.nextNode());){let e=n.parentElement;if(e&&!e.closest(skip)&&visible(e))visit(n.textContent,false);}
  for(const e of document.querySelectorAll('[role=alert],[role=status],.toast,.notice,.wpcf7-response-output,.elementor-message,.gform_confirmation_message'))if(!e.closest(skip)&&visible(e))visit(e.innerText,true);
  return found;
}"""

POSITIVE={'submitted','received','review','backend'}
DEFINITIVE=POSITIVE|{'error','placeholder','challenge'}
NATIVE_POSITIVE={'submitted','received','review'}


def safe_url(url):
    u=urlsplit(url)
    return urlunsplit((u.scheme,u.hostname or '',u.path,'',''))[:350]


def redact(text,values=()):
    text=re.sub(r'[\w.+%-]+@[\w.-]+\.[A-Za-z]{2,}','[邮箱已隐藏]',str(text))
    text=re.sub(r'https?://[^\s]+','[链接已隐藏]',text,flags=re.I)
    text=re.sub(r'(?i)(token|password|cookie|secret|验证码|密码)\s*[:=：]\s*\S+',r'\1 [已隐藏]',text)
    for v in sorted((str(v) for v in values if isinstance(v,str) and len(v)>=4),key=len,reverse=True):
        text=re.sub(re.escape(v),'[已隐藏]',text,flags=re.I)
    return text[:180]


def _backend_outcome(data,depth=0):
    """只接受响应 JSON 中的显式结果，不把 2xx 或泛化文案当作成功。"""
    if depth>2 or not isinstance(data,dict):return None
    status=str(data.get('status') or '').strip().lower()
    error=data.get('error')
    explicit_error=(data.get('success') is False or data.get('ok') is False or bool(error)
                    or status in {'error','failed','failure','rejected','invalid'})
    if explicit_error:return ('failure','explicit failure')
    if data.get('success') is True:return ('success','success=true')
    if data.get('ok') is True:return ('success','ok=true')
    if status in {'success','submitted','received','pending','queued','awaiting approval','in review'}:
        return ('success','status='+status)
    for key in ('data','result'):
        nested=_backend_outcome(data.get(key),depth+1)
        if nested:return nested
    return None


class ReceiptWatch:
    def __init__(self,page,values=(),matches_request=None,baseline=None,before=None):
        self.page=page;self.values=tuple(values);self.before=safe_url(before if before is not None else page.url)
        if baseline is None:
            self.baseline={(x['kind'],redact(x['text'],self.values)) for x in page.evaluate(SCAN)}
        else:
            self.baseline={tuple(x) for x in baseline}
        self.events=[];self.enabled=True
        self._matches_request=matches_request
        self._responses=[];self._inspected=set();self._listeners=[]
        name='__receipt_'+uuid4().hex
        def receive(source,items,url):
            if source.get('frame')!=self.page.main_frame or source.get('page')!=self.page:return
            if not self.enabled or not isinstance(items,list):return
            for item in items:
                if not isinstance(item,dict) or item.get('kind') not in {'submitted','received','review','pending','error','placeholder','notice','challenge'}:continue
                kind=item['kind'];text=redact(item.get('text',''),self.values)
                if (kind,text) in self.baseline:continue
                event={'kind':kind,'text':text,'url':safe_url(str(url))}
                if len(self.events)<48 and event not in self.events:self.events.append(event)
        page.expose_binding(name,receive)
        script="""(() => {if(window.top!==window.self)return;const scan=SCAN;const report=()=>{try{const a=scan();if(a.length)window[NAME](a,location.href).catch(()=>{});}catch(e){}};
        const start=()=>{report();new MutationObserver(report).observe(document.documentElement,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:['hidden','style','class','aria-hidden','role']});};
        if(document.documentElement)start();else document.addEventListener('DOMContentLoaded',start,{once:true});})()""".replace('SCAN',SCAN).replace('NAME',json.dumps(name))
        page.add_init_script(script=script);page.evaluate(script)
        if callable(matches_request):
            def matched(request):
                try:return bool(matches_request(request))
                except Exception:return False
            def on_request(request):
                if self.enabled:
                    if matched(request):self._add('request',request.method,safe_url(request.url))
                    elif self._is_navigation(request):self._add('navigation',f'{request.method} navigation',safe_url(request.url))
            def on_response(response):
                if self.enabled and matched(response.request):
                    self._responses.append(response)
                    self._add('response',f'HTTP {response.status}',safe_url(response.url))
                elif self.enabled and self._is_navigation(response.request):
                    self._add('navigation',f'HTTP {response.status}',safe_url(response.url))
            def on_navigated(frame):
                if self.enabled and frame==self.page.main_frame:
                    self._add('navigation','main frame',safe_url(frame.url))
            for event,handler in [('request',on_request),('response',on_response),('framenavigated',on_navigated)]:
                page.on(event,handler);self._listeners.append((event,handler))
    def _is_navigation(self,request):
        try:return bool(request.is_navigation_request() and request.frame==self.page.main_frame)
        except Exception:return False
    def _add(self,kind,text,url=None):
        event={'kind':kind,'text':redact(text,self.values),'url':url or self.before}
        if len(self.events)<48 and event not in self.events:self.events.append(event)
    def _scan_dom(self):
        try:
            items=self.page.evaluate(SCAN)
        except Exception:
            # 页面正在跳转时执行上下文会短暂销毁；下一轮或落地页恢复后再读。
            return
        for x in items:
            kind=x['kind'];text=redact(x['text'],self.values)
            event={'kind':kind,'text':text,'url':safe_url(self.page.url)}
            if (kind,text) not in self.baseline and event not in self.events and len(self.events)<48:self.events.append(event)
    def _inspect_responses(self):
        for index,response in enumerate(list(self._responses)):
            if index in self._inspected:continue
            try:
                headers=response.headers or {};ctype=str(headers.get('content-type') or '').lower()
                if not any(marker in ctype for marker in ('application/json','+json','text/plain')):
                    self._inspected.add(index);continue
                status=int(response.status);raw=response.text()
            except Exception:
                continue
            self._inspected.add(index)
            if status>=400:
                self._add('error',f'HTTP {status} business response',safe_url(response.url));continue
            if not 200<=status<300:continue
            try:data=json.loads(raw)
            except (ValueError,TypeError):
                continue
            outcome=_backend_outcome(data)
            if outcome and outcome[0]=='success':
                self._add('backend',f'HTTP {status} explicit {outcome[1]}',safe_url(response.url))
            elif outcome and outcome[0]=='failure':
                self._add('error',f'HTTP {status} explicit failure',safe_url(response.url))
    def finish(self,wait_ms=1400,*,ready=None,max_wait_ms=7000):
        started=time.monotonic();settled=None
        try:
            while True:
                self._scan_dom();self._inspect_responses()
                now=time.monotonic();kinds={x['kind'] for x in self.events}
                if kinds & DEFINITIVE:
                    if settled is None:settled=now
                    if now-settled>=0.35:break
                else:
                    settled=None
                    activity=bool(kinds & {'request','response','navigation'}) or bool(ready and ready())
                    if not activity and (now-started)*1000>=wait_ms:break
                if (now-started)*1000>=max_wait_ms:break
                try:self.page.wait_for_timeout(120)
                except Exception:
                    if self.page.is_closed():break
        finally:
            self._inspect_responses();self.enabled=False
        return list(self.events)
    def close(self):
        self.enabled=False
        for event,handler in self._listeners:
            try:self.page.remove_listener(event,handler)
            except Exception:pass
        self._listeners=[]
    def proof(self,events,reference,matched_requests):
        kinds={x['kind'] for x in events}
        if kinds & {'error','placeholder','challenge'}:return None
        host=(urlsplit(self.before).hostname or '').removeprefix('www.')
        native=[e for e in events if e.get('kind') in NATIVE_POSITIVE|{'pending','notice'}]
        # 明确的原生成功提示出现在点击后的异站落地页时，也能作为同一次动作的证据；
        # 同站页面则仍须有匹配的业务请求，避免把旧提示或纯 200 当成功。
        moved_positive=any(e.get('kind') in NATIVE_POSITIVE and safe_url(e.get('url','')) not in ('',self.before) for e in native)
        if matched_requests<1 and not moved_positive:return None
        cross_allowed=matched_requests<1 or 'navigation' in kinds
        if any((urlsplit(e.get('url','')).hostname or '').removeprefix('www.')!=host
               and not (cross_allowed and e.get('kind') in NATIVE_POSITIVE and safe_url(e.get('url','')) not in ('',self.before))
               for e in native):return None
        if any(re.search(r'(?i)(?:not|never) (?:been )?(?:successfully )?(?:submitted|received)|\b(?:if|when|once) your (?:tool|submission|request) (?:was|has been|is) (?:successfully )?received|submission unsuccessful|failed to submit|未提交|没[有]?保存|提交失败',e.get('text','')) for e in events if e.get('kind') in NATIVE_POSITIVE|{'pending','notice'}):return None
        if kinds & {'submitted','received','review','backend'}:
            waiting=bool(kinds & {'review','pending'}) or any(e.get('kind') in POSITIVE and re.search(r'queue|review|awaiting|pending',e.get('text',''),re.I) for e in events)
            return SiteEvidence('receipt matched',reference,'awaiting approval' if waiting else 'submitted')
        return None

def save_receipt(path,data):
    with Path(path).open('x',encoding='utf-8') as f:json.dump(data,f,ensure_ascii=False,indent=2)

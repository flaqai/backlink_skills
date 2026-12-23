"""One measured Skydive consultation per failed, reversible product form control."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from batch_record import find_site, record_lock, save_site
from check_final_action import OPEN_STATUSES, require_allowed
from audit_submission_record import parse_record, NO_ACTION_CONTENT_SURFACES, WEB_FORM_CHANNEL

FIELD = 'SC control log'
TYPES = {'category':'分类','tags':'标签','dropdown':'下拉选择','upload':'上传区域',
         'editor':'产品描述','date':'日期选择','picker':'选择器','field':'普通文本框'}
STAGES = {'blocked':'未派发','running':'核对中','waiting':'等待交还','observed':'待原页复核',
          'failed':'未取得有效观察','unresolved':'未解决','resolved':'已解决','independent':'自行恢复'}
# Return only a stable local identifier, never the value, options, or surrounding page text.
IDENTIFY = r"""el => {
 const r=el.getBoundingClientRect(), bad=/captcha|turnstile|challenge|payment|billing|checkout|pricing|price|subscription|paid.?promotion|promotion.?interest|(?:^|[ _-])(?:free|paid|plan|purchase|upgrade|subscribe|send|continue|next|save draft)(?:[ _-]|$)|password|passcode|sign.?in|log.?in|register|oauth|authenticat|otp|receipt|verify|verification|promo.?code|terms|privacy|submit|publish|send for review|consent|agreement|(?:验证|登录|注册|密码|同意|隐私|付费|价格|定价|推广|套餐|支付|收件|提交|发布)/i;
 const terms=[el.name,el.id,el.getAttribute('aria-label'),el.getAttribute('placeholder'),
     el.getAttribute('data-testid'),el.closest('fieldset')?.querySelector('legend')?.textContent,
     ...Array.from(el.labels||[],l=>l.innerText),el.closest('label')?.innerText,
     el.parentElement?.querySelector(':scope > label')?.innerText,
     el.matches('button,[role=button],[role=combobox]')?el.innerText:''].join(' ');
 if (el.matches(':disabled,[aria-disabled=true],[aria-busy=true],a,button[type=submit],button:not([type]),input[type=submit],input[type=password],input[type=email],input[type=tel],input[type=hidden],input[type=checkbox],input[type=radio]')||
     el.closest('[inert],[aria-hidden=true],[aria-disabled=true],nav,header,footer')||
     !r.width||!r.height||getComputedStyle(el).visibility==='hidden'||bad.test(terms))return '';
 if (!el.matches('input,select,textarea,button,label,[contenteditable=true],[role=combobox],[role=listbox],[role=textbox],[role=button],[role=option],[role=slider],[role=group],[data-slot],[tabindex],[class*=dropzone]'))return '';
 if (el.matches('label') && el.control && (el.control.disabled||bad.test(el.control.name+' '+el.control.id)||/checkbox|radio|password|submit/.test(el.control.type)))return '';
 const k=el.name||el.getAttribute('aria-label')||el.getAttribute('data-testid')||
     el.getAttribute('id')||el.labels?.[0]?.textContent||[...document.querySelectorAll(el.localName)].indexOf(el);
 return el.localName+':'+k;
}"""
# Returning a page with a security gate, a login dialog or sensitive fields never opens the desktop.
SAFE = r"""() => {
 const visible=e=>{let r=e.getBoundingClientRect();return r.width>0&&r.height>0&&r.top<innerHeight&&r.bottom>0&&r.left<innerWidth&&r.right>0&&getComputedStyle(e).visibility!=='hidden'};
 if(!document.hasFocus()||document.visibilityState!=='visible'||/\/(login|sign-in|register|checkout|billing|payment|auth|receipt|verify)(\/|$)/i.test(location.pathname))return false;
 for(const e of document.querySelectorAll('input,textarea,[contenteditable=true]')){
   if(!visible(e))continue;
   if(e.type==='password'||e.autocomplete==='one-time-code'||e.autocomplete?.startsWith('cc-'))return false;
   if(!['button','submit','checkbox','radio'].includes(e.type)&&(e.value||e.innerText||'').trim())return false;
 }
 for (const f of document.querySelectorAll('iframe'))if(visible(f)&&/captcha|challenges.cloudflare|hcaptcha/i.test(f.src))return false;
 const messages=[...document.querySelectorAll('label,h1,h2,h3,p,span,code,a,pre,td,li,[role=dialog],[role=status],[role=alert],div:not(:has(*))')].filter(visible).map(n=>n.innerText||'').join('\n');
 return !/human verification|verify (?:that )?you|complete (?:the )?(?:captcha|verification)|sign in to continue|sign in or register|log in to continue|payment required|请先登录|人机验证|安全验证|验证码|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:\+?\d[ ()-]*){9,}|(?:password|secret|token|密码)\s*[:=：]\s*\S+/i.test(messages)
}"""

OUTLINE = """el=>{
 const m=document.getElementById('spd-observation-mark'), b=el.getBoundingClientRect();
 if(!m||!el.isConnected||b.top<0||b.bottom>innerHeight||b.left<0||b.right>innerWidth)return false;
 const line=document.createElement('div');
 line.style.cssText='position:fixed!important;pointer-events:none!important;z-index:2147483646!important;border:3px solid #f58018!important;border-radius:5px!important;';
 line.style.left=(b.left-5)+'px';line.style.top=(b.top-5)+'px';
 line.style.width=(b.width+4)+'px';line.style.height=(b.height+4)+'px';
 line.setAttribute('aria-hidden','true');document.documentElement.appendChild(line);
 const cleanup=()=>{line.remove();watch.disconnect()};
 const watch=new MutationObserver(()=>{if(!m.isConnected)cleanup()});
 watch.observe(document.documentElement,{childList:true});
 m.addEventListener('spd-end',cleanup,{once:true});
 m.sameControl=()=>{
   const r=el.getBoundingClientRect();
   return el.isConnected && line.isConnected && Math.abs(r.left-b.left)<3 && Math.abs(r.top-b.top)<3 &&
       Math.abs(r.width-b.width)<3 && Math.abs(r.height-b.height)<3;
 };
 return true;
}"""

def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]

def read_log(fields):
    items=json.loads(fields.get(FIELD,'{}'))
    if not isinstance(items,dict) or any(not re.fullmatch('[a-f0-9]{24}',key) or
          not isinstance(row,dict) or row.get('kind') not in TYPES or row.get('stage') not in STAGES
          for key,row in items.items()):
        raise ValueError('控件记录损坏，保留原记录')
    return items

def save_case(path,q,key,row):
    with record_lock(Path(path)) as p:
        raw,site=find_site(p,q)
        data=read_log(site['fields'])
        data[key]=row
        save_site(p,raw,site,{FIELD:json.dumps(data,separators=(',',':'),ensure_ascii=False)})

def summary(jobs):
    result=dict(eligible=0,launched=0,accepted=0,observed=0,resolved=0,pending=0,details=[])
    total=0
    for j in jobs:
        for row in j.get('control_cases',{}).values():
            result['eligible']+=1
            sent=row.get('launched') is True
            accepted=sent and row.get('accepted') is True
            observed=accepted and row.get('observed') is True
            result['launched']+=sent
            result['accepted']+=accepted
            result['observed']+=observed
            result['resolved']+=observed and row['stage']=='resolved' and row.get('checked') is True
            result['pending']+=sent and row['stage'] in ('running','waiting','observed')
            ms=max(0,int(row.get('ms',0))) if sent else 0
            total+=ms
            result['details'].append(dict(id=j['id'],brand=j['brand'],domain=j['domain'],
                control=TYPES[row['kind']],stage=STAGES[row['stage']],seconds=round(ms/1000,2) if sent else None))
    n=result['launched']
    result.update(rate=round(100*result['resolved']/n,1) if n else None,total_seconds=round(total/1000,2),
                  average_seconds=round(total/1000/n,2) if n else None)
    return result

def apply_result(row,result,start):
    if row.get('launched'):
        row['ms']+=max(0,round((time.monotonic()-start)*1000))
    if result.state=='observation' and result.reason=='matched' and result.page is not None and row.get('launched'):
        row.update(stage='observed',accepted=True,observed=True)
    elif result.page is None and result.state in ('skydive_pending','original_page_unavailable','cdp_unavailable'):
        row['stage']='waiting'
    else:
        row['stage']='failed' if row.get('launched') else 'blocked'

def allowed(path,q,page):
    require_allowed(path,q,'verify')
    text,site=find_site(Path(path),q)
    f=site['fields']
    controls,_=parse_record(text)
    host=urlsplit(f['Website']).hostname or ''
    current=urlsplit(page.url)
    return (controls.get('Automation authorization')=='authorized'
        and f.get('Status') in OPEN_STATUSES and f.get('Action channel',WEB_FORM_CHANNEL)==WEB_FORM_CHANNEL
        and f.get('Content surface') not in NO_ACTION_CONTENT_SURFACES
        and not any(f.get(k) for k in ('Action pending','Submission run','Submit observation'))
        and not (f.get('Verification queued at') and f.get('Verification handoff')!='verified')
        and f.get('Verification handoff') not in ('awaiting user','awaiting site proof')
        and all(f.get(k,'0').split('/')[0]=='0' for k in ('Form submit attempts','Email send attempts'))
        and current.scheme in ('http','https') and bool(host)
        and host.removeprefix('www.')==(current.hostname or '').removeprefix('www.'))

# Detect real user-like input on the target. A boolean returned by a caller is not a failure.
WATCH = """e=>{const set=new Set(),note=x=>{if(x.isTrusted)set.add(x.type)};
 const types=['input','change','keydown','click','pointerdown','drop'];
 for(const t of types)e.addEventListener(t,note,true);
 return ()=>{for(const t of types)e.removeEventListener(t,note,true);return [...set].sort().join(',')};
}"""

class ControlCase:
    """Actions accept (page, locator). readback(page) checks site state, including persistence."""
    def __init__(self,visual,record,q,kind,selector,readback,*,guard=lambda:None):
        if kind not in TYPES or not callable(readback):raise ValueError('需指定普通表单控件和回读方法')
        self.visual,self.record,self.q=visual,Path(record),q
        self.kind,self.selector,self.readback,self.guard=kind,selector,readback,guard
        self.row={};self.key='';self.bound='';self.observation=''
        self.proved=False
        self.can_use_desktop=lambda:True

    def identity(self,page):
        from skydive_visual import _identity
        return digest('|'.join((*_identity(page),str(page.evaluate('performance.timeOrigin')))))

    def target(self,page):
        el=page.locator(self.selector)
        if el.count()!=1:return None
        token=el.evaluate(IDENTIFY,timeout=1300)
        if not token:return None
        key=digest(token)
        if self.key and self.key!=key:return None
        self.key=key
        return el

    def _save(self,**changes):
        self.row.update(changes)
        save_case(self.record,self.q,self.key,self.row)

    def safe(self,page):
        self.guard()
        if self.bound!=self.identity(page) or not allowed(self.record,self.q,page):return False
        if self.visual.task_tabs:self.visual.task_tabs.require_managed(page,self.q,10)
        return True

    def _step(self,page,action,*,repair=False):
        el=self.target(page)
        if el is None:return 'ineligible'
        tracker=el.evaluate_handle(WATCH,timeout=1300)
        timeout=False
        try:
            try:action(page,el)
            except Exception as error:
                if not type(error).__module__.startswith('playwright.') or type(error).__name__!='TimeoutError':raise
                if not re.search(r'intercepts pointer|not interactable|not stable|outside of the viewport|not enabled|not visible|waiting for element to be visible',str(error),re.I):
                    return 'inconclusive'
                timeout=True
        finally:
            try:events=tracker.evaluate('stop=>stop()')
            finally:tracker.dispose()
        if not self.safe(page):return 'changed'
        if repair and not events:return 'inconclusive'
        page.wait_for_timeout(250)
        if not self.safe(page):return 'changed'
        value=self.readback(page)
        if value is True:return 'ok'
        if value is not False:return 'inconclusive'
        if timeout:return 'pointer_timeout'
        return events or 'inconclusive'

    def eligible(self,page):
        return (self.proved and self.can_use_desktop() and self.safe(page) and self.target(page) is not None
                and self.readback(page) is False and page.evaluate(SAFE) is True)

    def still_blocked(self,page):
        self.guard()
        fields=find_site(self.record,self.q)[1]['fields']
        return (self.can_use_desktop() and fields.get('Skydive control key')==self.key and fields.get('Skydive pending')=='yes'
                and fields.get('Status') in OPEN_STATUSES and not fields.get('Action pending')
                and fields.get('Handover mode')!='live takeover' and self.bound==self.identity(page)
                and self.target(page) is not None and self.readback(page) is False and page.evaluate(SAFE) is True)

    def record_result(self,result,start):
        self.proved=False
        apply_result(self.row,result,start)
        if self.row['stage']=='observed':self.observation=result.evidence
        self._save()

    def resume(self):
        self.guard()
        fields=find_site(self.record,self.q)[1]['fields']
        if not self.key or fields.get('Skydive control key')!=self.key:raise ValueError('没有该控件的在途任务')
        result=self.visual.resume(self.record,self.q)
        self.row=read_log(find_site(self.record,self.q)[1]['fields'])[self.key]
        if self.row['stage']=='observed':self.observation=result.evidence
        return result

    def run(self,page,primary,alternative,*,timeout=30):
        from skydive_visual import VisualHandoff
        if (not callable(primary) or not callable(alternative) or primary is alternative or
                (getattr(primary,'__code__',None) is not None and primary.__code__ is getattr(alternative,'__code__',None)
                 and getattr(primary,'__closure__',None)==getattr(alternative,'__closure__',None))):
            return VisualHandoff('need_different_approach',page)
        self.bound=self.identity(page)
        if not self.safe(page) or self.target(page) is None:return VisualHandoff('ineligible',page)
        if self.row.get('launched'):return VisualHandoff('already_checked',page)
        previous=read_log(find_site(self.record,self.q)[1]['fields']).get(self.key)
        if previous and previous.get('launched'):return VisualHandoff('already_checked',page)
        initial=self.readback(page)
        if initial is True:return VisualHandoff('playwright_ok',page)
        if initial is not False:return VisualHandoff('inconclusive',page)
        failures=[]
        for action in (primary,alternative):
            if not self.safe(page):return VisualHandoff('changed')
            result=self._step(page,action)
            if result=='ok':return VisualHandoff('playwright_ok',page)
            if result in ('changed','ineligible','inconclusive'):return VisualHandoff(result,page)
            failures.append(result)
        if self.target(page) is None or self.readback(page) is not False:return VisualHandoff('inconclusive',page)
        self.row=dict(kind=self.kind,bound=self.bound,attempts=failures,ms=0,stage='blocked')
        self.proved=True
        return self.visual._failed_control(self,page,timeout)

    def finish(self,page,repair):
        """Only a new Playwright action with the original readback may earn a resolution."""
        if not self.observation or self.row.get('stage')!='observed':return False
        if repair is not None and not callable(repair):raise ValueError('需用原页实际控件操作来复核')
        stored=read_log(find_site(self.record,self.q)[1]['fields']).get(self.key)
        if stored!=self.row or not self.safe(page):return False
        if self.readback(page) is not False:
            self._save(stage='independent')
            return False
        self._save(stage='unresolved')
        if repair is None:return False
        if self._step(page,repair,repair=True)!='ok':return False
        page.wait_for_timeout(260)
        if not self.safe(page) or self.readback(page) is not True:return False
        self._save(stage='resolved',checked=True)
        return True

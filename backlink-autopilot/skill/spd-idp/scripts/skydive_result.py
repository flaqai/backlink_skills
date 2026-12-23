"""Match a single SC command to the visibly marked tab. Never infer a receipt or verification pass."""
import hashlib
import re
import secrets
import subprocess

# No marker value is included in the instruction. The returned identifier must be read from the page.
MOUNT = r"""mark => {
    const key='spd-observation-mark';
    if (document.visibilityState !== 'visible' || !document.hasFocus() || document.getElementById(key)) return false;
    const el=document.createElement('div');
    el.id=key;
    el.setAttribute('aria-hidden','true');
    el.style.cssText='all:initial!important;position:fixed!important;right:20px!important;top:104px!important;z-index:2147483647!important;pointer-events:none!important;opacity:1!important;display:block!important';
    const box=el.attachShadow({mode:'open'});
    const label=document.createElement('span');
    label.style.cssText='all:initial;display:block;background:#0745ac;color:white;border:3px solid white;border-radius:8px;font:bold 26px/1.4 Arial,sans-serif;font-variant-numeric:tabular-nums;padding:7px 15px;white-space:nowrap;pointer-events:none';
    label.textContent='PAGE '+mark;
    box.append(label);
    const obstacles=Array.from(document.querySelectorAll(
        'a[href],area,button,iframe,input,select,textarea,summary,label,[role=button],[role=link],[role=checkbox],[role=radio],[role=tab],[role=switch],[role=combobox],[contenteditable=true],[onclick],[tabindex]:not([tabindex="-1"]),[role=alert],[role=status],[aria-live],.toast,.error,.notice,h1,h2,p'
    )).filter(n=>n.getClientRects().length && getComputedStyle(n).visibility!=='hidden')
      .flatMap(n=>Array.from(n.getClientRects())).filter(r=>r.width>1 && r.height>1);
    const clear=()=> {
        const r=el.getBoundingClientRect();
        return r.width>=140 && r.top>=0 && r.right<=innerWidth && r.left>=0 && r.bottom<=innerHeight &&
        !obstacles.some(b=>b.top<r.bottom+4&&b.bottom>r.top-4&&b.left<r.right+4&&b.right>r.left-4);
    };
    document.documentElement.append(el);
    const boxes=[['right','top',104],['right','bottom',24],['left','bottom',24],['left','top',24],['right','top',24],
                 ['right','top','45%'],['left','top','45%']];
    const mounted=boxes.some(([x,y,offset])=>{
        for(const side of ['left','top','right','bottom'])el.style.setProperty(side,'auto','important');
        el.style.setProperty(x,'20px','important');
        el.style.setProperty(y,typeof offset==='number'?offset+'px':offset,'important');
        return clear();
    });
    if(!mounted){el.remove();return false}
    const stale=()=>{if(document.visibilityState!=='visible')el.dataset.lost='1'};
    document.addEventListener('visibilitychange',stale);
    const erase=()=>{document.removeEventListener('visibilitychange',stale);el.remove()};
    el.addEventListener('spd-end',erase,{once:true});setTimeout(erase,135000);
    return true;
}"""
CHECK = r"""() => {
    const el=document.getElementById('spd-observation-mark');
    if (!el || el.dataset.lost || (el.sameControl && !el.sameControl()) || document.visibilityState!=='visible' || el.getBoundingClientRect().width<140) return '';
    return el.shadowRoot?.textContent || '';
}"""
UNMOUNT = r"""key => {
    const el=document.getElementById('spd-observation-mark');
    if(el?.shadowRoot?.textContent===key)el.dispatchEvent(new Event('spd-end'));
}"""

def mark_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()

def mount(page):
    pin=''.join(secrets.choice('23456789') for _ in range(6))
    if page.evaluate(MOUNT,pin) is not True:return ''
    return mark_hash('PAGE '+pin)

def current(page,digest):
    try:
        value=page.evaluate(CHECK)
        return bool(isinstance(value,str) and value and secrets.compare_digest(mark_hash(value),digest))
    except Exception:return False

def cleanup(page,digest):
    try:
        text=page.evaluate("() => document.getElementById('spd-observation-mark')?.shadowRoot?.textContent || ''")
        if text and mark_hash(text)==digest:page.evaluate(UNMOUNT,text)
    except Exception:pass

def valid_id(value):
    return isinstance(value,str) and re.fullmatch('ZK[0-9]{6}',value) is not None

def reason(payload):
    err=str(payload.get('error',''))
    if err=='privacy_guard':return 'privacy_guard'
    if '输入校验' in err:return 'input_unconfirmed'
    if '草稿' in err or '聚焦' in err or '输入框' in err:return 'composer_not_ready'
    if '权限' in err:return 'permission_unavailable'
    if '忙' in err or '其他进程正在派发' in err:return 'busy'
    if err:return 'cli_error'
    return {'timeout':'timeout','not_found':'overlay_not_found','unconfirmed':'launch_uncertain',
            'active':'working','working':'working','idle':'overlay_not_found'}.get(payload.get('state'),'invalid_result')

def decode(data,expected,digest):
    if not isinstance(data,dict):return 'invalid_result',''
    if not valid_id(expected):return 'task_mismatch',''
    if data.get('error') and not data.get('id'):return reason(data),''
    if data.get('id')!=expected:return 'task_mismatch',''
    if data.get('state')!='result':return reason(data),''
    if not isinstance(data.get('text'),str):return 'invalid_format',''
    raw=data['text'].strip()
    if len(raw)>295 or any(ord(x)<32 and x not in '\r\n\t' for x in raw):return 'invalid_format',''
    match=re.fullmatch(r'(?:PAGE\s*[:：=]?\s*)?([2-9]{6})(?!\d)[ \t\r\n|｜:：,，—-]+(.+)',raw,re.I|re.S)
    if not match:return 'invalid_format',''
    if mark_hash('PAGE '+match[1])!=digest:return 'page_mismatch',''
    note=' '.join(match[2].split()).strip()
    if not note or not re.search(r'[a-zA-Z\u3400-\u9fff]',note) or re.match(r'(?i)^(?:unknown\b|unconfirmed\b|unclear\b|not sure\b|看不清|未知|无法确认|不明确)',note):return 'no_observation',''
    if re.search(r'(?i)\b(?:unknown|unclear|unconfirmed)\b|看不清|无法确认|不明确|位置未知',note):return 'no_observation',''
    if re.search(r"(?i)\b(?:can[’']?t|cannot|could not|unable to|no (?:visible )?(?:issue|obstacle|control)|not sure|couldn[’']t|not identifiable)\b|未能识别|无法识别|未发现障碍|没有异常|不确定",note):return 'no_observation',''
    if re.fullmatch(r'(?i)(?:ok|yes|no|done|success|completed|none|n/a|free|正常|成功|已完成)[.。! ]*',note):return 'no_observation',''
    if re.search(r'(?i)https?://|[\w.+-]+@[\w.-]+|\b(?:password|cookie|secret|token|passcode|answer|otp)\s*[:=]|验证码[：:]|\d{7,}|\bZK\d{6}\b',note):
        return 'sensitive_output',''
    return 'matched',note[:200]

def collect(command,cli,task,digest,*,timeout,wait=True):
    """Read only the existing task, even if its first process timed out."""
    if not valid_id(task):return 'launch_uncertain',''
    try:
        code,data=command(cli,'wait' if wait else 'result',task,timeout=max(.1,timeout))
    except subprocess.TimeoutExpired:return 'timeout',''
    except (ValueError,OSError):return 'cli_error',''
    if not isinstance(data,dict):return 'invalid_result',''
    if code and data.get('state')=='result':return 'invalid_result',''
    return decode(data,task,digest)

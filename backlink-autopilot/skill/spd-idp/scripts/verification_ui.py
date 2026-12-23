"""Locate visible, native verification UI. No answer, challenge material or session data is logged."""
from __future__ import annotations
import re
from urllib.parse import urlsplit
from skydive_visual import _identity

# Only visible, paired controls on the same form count. A hidden response field,
# anti-spam script, badge or an email code alone never starts a challenge.
LOCATE = r"""align => {
  const visible=e=>{const r=e.getBoundingClientRect(),s=getComputedStyle(e);
    return r.width>3&&r.height>3&&s.visibility==='visible'&&s.display!=='none'&&s.opacity!=='0'&&!e.closest('[inert],[aria-hidden=true]')};
  const images=Array.from(document.images);
  const fields=Array.from(document.querySelectorAll('input,textarea'));
  const frames=Array.from(document.querySelectorAll('iframe'));
  const match=/captcha|security[_ -]?code|human[_ -]?check|spam[_ -]?check|checkcode|图形验证|图片验证/i;
  const candidates=[];
  for(const el of fields){
    if(!visible(el)||!['text','number','tel','textarea'].includes(el.type)||el.autocomplete==='one-time-code')continue;
    const name=[el.name,el.id,el.placeholder,el.getAttribute('aria-label'),...(el.labels||[])].map(t=>t?.innerText||t||'').join(' ');
    if(!match.test(name)||/sms|email code|phone code|手机|短信|邮箱/i.test(name))continue;
    const peers=images.filter(im=>visible(im)&&(im.closest('form')===el.form)&&match.test([im.id,im.className,im.alt,im.src].join(' ')));
    if(peers.length!==1)continue;
    const im=peers[0];
    const related=el.form?[...el.form.querySelectorAll('button,input[type=button]')].filter(b=>visible(b)&&
          /^(verify|check|validate|验证|校验)$/i.test((b.innerText||b.value||'').trim())):[];
    candidates.push({anchor:im,entry:el,kind:'image_text',picture:images.indexOf(im),field:fields.indexOf(el),
       loaded:im.complete&&im.naturalWidth>0,filled:!!el.value.trim(),editable:!el.disabled&&!el.readOnly,
       coupled:!!el.form&&!related.length,required:!!el.required});
  }
  for(const frame of frames){
    if(!visible(frame)||frame.getBoundingClientRect().height<45||frame.closest('.grecaptcha-badge'))continue;
    let url;try{url=new URL(frame.src)}catch{continue}
    if(!/(^|\.)(google\.com|recaptcha\.net|hcaptcha\.com|challenges\.cloudflare\.com)$/.test(url.hostname))continue;
    if(!/recaptcha.*(?:anchor|bframe)|challenges\.cloudflare\.com|hcaptcha\.com/i.test(frame.src))continue;
    const kind=/\/bframe/.test(url.pathname)?'challenge_panel':/recaptcha.*\/anchor/.test(url.pathname)?'checkbox':'widget';
    candidates.push({anchor:frame,entry:frame,kind,frame:frames.indexOf(frame),loaded:true});
  }
  const top=candidates.filter(c=>c.kind==='challenge_panel');
  const list=top.length?top:candidates;
  if(list.length!==1)return {kind:list.length?'ambiguous':'none',count:list.length};
  const {anchor,entry,...data}=list[0];
  if(align)anchor.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'});
  const fits=e=>{const r=e.getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight&&r.left>=0&&r.right<=innerWidth};
  return {...data,in_view:fits(anchor)&&fits(entry),count:1};
}"""

def detect(page,*,align=False):
    return page.evaluate(LOCATE,align)

def align(page):
    before=detect(page)
    if before.get('count')!=1 or before.get('in_view'):return before
    current=detect(page,align=True)
    page.wait_for_timeout(150)
    after=detect(page)
    if any(before.get(k)!=after.get(k) or current.get(k)!=after.get(k) for k in ('kind','field','picture','frame')):
        return {'kind':'changed','count':0}
    return after

def checkbox_state(page):
    """Only visible, official checkbox state. Never use hidden response values."""
    for frame in getattr(page,'frames',()):
        u=urlsplit(frame.url)
        if (u.scheme!='https' or u.hostname not in ('www.google.com','www.recaptcha.net','google.com','recaptcha.net')
            or '/recaptcha/' not in u.path or not u.path.endswith('/anchor')):continue
        try:
            if not frame.frame_element().is_visible():continue
            box=frame.get_by_role('checkbox')
            if box.count()==1 and box.is_visible():
                checked=box.get_attribute('aria-checked',timeout=800)
                if checked in ('true','false'):return checked=='true'
        except Exception:continue
    return None

def inspect_ui(page):
    state=detect(page)
    if state.get('kind')=='checkbox':state['checked']=checkbox_state(page)
    return state

def eligible(record,q,session,fields,*,guard):
    """Proof of current scope and original page is required before any native interaction."""
    guard()
    from batch_record import find_site
    from audit_submission_record import parse_record
    from verification_handoff import MANUAL_VERIFICATION
    data,site=find_site(record,q);f=site['fields']
    controls,_=parse_record(data)
    if fields!=f or f.get('Status')!=MANUAL_VERIFICATION or not f.get('Verification queued at'):return False
    if controls.get('Automation authorization')!='authorized' or controls.get('Verification UI')!='approved':return False
    if session.q!=q or session.record.resolve()!=record.resolve():return False
    if str(session.conf['profile'])!=f.get('Visual profile') or f.get('Handover mode')=='live takeover':return False
    if f.get('Skydive pending')=='yes' or any(f.get(k) for k in ('Action pending','Submission run','Submit observation')):return False
    if any(f.get(k,'0').split('/')[0]!='0' for k in ('Form submit attempts','Email send attempts')):return False
    u=urlsplit(session.page.url);host=urlsplit(f['Website']).hostname or ''
    if u.scheme!='https' or host.removeprefix('www.')!=(u.hostname or '').removeprefix('www.'):return False
    if not host or _identity(session.page)!=(f.get('Visual target'),f.get('Visual url hash')):return False
    if f.get('Visual stage') in ('verified','restricted','approval_required','human'):return False
    return True

def outcome(before,after):
    """Capture a state change separately from independent acceptance by the site."""
    if before['kind']=='image_text' and after['kind']=='image_text' and not before.get('filled') and after.get('filled'):
        if before.get('field')==after.get('field') and before.get('picture')==after.get('picture'):
            return 'joint_check' if after.get('coupled') else 'attempted'
    if before['kind']=='checkbox' and before.get('checked') is False:
        if after['kind']=='checkbox' and after.get('checked') is True:return 'widget_passed'
        if after['kind']=='challenge_panel':return 'challenge_opened'
    return 'unconfirmed'

def cover_static_defaults(page):
    """Temporarily mask preprinted, read-only form text for the visual assistant.
    No field value or enabled state changes. Secrets and entered data still block."""
    if detect(page).get('kind')!='image_text':return False
    return page.evaluate(r"""()=>{
        const targets=[...document.querySelectorAll('input[type=text][readonly],textarea[readonly]')].filter(e=>{
          const r=e.getBoundingClientRect();
          return r.width>0&&r.height>0&&r.bottom>0&&r.top<innerHeight&&e.value&&e.value===e.defaultValue&&
            !e.autocomplete?.startsWith('cc-')&&e.autocomplete!=='one-time-code'&&
            !/captcha|auth|credential|token|email|secret|phone|passw|^otp$/i.test(e.name+' '+e.id)
        });
        if(!targets.length||document.getElementById('spd-print-mask'))return false;
        const style=document.createElement('style');style.id='spd-print-mask';
        const tag='data-spd-print-mask';
        style.textContent='input[readonly]['+tag+'],textarea[readonly]['+tag+']{visibility:hidden!important}';
        document.head.append(style);
        for(const n of targets)n.setAttribute(tag,'');
        const clear=()=>{for(const n of targets)n.removeAttribute(tag);style.remove()};
        style.addEventListener('spd-unmask',clear,{once:true});
        setTimeout(clear,135000);
        return true;
    }""")

def uncover(page):
    try:page.evaluate("()=>document.getElementById('spd-print-mask')?.dispatchEvent(new Event('spd-unmask'))")
    except Exception:pass

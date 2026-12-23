"""Final verification tools. Native UI requires current permission. Never submit a listing."""
from __future__ import annotations
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from batch_record import find_site, record_lock, save_site
from check_final_action import require_allowed
from verification_handoff import MANUAL_VERIFICATION, UNKNOWN_SUBMISSION
from skydive_visual import VisualHandoff, _identity, _command, proof

HOST_RESULTS = ('inspect_layout','site_processing','needs_person','approval_required','restricted','recheck')
VISUAL_RESULTS = {'inspect_layout','site_processing','recheck','unavailable','timeout','no_report'}
SAFE_MODES = {'interactive','page_incomplete','loading','not_visible','manual','blocked'}

def codex_cli():
    configured=os.environ.get('SPD_CODEX_CLI','').strip()
    if configured and Path(configured).is_file():
        return configured
    found=shutil.which('codex')
    if found:return found
    candidate=('/Applications/ChatGPT.app/Contents/Resources/codex-cli/'
               'CodexCLI.app/Contents/MacOS/codex')
    return candidate if Path(candidate).is_file() else ''

def av_skill():
    root=Path.home()/'.codex/plugins/cache/agent-verify/agent-verify'
    paths=list(root.glob('*/skills/solve-verification-challenge/SKILL.md'))
    return max(paths,key=lambda p:p.stat().st_mtime) if paths else None

def assess(surface,*,readonly,guard,timeout=32):
    """Invoke the installed AV instructions via a read-only Codex host, with no site data."""
    if os.environ.get('SPD_OFFLINE')=='1' or os.environ.get('SPD_VERIFY_ONLY')=='1':
        return 'unavailable'
    guard()
    skill=av_skill()
    exe=codex_cli()
    if surface not in SAFE_MODES or not exe or not skill:return 'unavailable'
    # The skill is instructions, not a local executable. Keep private browser data out
    # of the child. The parent owns the live CDP page and all subsequent state checks.
    prompt="""使用 agent-verify:solve-verification-challenge 的只读诊断步骤。以下是系统提供的原页状态分类，不包含用户资料或验证码。只判断下一步，不调用工具、不开浏览器、不访问文件或网络，不执行任何验证或业务动作。明确要求本人或审批分别返回 needs_person 或 approval_required。站方禁止、拒绝、限流返回 restricted。自动检查仍在进行返回 site_processing。需核对页面遮挡、组件是否加载或进度停滞返回 inspect_layout。仅需原页回查返回 recheck。不能猜测通过。\n"""
    prompt+=json.dumps(dict(surface=surface,previous_action_uncertain=bool(readonly)))
    prompt+='\n已安装的 AV 技能原文，仅使用上述只读范围内的规则。\n'+skill.read_text(encoding='utf-8')
    with tempfile.TemporaryDirectory(prefix='spd-av-') as tmp:
        schema=Path(tmp)/'schema.json';out=Path(tmp)/'result.json'
        schema.write_text(json.dumps(dict(type='object',additionalProperties=False,
            properties={'state':dict(type='string',enum=list(HOST_RESULTS))},required=['state'])))
        cmd=[exe,'exec','--sandbox','read-only','--ephemeral','--skip-git-repo-check',
             '--model','gpt-6-luna','-c','model_reasoning_effort="max"','-c','service_tier="fast"',
             '--output-schema',str(schema),'--output-last-message',str(out),'-']
        try:
            with subprocess.Popen(cmd,cwd=tmp,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL,text=True) as child:
                until=time.monotonic()+timeout
                try:
                    payload=prompt
                    while True:
                        guard()
                        remain=until-time.monotonic()
                        if remain<=0:return 'timeout'
                        try:
                            child.communicate(input=payload,timeout=min(1,remain))
                            break
                        except subprocess.TimeoutExpired:payload=None
                finally:
                    if child.poll() is None:child.kill();child.wait()
                if child.returncode or not out.is_file():return 'no_report'
            result=json.loads(out.read_text())
            if isinstance(result,dict) and result.get('state') in HOST_RESULTS:return result['state']
        except (ValueError,OSError,subprocess.SubprocessError):pass
    return 'no_report'

def surface(page):
    """Only coarse, visible status. No answers, DOM field values or website text leave the browser."""
    result=page.evaluate(r"""() => {
      const visible=n=>n.getClientRects().length>0&&getComputedStyle(n).visibility!=='hidden';
      const body=[...document.querySelectorAll('h1,h2,p,label,[role=alert],[role=status],.error')].filter(visible).map(n=>n.innerText).join(' ');
      if(/too many requests|access denied|rate limit exceeded|browser not supported|拒绝访问|不支持当前浏览器|访问过于频繁/i.test(body))return 'blocked';
      if(/must be completed (by you|manually)|manual verification required|本人完成|必须人工/i.test(body))return 'manual';
      if(/please wait|checking your browser|verification in progress|验证中/i.test(body))return 'loading';
      if(document.readyState!=='complete')return 'page_incomplete';
      if([...document.querySelectorAll('iframe')].some(e=>visible(e)&&e.getBoundingClientRect().height>=45&&/captcha|challenges\.cloudflare/.test(e.src)))return 'interactive';
      return /human verification|security check|verify you|re.?captcha|人机验证|安全验证/i.test(body)?'interactive':'not_visible';
    }""")

    if result in ('blocked','manual'):return result
    from verification_ui import detect
    ui=detect(page)
    if ui.get('kind') not in ('none','changed'):return 'interactive'
    return result

def _save(p,q,updates):
    with record_lock(p) as path:
        raw,site=find_site(path,q)
        save_site(path,raw,site,updates)

class VerificationScreen:
    """Separate from ControlCase: never earns a form-control resolution."""
    def __init__(self,p,q,original,guard,private_ok):
        self.p,self.q,self.original=p,q,original
        self.guard,self.private_ok=guard,private_ok
        self.key='verification'
    def still_blocked(self,page):
        self.guard()
        f=find_site(self.p,self.q)[1]['fields']
        if getattr(self,'native',False):
            import verification_ui as ui
            seen=ui.inspect_ui(page)
            if (seen['kind']!=self.ui_kind or not seen.get('in_view') or seen.get('filled') or seen.get('checked')
                or not seen.get('editable',True) or f.get('Status')!=MANUAL_VERIFICATION
                or f.get('Verification UI transfer')!='approved' or f.get('Action pending') or f.get('Submission run')):return False
            if self.ui_kind=='image_text' and (str(seen.get('field'))!=f.get('Verification field index') or
                    str(seen.get('picture'))!=f.get('Verification picture index')):return False
        return (f.get('Skydive verification')=='yes' and f.get('Skydive pending')=='yes'
                and f.get('Status') in (MANUAL_VERIFICATION,UNKNOWN_SUBMISSION)
                and f.get('Handover mode')!='live takeover' and _identity(page)==self.original
                and self.private_ok(page))
    def _save(self,**kw):
        if 'launched' in kw:_save(self.p,self.q,{'Visual launches':'1' if kw['launched'] else None})
        if kw.get('accepted'):_save(self.p,self.q,{'SC accepted tasks':'1'})

def diagnose(visual,p,q,page,*,guard,private_ok,timeout=25):
    """Caller holds the one-device lock. No freeform prompt or generic inspect entry."""
    guard()
    f=find_site(p,q)[1]['fields']
    orig=(f.get('Visual target'),f.get('Visual url hash'))
    if (not f.get('Verification queued at') or f.get('Status') not in (MANUAL_VERIFICATION,UNKNOWN_SUBMISSION)
        or f.get('Visual stage')!='sc_running' or f.get('AV outcome') not in VISUAL_RESULTS or
        f.get('Skydive pending')=='yes' or f.get('Visual launches') or f.get('Skydive last task')
        or f.get('Handover mode')=='live takeover' or _identity(page)!=orig):
        return VisualHandoff('ineligible',page,reason='ineligible')
    if not visual.cli or not visual.bind_screen:return VisualHandoff('cli_unavailable',page,reason='cli_unavailable')
    try:code,status=_command(visual.cli,'status',timeout=3)
    except (ValueError,OSError,subprocess.TimeoutExpired):
        return VisualHandoff('cli_unavailable',page,reason='cli_unavailable')
    if code or status.get('screen_access') is False:
        return VisualHandoff('unavailable',page,reason='permission_unavailable')
    if status.get('state')!='idle':return VisualHandoff('busy',page,reason='busy')
    guard()
    if not private_ok(page):return VisualHandoff('protected',page,reason='privacy_guard')
    with record_lock(p) as path:
        require_allowed(path,q,'verify')
        raw,site=find_site(path,q);live=site['fields']
        if (live.get('Visual stage')!='sc_running' or live.get('Visual launches') or _identity(page)!=orig
            or live.get('Status') not in (MANUAL_VERIFICATION,UNKNOWN_SUBMISSION)
            or live.get('AV outcome') not in VISUAL_RESULTS or not live.get('Verification queued at')):
            return VisualHandoff('ineligible',page,reason='page_changed')
        save_site(path,raw,site,{'Skydive pending':'yes','Skydive verification':'yes',
            'Skydive target':orig[0],'Skydive page hash':orig[1],'Skydive task id':None,
            'Skydive next step':'只按原任务号回查并接回原标签页。','Skydive result reason':None,
            'Skydive marker hash':None,'Skydive control key':None})
    visual._original_pages[p.resolve(),q]=page
    screen=VerificationScreen(p,q,orig,guard,private_ok)
    from audit_submission_record import parse_record
    controls,_=parse_record(p.read_text(encoding='utf-8'))
    screen.native=(controls.get('Verification UI')=='approved' and controls.get('Automation authorization')=='authorized'
        and f.get('Verification UI transfer')=='approved' and f.get('Status')==MANUAL_VERIFICATION
        and not any(f.get(k) for k in ('Submission run','Action pending','Submit observation'))
        and all(f.get(k,'0').split('/')[0]=='0' for k in ('Form submit attempts','Email send attempts')))
    screen.ui_kind=f.get('Verification prior kind')
    return visual._marked(p,q,page,screen,timeout,verification=True)

"""单机验证收尾。默认由主控串行核对，不代答人机验证，不执行或重放投稿。"""
from __future__ import annotations
from pathlib import Path
from contextlib import contextmanager
import hashlib,os,json,re,time,fcntl
from urllib.parse import urlsplit
import workflow as w
from budget import guard,now,read,atomic
from batch_record import find_site,record_lock,save_site
from verification_queue import defer_verification
from verification_handoff import begin_verification,resume_verification,MANUAL_VERIFICATION,UNKNOWN_SUBMISSION
import skydive_visual as sky

LABELS={
 'desktop_ready':'等待主控桌面收尾','desktop_running':'主控正在桌面收尾',
 'desktop_uncertain':'动作结果待核，禁止重复提交','desktop_resolved':'桌面收尾已处理',
 'desktop_stopped':'桌面收尾已停止','desktop_verification':'等待主控核对原验证页',
 'host_action':'宿主验证中','attempted':'已操作，未确认通过','joint_check':'待随表单核验',
 'closing':'收尾处理中','av_running':'Agent Verify 核对中','sc_running':'Skydive 核对中',
 'unresolved':'本轮未解决','approval_required':'需要外部审批或本人操作，已跳过','restricted':'站方限制，已跳过','deferred':'本轮暂未处理',
 'historical':'历史记录，当时未入队','historical_queued':'历史记录，当时已入队','queued':'待收尾核对','busy':'桌面正忙','pending':'等待原页面交还','unavailable':'视觉工具不可用',
 'agent_needed':'等待 Agent Verify 核对','agent_view':'原页已定位，等待宿主回报','observed':'已核对提示，未确认通过','human':'用户正在接管',
 'awaiting_proof':'等待站方验证结果','verified':'已核实验证通过','missing_page':'未定位到原页',
 'protected':'当前页面含隐私信息','returned':'已返回原浏览器','interrupted':'核对中断','inspecting':'正在只读核对'}
CAPTCHA=re.compile(r'(?i)(?:re[ -]?captcha|hcaptcha|turnstile|captcha|人机验证|人机校验|安全码验证|验证码验证失败|verify (?:that )?you(?: are|.re) (?:a )?human|prove you are human|human verification)')
ACTIVE={MANUAL_VERIFICATION,UNKNOWN_SUBMISSION}
SKIP={'agent_view','observed','human','awaiting_proof','verified','agent_needed','missing_page','protected','unavailable','interrupted'}
def num(v):
    try:return max(0,int(v or 0))
    except (TypeError,ValueError):return 0

def needs(f):
    return (f.get('Status') in ACTIVE and f.get('Verification handoff')!='verified' and
            (f.get('Status')==MANUAL_VERIFICATION or f.get('Barrier kind')=='captcha'
             or f.get('Verification queued at') or CAPTCHA.search(f.get('Exact result',''))))

def readonly(f):
    return (f.get('Status')==UNKNOWN_SUBMISSION or num(f.get('Form submit attempts','0').split('/')[0])>0
            or bool(f.get('Submission run') or f.get('Action pending')))

def on_record(p,q,changes):
    with record_lock(p):
        raw,site=find_site(p,q)
        save_site(p,raw,site,changes)
def fields(p,q):
    return find_site(p,q)[1]['fields']

def metadata(f):
    lead=f.get('Closing owner')=='lead'
    av=f.get('AV stage','')
    encountered=bool(f.get('Verification encountered')=='yes' or av or f.get('Verification proof kind')
                     or f.get('Verification queued at') or f.get('Verification baseline') or f.get('Verification evidence')
                     or f.get('Barrier kind')=='captcha')
    if not lead and not needs(f) and not f.get('Visual stage') and not encountered:return {}
    stage=f.get('Visual stage','queued' if f.get('Verification queued at') else 'historical')
    if lead:stage='desktop_'+f.get('Closing state','stopped')
    elif stage=='queued' and f.get('Closing origin') and f.get('Closing window'):stage='desktop_verification'
    return dict(stage=stage,av_stage=av,av_passed=num(f.get('AV passed')),av_attempts=num(f.get('AV attempts')),
        closing_accepted=f.get('Closing accepted',''),closing_seconds=f.get('Closing seconds',''),closing_requests=num(f['Closing requests']) if f.get('Closing requests') else None,closing_restored=f.get('Closing restored',''),closing_owner=f.get('Closing owner',''),closing_state=f.get('Closing state',''),attempts=num(f.get('Visual attempts')),
        skydive_runs=num(f.get('Visual launches')),skydive_started=num(f.get('SC accepted tasks')),
        skydive_matches=num(f.get('SC matched observations')),skydive_reason=f.get('SC reason',''),
        skydive_seconds=f.get('SC seconds',''),skydive_note=('已恢复输入焦点。' if f.get('Skydive focus')=='restored' else '')+SC_REASON.get(f.get('SC reason',''),''),
        queued_once=encountered,
        resumed=f.get('Verification restored')=='yes',av_seconds=f.get('AV seconds',''),
        widget=f.get('Verification proof kind')=='widget',
        av_actions=num(f.get('AV actions')),sc_actions=num(f.get('SC actions')),joint=f.get('Visual stage')=='joint_check',
        agent_reviews=num(f.get('Visual agent reviews')),
        tool=f.get('Visual tool',''),updated=f.get('Visual updated',f.get('Verification queued at','')),
        observation=w.scrub(f.get('Visual observation',''))[:150],next=w.scrub(f.get('Visual next','')),
        readonly=readonly(f),handoff=f.get('Verification handoff',''),bound=bool(f.get('Visual target')))

def view(jobs):
    out=[]
    for j in jobs:
        if j.get('closing_owner')!='lead' and not (j.get('visual') or {}).get('av_stage') and j['status'] not in ('verification','unknown','active'):continue
        v=dict(j.get('visual') or {})
        if not v:
            if (j['status']!='verification' and not (j['status']=='unknown' and
                (j.get('barrier')=='captcha' or j.get('verification_pending') or CAPTCHA.search(j.get('reason',''))))):continue
            v=dict(stage='historical_queued' if j.get('verification_pending') else 'historical',tool='',skydive_runs=0,agent_reviews=0,attempts=0,observation='',updated=j['updated'],
                   next='历史记录没有保存原标签页标识，仅展示待办，不自动打开或重投。')
        v['readonly']=bool(v.get('readonly') or j['status']=='unknown' or j.get('attempts') or j.get('closing_state')=='uncertain')
        v.update({k:j[k] for k in ('id','domain','brand','round')})
        v['label']=LABELS.get(v['stage'],'待核实')
        v['entry']=w.clean(j.get('handover') or j.get('entry','')).split('?')[0]
        if not v.get('next'):v['next']=j.get('next') or '按品牌和原标签页核对。'
        out.append(v)
    return out

def visible_gate(page):
    # 只认同表单上的可见图片和匹配的输入框。脚本、隐藏响应、邮件验证码不入队。
    from verification_ui import detect
    if detect(page).get('count',0)>0:return True
    return page.evaluate(r'''() => {
        const visible=e=>!!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden' &&
          getComputedStyle(e).display!=='none' && e.getBoundingClientRect().height>0;
        const frames=[...document.querySelectorAll('iframe')].filter(visible);
        if(frames.some(e=>e.getBoundingClientRect().height>=45 &&
          /recaptcha.*(?:anchor|bframe)|challenges\.cloudflare\.com|hcaptcha\.com/i.test(e.src) &&
          !e.closest('.grecaptcha-badge')))return true;
        return [...document.querySelectorAll('h1,h2,h3,p,label,[role=alert],[role=status],.error,.notice')].some(e=>visible(e)&&
          /(?:please |to continue, )?(?:verify (?:you are|that you are) (?:a )?human|^human verification\s*[:*]?\s*$|complete (?:the )?(?:captcha|security check))|(?:re[ -]?captcha|hcaptcha|turnstile).{0,45}(?:failed|expired|invalid|required)|请完成(?:人机|安全)验证|人机验证失败/i.test(e.innerText||''));
    }''')

def closing_identity(page):
    """Bind a desktop handoff to the current document and Chromium window."""
    raw_origin=page.evaluate('performance.timeOrigin')
    if isinstance(raw_origin,bool) or not isinstance(raw_origin,(int,float)) or raw_origin<=0:
        raise ValueError('无法确认原页面加载时间')
    target=sky._target_id(page)
    cdp=page.context.browser.new_browser_cdp_session()
    try:
        window=cdp.send('Browser.getWindowForTarget',{'targetId':target})['windowId']
        if isinstance(window,bool) or not isinstance(window,int):
            raise ValueError('无法确认原页面和窗口')
        return str(raw_origin),str(window)
    finally:
        cdp.detach()

def enqueue(session,entered='',limitation='',reason=''):
    """保留目标标识，不存答案、完整网址、表单值或浏览器连接密钥。"""
    guard()
    p,q,page=session.record,session.q,session.page
    f=fields(p,q)
    if w.round_mode(getattr(session,'t',None)) and f.get('AV stage')!='desktop' and not readonly(f):
        raise ValueError('首次验证应在本品牌先调用 Agent Verify，不可直接转桌面')
    if f.get('Verification handoff') in ('awaiting user','awaiting site proof') or f.get('Skydive pending')=='yes':return False
    if f.get('Verification queued at') and f.get('Visual target'):return True
    if not (session.job and session.job['id']==q and session.job['brand']==session.brand):
        raise ValueError('验证任务与原品牌不符')
    session.tabs.require_managed(page,q,10)
    entry=w.clean(page.url).split('?')[0] or f['Website']
    if not w.same(urlsplit(page.url).hostname or '',session.job['domain']) and entry!=w.clean(f['Website']).split('?')[0]:
        raise ValueError('验证页不属于当前站点，只能交给原执行者核对')
    try:target,digest=sky._identity(page)
    except Exception:target,digest='',''
    status=f['Status']
    if status not in ACTIVE and status not in ('not attempted','form in progress','draft saved'):return False
    if status!=UNKNOWN_SUBMISSION and readonly(f):raise ValueError('可能已有最终动作，先核对原次结果')
    try:baseline=_hint(page)
    except Exception:baseline='unreadable'
    identity={}
    if w.desktop_mode(getattr(session,'t',None)):
        try:
            origin,window=closing_identity(page)
            identity={'Closing origin':origin,'Closing window':window}
        except Exception:
            # 保留原有验证待办，缺身份时主控不得自动操作。
            identity={'Closing origin':None,'Closing window':None}
    defer_verification(p,q,recovery=entry,fields_entered=entered or f.get('Fields entered'),
                       prefill_limitation=limitation or f.get('Prefill limitation') or (None if entered or f.get('Fields entered') else '验证阻止继续，字段进度需在原页核实。'))
    protected=status==UNKNOWN_SUBMISSION
    changes={'Barrier kind':'captcha','Handover page required':'yes',
             'Verification baseline':baseline,
             'Visual profile':str(session.conf['profile']),'Visual target':target or None,'Visual url hash':digest or None,
             'Visual stage':'queued' if target else 'missing_page','Visual updated':now(),
             'Visual next':'仅核验本次请求和站方结果，不重复提交。' if protected else '保留原页，常规任务结束后由主控核对验证提示。',
             'Last checked':now(),**identity}
    if identity and not identity.get('Closing origin'):
        changes['Visual next']='原页面身份未完整保存，仅保留待核，不自动操作。'
    if f.get('Verification handoff')=='verified':
        changes.update({'Verification handoff':None,'Verification evidence':None,'Visual before proof':None,
                        'Visual observation':None,'Visual tool':None})
    if not protected:
        if f.get('Duplicate check','not checked')=='not checked':
            changes['Verification resume status']='not attempted'
        changes['Exact result']=w.scrub(reason or '出现验证，已保留原页并排入收尾队列。')
        if f.get('Evidence reference','').lower() in ('','not applicable','n/a'):
            changes['Evidence reference']=session.evidence('当前任务页有待人工核实的验证提示。','verification')
        changes.setdefault('Verification resume status','form in progress')
    on_record(p,q,changes)
    w.sync(session.c,session.t,True,session.brand)
    return True

def original_page(browser,f,profile,*,returned=False):
    if str(f.get('Visual profile'))!=str(profile) or not f.get('Visual target'):return None
    if len(browser.contexts)!=1:return None
    for page in browser.contexts[0].pages:
        if page.is_closed():continue
        digest=hashlib.sha256(page.url.encode()).hexdigest()
        if digest!=f.get('Visual url hash') and not returned:continue
        if sky._target_id(page)!=f['Visual target']:continue
        if returned and digest!=f.get('Visual url hash'):
            old=urlsplit(f.get('Handover page',''));cur=urlsplit(page.url)
            if (cur.scheme,cur.netloc,cur.path)!=(old.scheme,old.netloc,old.path):continue
        return page
    return None

def privacy_ok(page,foreground=True):
    """仅读取布尔值。可见资料、密码和登录页不允许走整屏视觉。"""
    if re.search(r'/(?:sign-in|login|oauth|checkout|billing|password)(?:/|$)',urlsplit(page.url).path,re.I):return False
    return page.evaluate(r"""foreground => {
      if(foreground && (!document.hasFocus() || document.visibilityState!=='visible')) return false;
      const visible=e=>{let r=e.getBoundingClientRect();return r.width&&r.height&&r.bottom>0&&r.top<innerHeight&&r.right>0&&r.left<innerWidth&&getComputedStyle(e).visibility!=='hidden'};
      for(const e of document.querySelectorAll('input,textarea,[contenteditable=true]')){
        if(visible(e) && (e.type==='password'||e.autocomplete==='one-time-code'||e.autocomplete?.startsWith('cc-')))return false;
        if(visible(e) && !['radio','checkbox','submit','button'].includes(e.type) && (e.value||e.innerText||'').trim())return false;
      }
      return ![...document.querySelectorAll('label,p,span,code,a,pre,td,li,h1,h2,div:not(:has(*))')].some(e=>visible(e)&&
          /[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:\+?\d[ ()-]*){9,}|(?:password|secret|token|验证码|密码)\s*[:=：]\s*\S+/i.test(e.innerText||''));
    }""",foreground)

def safe_hint(text):
    text=' '.join(str(text).split())
    if re.search(r'@|https?://|\d{4,}|[\w-]{24,}|(?:密码|验证码|password|cookie|token|secret|passcode|answer|签名|答案)\s*[:=：]',text,re.I):
        return '仅记录已检查页面，原提示因包含敏感内容已省略。'
    return w.scrub(text)[:150]

def bind_stage(p,q,stage,why,**more):
    f=fields(p,q)
    if readonly(f) and '不重投' not in why:why+=' 仅核验原结果，不重投。'
    if f.get('Visual stage')==stage and f.get('Visual next')==why and not more:return
    on_record(p,q,{'Visual stage':stage,'Visual next':why,'Visual updated':now(),**more})

def _hint(page):
    """读取站方可见状态，不读验证码、令牌、隐藏字段或验证框内容。"""
    return page.evaluate(r"""() => {
      const visible=e=>!!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
      const selectors='[role=status],[role=alert],[data-verification-status],.verification-success,.verification-status';
      const passed=/^(?:(?:human|security) )?verification (?:successful|passed|complete|completed)|^(?:人机|安全)?验证(?:成功|已通过|通过)/i;
      const notices=[...document.querySelectorAll(selectors)].filter(e=>visible(e)&&!e.closest('aside,nav,footer,.ads,[data-ad]'));
      if(notices.some(e=>/submission received|submitted|submitting|in review queue|under review|已提交|提交中|提交成功|已收件|审核中/i.test(e.innerText)))return 'action';
      return notices.some(e=>passed.test((e.innerText||'').trim()) && !/failed|not |unsuccessful|失败|未通过/i.test(e.innerText))?'pass':'unknown';
    }""")

def _row(c,t,j):
    p=w.path(t['id'],j['brand'],j['round'])
    return p,fields(p,j['id'])

def _agent_available():
    return any((Path.home()/'.codex/plugins/cache/agent-verify/agent-verify').glob('*/skills/solve-verification-challenge/SKILL.md'))

def _fallback(p,q,reason):
    if _agent_available():
        bind_stage(p,q,'agent_needed',reason+' 收尾按原品牌核对验证状态。')
    else:
        bind_stage(p,q,'unavailable',reason+' 本机未找到 Agent Verify，保留未完成原因。')

def _live_session(j,t):
    from worker import BrandSession
    return BrandSession(j['brand'],j['owner'],t['id'])

def _attach(session,p,j,f,returned=False):
    page=original_page(session.browser,f,session.conf['profile'],returned=returned)
    if page is None:return False
    host=urlsplit(page.url).hostname or ''
    if not w.same(host,j['domain']) and w.clean(page.url).split('?')[0]!=w.clean(f['Website']).split('?')[0]:return False
    session.page=page;session.q=j['id'];session.record=p;session.job=j
    return True

SC_REASON={
 'original_page_unavailable':'Skydive 已空闲，原品牌页面失联。',
 'composer_batch_hold':'同机输入框或权限未就绪，本轮未重复唤起 Skydive。',
 'missing_task':'客户端未返回有效任务号，无法核对。',
 'invalid_result':'客户端返回无效，未采信。',
 'cli_error':'读取观察失败，未重发。',
 'draft_preserved':'Skydive 已有草稿，未改动、未派发。',
 'foreground_changed':'原页面已不在前台，未派发。',
 'preflight_timeout':'准备时间已用尽，未派发。',
 'composer_not_ready':'Skydive 输入框未就绪，可能未聚焦或已有草稿，未派发。',
 'input_unconfirmed':'输入未核对成功，未按回车，请保留现有草稿。',
 'launch_uncertain':'未确认客户端接单，不能重发。',
 'invalid_format':'标注格式不完整，无法确认当前页面。',
 'task_mismatch':'任务编号不匹配，已丢弃观察。',
 'page_mismatch':'页面编号错误，已丢弃其它页面的观察。',
 'page_changed':'核对期间发生切页或重新加载，已丢弃观察。',
 'target_unavailable':'目标页未就绪或无法安全显示临时编号。',
 'overlay_not_found':'工具空闲但未读到标注。',
 'no_observation':'工具没有识别出明确提示。',
 'timeout':'等待读取结果超时，不能重发。',
 'privacy_guard':'原页未处于前台或资料可见，未派发。',
 'sensitive_output':'结果可能包含敏感资料，已忽略。',
 'dispatch_uncertain':'派发结果不明，不能自动重发。',
 'permission_unavailable':'客户端缺少所需权限，未派发。',
 'busy':'客户端忙，未派发。',
 'matched':'已核对任务编号、临时页面编号和原标签页。'
}

def _resume_pending(p,q,session,f):
    """仅接回已有任务。resume 只读取原任务号，不发送新指令。"""
    if f.get('Skydive pending')!='yes':
        raise ValueError('没有等待接回的旧任务')
    if not sky.proof.valid_id(f.get('Skydive task id')):
        bind_stage(p,q,'pending','旧任务缺少有效编号，保留记录，不重新派发。',**{'SC reason':'missing_task'})
        return False
    started=time.monotonic()
    result=sky.SkydiveVisual(session.play,session.endpoint).resume(p,q)
    if result.state in ('device_visual_busy','skydive_pending'):
        bind_stage(p,q,'pending','等待旧任务交还，保留原页面。')
        return False
    current=fields(p,q)
    reason=result.state if result.state in ('original_page_unavailable','cdp_unavailable') else (
        result.reason or current.get('Skydive result reason') or result.state)
    counters={'SC reason':reason,'SC seconds':str(round(
        time.monotonic()-started+float(current.get('SC seconds') or 0),2))}
    if result.state=='observation' and reason=='matched':
        task=current.get('Skydive last task')
        if task and current.get('SC counted id')!=task:
            counters.update({'SC counted id':task,'SC accepted tasks':str(num(current.get('SC accepted tasks'))+1)})
        counters['SC matched observations']=str(num(current.get('SC matched observations'))+1)
    on_record(p,q,counters)
    if current.get('Skydive pending')=='yes':
        bind_stage(p,q,'pending','等待旧任务接回原品牌原标签页。')
        return False
    if result.page is None or sky._identity(result.page)!=(f['Visual target'],f['Visual url hash']):
        bind_stage(p,q,'missing_page','未能接回同一页面，不另开页面或重投。')
        return True
    session.page=result.page
    session.page.evaluate('() => document.readyState')
    if result.state=='observation' and result.evidence and not re.match(r'(?i)^(unknown|unconfirmed|无法确认|不明确|未知)',result.evidence):
        bind_stage(p,q,'observed','旧任务只读核对已结束，已返回原品牌页面。',
                   **{'Visual observation':safe_hint(result.evidence),'Visual tool':'Skydive CLI'})
    else:
        _fallback(p,q,SC_REASON.get(reason,'旧任务已交还原页，未取得可靠观察。'))
    return True

def _inspect(p,q,session,f):
    if f.get('Skydive pending')=='yes':
        return _resume_pending(p,q,session,f)
    # 只请求宿主的只读核对。此处不唤起页面、桌面或视觉工具。
    _fallback(p,q,'已定位原标签页。')
    return True

def _operator_action(p,q,session,f,mode,note):
    if mode=='focus':
        if f.get('Visual stage')!='agent_needed':raise ValueError('当前没有 Agent Verify 核对请求')
        with sky_slot() as acquired:
            if not acquired:raise ValueError('同设备桌面正忙')
            if sky._identity(session.page)!=(f.get('Visual target'),f.get('Visual url hash')):raise ValueError('目标已变化')
            session.page.bring_to_front()
            if sky._identity(session.page)!=(f.get('Visual target'),f.get('Visual url hash')):raise ValueError('目标已变化')
            bind_stage(p,q,'agent_view','已定位原页。由宿主只读核对提示，不能将定位计为调用。')
    elif mode=='agent':
        if f.get('Visual stage')!='agent_view' or not note:raise ValueError('没有对应的 Agent Verify 核对请求')
        with sky_slot() as acquired:
            if not acquired:raise ValueError('桌面正忙，保留原处理状态')
            if sky._identity(session.page)!=(f.get('Visual target'),f.get('Visual url hash')):raise ValueError('页面变更')
            bind_stage(p,q,'observed','已收到 Agent Verify 回报，仍须站方证据。',
                       **{'Visual observation':safe_hint(note),'Visual tool':'Agent Verify',
                          'Visual agent reviews':str(num(f.get('Visual agent reviews'))+1)})
    elif mode=='skip':
        if f.get('Visual stage') not in ('agent_view','agent_needed'):raise ValueError('没有等待移交的技能任务')
        bind_stage(p,q,'unavailable','宿主无法核对验证提示，本站本轮结束。')
    elif mode=='handoff':
        if f.get('Verification handoff') in ('awaiting user','awaiting site proof'):raise ValueError('验证已经交接')
        with sky_slot() as acquired:
            if not acquired:raise ValueError('桌面正忙，暂不交接')
            if sky._identity(session.page)!=(f.get('Visual target'),f.get('Visual url hash')):raise ValueError('原页身份已变化')
            session.page.bring_to_front()
            if sky._identity(session.page)!=(f.get('Visual target'),f.get('Visual url hash')):raise ValueError('原页身份已变化')
            before=_hint(session.page)
            begin_verification(p,q,session.page)
            bind_stage(p,q,'human','请在原标签页完成人机验证后归还控制。',**{'Visual before proof':before})
    elif mode=='return':
        def proof(page):
            if f.get('Visual before proof')!='unknown' or _hint(page)!='pass':return None
            if sky._target_id(page)!=f.get('Visual target'):return None
            name=f'{q}-verified-{time.time_ns()}.json'
            atomic(session.directory/name,dict(at=now(),id=q,proof='原页新增站方明确验证通过提示'))
            return session.brand+'/'+name
        outcome=resume_verification(p,q,session.page,read_pass_evidence=proof)
        if outcome=='awaiting_site_proof':
            bind_stage(p,q,'awaiting_proof','已归还控制，尚未看到站方新增的验证通过提示。')
        else:
            changes={'Visual url hash':sky._identity(session.page)[1],'Handover page required':None}
            if outcome=='resume_form':
                if fields(p,q).get('Status')=='not attempted':
                    changes['Verification fields']=f.get('Fields entered')
                    changes['Fields entered']=None
                changes['Follow-up']='执行者须接回原页核对表单及站方回执，再继续未执行的步骤。'
                changes['Exact result']='原页已出现站方验证通过提示，尚未执行后续提交。'
            bind_stage(p,q,'verified','站方已确认验证通过。'+('可以回原页检查未完成表单。' if outcome=='resume_form' else '仅可查原动作。'),**changes)

@contextmanager
def sky_slot():
    from verification_queue import device_visual_slot
    with device_visual_slot() as free:yield free

@contextmanager
def coordinator():
    # 跨进程和品牌串行；旧在途任务继续保留占用状态。
    with (w.DATA/'visual-queue.lock').open('a') as f:
        try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:yield False;return
        yield True

def desktop_reserved():
    # An archived SC process may outlast this batch. Only proof of idle releases
    # its desktop lease. A human-owned lease is never cleared by the scheduler.
    lease=w.DATA/'desktop-control.json'
    info=read(lease,{}) or {}
    if info.get('kind')!='sc-ended':return info
    with sky_slot() as free:
        if not free:return info
        cli=sky._installed_cli()
        if cli and sky._is_idle(cli) and read(lease,{})==info:
            lease.unlink(missing_ok=True)
            return {}
    return info

def _owns_desktop(f):
    # 设备已空闲但原页失联时，仍锁住本站操作，释放其它品牌所需的桌面。
    return f.get('Skydive pending')=='yes' and f.get('Skydive parked')!='yes'

def _park_if_idle(p,q):
    cli=sky._installed_cli()
    if not cli:return False
    with sky_slot() as free:
        if not free or not sky._is_idle(cli):return False
        f=fields(p,q)
        if f.get('Skydive pending')!='yes':return False
        reason='missing_task' if f.get('SC reason')=='missing_task' else 'original_page_unavailable'
        why=('Skydive 已空闲，旧任务缺少有效编号。保留本站待办，继续其它站。' if reason=='missing_task'
             else 'Skydive 已空闲，原页未接回。保留本站待办，继续其它站。')
        bind_stage(p,q,'missing_page',why,**{'Skydive parked':'yes','SC reason':reason})
        return True

def run_queue(c,t,*,mode='inspect',qid=None,note=None,session_factory=None):
    """普通任务排空后核对原页并交接。单站失联不会阻断其它品牌。"""
    guard();b=t['id'];factory=session_factory or _live_session
    if w.desktop_mode(t):raise ValueError('本批验证由主控桌面收尾，禁止调用旧验证队列')
    if mode not in ('inspect','focus','agent','skip','handoff','return','retry'):raise ValueError('未知操作')
    if mode!='inspect' and not qid:raise ValueError('需指定原队列编号')
    if session_factory is None and os.environ.get('SPD_OFFLINE')=='1':raise ValueError('离线测试不能使用真实桌面')
    if (w.DATA/b/'交付快照.json').exists() or os.environ.get('SPD_VERIFY_ONLY')=='1':
        raise ValueError('历史批次和定期复查不启动桌面')
    w.sync(c,t,True)
    jobs=list(w.rows(c,b));pool=[]
    for j in jobs:
        if j['status'] not in ('verification','unknown'):continue
        p,f=_row(c,t,j)
        if needs(f):pool.append((j,p,f))
    if qid and not any(x[0]['id']==qid for x in pool):raise ValueError('未找到本批待核任务')
    if mode in ('inspect','retry') and any(j['status'] in ('active','queued') for j in jobs):
        return {'state':'deferred','processed':0}
    changes=0
    with coordinator() as acquired:
        if not acquired:return {'state':'busy','processed':0}
        # 进程退出后同机仍可能有其它批次的人工交接或视觉任务。
        exclusive=w.DATA/'desktop-control.json'
        reserved=desktop_reserved()
        if reserved.get('batch') and reserved['batch']!=b:
            return {'state':'busy','processed':0}
        if reserved and not any(j['id']==reserved.get('job') and (_owns_desktop(f) or f.get('Handover mode')=='live takeover' or f.get('Visual stage')=='agent_view') for j,_,f in pool):
            exclusive.unlink(missing_ok=True)
        # 从未交还的页面开始，不抢占用户或另一品牌的视觉操作。
        pool.sort(key=lambda x: not _owns_desktop(x[2]))
        if any(f.get('Visual stage')=='agent_view' and (qitem['id']!=qid or mode not in ('agent','skip','handoff')) for qitem,_,f in pool):
            return {'state':'agent_view','processed':0}
        if mode!='return' and any(f.get('Handover mode')=='live takeover' for _,_,f in pool):
            return {'state':'human','processed':0}
        if any(_owns_desktop(f) and (mode not in ('inspect','retry') or qid and qid!=j['id']) for j,_,f in pool):
            return {'state':'pending','processed':0}
        for j,p,_ in pool:
            guard();q=j['id']
            if qid and qid!=q:continue
            f=fields(p,q)
            if not needs(f):continue
            pending=f.get('Skydive pending')=='yes'
            if f.get('Skydive parked')=='yes' and pending:
                if mode=='inspect':continue
                if mode!='retry':raise ValueError('原页失联，先尝试接回原页')
            if mode=='inspect' and not pending and f.get('Visual stage') in SKIP:continue
            if mode=='retry' and f.get('Visual stage') in ('agent_view','observed','human','awaiting_proof','verified'):continue
            cont=True
            attached=False
            try:
                if not f.get('Visual target') or not f.get('Visual url hash'):
                    bind_stage(p,q,'missing_page','缺少原标签页标识，禁止猜测或另开同名站点。')
                else:
                    with factory(j,t) as session:
                        attached=_attach(session,p,j,f,returned=mode=='return')
                        if not attached:
                            if mode=='return' and f.get('Handover mode')=='live takeover':
                                on_record(p,q,{'Verification handoff':'awaiting site proof','Handover mode':None})
                            bind_stage(p,q,'pending' if pending else 'missing_page','原浏览器或标签页身份不匹配，保留待办。')
                            cont=not pending
                        elif mode in ('inspect','retry'):
                            cont=_inspect(p,q,session,f)
                        else:
                            _operator_action(p,q,session,f,mode,note)
            except (BlockingIOError,TimeoutError):
                bind_stage(p,q,'pending' if pending else 'busy','品牌浏览器仍占用，稍后接回。')
                cont=not pending
            except Exception as error:
                if mode in ('focus','agent','return','skip','handoff'):raise
                waiting=fields(p,q).get('Skydive pending')=='yes'
                bind_stage(p,q,'pending' if waiting else 'interrupted','未能完成原页检查，保留待办。'+type(error).__name__)
                cont=not waiting
            latest=fields(p,q)
            if latest.get('Skydive pending')=='yes' and not cont and mode in ('inspect','retry'):
                # 旧任务只接回原编号，确认空闲且原页失联后才释放设备。
                if pending and (not attached or latest.get('SC reason') in ('original_page_unavailable','cdp_unavailable','missing_task')):
                    cont=_park_if_idle(p,q)
                    latest=fields(p,q)
            if _owns_desktop(latest) or latest.get('Handover mode')=='live takeover' or latest.get('Visual stage')=='agent_view':
                atomic(exclusive,{'batch':b,'job':q})
            elif read(exclusive,{}).get('job')==q:
                exclusive.unlink(missing_ok=True)
            changes+=1
            w.sync(c,t,True,j['brand'])
            if not cont:break
    items=view(list(w.rows(c,b)))
    for item in items:
        if item['stage'] in ('pending','busy'):
            w.dispatch.signal(c,b,'等待视觉交还',item['brand']+' · '+item['domain']+' 等待工具空闲。','busy/'+item['id'])
        if item['stage']=='agent_needed':
            item['skill']='agent-verify:solve-verification-challenge'
            item['scope']='仅使用宿主技能只读定位验证提示，不读取答案、不操作控件、不投递。'
            w.dispatch.signal(c,b,'Agent Verify 待核对',item['brand']+' · '+item['domain']+' 等待主控定位原页，宿主尚未调用。','agent/'+item['id'])
    return {'state':'checked','processed':changes,'items':items}

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--batch',required=True);parser.add_argument('--id')
    parser.add_argument('--mode',default='close',choices=['inspect','retry','focus','agent','skip','handoff','return','close'])
    parser.add_argument('--observation')
    args=parser.parse_args()
    guard();conn=w.db();target=w.batch(conn,args.batch)
    if args.mode=='close':
        import unattended
        result=unattended.close(conn,target)
    else:result=run_queue(conn,target,mode=args.mode,qid=args.id,note=args.observation)
    print(json.dumps(result,ensure_ascii=False))

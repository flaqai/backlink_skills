"""End-of-batch routing to an authorized live host, separate from product submission."""
from __future__ import annotations
from pathlib import Path
import os,time
import workflow as w
from budget import atomic,guard,now,read
import visual_queue as v
import skydive_visual as sky
import verification_tools as tools
import verification_ui as ui
import verification_actions as actions
from batch_record import record_lock,find_site,save_site
from check_final_action import OPEN_STATUSES

FINAL={'joint_check','attempted','unresolved','approval_required','restricted','deferred','verified','protected','missing_page','interrupted'}
REASONS={
    'approval_required':'外部审批是必需条件，本轮跳过。',
    'needs_person':'站方要求本人完成验证，本轮跳过。',
    'restricted':'站方明确拒绝、限流或不支持当前访问，本轮跳过。',
    'unavailable':'没有可用的宿主核对结果。',
    'timeout':'宿主核对超时。',
    'no_report':'未收到有效的宿主回报。',
}

def stats(jobs):
    from round_metrics import verification_stats
    return verification_stats(jobs)


def _stop(p,q,stage,msg,**changes):
    f=v.fields(p,q)
    if not v.needs(f) or f.get('Handover mode')=='live takeover':return
    if v.readonly(f):msg+=' 只核验原动作，不重投。'
    changes.update({'Visual stage':stage,'Visual next':msg,'Follow-up':msg,'Visual updated':now()})
    v.on_record(p,q,changes)

def _current(session,f):
    return (str(session.conf['profile'])==str(f.get('Visual profile')) and
            sky._identity(session.page)==(f.get('Visual target'),f.get('Visual url hash')))

def _proof(p,q,session):
    """Neither a model report nor an absence of UI is success. Require *new* server evidence."""
    guard()
    f=v.fields(p,q)
    if not v.needs(f) or f.get('Handover mode')=='live takeover':return 'skip'
    if f.get('Skydive pending')=='yes':return 'waiting'
    if not _current(session,f):return 'changed'
    after=v._hint(session.page)
    if after=='action' or f.get('Verification baseline')=='action':
        _stop(p,q,'unresolved','原页出现提交或收件迹象，仅核查该次操作，不重投。')
        return 'skip'
    def passed():
        if v._hint(session.page)=='action':return False
        if v._hint(session.page)=='pass':return True
        return (f.get('Verification observed change')=='widget_passed' and
                ui.checkbox_state(session.page) is True)
    if f.get('Verification baseline')!='unknown' or not passed():return ''
    # No switch to a different page or a different document while saving evidence.
    if not _current(session,f):return 'changed'
    readonly=v.readonly(f)
    name=f'{q}-verification-{time.time_ns()}.json'
    widget=f.get('Verification observed change')=='widget_passed' and after!='pass'
    detail='原站验证组件由未选中变为已选中，未核验投稿后台。' if widget else '同一原页新增明确的站方验证通过提示。'
    atomic(session.directory/name,dict(id=q,at=now(),proof=detail))
    controls,_=w.parse_record(p.read_text(encoding='utf8'))
    test_only=controls.get('Verification test')=='yes' or controls.get('Form authorization')=='prefill only'
    changes={'Verification handoff':'verified','Verification queued at':None,
             'Verification proof kind':'widget' if widget else 'site',
             'Verification evidence':session.brand+'/'+name,'Verification target':None,
             'Verification origin':None,'Visual stage':'verified','Visual updated':now(),
             'Handover page required':None,'Visual next':'验证通过，仅查本次提交，不重投。' if readonly else '已核实验证通过，交回原品牌执行者继续原表单。'}
    if test_only and not readonly:
        changes.update({'Status':'verification test completed','Visual next':detail+'仅验证实测，已结束。',
                        'Exact result':detail+'验证测试结束，未提交产品。','Follow-up':'不再继续业务动作。'})
    elif not readonly:
        status=f.get('Verification resume status','form in progress')
        if status not in OPEN_STATUSES or status=='draft saved':status='form in progress'
        changes.update({'Status':status,'Verification restored':'yes','Platform reuse':'wait',
            'Exact result':detail+'未执行最终提交。','Follow-up':'接回原标签页，回读原表单后继续尚未完成的操作。'})
        if status=='not attempted':
            changes.update({'Verification fields':f.get('Fields entered'),'Fields entered':None})
    else:
        changes['Follow-up']='仅核验原动作，不重新提交。'
    with record_lock(p) as path:
        raw,site=find_site(path,q)
        if f!=site['fields'] or not _current(session,f) or not passed():return 'changed'
        save_site(path,raw,site,changes)
    return 'readonly' if readonly or test_only else 'resume'

def _handle_proof(p,q,s):
    result=_proof(p,q,s)
    if result=='changed':_stop(p,q,'missing_page','原页身份已变化，未引用其它站点的结果。')
    return result

def _return_sc(p,q,s,result,started):
    f=v.fields(p,q)
    reason=result.reason or result.state
    elapsed=round(time.monotonic()-started,2)
    changes={'SC seconds':str(round(float(f.get('SC seconds') or 0)+elapsed,2)),
             'Skydive seconds':str(round(float(f.get('Skydive seconds') or 0)+elapsed,2)),
             'Skydive dispatches':str(v.num(f.get('Skydive dispatches'))+1),
             'SC reason':reason}
    if f.get('Skydive pending')=='yes':
        v.on_record(p,q,changes)
        v.bind_stage(p,q,'pending','工具尚未交还，保留原任务号，禁止重发。')
        return 'waiting'
    if result.page is None or sky._identity(result.page)!=(f.get('Visual target'),f.get('Visual url hash')):
        _stop(p,q,'missing_page','未接回原品牌原页，不切到同域其它页面。',**changes)
        return 'changed'
    s.page=result.page
    if f.get('Verification UI transfer')=='approved':ui.uncover(s.page)
    if f.get('Verification UI transfer')=='approved':
        before={'kind':f.get('Verification prior kind'),'checked':False,'filled':False,
                'field':v.num(f.get('Verification field index')),'picture':v.num(f.get('Verification picture index'))}
        action=ui.outcome(before,ui.inspect_ui(s.page))
        if action!='unconfirmed':changes.update({'SC actions':'1','Verification observed change':action})
    if result.state=='observation' and reason=='matched':
        changes.update({'SC matched observations':'1','SC accepted tasks':'1',
                        'Skydive passes':str(v.num(f.get('Skydive passes'))+1),
                        'Visual tool':'Skydive CLI','Visual observation':('已取得任务标注，按原页控件状态核验。' if f.get('Verification UI transfer')=='approved' else v.safe_hint(result.evidence))})
    v.on_record(p,q,changes)
    # Even when the CLI lost its annotation the original site may have recovered.
    proof=_handle_proof(p,q,s)
    if proof:return proof
    if f.get('Verification UI transfer')=='approved' and result.state=='observation':
        follow=actions.recheck_sc(p,q,s,result.evidence)
        if follow:return follow
    if changes.get('Verification observed change')=='joint_check':
        actions.joint(p,q,s,'SC')
        return 'resume' if v.fields(p,q).get('Verification handoff')=='joint check' else 'done'
    why={'privacy_guard':'当前前台或内容不适合屏幕核对。',
         'busy':'桌面正忙，未切换到其它品牌。','cli_unavailable':'Skydive 不可用。',
         'matched':'已核对页面，站方仍未确认验证通过。'}.get(reason,v.SC_REASON.get(reason,'未取得有效页面观察。'))
    _stop(p,q,'protected' if reason=='privacy_guard' else 'unresolved',why)
    return 'busy' if reason in ('busy','composer_not_ready','draft_preserved','permission_unavailable') else 'done'

def process(p,q,s,*,assess,screen,surface,hold=False):
    """One original tab, one AV assessment, at most one SC dispatch per blocker."""
    guard()
    if w.desktop_record(p):raise ValueError('本批由主控桌面收尾，禁止旧验证派发')
    f=v.fields(p,q)
    if f.get('Skydive pending')=='yes':
        if f.get('Skydive verification')!='yes':
            if not v._resume_pending(p,q,s,f):return 'waiting'
            return _handle_proof(p,q,s) or 'done'
        started=time.monotonic()
        outcome=sky.SkydiveVisual(s.play,s.endpoint).resume(p,q)
        return _return_sc(p,q,s,outcome,started)
    if f.get('Visual stage') in FINAL:return 'done'
    with v.sky_slot() as free:
        if not free:
            _stop(p,q,'deferred','同机桌面已被占用，本轮不抢占。');return 'busy'
        proof=_handle_proof(p,q,s)
        if proof:return proof
        if f.get('Visual stage')=='host_action' and f.get('AV followup')=='coupled_field':
            if ui.eligible(p,q,s,f,guard=guard) and not hold:return 'verify_ui'
            _stop(p,q,'deferred','原会话不可用，后续操作未派发。');return 'done'
        transfer=f.get('Verification UI transfer')=='approved' and f.get('Visual stage')=='closing'
        if transfer and not ui.eligible(p,q,s,f,guard=guard):
            _stop(p,q,'restricted','验证授权或原页绑定已变化。');return 'done'
        if not transfer and (f.get('Visual stage') in ('av_running','sc_running') or f.get('Verification cycle')=='closed'):
            _stop(p,q,'interrupted','前次处理已经启动，当前只核对原页，不再派发。')
            return 'done'
        if not transfer and (f.get('AV outcome') or f.get('Visual launches') or f.get('Visual agent reviews')):
            _stop(p,q,'unresolved','已经核对过这项验证，未取得站方通过证据，不重复派发。')
            return 'done'
        kind=surface(s.page)
        if kind in ('blocked','manual'):
            _stop(p,q,'restricted' if kind=='blocked' else 'approval_required',
                  REASONS['restricted' if kind=='blocked' else 'needs_person'])
            return 'done'
        if transfer:
            av='inspect_layout'
        else:
            if actions.enabled(p) and not v.readonly(f):
                if hold:
                    _stop(p,q,'deferred','桌面正忙，本站不抢占其它任务。');return 'done'
                return actions.offer(p,q,s,f) or 'done'
            v.bind_stage(p,q,'av_running','正在核对验证状态。',**{'Verification cycle':'closed'})
            start=time.monotonic()
            try:av=assess(kind,readonly=v.readonly(f),guard=guard)
            except Exception:av='no_report'
            guard()
            if av not in tools.HOST_RESULTS and av not in tools.VISUAL_RESULTS:av='no_report'
            elapsed=round(time.monotonic()-start,2)
            info={'AV outcome':av,'AV seconds':str(elapsed),
                  'AV detected':str(v.num(f.get('AV detected'))+1),
                  'AV calls':str(v.num(f.get('AV calls'))+1),
                  'AV dispatch seconds':str(elapsed)}
            if av in tools.HOST_RESULTS:
                info.update({'Visual agent reviews':'1','Visual tool':'Agent Verify'})
            v.on_record(p,q,info)
        if av in ('needs_person','approval_required','restricted'):
            _stop(p,q,'restricted' if av=='restricted' else 'approval_required',REASONS[av]);return 'done'
        if av=='site_processing':s.page.wait_for_timeout(1500)
        proof=_handle_proof(p,q,s)
        if proof:return proof
        if av not in tools.VISUAL_RESULTS:
            _stop(p,q,'unresolved','没有可继续的自动处理步骤。');return 'done'
        kind=surface(s.page)
        if kind in ('blocked','manual'):
            _stop(p,q,'restricted' if kind=='blocked' else 'approval_required',
                  REASONS['restricted' if kind=='blocked' else 'needs_person']);return 'done'
        guard()
        if not _current(s,f):return 'changed'
        if hold:
            _stop(p,q,'deferred','桌面正忙，已完成原页只读检查，本轮不切换前台。');return 'done'
        if screen is tools.diagnose:
            cli=sky._installed_cli()
            if not cli or not sky._is_idle(cli):
                _stop(p,q,'deferred','Skydive 不可用或正忙，未占用桌面。');return 'busy'
        if transfer:
            state=ui.align(s.page)
            if (state['kind']!=f.get('Verification prior kind') or not state.get('in_view')
                or state.get('filled') or not state.get('loaded')):
                _stop(p,q,'unresolved','验证控件已变化，未派发旧操作。');return 'done'
        masked=ui.cover_static_defaults(s.page) if transfer else False
        try:
            # Evaluate privacy while backgrounded before bringing one validated tab forward.
            if not v.privacy_ok(s.page,foreground=False):
                _stop(p,q,'protected','原页含个人资料或敏感字段，未启动屏幕核对。');return 'done'
            s.page.bring_to_front()
            if not _current(s,f) or not v.privacy_ok(s.page):
                _stop(p,q,'protected','未确认安全的原页面，未发送视觉任务。');return 'done'
            proof=_handle_proof(p,q,s)
            if proof:return proof
            v.bind_stage(p,q,'sc_running','Skydive 正在处理已授权的验证区域。' if transfer else 'Skydive 正在只读核对页面异常。')
            visual=sky.SkydiveVisual(s.play,s.endpoint)
            started=time.monotonic()
            result=screen(visual,p,q,s.page,guard=guard,private_ok=v.privacy_ok)
            return _return_sc(p,q,s,result,started)
        finally:
            if masked and v.fields(p,q).get('Skydive pending')!='yes':ui.uncover(s.page)

def close(c,t,*,session_factory=None,assess=None,screen=None,surface=None):
    """No UI request to the user. Any mandatory approval is local to that job."""
    guard()
    if w.desktop_mode(t):raise ValueError('本批由主控桌面收尾，禁止旧验证队列')
    b=t['id'];directory=w.DATA/b
    if (directory/'交付快照.json').exists() or os.environ.get('SPD_VERIFY_ONLY')=='1':
        raise ValueError('归档或复查只读')
    if os.environ.get('SPD_OFFLINE')=='1' and not all((session_factory,assess,screen,surface)):
        raise ValueError('离线收尾必须隔离全部外部服务')
    w.sync(c,t,True)
    jobs=list(w.rows(c,b))
    if any(j['status'] in ('active','queued') for j in jobs):return {'state':'deferred','processed':0}
    pool=[]
    for j in jobs:
        if j['status'] not in ('verification','unknown'):continue
        p,f=v._row(c,t,j)
        if v.needs(f):pool.append((j,p,f))
    pool.sort(key=lambda x:(not v._owns_desktop(x[2]),x[2].get('Visual stage') not in ('host_action','closing')))
    def result(state,n=0):
        return {'state':state,'processed':n,'items':v.view(list(w.rows(c,b)))}
    exclusive=w.DATA/'desktop-control.json'
    with v.coordinator() as acquired:
        if not acquired:return result('busy')
        reserved=v.desktop_reserved()
        if reserved and not any(j['id']==reserved.get('job') and reserved.get('batch')==b for j,_,_ in pool):
            return result('reserved')
        human=any(f.get('Handover mode')=='live takeover' for _,_,f in pool)
        hold=human
        done=0
        for j,p,_ in pool:
            guard();q=j['id'];f=v.fields(p,q)
            if f.get('Handover mode')=='live takeover':continue
            if not v.needs(f):continue
            if f.get('Visual stage') in FINAL and not v._owns_desktop(f):continue
            outcome='done'
            try:
                if not f.get('Visual target') or not f.get('Visual url hash'):
                    _stop(p,q,'missing_page','原页缺少绑定信息，未重开同域站。')
                else:
                    with (session_factory or v._live_session)(j,t) as session:
                        if not v._attach(session,p,j,f):_stop(p,q,'missing_page','未定位原品牌原页，保留记录。')
                        else:
                            outcome=process(p,q,session,assess=assess or tools.assess,
                                            screen=screen or tools.diagnose,surface=surface or tools.surface,hold=hold)
            except Exception as exc:
                _stop(p,q,'interrupted','本站核对中断，保留原状态。'+type(exc).__name__)
            guard()
            f=v.fields(p,q)
            if outcome=='verify_ui':
                atomic(exclusive,{'batch':b,'job':q,'kind':'authorized-ui'})
                w.sync(c,t,True,j['brand'])
                return dict(result('verify_ui',done),request={'id':q,'brand':j['brand'],'domain':j['domain'],
                    'kind':f.get('Verification kind'),'skill':'agent-verify:solve-verification-challenge'})
            if v._owns_desktop(f):
                atomic(exclusive,{'batch':b,'job':q})
                outcome='waiting'
            elif (read(exclusive,{}) or {}).get('job')==q:
                exclusive.unlink(missing_ok=True)
            done+=1;w.sync(c,t,True,j['brand'])
            if outcome=='waiting':
                if not human and f.get('Skydive pending')=='yes' and f.get('Visual stage') in ('missing_page','interrupted'):
                    if v._park_if_idle(p,q):
                        if (read(exclusive,{}) or {}).get('job')==q:exclusive.unlink(missing_ok=True)
                        w.sync(c,t,True,j['brand'])
                        continue
                return result('pending',done)
            if outcome=='resume':return result('resume',done)
            if outcome=='busy':hold=True
        return result('checked',done)

def close_unresolved(c,t,state):
    """Terminal for this pass. Never take back a human-owned page or clear an unresolved action."""
    if w.desktop_mode(t):raise ValueError('本批保留主控收尾结果，禁止旧队列改写')
    b=t['id']
    for j in w.rows(c,b):
        if j['status'] not in ('verification','unknown'):continue
        p,f=v._row(c,t,j)
        if not v.needs(f) or f.get('Handover mode')=='live takeover':continue
        if f.get('Visual stage') in FINAL:continue
        pending=v._owns_desktop(f)
        grant=w.DATA/'desktop-control.json'
        if pending and (read(grant,{}) or {}).get('job')==j['id']:
            atomic(grant,dict(batch=b,job=j['id'],kind='sc-ended'))
        msg=('工具仍未交还，原页受保护，不重发。' if pending else
             '桌面被占用，本轮跳过，未重复派发。' if state=='reserved' else
             '原页无法自动完成核对，已记录本轮未解决。')
        _stop(p,j['id'],'deferred' if pending or state=='reserved' else 'unresolved',msg)
    w.sync(c,t,True)

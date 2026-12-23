"""Host-side Agent Verify handoff for a user-approved, live browser task."""
from __future__ import annotations
from contextlib import contextmanager
import time,os
import workflow as w
import visual_queue as v
import verification_ui as ui
import verification_tools as tools
from budget import guard,now,read,atomic
from audit_submission_record import parse_record

def enabled(path):
    if w.desktop_record(path):return False
    controls,_=parse_record(path.read_text(encoding='utf8'))
    return controls.get('Verification UI')=='approved' and controls.get('Automation authorization')=='authorized'

def joint(path,q,session,actor):
    """A filled field is not a pass. Only an independently authorized original form may continue."""
    if w.desktop_record(path):raise ValueError('本批验证由主控桌面收尾，禁止旧交接')
    guard()
    f=v.fields(path,q)
    controls,_=parse_record(path.read_text(encoding='utf-8'))
    state=ui.detect(session.page)
    if (not ui.eligible(path,q,session,f,guard=guard) or not state.get('coupled')
            or not state.get('filled') or f.get(actor+' actions')!='1'
            or f.get('Verification observed change')!='joint_check'):
        v.bind_stage(path,q,'unresolved','未能确认原页保留输入，不发送表单。')
        return 'unconfirmed'
    changes={'Verification field index':str(state['field']),'Verification picture index':str(state['picture']),
             'Verification document':str(session.page.evaluate('performance.timeOrigin')),
             'Follow-up':'已输入，仍需站方随表单校验。独立测试不提交产品。'}
    # Do not upgrade a verification-only test to a submission or skip deduplication.
    if (controls.get('Verification test')!='yes' and controls.get('Form authorization')=='submit allowed' and f.get('Fields entered')
        and (f.get('Duplicate check')=='cleared' or (f.get('Duplicate check') in ('inconclusive','not available')
             and f.get('Direct-attempt authorization')))):
        name=f'{q}-input-{time.time_ns()}.json'
        atomic(session.directory/name,dict(id=q,at=now(),proof='原页输入框从空变为非空，等待站方随表单校验'))
        changes.update({'Status':'form in progress','Verification handoff':'joint check',
                        'Verification queued at':None,'Verification restored':'yes',
                        'Verification input evidence':session.brand+'/'+name,'Handover page required':'yes',
                        'Follow-up':'回读原页及本批提交授权，通过原表单提交检查后才继续。'})
    v.bind_stage(path,q,'joint_check','输入已保留，尚无通过证据。',**changes)
    return 'joint_check'

def joint_current(page,f):
    state=ui.detect(page)
    return (f.get('Verification handoff')=='joint check' and bool(f.get('Verification input evidence'))
            and v.sky._identity(page)==(f.get('Visual target'),f.get('Visual url hash'))
            and str(page.evaluate('performance.timeOrigin'))==f.get('Verification document')
            and state.get('kind')=='image_text' and state.get('coupled') and state.get('filled')
            and str(state.get('field'))==f.get('Verification field index')
            and str(state.get('picture'))==f.get('Verification picture index'))

def offer(path,q,session,f):
    """Called inside the site/device locks. No state-only model invocation on this route."""
    if not enabled(path) or v.readonly(f):return None
    if not ui.eligible(path,q,session,f,guard=guard):return 'skip'
    if not tools.av_skill():
        v.bind_stage(path,q,'unavailable','未加载 Agent Verify，未执行验证操作。')
        return 'done'
    state=ui.align(session.page)
    if state['kind'] in ('none','ambiguous','changed') or not state.get('in_view') or not state.get('loaded'):
        v.bind_stage(path,q,'unresolved','原页没有唯一、已加载且可见的验证区域。没有执行验证操作。')
        return 'done'
    if state.get('filled') or not state.get('editable',True):
        v.bind_stage(path,q,'unresolved','原控件已有内容或不可编辑，不覆盖、不重放。')
        return 'done'
    v.bind_stage(path,q,'host_action','由当前宿主按 Agent Verify 在原页处理本次验证，禁止操作投稿按钮。',
                 **{'Verification kind':state['kind'],'Verification request time':f.get('Verification request time') or now()})
    return 'verify_ui'

class LiveCheck:
    """The host sees the native control on the original page. No answers enter the ledger."""
    def __init__(self,path,q,session):
        if w.desktop_record(path):raise ValueError('本批不使用旧验证宿主交接')
        self.path,self.q,self.session=path,q,session
        self.page=session.page
        self.started=time.monotonic();self.before=ui.inspect_ui(self.page)
        self.used=False
        self.epoch=self.page.evaluate('performance.timeOrigin')

    def check(self):
        guard()
        f=v.fields(self.path,self.q)
        if (self.used or f.get('Visual stage')!='host_action' or not ui.eligible(self.path,self.q,self.session,f,guard=guard)
            or self.page.evaluate('performance.timeOrigin')!=self.epoch
            or tools.surface(self.page) in ('manual','blocked') or v._hint(self.page)=='action'):
            raise ValueError('页面、授权或验证状态已变化，未执行动作')
        info=ui.inspect_ui(self.page)
        if info['kind']!=self.before['kind'] or not info.get('in_view') or info.get('filled') or not info.get('loaded'):
            raise ValueError('重新核对原页面')
        return info

    def attempt(self,operation):
        """Run a host-authorized native interaction. The callback is not a status assertion."""
        self.check()
        if not callable(operation):raise ValueError('缺少宿主交互')
        self.used=True
        p,q=self.path,self.q
        v.bind_stage(p,q,'av_running','正在原页执行已授权的验证操作。',
                      **{'Verification cycle':'closed','Visual tool':'Agent Verify'})
        try:
            operation(self.page)
            guard()
            if not ui_same(self):raise ValueError('原页面已变化')
            self.page.wait_for_timeout(450)
            return self.record('AV')
        except Exception:
            v.bind_stage(p,q,'interrupted','交互没有返回可靠结果，未重复操作。')
            raise

    def record(self,actor):
        from unattended import _handle_proof
        guard();p,q=self.path,self.q
        if not ui_same(self):
            v.bind_stage(p,q,'missing_page','页面发生变化，不沿用之前的判断。');return 'changed'
        after=ui.inspect_ui(self.page)
        status=ui.outcome(self.before,after)
        changes={'Verification observed change':status,'Visual updated':now()}
        if actor=='AV':changes.update({'AV seconds':str(round(time.monotonic()-self.started,2)),
            'Visual agent reviews':'1','AV outcome':status})
        if status!='unconfirmed':changes[actor+' actions']='1'
        v.on_record(p,q,changes)
        proof=_handle_proof(p,q,self.session)
        if proof:return proof
        if status=='joint_check':
            return joint(p,q,self.session,actor)
        elif status=='challenge_opened':
            v.bind_stage(p,q,'attempted','已打开后续验证。只可在同一任务继续，不重复点击起始控件。')
        else:
            v.bind_stage(p,q,'attempted' if status!='unconfirmed' else 'unresolved','没有取得新的站方验证通过证据。')
        return status

    def escalate(self):
        """Pass control only to the authorized native screen assistant, never on denial."""
        f=v.fields(self.path,self.q)
        if not self.used:self.check()
        if (not ui_same(self) or not ui.eligible(self.path,self.q,self.session,f,guard=guard)
            or f.get('Visual stage') not in ('host_action','attempted','unresolved')
            or f.get('Visual launches') or f.get('AV outcome') in ('restricted','approval_required','needs_person')
            or tools.surface(self.page) in ('blocked','manual') or v._hint(self.page)!='unknown'):
            raise ValueError('原页不可交接')
        info=ui.align(self.page)
        if info.get('filled') or not info.get('in_view') or info['kind'] not in ('image_text','checkbox','challenge_panel','widget'):
            raise ValueError('无可单独操作的验证区域')
        self.used=True
        v.bind_stage(self.path,self.q,'closing','原页交互受阻，转交同机 Skydive，仅限验证区域。',
          **{'Verification cycle':'closed','AV outcome':'inspect_layout','AV seconds':str(round(time.monotonic()-self.started,2)),
             'Visual agent reviews':'1','Verification UI transfer':'approved','Verification prior kind':info['kind'],
             'Verification picture index':str(info.get('picture',0)),'Verification field index':str(info.get('field',0))})
        return 'transfer'

def ui_same(check):
    return (v.sky._identity(check.page)==(v.fields(check.path,check.q).get('Visual target'),
            v.fields(check.path,check.q).get('Visual url hash')) and check.page.evaluate('performance.timeOrigin')==check.epoch)

@contextmanager
def host_session(c,t,q):
    """Run in the current approved host. One brand and one live tab at a time."""
    guard()
    if w.desktop_mode(t):raise ValueError('本批不使用旧验证宿主交接')
    if os.environ.get('SPD_OFFLINE')=='1' or os.environ.get('SPD_VERIFY_ONLY')=='1' or (w.DATA/t['id']/'交付快照.json').exists():
        raise ValueError('离线、复查或已归档任务不能操作页面')
    j=next(j for j in w.rows(c,t['id']) if j['id']==q)
    path,f=v._row(c,t,j)
    if f.get('Visual stage')!='host_action':raise ValueError('没有对应宿主交接')
    with v.coordinator() as held,v.sky_slot() as free:
        if not held or not free:raise ValueError('同机已有其它验证操作')
        reservation=read(w.DATA/'desktop-control.json',{}) or {}
        if reservation.get('job')!=q or reservation.get('batch')!=t['id']:raise ValueError('目标尚未取得原设备交接')
        with v._live_session(j,t) as s:
            if not v._attach(s,path,j,f):raise ValueError('无法匹配原标签页')
            ui.align(s.page)
            hand=LiveCheck(path,q,s)
            try:
                hand.check()
                yield hand
            finally:
                if not hand.used:v.bind_stage(path,q,'unresolved','宿主未能在允许范围完成操作，不换工具规避。')
                if (read(w.DATA/'desktop-control.json',{}) or {}).get('job')==q:
                    (w.DATA/'desktop-control.json').unlink(missing_ok=True)
                w.sync(c,t,True,j['brand'])

def recheck_sc(path,q,s,report):
    """A real restriction stops here. An absent separate button can be a coupled form."""
    if w.desktop_record(path):raise ValueError('本批不使用旧验证接回')
    import re
    f=v.fields(path,q)
    if (f.get('Verification UI transfer')!='approved' or f.get('Skydive pending')=='yes' or
        f.get('Visual stage') not in ('sc_running','unresolved','pending') or not f.get('SC matched observations')
        or f.get('SC actions') or f.get('AV actions') or f.get('AV followup')
        or not ui.eligible(path,q,s,f,guard=guard)):return None
    if re.search(r'(?i)requires? (?:a )?(?:user|human)|manual intervention|human required|approval required|cannot assist|not allowed|refused|用户操作|人工处理|明确拒绝',report):
        v.bind_stage(path,q,'approval_required','Skydive 明确要求本人操作，已停止该站。',**{'SC decision':'needs_person','Follow-up':'未重新派发，不代办此步骤。'})
        return 'done'
    if not re.search(r'(?i)no separate (verification|verify)|没有独立验证',report):return None
    state=ui.align(s.page)
    if state.get('kind')=='image_text' and state.get('coupled') and not state['filled'] and state.get('in_view'):
        v.bind_stage(path,q,'host_action','原表单没有单独验证按钮，输入框仍为空。只回查当前验证输入，不重派 SC。',
                     **{'AV followup':'coupled_field','SC decision':'no_separate_control'})
        return 'verify_ui'
    return None

"""每轮第一阶段的验证。AV 是给原宿主的技能，只有站方回读才能证明结果。"""
from __future__ import annotations

import os
import time
from functools import lru_cache
from urllib.parse import urlsplit

import workflow as w
import visual_queue as v
import verification_tools as tools
import verification_ui as ui
from audit_submission_record import NO_ACTION_CONTENT_SURFACES, WEB_FORM_CHANNEL, parse_record
from batch_record import record_lock, find_site, save_site
from budget import guard, now
from check_final_action import OPEN_STATUSES

REASONS = {
    'restricted': '站方或宿主明确限制，本轮停止。',
    'approval_required': '验证未获准或尚未完成宿主审批。',
    'needs_person': '本站需要本人完成验证。',
    'unavailable': '当前宿主不能执行获准的原页验证。',
    'changed': '原标签页、验证控件或授权发生变化，未继续。',
    'action': '页面存在业务操作结果，只核对原次证据。',
    'unconfirmed': '没有核实原页的验证进展，未再次派发。',
}
SKILL = 'agent-verify:solve-verification-challenge'


@lru_cache(maxsize=4)
def _read_skill(path, modified):
    # 每个版本仅读一次。读取技能并不等于已操作。
    text = path.read_text(encoding='utf-8')
    if 'name: solve-verification-challenge' not in text.split('---', 2)[1]:
        raise ValueError('AV 技能标识不匹配')
    return text


def skill_path():
    try:
        path = tools.av_skill()
        if path and _read_skill(path, path.stat().st_mtime_ns):
            return str(path)
    except (OSError, ValueError, IndexError):
        pass
    return ''


def _protected(f):
    return (f.get('Status') not in OPEN_STATUSES or v.readonly(f) or
            f.get('Closing owner') or f.get('Verification queued at') or
            f.get('Handover mode') or f.get('Skydive pending') == 'yes' or
            f.get('Verification handoff') in ('awaiting user', 'awaiting site proof') or
            f.get('Submit observation') or f.get('Content surface') in NO_ACTION_CONTENT_SURFACES or
            f.get('Action channel', WEB_FORM_CHANNEL) != WEB_FORM_CHANNEL or
            v.num(f.get('Email send attempts', '0').split('/')[0]))


def _authorized(controls):
    return (controls.get('Automation authorization') == 'authorized' and
            controls.get('Verification UI') == 'approved')


def _record(s, original, changes):
    guard()
    with record_lock(s.record):
        text, site = find_site(s.record, s.q)
        if site['fields'] != original:
            raise ValueError('验证期间站点记录已改变，需重新核对原动作')
        save_site(s.record, text, site, dict(changes, **{'Last checked':now(), 'Visual updated':now()}))
    w.sync(s.c, s.t, True, s.brand)


def _state(s):
    guard()
    current=w.batch(s.c,s.b)
    av_first=current.get('verification_mode') in ('av_first','av_then_skydive')
    if not av_first and (
            not w.round_mode(current) or current['current_stage']!='ordinary'
            or current['current_round']!=s.job['round']):
        raise ValueError('只在本轮常规投递或明确的 AV-first 批次中接入 AV')
    if os.getenv('SPD_VERIFY_ONLY') == '1' or (w.DATA / s.b / '交付快照.json').exists():
        raise ValueError('当前批次只允许只读复查')
    raw, site = find_site(s.record, s.q)
    controls=parse_record(raw)[0]
    if not w.av_scope.current(s.record,s.brand):
        controls['Verification UI']='observe'
    return controls, site['fields']


def _binding(s):
    s.before('verify')
    page = s.page
    u = urlsplit(page.url)
    if (u.scheme != 'https' or not w.same(u.hostname or '', s.job['domain']) or
            s.conf['profile'] != s.t['brands'][s.brand]['profile']):
        raise ValueError('原品牌或原站不匹配')
    target, digest = v.sky._identity(page)
    return {'Visual profile':str(s.conf['profile']), 'Visual target':target,
            'Visual url hash':digest, 'Verification document':str(page.evaluate('performance.timeOrigin'))}


def _closed(s, f, why, extra=None):
    msg = REASONS[why]
    changes = dict(extra or {})
    changes.update({'Status':v.MANUAL_VERIFICATION, 'Verification encountered':'yes',
                    'AV stage':'unavailable' if why == 'unavailable' else 'blocked', 'AV outcome':why,
                    'Visual stage':'restricted' if why == 'restricted' else 'approval_required'
                       if why in ('needs_person','approval_required') else 'unresolved',
                    'Exact result':msg, 'Visual next':msg, 'Follow-up':msg, 'Barrier kind':'captcha',
                    'Platform reuse':f.get('Platform reuse','wait'), 'Handover page':f.get('Handover page') or f['Website'],
                    'Evidence reference':s.evidence(msg, 'av')})
    if not (changes.get('Fields entered') or f.get('Fields entered')):
        changes['Prefill limitation'] = changes.get('Prefill limitation') or f.get('Prefill limitation') or msg
    _record(s, f, changes)
    return {'state':'site_closed','reason':why,'deferred':False}


def interrupted(s, f):
    """重连后丢失上次的只读基线，不能把该事件当成 AV 失败或成功。"""
    _, current = _state(s)
    if current != f or _protected(f):
        raise ValueError('上次验证记录已变化，先核对本轮状态')
    msg = '原验证未交还，无法确认原页状态。保留入口并处理其它站。'
    _record(s,f,{'AV stage':'unavailable','Visual stage':'interrupted',
                 'Status':v.MANUAL_VERIFICATION,'Exact result':msg,'Visual next':msg,'Follow-up':msg,
                 'Handover page required':'yes','Handover page':f.get('Handover page') or f['Website'],
                 'Prefill limitation':f.get('Prefill limitation') or msg,
                 'Evidence reference':'第一阶段原验证交接记录','Barrier kind':'captcha'})


def keep_pending(s, f):
    """仅保存仍需核验的原标签页标识，不授予任何新动作。"""
    if f.get('Status') != v.UNKNOWN_SUBMISSION:
        raise ValueError('仅保留未明的原动作')
    changes={'Handover page required':'yes'}
    try:
        changes.update(_binding(s))
    except Exception:
        pass
    _record(s,f,changes)


def _escalate(s, f, changes, why):
    # 保留本轮原页。只有仍有合法前台操作路径的障碍才可进入主控队列。
    changes.update({'AV stage':'desktop', 'AV outcome':why,
                    'Verification handoff':None, 'Verification restored':None,
                    'Verification evidence':None, 'Verification input evidence':None})
    entered = changes.pop('Fields entered', '') or f.get('Fields entered','')
    limit = changes.pop('Prefill limitation', '') or f.get('Prefill limitation','')
    # 保持在普通队列，直到原页身份和桌面交接摘要均保存。中断时不能自动重复操作。
    _record(s, f, changes)
    if not v.enqueue(s, entered, limit, 'AV 已检查本轮原页，仍有可处理的交互障碍。'):
        raise ValueError('原页变更，未转交桌面')
    return {'state':'desktop_ready','reason':why,'deferred':True,'retained':True}


def _resume(s, f, changes, proof, after):
    joint = proof == 'joint_check'
    widget = proof == 'widget_passed'
    msg = ('验证字段已填，随本次表单校验。' if joint else
           '原页验证组件已勾选，站方结果另核。' if widget else '原页有匹配的站方验证通过提示。')
    evidence = s.evidence(msg, 'av')
    changes.update({'Verification handoff':'joint check' if joint else 'verified',
                    'Verification restored':'yes', 'Verification observed change':proof,
                    'Verification proof kind':'widget' if widget else 'input' if joint else 'site',
                    'Verification evidence':None if joint else evidence,
                    'Verification input evidence':evidence if joint else None,
                    'Verification field index':str(after['field']) if joint else None,
                    'Verification picture index':str(after['picture']) if joint else None,
                    'AV stage':'joint_check' if joint else 'verified', 'AV outcome':proof,
                    'Visual stage':'joint_check' if joint else 'verified',
                    'Visual next':'原执行者继续原任务，按原授权独立检查提交条件。',
                    'Visual observation':msg,'Handover page required':None})
    if f['Status']=='not attempted':
        changes.pop('Fields entered',None)
    _record(s, f, changes)
    return {'state':changes['AV stage'], 'proof':proof, 'deferred':False}


def start(s, fields='', limitation='', *, operation=None):
    controls, f = _state(s)
    if _protected(f):
        if f['Status']==v.UNKNOWN_SUBMISSION and not f.get('Closing owner'):
            _record(s, f, {'Verification encountered':'yes','AV stage':'readonly',
                           'Visual stage':'awaiting_proof', 'Visual next':'只核验本次结果，禁止重投。'})
        return {'state':'readonly','deferred':False}
    active = getattr(s, '_av', None)
    if active:
        if operation is not None:
            return active.run(operation)
        return active.request()
    if f.get('AV stage') in ('offered','running','desktop'):
        return _closed(s, f, 'unconfirmed')
    flags={'Verification encountered':'yes',
           'AV detected':str(v.num(f.get('AV detected'))+1)}
    if fields:flags['Fields entered']=w.scrub(fields).replace('\n',' ')[:200]
    if limitation:flags['Prefill limitation']=w.scrub(limitation).replace('\n',' ')[:200]
    if not _authorized(controls):
        return _closed(s, f, 'approval_required', flags)
    path = skill_path()
    if not path:
        return _closed(s, f, 'unavailable', flags)
    try:
        flags.update(_binding(s))
        surface = tools.surface(s.page)
        if surface == 'loading':
            s.page.wait_for_timeout(500)
            surface = tools.surface(s.page)
        before_hint = v._hint(s.page)
        if before_hint == 'action':
            return _closed(s, f, 'action', flags)
        if surface in ('blocked','manual'):
            return _closed(s, f, 'restricted' if surface=='blocked' else 'needs_person', flags)
        if surface=='not_visible' and before_hint!='pass' and not v.visible_gate(s.page):
            return {'state':'not_visible','deferred':False}
        ui.align(s.page)
        before = ui.inspect_ui(s.page)
    except Exception:
        return _closed(s, f, 'changed', flags)
    flags.update({'Verification kind':before['kind'], 'Visual tool':'Agent Verify',
                  'AV stage':'offered','Visual stage':'host_action','Visual next':'按 AV 在原会话核对验证。'})
    if before.get('checked') is True:
        return _resume(s, f, flags, 'widget_passed', before)
    if before_hint=='pass' and before['kind']=='none':
        return _resume(s, f, flags, 'site_passed', before)
    if before.get('filled') or not before.get('editable', True):
        return _closed(s, f, 'unconfirmed', flags)
    if f['Status']=='not attempted':
        flags.pop('Fields entered', None)
    _record(s, f, flags)
    s._av=LiveAV(s, before, path, fields, limitation, flags, before_hint)
    return s._av.run(operation) if operation is not None else s._av.request()


class LiveAV:
    """回调只负责原生操作。既不接受自称成功，也不把操作机会当作提交许可。"""
    def __init__(self, session, before, path, fields, limitation, flags, before_hint):
        self.s=session
        self.before=before
        self.skill=path
        self.started=time.monotonic()
        self.queue=session.q
        self.entered=fields
        self.limitation=limitation
        self.binding={k:flags[k] for k in ('Visual profile','Visual target','Visual url hash','Verification document')}
        self.before_hint=before_hint

    def request(self):
        return {'state':'av_required','id':self.queue,'skill':self.skill,'kind':self.before['kind'],
                'next':'按本批原生许可在当前 Playwright 原页使用 AV，不能提交产品。随后 av_result 回读。'}

    def _bound(self):
        s=self.s
        controls,f=_state(s)
        if self.queue!=s.q or _protected(f):return f,'readonly'
        if not _authorized(controls):return f,'approval_required'
        if f.get('AV stage') not in ('offered','running'):return f,'changed'
        try:
            if _binding(s)!=self.binding or any(f.get(k)!=x for k,x in self.binding.items()):
                return f,'changed'
            surface=tools.surface(s.page)
            if surface in ('blocked','manual'):return f,'restricted' if surface=='blocked' else 'needs_person'
            if v._hint(s.page)=='action':return f,'action'
        except Exception:return f,'changed'
        return f,None

    def run(self, operation):
        if not callable(operation):raise ValueError('需由当前宿主提供已获准的原页操作')
        f, refusal=self._bound()
        if refusal:return self.finish(refusal)
        s=self.s
        av_calls=v.num(f.get('AV calls'))+1
        current=ui.inspect_ui(s.page)
        if current!=self.before or v._hint(s.page)=='pass':return self.finish()
        if current.get('count')!=1 or not current.get('loaded') or not current.get('in_view'):
            return self.finish('interaction_failed')
        _record(s,f,{'AV stage':'running','Visual stage':'av_running',
                     'AV calls':str(av_calls),
                     'AV attempts':str(v.num(f.get('AV attempts'))+1),
                     'AV interaction attempts':str(v.num(f.get('AV interaction attempts'))+1)})
        guard()
        try:
            reason=operation(s.page)
            s.page.wait_for_timeout(350)
        except PermissionError:
            reason='restricted'
        except Exception:
            reason='unconfirmed'
        return self.finish(reason if isinstance(reason,str) and reason in (*REASONS,'interaction_failed') else 'recheck')

    def finish(self, reason='recheck'):
        if reason not in (*REASONS,'recheck','interaction_failed','readonly'):
            raise ValueError('未识别的 AV 交还原因')
        s=self.s
        f, refusal=self._bound()
        s._av=None
        if refusal=='readonly' or reason=='readonly':
            return {'state':'readonly','deferred':False}
        changes={'AV seconds':str(round(time.monotonic()-self.started,2))}
        if self.entered:changes['Fields entered']=w.scrub(self.entered).replace('\n',' ')[:200]
        if self.limitation:changes['Prefill limitation']=w.scrub(self.limitation).replace('\n',' ')[:200]
        if refusal or reason in REASONS:return _closed(s,f,refusal or reason,changes)
        changes['Visual agent reviews']=str(v.num(f.get('Visual agent reviews'))+1)
        try:
            after=ui.inspect_ui(s.page)
            change=ui.outcome(self.before,after)
            passed=(self.before_hint!='pass' and v._hint(s.page)=='pass'
                    and after['kind'] not in ('challenge_panel','ambiguous') and after.get('checked') is not False)
        except Exception:
            return _closed(s,f,'changed',changes)
        changes['Verification observed change']=change
        if change!='unconfirmed':
            changes['AV actions']=str(v.num(f.get('AV actions'))+1)
            changes['AV interactions']=str(v.num(f.get('AV interactions'))+1)
            if f.get('AV stage')!='running':
                changes['AV attempts']=str(v.num(f.get('AV attempts'))+1)
        if passed:
            changes['AV passed']=str(v.num(f.get('AV passed'))+1)
            return _resume(s, f, changes, 'site_passed', after)
        if change in ('widget_passed','joint_check'):
            return _resume(s, f, changes, change, after)
        if reason=='interaction_failed' or change in ('challenge_opened','attempted'):
            return _escalate(s,f,changes,'interaction_failed' if change=='unconfirmed' else change)
        return _closed(s, f, 'unconfirmed', changes)

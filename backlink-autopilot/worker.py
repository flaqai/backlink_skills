"""给单一品牌执行者复用。站点的免费条件、字段映射和回执由执行者按实际页面判读。"""
from workflow import *
from control import validate_card
from brand_card import load_card
from task_tabs import TaskTabs
from check_final_action import require_allowed
from submit_with_evidence import submit_with_evidence,SiteEvidence
from visual_queue import enqueue,original_page,fields as verification_fields,needs as needs_verification, visible_gate
from playwright.sync_api import sync_playwright
from receipts import ReceiptWatch, save_receipt, safe_url
import playbooks
import first_pass
import workflow as w
from p0_gate import gate_legacy_action, gate_legacy_state
from urllib.parse import unquote_plus
import fcntl,time
def free_path_matches(page,proof):
    """仅核实提交路径的可见免费说明。账号试用、产品定价和普通标题不作为依据。"""
    return bool(isinstance(proof,str) and 1<len(proof.strip())<=220
                and re.search(r'\bfree\b|免费|\bno charge\b|\bno (?:submission|listing) fee\b',proof,re.I)
                and not re.search(r"\bnot free\b|\bfree (?:trial|account|credits?|download)\b|非免费|不免费|免费(?:试用|注册|下载)",proof,re.I)
                and proof in page.locator('body').inner_text(timeout=1800))

def check_destination(url):
    dest=urlsplit(clean(url))
    if not dest.hostname or dest.scheme!='https' or re.search(r'(?i)(?:^|/)(?:placeholder|your[-_]?form[-_]?id|your[-_]?endpoint|example|test[-_]?form|replace[-_]?me)(/|$)',dest.path) or dest.hostname in ('example.com','example.org','example.net','localhost'):
        raise ValueError('提交地址未配置或是占位符')
    return dest.hostname
class BrandSession:
    def __init__(self,brand,owner,batch_id=None):
        guard();self.c=db();self.t=batch(self.c,batch_id);self.b=self.t['id']
        self.brand=brand;self.owner=owner;self.conf=self.t['brands'][brand]
        self.card=load_card(validate_card(brand,self.conf))
        self.directory=DATA/self.b/brand;self.directory.mkdir(exist_ok=True,mode=0o700)
        self.job=None;self.page=None;self.tabs=None;self.play=None;self.lock=None
        self._tab_sets={};self._prepared=None;self._control=None;self._parked={}
        self._readbacks={}
        self.av_operation=None
        self._av=None
    def __enter__(self):
        if os.environ.get('SPD_OFFLINE')=='1':raise ValueError('离线回归不访问真实浏览器、站点或归档')
        guard()
        self.lock=(DATA/f"browser-{self.conf['profile']}.lock").open('a')
        try:
            fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            prof=read(DATA/'profiles.json',{}).get(self.brand,{})
            if prof.get('profile')!=self.conf['profile']:raise ValueError('需重新核对本品牌浏览器')
            self.play=sync_playwright().start()
            self.endpoint='http://127.0.0.1:'+str(int(prof['port']))
            self.browser=self.play.chromium.connect_over_cdp(self.endpoint,timeout=9000)
            if len(self.browser.contexts)!=1:raise ValueError('品牌上下文不唯一，请先核对')
            self.context=self.browser.contexts[0]
            if w.round_mode(self.t):self._restore_tabs()
            return self
        except BaseException:
            self.__exit__(None,None,None);raise
    def __exit__(self,*_):
        # 仅断开本客户端，不关闭整个浏览器。
        if self.play:self.play.stop()
        if self.lock:self.lock.close()
        self.c.close()
    def _tabs_for(self,record):
        key=Path(record).resolve()
        if key not in self._tab_sets:self._tab_sets[key]=TaskTabs(record_path=record)
        return self._tab_sets[key]
    def _restore_tabs(self):
        # 跨轮重连只接回有原品牌、原任务标识的标签页。不能扫描后擅关其它页。
        for r in (1,2):
            record=path(self.b,self.brand,r)
            if not record.exists():continue
            for site in parse_record(record.read_text())[1]:
                f=site['fields']
                if not f.get('Visual target'):continue
                if (f.get('Handover page required')!='yes' and
                        f.get('AV stage') not in ('offered','running','verified','joint_check')):continue
                page=original_page(self.browser,f,self.conf['profile'])
                if page is not None:self._tabs_for(record).adopt(page,f['Queue ID'])
        self._balance_tabs()
    def _capacity(self):
        self._balance_tabs()
        if len(self.tabs._active())<self.tabs.limit:return True
        for record,tabs in self._tab_sets.items():
            tabs.close_unneeded(record,current_site=self.q)
        self._balance_tabs()
        return len(self.tabs._active())<self.tabs.limit
    def take(self):
        guard()
        if self.job:raise ValueError('当前任务需先保存结果并切站')
        if getattr(self,'_readbacks',None):self.poll_readbacks(wait_ms=150,max_wait_ms=900)
        while True:
            item=claim(self.c,self.t,self.brand,self.owner)
            if not item:return None
            self.job=item;self.record=Path(item['record']);self.q=item['id']
            self.tabs=self._tabs_for(self.record)
            self._balance_tabs()
            f=verification_fields(self.record,self.q)
            if not w.round_mode(self.t):break
            if f.get('AV stage') in ('offered','running'):
                # 旧宿主退出后不能把另一个页面当作原验证。只保留恢复入口。
                first_pass.interrupted(self,f)
                self.job=None;self.page=None
                continue
            break
        if f.get('Verification handoff') in ('verified','joint check') and f.get('Visual target'):
            self.page=original_page(self.browser,f,self.conf['profile'])
            if self.page is None:
                self.write({'Status':'unavailable','Exact result':'通过验证后的原页已失联，未重新开页或重投。',
                    'Follow-up':'核查原页或后台，禁止重投。','Platform reuse':'wait'})
                self.job=None;self.page=None
                return self.take()
            self.tabs.adopt(self.page,self.q)
            item['restored']=True
        else:
            self.page=self.tabs.open_page(self.context,self.q)
        self._balance_tabs()
        self.tabs.save_peak(self.record)
        return item
    def goto(self,url=None):
        guard()
        self._ordinary()
        if self.job.get('restored') and not url:return None
        url=clean(url or self.job['entry'])
        if not url or not (same(urlsplit(url).hostname,self.job['domain']) or url==self.job['entry']):raise ValueError('仅打开本站公开入口')
        return self.page.goto(url,wait_until='domcontentloaded',timeout=18000)
    def fields(self):
        guard()
        return self.page.locator('input, textarea, select, button').evaluate_all("""els=>els.map((el,i)=>({
          i,tag:el.tagName,type:el.type,name:el.name,show:!!el.getClientRects().length&&getComputedStyle(el).visibility==='visible',
          label:(el.labels?.[0]?.innerText||el.getAttribute('aria-label')||el.placeholder||(el.tagName==='BUTTON'?el.innerText:'')).trim().slice(0,120),
          value:(el.tagName==='INPUT' || el.tagName==='TEXTAREA') ? el.value : (el.tagName==='OPTION' ? el.value : (el.value||'')),
          max:el.maxLength,required:!!el.required,disabled:!!el.disabled,
          options:el.options?[...el.options].slice(0,45).map(o=>o.text):undefined
        })).filter(o=>o.show&&o.type!=='hidden')""")
    def fill(self,mapping):
        # 映射采用现场 locator，避免元素顺序变化时填错。绝不输出字段原值。
        self._ordinary()
        mapping=list(mapping)
        for elem,_ in mapping:
            guard()
            if elem.count()!=1:raise ValueError('控件不可唯一编辑')
            dest=elem.evaluate('e=>e.form?.action||location.href',timeout=1500)
            check_destination(dest)
        for elem,value in mapping:
            guard()
            if elem.count()!=1 or not elem.is_visible() or not elem.is_editable():raise ValueError('控件不可唯一编辑')
            tag,typ,limit=elem.evaluate('e=>[e.tagName,e.type,e.maxLength]')
            if typ in ('password','file','checkbox','radio','hidden','submit'):raise ValueError('该字段需按实际用途单独处理')
            if limit is not None and limit>=0 and len(str(value).encode('utf-16-le'))//2>limit:raise ValueError('需缩短字段')
            if tag=='SELECT':elem.select_option(label=value,timeout=2500)
            else:
                elem.fill(value,timeout=2500)
                if elem.input_value(timeout=2000)!=value:raise ValueError('回读字段不一致')
    def write(self,fields):
        gate_legacy_state(self, fields)
        guard();return update(self.c,self.t,self.q,self.owner,fields)
    def _ordinary(self):
        f=verification_fields(self.record,self.q)
        if f.get('Closing owner')=='lead':
            raise ValueError('桌面收尾由主控处理，普通执行者不能操作')
        if w.round_mode(getattr(self,'t',None)):
            if f.get('Handover mode')=='live takeover' or f.get('Skydive pending')=='yes':
                raise ValueError('原页没有交还，不能继续操作')
            current=batch(self.c,self.b)
            if current['current_round']!=self.job['round'] or current['current_stage']!='ordinary':
                raise ValueError('原轮次已结束，普通执行者不能操作')
    def evidence(self,message,kind='page'):
        guard()
        if not re.fullmatch('[a-z-]+',kind):raise ValueError('证据类别有误')
        name=self.q+'-'+kind+'-'+str(time.time_ns())+'.json'
        atomic(self.directory/name,dict(at=now(),id=self.q,url=clean(self.page.url).split('?')[0],summary=scrub(message)))
        return self.brand+'/'+name
    def before(self,action):
        guard()
        self._ordinary()
        j=next(x for x in rows(self.c,self.b) if x['id']==self.q)
        if j['owner']!=self.owner or j['brand']!=self.brand or j['domain']!=self.job['domain']:raise ValueError('任务归属不符')
        self.tabs.require_managed(self.page,self.q,None)
        saved=verification_fields(self.record,self.q)
        if action!='verify' and w.round_mode(self.t) and saved.get('AV stage') in ('offered','running'):
            raise ValueError('先用 av_result 回查原页，不重复派发验证或提交')
        if action!='verify' and (needs_verification(saved) or saved.get('Verification queued at')):
            raise ValueError('验证尚未交还，只能核对原动作')
        require_allowed(self.record,self.q,action)
    def _balance_tabs(self):
        # 只做失效页面清理，不按数量阻塞。用完的页面由 close_unneeded 关闭。
        for tabs in self._tab_sets.values():
            tabs._active()
    def _target(self,target):
        _,site=find_site(self.record,self.q)
        f=site['fields']
        if target not in [self.conf['home'],*self.conf.get('pages',[])]:
            raise ValueError('目标未列入启动卡')
        if target!=f.get('Target URL',self.conf['home']):
            raise ValueError('表单与原记录目标不一致')
        return f
    def _accept_control(self,outcome):
        if outcome.page is not None:
            self.page=outcome.page
            self.context=self.page.context
            self.browser=self.context.browser
        sync(self.c,self.t,True,self.brand)
        return {'state':outcome.state,'reason':outcome.reason,'observation':scrub(outcome.evidence),
                'pending':verification_fields(self.record,self.q).get('Skydive pending')=='yes'}

    def _remember_free_path(self):
        if not w.round_mode(self.t) or not self._prepared:return
        proof=self._prepared.get('free_evidence')
        f=verification_fields(self.record,self.q)
        if (proof and f.get('Platform reuse') not in ('no','brand')
                and not f.get('Free path evidence') and free_path_matches(self.page,proof)):
            self.write({'Free path evidence':self.evidence('已核实原站免费入口。','free')})

    def control(self,kind,selector,primary,alternative,readback,*,timeout=30):
        """Run two local approaches at most. Never use a submit, login or verification action."""
        self.before('verify')
        if (self.job.get('brand')!=self.brand or not same(urlsplit(self.page.url).hostname or '',self.job['domain'])
                or (DATA/self.b/'交付快照.json').exists() or os.environ.get('SPD_VERIFY_ONLY')=='1'):
            raise ValueError('仅在本批原站的产品表单操作控件')
        if visible_gate(self.page) or needs_verification(verification_fields(self.record,self.q)):
            if w.round_mode(self.t):
                result=self.verification()
                if result['state'] not in ('verified','joint_check'):return result
            else:
                return {'state':'verification_deferred'}
        if getattr(self,'_control',None) and self._control.row.get('stage')=='observed':
            raise ValueError('先回读上一个控件或标记未解决')
        if (DATA/"current-run.json").exists() or w.round_mode(self.t):
            # 本轮常规控件只走已有的两种原页操作。桌面归主控独占。
            from control_assist import ControlCase
            from skydive_visual import VisualHandoff
            from types import SimpleNamespace
            local=SimpleNamespace(task_tabs=self.tabs,
                _failed_control=lambda _,page,timeout:VisualHandoff('desktop_needed',page,reason='原页两种操作均未生效'))
            case=ControlCase(local,self.record,self.q,kind,selector,readback,guard=guard)
            return self._accept_control(case.run(self.page,primary,alternative,timeout=timeout))
        from skydive_visual import SkydiveVisual
        visual=SkydiveVisual(self.play,self.endpoint,task_tabs=self.tabs)
        self._control=visual.control(self.record,self.q,kind,selector,readback,guard=guard)
        self._control.can_use_desktop=lambda: not read(DATA/'desktop-control.json',{}) and not visible_gate(self.page)
        self._category_option=None
        return self._accept_control(self._control.run(self.page,primary,alternative,timeout=timeout))

    def resume_control(self,qid=None):
        guard()
        if self.job:
            if not self._control or self._control.q!=self.q or (qid and qid!=self.q):
                raise ValueError('没有属于当前控件的在途请求')
            return self._accept_control(self._control.resume())
        if qid not in self._parked:raise ValueError('本会话没有该控件的待办')
        job,tabs,case,option=self._parked[qid]
        site=next(j for j in rows(self.c,self.b) if j['id']==qid)
        if site['owner']!=self.owner or site['brand']!=self.brand or site['status']!='blocked' or site.get('attempts'):
            raise ValueError('待办状态已变化，禁止恢复填表')
        result=case.resume()
        if result.page is None:return {'state':result.state,'pending':True}
        self.job,self.tabs,self._control,self._category_option=job,tabs,case,option
        self.q,self.record=qid,case.record
        del self._parked[qid]
        response=self._accept_control(result)
        self.write({'Status':'form in progress','Handover page required':None,
                    'Exact result':'已接回原控件所在的标签页，须核对原表单。','Follow-up':None})
        return response

    def finish_control(self,repair=None):
        """A report from the model alone is not evidence. Reuse the original local readback."""
        self.before('verify')
        if not getattr(self,'_control',None) or self._control.q!=self.q:return False
        try:return self._control.finish(self.page,repair)
        finally:sync(self.c,self.t,True,self.brand)

    def choose_category(self,selector,option):
        from form_controls import category_actions
        actions=category_actions(selector,option)
        result=self.control('category',selector,*actions)
        if result['state'] in ('observation','skydive_pending'):
            self._category_option=option
        return result

    def finish_category(self,method):
        if not method:return self.finish_control()
        if (method!='keyboard_option' or not getattr(self,'_category_option',None) or
                not getattr(self,'_control',None) or self._control.kind!='category'):
            raise ValueError('只可修复当前分类控件')
        def keyboard_option(page,el):
            if el.get_attribute('role')!='combobox':return
            if el.get_attribute('aria-expanded')!='true':
                el.focus(timeout=1200);el.press('ArrowDown',timeout=1200)
            item=page.get_by_role('option',name=self._category_option,exact=True)
            if item.count()!=1 or not item.is_visible() or not item.is_enabled():return
            item.focus(timeout=1100)
            if item.evaluate('e=>document.activeElement===e'):
                item.press('Space',timeout=1100)
        return self.finish_control(keyboard_option)

    def prepare_playbook(self,values,*,free_evidence=None):
        """核对并填写。差异直接返回，资料仅留在内存。"""
        guard();self._prepared=None
        try:
            self.before('submit')
            if not same(urlsplit(self.page.url).hostname or '',self.job['domain']):
                return {'ready':False,'differences':['表单不属于当前任务']}
            host,book,mapped,button,dif=playbooks.inspect(self.page,values)
            self._target(values.get('website',''))
            if free_evidence and not (free_path_matches(self.page,free_evidence) if w.round_mode(self.t)
                                      else free_evidence in self.page.locator('body').inner_text()):
                dif.append('免费依据与当前页面不同')
            if not dif:
                for key,el in mapped.items():
                    value=values[key]
                    tag,typ,limit=el.evaluate('e=>[e.tagName,e.type,e.maxLength]')
                    if limit is not None and limit>=0 and len(value.encode('utf-16-le'))//2>limit:
                        dif.append('字段内容过长：'+key)
                    if tag=='SELECT' and value not in el.locator('option').all_inner_texts():
                        dif.append('选项不存在：'+key)
            if dif:return {'ready':False,'differences':dif}
            self.fill([(el,values[key]) for key,el in mapped.items()])
            self._prepared=dict(values=values.copy(),free_evidence=free_evidence,host=host)
            return {'ready':True,'differences':[],'fields':list(mapped)}
        except (ValueError,TypeError) as e:
            return {'ready':False,'differences':[str(e)]}
    def send_playbook(self,*,_resumed=False):
        """重查页面与填写值后，调用带证据的单次提交。"""
        guard()
        if not self._prepared:raise ValueError('请先核对并填写站点表单')
        prepared=self._prepared;values=prepared['values']
        host,book,mapped,button,dif=playbooks.inspect(self.page,values)
        if host!=prepared['host']:dif.append('站点已变化')
        if prepared['free_evidence'] and not (free_path_matches(self.page,prepared['free_evidence']) if w.round_mode(self.t)
                                              else prepared['free_evidence'] in self.page.locator('body').inner_text()):
            dif.append('免费依据与当前页面不同')
        self._target(values['website'])
        for key,el in mapped.items():
            actual=el.evaluate("e=>e.tagName==='SELECT'?e.selectedOptions[0]?.textContent.trim():e.value")
            if actual!=values[key]:dif.append('已填内容变化：'+key)
        if dif:raise playbooks.PlaybookMismatch(dif)
        target=values['website'];name=values['tool_name']
        def matches(request):
            u=urlsplit(request.url)
            if request.method!='POST' or (u.hostname or '').removeprefix('www.')!=host:return False
            body=unquote_plus(request.post_data or '').replace(chr(92)+'/', '/')
            return target in body and name.casefold() in body.casefold()
        def protect(route):
            req=route.request
            if req.method not in ('GET','HEAD','OPTIONS') and not matches(req):
                route.abort();return
            if req.method in ('GET','HEAD') and (target in unquote_plus(req.url) or values['email'] in unquote_plus(req.url)):
                route.abort();return
            route.fallback()
        # 验证和正式表单各自使用原生业务通道。只有实际投稿阶段套用表单请求检查。
        submitted=False
        try:
            res=self.send_form(target,button,matches,protect=protect,_resumed=_resumed)
            submitted=res.get('state')!='av_required'
            return res
        finally:
            if submitted or not getattr(self,'_av',None):self._prepared=None
    def send_form(self,target,button,matches_request,observe=None,*,protect=None,_resumed=False):
        def send():
            return self._send_form(target,button,matches_request,observe,protect=protect,_resumed=_resumed)
        if not w.round_mode(getattr(self,'t',None)):return send()
        with w.round_flow.active_slot(w.DATA/self.b,self.job['round']) as free:
            if not free:raise ValueError('轮次正在交接，核对进度后再继续')
            return send()
    def _send_form(self,target,button,matches_request,observe=None,*,protect=None,_resumed=False):
        # P0 默认关闭。shadow 只旁路记录，enforce 模式要求有效 action lease。
        gate_legacy_action(self, "submit_form")
        guard()
        _,site=find_site(self.record,self.q);f=site['fields']
        limit=self.conf.get('form_limit',4)
        if int(f.get('Form submit attempts','0/4').split('/')[0])>=limit:raise ValueError('达到本品牌次数限制')
        if target not in [self.conf['home'],*self.conf.get('pages',[])]:raise ValueError('目标未列入启动卡')
        if target!=f.get('Target URL',self.conf['home']):raise ValueError('表单与原记录目标不一致')
        if not same(urlsplit(self.page.url).hostname or '',self.job['domain']) and clean(self.page.url)!=self.job['entry']:raise ValueError('当前页归属不明')
        self.before('submit')
        if button.count()!=1 or not button.is_visible():raise ValueError('请核实当前表单按钮')
        # 某些 WordPress 表单包含名为 `action` 的输入字段。此时
        # `form.action` 会被字段对象遮蔽，不能把它当作提交地址。
        # 优先读取 HTML 属性，再回退到规范化后的表单属性。
        dest=button.evaluate("""e=>{
            const form=e.form;
            const formaction=e.getAttribute('formaction');
            if (formaction) return new URL(formaction, location.href).href;
            const attr=form?.getAttribute('action');
            if (attr) return new URL(attr, location.href).href;
            const prop=form?.action;
            return typeof prop==='string' && prop ? prop : location.href;
        }""",timeout=1800)
        host=check_destination(dest)
        if host.removeprefix('www.')!=(urlsplit(self.page.url).hostname or '').removeprefix('www.'):raise ValueError('提交地址不属于本站')
        if not callable(matches_request):raise ValueError('缺少业务请求匹配步骤')
        from visual_queue import _hint
        import verification_actions,verification_ui
        joint=f.get('Verification handoff')=='joint check'
        if joint and not verification_actions.joint_current(self.page,f):
            raise ValueError('联合校验输入已失效或不是原页面，不执行提交')
        widget=f.get('Verification observed change')=='widget_passed'
        if widget and verification_ui.checkbox_state(self.page) is not True:
            raise ValueError('勾选状态已过期或无法核对，须在原页重新验证，未执行提交')
        if not joint and not widget and visible_gate(self.page) and (f.get('Verification handoff')!='verified' or _hint(self.page)!='pass'):
            if _resumed:
                raise ValueError('接回后验证状态再次变化，未提交，请先核对原页')
            if desktop_mode(getattr(self,'t',None)) and not f.get('Target URL'):
                self.write({'Target URL':target})
            result=self.verification(limitation='提交前已发现原站可见验证。')
            if not w.round_mode(self.t):
                return dict(status='blocked — manual verification',confirmed_click=False,matched_requests=0,
                            response_statuses=[],observation='verification queued',page_signals=[],receipt_evidence=None)
            if result['state'] not in ('verified','joint_check'):
                return dict(result,status=verification_fields(self.record,self.q)['Status'],
                            confirmed_click=False,matched_requests=0,response_statuses=[],page_signals=[],receipt_evidence=None)
            # 接回同一原页后重新核对单站身份、表单映射与提交按钮。
            if protect is not None:return self.send_playbook(_resumed=True)
            return self.send_form(target,button,matches_request,observe,_resumed=True)
        watch=ReceiptWatch(self.page, (self._prepared or {}).get('values',{}).values(),matches_request=matches_request)
        requests=[]
        def on_request(req):
            if matches_request(req):requests.append(req.method)
        evidence_file=None
        events=[]
        def read(page):
            nonlocal evidence_file,events
            events=watch.finish(
                ready=lambda: bool(requests),
                wait_ms=7000,
                max_wait_ms=7000,
            )
            name=self.q+'-receipt-'+str(time.time_ns())+'.json'
            evidence_file=self.brand+'/'+name
            auto=watch.proof(events,evidence_file,len(requests))
            save_receipt(self.directory/name,dict(at=now(),before=watch.before,after=safe_url(page.url),signals=events,matched_requests=len(requests)))
            if observe:
                manual=observe(page)
                if manual:return manual
            return auto
        if 'Form submit attempts' not in f:self.write({'Form submit attempts':f'0/{limit}'})
        guard()
        if protect is not None:self.page.route('**/*',protect)
        self.page.on('request',on_request)
        try:
            res=submit_with_evidence(self.record,self.q,self.page,button,matches_request=matches_request,observe=read,task_tabs=self.tabs)
        finally:
            self.page.remove_listener('request',on_request)
            if protect is not None:self.page.unroute('**/*',protect)
            watch.close()
        sync(self.c,self.t,True,self.brand)
        if evidence_file:
            _,site=find_site(self.record,self.q)
            ref=site['fields'].get('Evidence reference','')
            extra={}
            if evidence_file not in ref:extra['Evidence reference']=(ref+' / '+evidence_file).strip(' /')
            if res.get('observation')=='receipt matched':
                quote=next((e['text'] for e in events if e['kind'] in ('review','received','submitted','backend')),'')
                if quote:extra['Exact result']='站方提示 “'+scrub(quote)+'”'
                known_free = self._prepared and self.job['domain'] in playbooks.BOOKS
                if w.round_mode(self.t):
                    known_free = known_free or (site['fields'].get('Free path evidence') or '').strip().lower() not in (
                        '', 'none','n/a','not checked','not applicable')
                if known_free and site['fields'].get('Platform reuse') not in ('no','brand'):
                    extra['Platform reuse']='yes'
            if extra:self.write(extra)
        if res['status']=='submission outcome unknown':
            self._enqueue_readback(watch,res,len(requests),matches_request)
            if w.round_mode(self.t) and (
                    any(e['kind']=='challenge' for e in events) or (not self.page.is_closed() and visible_gate(self.page))):
                self.verification(limitation='提交后出现验证提示，保留原页和原次动作。')
        return dict(res,receipt_evidence=evidence_file,page_signals=events)
    def backend_evidence(self,rows_locator,*,tool_name,target):
        """只读核对当前后台中同名且目标一致的唯一条目。"""
        guard();self._target(target)
        if not same(urlsplit(self.page.url).hostname or '',self.job['domain']):
            raise ValueError('后台不属于本站')
        hits=[]
        for row in rows_locator.all():
            if not row.is_visible() or row.get_by_text(tool_name,exact=True).count()!=1:continue
            links=row.locator('a[href]').evaluate_all('els=>els.map(e=>e.href)')
            text=row.evaluate("""el=>{
                const w=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);const a=[];
                for(let n;(n=w.nextNode());)if(n.parentElement.getClientRects().length)a.push(n.nodeValue.trim());
                return a.join(' ');
            }""")
            urls=re.findall(r'https?://[^\s<>()]+',text)
            if not any(match_target(target,u.rstrip('.,，。')) for u in links+urls):continue
            if re.search(r'\b(?:cancelled|rejected|not pending|denied)\b|未通过|拒绝',text,re.I):continue
            status='awaiting approval' if re.search(r'\b(pending|in review|under review|awaiting review)\b|待审核|审核中',text,re.I) else ''
            if status:hits.append(status)
        if len(hits)!=1:return None
        name=self.q+'-backend-'+str(time.time_ns())+'.json'
        save_receipt(self.directory/name,dict(at=now(),page=safe_url(self.page.url),matched_product=True,status=hits[0]))
        return SiteEvidence('backend matched',self.brand+'/'+name,hits[0])
    def _persist_readback(self,entry):
        folder=self.directory/'readback';folder.mkdir(parents=True,exist_ok=True,mode=0o700)
        public={k:v for k,v in entry.items() if not k.startswith('_')}
        atomic(folder/(entry['id']+'.json'),public)
    def _enqueue_readback(self,watch,result,matched_requests,matches_request):
        """把无明确证据的原次提交挂到只读回查队列；只保留原页引用，不重投。"""
        if not self.job or self.job['id']!=self.q:return None
        run_id=str(result.get('run_id') or time.time_ns())
        rid=f"{self.q}--{run_id}"
        stamp=now()
        entry=dict(id=rid,queue_id=self.q,domain=self.job['domain'],url=safe_url(self.page.url),
                   created_at=stamp,updated_at=stamp,state='pending',attempts=0,
                   matched_requests=int(matched_requests),submission_run=run_id,
                   receipt_evidence=result.get('receipt_evidence'),
                   initial_signals=list(result.get('page_signals') or []),
                   baseline=[list(x) for x in sorted(watch.baseline)],
                   last_check='提交后的监听窗口结束，尚无明确成功证据；原页面保留供只读回查。')
        entry['_page']=self.page;entry['_matches']=matches_request
        self._readbacks[rid]=entry;self._persist_readback(entry)
        self.write({'Follow-up':'回执监听未取得明确成功证据；原页面已加入只读回查队列，保留结果不明，不自动重投。'})
        return rid
    def poll_readbacks(self,*,wait_ms=250,max_wait_ms=2500):
        """在同一执行会话里只读检查队列中的原页面；绝不点击或重投。"""
        guard();summary=[]
        for rid,entry in list(self._readbacks.items()):
            if entry.get('state')!='pending':continue
            q=entry['queue_id'];page=entry.get('_page');attempt=int(entry.get('attempts',0))+1
            stamp=now()
            if page is None or page.is_closed():
                entry.update(state='page_lost',attempts=attempt,updated_at=stamp,last_check='原页面已关闭，未重新打开或重投。')
                self._persist_readback(entry);self._readbacks.pop(rid,None)
                summary.append({'id':rid,'queue_id':q,'state':'page_lost'});continue
            watch=ReceiptWatch(page,matches_request=entry.get('_matches'),baseline=entry.get('baseline',[]),
                               before=entry.get('url'))
            try:
                # 原请求已经发生，回查时没有新的活动事件可等；用完整窗口等待迟到回执。
                events=watch.finish(wait_ms=max_wait_ms,max_wait_ms=max_wait_ms)
                proof=watch.proof(events,'pending',int(entry.get('matched_requests',0)))
            finally:
                watch.close()
            name=f"{q}-readback-{time.time_ns()}.json";ref=self.brand+'/'+name
            if proof:
                proof=watch.proof(events,ref,int(entry.get('matched_requests',0)))
                save_receipt(self.directory/name,dict(at=now(),queue_id=q,attempt=attempt,
                            matched_requests=int(entry.get('matched_requests',0)),events=events,
                            baseline_recheck=True,outcome=proof.status))
                _,site=find_site(self.record,q);old=site['fields'].get('Evidence reference','')
                ev=old if ref in old else (old+' / '+ref).strip(' /')
                quote=next((e['text'] for e in events if e['kind'] in ('review','received','submitted','backend')),'明确成功证据')
                fields={'Status':proof.status,'Submit observation':'receipt matched','Evidence reference':ev,
                        'Exact result':'只读回查原页确认站方回执：“'+quote+'”',
                        'Outcome checks':f'第 {attempt} 次只读回查取得明确成功证据；未再次点击或重投。',
                        'Follow-up':'等待站方审核或通知；不重复提交。'}
                try:
                    update(self.c,self.t,q,self.owner,fields)
                    entry.update(state='resolved',resolution=proof.status,resolved_at=now(),updated_at=now(),
                                 attempts=attempt,evidence=ref,last_check='只读回查取得明确成功证据。')
                    self._persist_readback(entry);self._readbacks.pop(rid,None)
                    if page in self.tabs._active():self.tabs.close_page(page)
                    summary.append({'id':rid,'queue_id':q,'state':'resolved','status':proof.status,'evidence':ref})
                except Exception as ex:
                    entry.update(attempts=attempt,updated_at=now(),last_check='已见站方证据但记录更新失败：'+type(ex).__name__)
                    self._persist_readback(entry)
                    summary.append({'id':rid,'queue_id':q,'state':'evidence_pending_update','error':type(ex).__name__})
                continue
            entry.update(attempts=attempt,updated_at=stamp,last_check='只读回查仍无明确成功证据，保留结果不明；未再次点击或重投。')
            self._persist_readback(entry)
            try:
                update(self.c,self.t,q,self.owner,{'Outcome checks':f'已加入只读回查队列；第 {attempt} 次只读回查仍无明确证据，保留结果不明，未再次点击或重投。'})
            except Exception:pass
            summary.append({'id':rid,'queue_id':q,'state':'pending','attempts':attempt})
        return summary
    def defer(self,kind,reason):
        """An unattended exception ends this station, never authorizes a second route."""
        guard()
        rules={'approval':'blocked — account or email policy','manual':'blocked — account or email policy',
               'access':'unavailable','out_of_scope':'ineligible','missing_data':'blocked — missing verified data'}
        if kind not in rules or not isinstance(reason,str) or not reason.strip():raise ValueError('缺单站阻塞原因')
        f=verification_fields(self.record,self.q)
        if f.get('Status') not in ('not attempted','form in progress','draft saved') or any(
                f.get(k) for k in ('Action pending','Verification queued at','Submission run','Skydive pending','Handover mode')):
            raise ValueError('原动作或验证已有记录，不能覆盖')
        if any(int(f.get(k,'0').split('/')[0]) for k in ('Form submit attempts','Email send attempts')):
            raise ValueError('仅核验原动作，不改为未投递')
        why=scrub(reason).replace('\n',' ').replace('\r',' ')[:240]
        self.write({'Status':rules[kind],'Barrier kind':kind,'Exact result':why,
                    'Evidence reference':self.evidence(why),'Platform reuse':'wait',
                    'Handover page':f.get('Handover page') or f['Website'],
                    'Follow-up':'已记录本轮限制，未执行受阻动作，继续其它站。'})
        self.leave()
        return {'state':'site_closed','reason':kind}
    def verification(self,fields='',limitation='',reason='',*,operation=None):
        self._ordinary()
        verification_mode=getattr(self,'t',{}).get('verification_mode','default')
        if w.round_mode(self.t) or verification_mode in ('av_first','av_then_skydive'):
            if not needs_verification(verification_fields(self.record,self.q)):
                self._remember_free_path()
            callback=getattr(self,'av_operation',None) if operation is None else operation
            return first_pass.start(self,fields,limitation,operation=callback)
        return enqueue(self,fields,limitation,reason)
    def av_result(self,reason='recheck'):
        guard()
        if not getattr(self,'_av',None) or reason not in ('recheck','interaction_failed','restricted','approval_required','needs_person','unavailable'):
            raise ValueError('没有对应的 AV 原页操作或交还原因无效')
        return self._av.finish(reason)
    def defer_desktop(self,reason):
        guard()
        if not desktop_mode(self.t):raise ValueError('本批未授权桌面收尾')
        self._ordinary()
        if w.round_mode(self.t) and visible_gate(self.page):
            result=self.verification()
            if result['state'] not in ('verified','joint_check'):return result
        self._remember_free_path()
        import desktop_closing
        if not desktop_closing.enqueue(self,reason):return False
        self.leave()
        return True
    def leave(self):
        guard()
        if getattr(self,'_av',None):self.av_result('unavailable')
        if getattr(self,'_readbacks',None):self.poll_readbacks(wait_ms=250,max_wait_ms=2500)
        f=verification_fields(self.record,self.q)
        if (w.round_mode(self.t) and f.get('Status')=='submission outcome unknown'
                and not f.get('Closing owner') and f.get('Handover page required')!='yes'):
            # 未明动作只能回看原页，切站时既不能关页也不能重新入队。
            first_pass.keep_pending(self,f)
            f=verification_fields(self.record,self.q)
        if f.get('Closing owner')!='lead' and f.get('Skydive pending')=='yes' and f.get('Skydive control key'):
            if self._control and self._control.q==self.q and f['Status'] in ('not attempted','form in progress','draft saved'):
                self._parked[self.q]=(self.job,self.tabs,self._control,self._category_option)
                self.write({'Status':'unavailable','Handover page required':'yes','Handover page':f['Website'],
                            'Exact result':'控件辅助尚未交还，保留原页，其他任务继续。',
                            'Platform reuse':'wait','Evidence reference':self.evidence('控件辅助未完成，未做最终提交。'),
                            'Follow-up':'空闲后按原任务号接回控件，禁止重发。'})
        if f.get('Closing owner')!='lead' and getattr(self,'_control',None) and self._control.row.get('stage')=='observed':
            self._control._save(stage='unresolved')
        if f.get('Closing owner')!='lead' and not f.get('Visual target') and not f.get('AV stage') and needs_verification(f) and f.get('Verification handoff')!='verified':
            self.verification()
        sync(self.c,self.t,True,self.brand)
        j=next(x for x in rows(self.c,self.b) if x['id']==self.q)
        if j['status'] in ('queued','active'):raise ValueError('需先保存结果或待办')
        pending=any(e.get('state')=='pending' for e in getattr(self,'_readbacks',{}).values())
        if not pending:self.tabs.close_unneeded(self.record)
        self._control=None;self._av=None
        self.job=None;self.page=None;self._prepared=None

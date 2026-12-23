"""一个品牌一个长连接。本机执行者通过标准输入提交逐步命令，输出不回显表单资料。"""
import argparse,json,sys,re
from pathlib import Path
from urllib.parse import urlsplit
from budget import guard
from worker import BrandSession,free_path_matches
from playbooks import book_for, PlaybookMismatch
from brand_card import MAIL
from workflow import scrub, clean, same
from lookup import queries,read_result
from resolution_state import validate_resolution
from visual_queue import fields as verification_fields
from runtime_manifest import record_start

def ensure_form_started(session):
    current=verification_fields(session.record,session.q)
    if current.get('Status') not in (None,'','not attempted','queued'):
        return
    duplicate=current.get('Duplicate check','')
    direct=current.get('Direct-attempt authorization','').strip()
    allowed={'cleared','inconclusive','not available',
             'inconclusive — user-authorized direct attempt',
             'not available — user-authorized direct attempt'}
    if duplicate not in allowed and not (
            duplicate in {'inconclusive','not available'} and direct):
        raise ValueError('先完成 SPD 查重并在记录中保存查重结果，再开始填写表单')
    fields={'Status':'form in progress'}
    existing=str(current.get('Evidence reference') or '').strip().lower()
    if existing in {'','none','not applicable','not checked','n/a'}:
        fields['Evidence reference']=session.evidence('首次填表或上传前，查重结果已保存。','form')
    session.write(fields)

def material(card, values):
    resolved={}
    for name,value in values.items():
        if not isinstance(value,str):
            raise ValueError('字段资料须为文字')
        if value.startswith('@card:'):
            key=value.partition(':')[2]
            allowed={'email':('登录身份','必填商务邮箱','一般联系邮箱','公开联系邮箱'),
                     'contact_name':('联系人',)}
            if key not in allowed.get(name,()):
                raise ValueError('启动卡字段与表单用途不匹配')
            choices=card.field(key)
            if name=='email':
                choices=tuple(dict.fromkeys(addr for text in choices for addr in MAIL.findall(text)))
            if len(choices)!=1:raise ValueError('卡片字段不唯一，请核对本品牌对应小节')
            value=choices[0]
        resolved[name]=value
    return resolved

def perform(session,item):
    guard()
    op=item['op']
    if op=='next':
        job=session.take()
        if not job:return {'done':True}
        try:
            _,book=book_for(job['entry'])
            shape=list(book['fields'])
        except PlaybookMismatch:shape=[]
        return {'job':job,'template_fields':shape}
    if op=='readback':
        return {'readback':session.poll_readbacks(wait_ms=item.get('wait_ms',250),
                                                  max_wait_ms=item.get('max_wait_ms',2500))}
    if op=='control_resume' and item.get('id'):return session.resume_control(item['id'])
    if not session.job or item.get('id')!=session.q:
        raise ValueError('操作与当前任务不符')
    if op=='open':
        current=verification_fields(session.record,session.q)
        bootstrap={}
        if not current.get('Target URL'):
            pages=session.conf.get('pages') or []
            bootstrap['Target URL']=pages[0] if pages else session.conf.get('home','')
        if bootstrap:
            session.write(bootstrap)
        reply=session.goto()
        return {'http':getattr(reply,'status',None),'fields':session.fields()}
    if op=='read_page':
        session._ordinary()
        text=session.page.locator('body').inner_text(timeout=3000)
        fields=[]
        for field in session.fields():
            fields.append({key:field.get(key) for key in ('i','tag','type','name','label','value','required','disabled','options')})
        return {'url':session.page.url.split('?')[0], 'title':session.page.title()[:180],
                'text':scrub(text[:3600]), 'fields':fields}
    if op=='check_selector':
        selector=item.get('selector')
        if not isinstance(selector,str) or not selector:
            raise ValueError('selector 必须是非空文字')
        session._ordinary()
        loc=session.page.locator('css='+selector)
        if loc.count()!=1:
            visible=[x for x in loc.all() if x.is_visible()]
            checked=[x for x in visible if x.is_checked()]
            if checked:
                return {'checked':True,'selector':selector,'note':'已有可见选项处于选中状态'}
            free=[x for x in visible if re.search(r'(?i)free|免费|\$0', (x.get_attribute('value') or '')+' '+(x.get_attribute('aria-label') or ''))]
            if len(free)==1:
                loc=free[0]
            else:
                raise ValueError('控件不是唯一可见控件')
        if not loc.is_visible():
            raise ValueError('控件不是唯一可见控件')
        typ=loc.get_attribute('type')
        if typ not in ('checkbox','radio'):
            raise ValueError('仅允许勾选 checkbox 或 radio')
        if not loc.is_checked():loc.check(timeout=3000)
        return {'checked':loc.is_checked(),'selector':selector}
    if op=='click_text':
        label=item.get('label')
        if not isinstance(label,str) or not label.strip():
            raise ValueError('label 必须是非空文字')
        if re.search(r'(?i)pay|purchase|checkout|delete|remove|submit|发送|提交|付款|支付|删除',label):
            raise ValueError('该文字按钮不允许使用通用点击')
        session._ordinary()
        buttons=[x for x in session.page.get_by_role('button',name=label,exact=True).all() if x.is_visible()]
        links=[x for x in session.page.get_by_role('link',name=label,exact=True).all() if x.is_visible()]
        candidates=buttons or links
        if len(candidates)!=1:
            raise ValueError('文字控件不是唯一可见控件')
        candidates[0].click(timeout=4000)
        session.page.wait_for_timeout(900)
        return {'url':session.page.url.split('?')[0],'fields':session.fields()}
    if op=='goto':
        # 仅允许从已核实的公开页面链接/导航进入同任务域内的公开提交页。
        # 不用于登录、账号、交易或跨站跳转；实际入口同步写回本条记录。
        target=item.get('url')
        if not isinstance(target,str) or not target.startswith('https://'):
            raise ValueError('goto 仅允许同站 https 公开页')
        u=urlsplit(target)
        if not u.hostname or not same(u.hostname,session.job['domain']):
            raise ValueError('goto 只允许当前任务域名内页面')
        if re.search(r'/(?:logout|login|signin|sign-in|signup|register|api/auth|oauth|unsubscribe|delete|checkout|cart|payment)(?:/|$|\?)',u.path,re.I):
            raise ValueError('账号或交易路径不属于公开表单导航')
        reply=session.goto(target)
        final=clean(session.page.url).split('?')[0]
        if not final or not same(urlsplit(final).hostname or '',session.job['domain']):
            raise ValueError('导航后页面不属于当前任务域')
        old=clean(session.job['entry']).split('?')[0]
        if final.rstrip('/')!=old.rstrip('/'):
            session.write({'Website':final})
            session.job['entry']=final
        return {'http':getattr(reply,'status',None),'url':final,'fields':session.fields()}
    if op in ('queries','outbound'):
        home=session.conf['home'];target=item.get('target',home)
        if target not in [home,*session.conf.get('pages',[])]:raise ValueError('仅查本品牌启动卡的目标')
        if op=='queries':
            return queries(session.brand,home,target,item.get('title',''),item.get('aliases',()))
        return read_result(session.page.locator(item['container']),home,target)
    if op=='fields':return {'fields':session.fields()}
    if op=='login':
        method=item.get('method','google')
        if method not in {'google','email','register'}:
            raise ValueError('登录方式仅支持 google、email 或 register')
        before=session.page.url
        if method=='google':
            button=session.page.get_by_role('button',name=re.compile(r'sign in with google|google',re.I))
            if button.count()!=1 or not button.is_visible():
                return {'state':'unavailable','reason':'当前页面没有唯一的 Google 登录按钮'}
            session.before('verify')
            button.click(timeout=3000)
        elif method=='email':
            return {'state':'needs_fields','reason':'邮箱登录需要站点专用字段映射，未自动猜测'}
        else:
            return {'state':'needs_fields','reason':'注册需要站点专用字段映射，未自动猜测'}
        session.page.wait_for_timeout(1200)
        try:
            fields=session.fields()
        except Exception:
            fields=[]
        return {'state':'page_changed' if session.page.url!=before else 'waiting','url':session.page.url.split('?')[0],
                'fields':fields}
    if op in ('oauth_account','oauth_continue'):
        # Google OAuth 可能在当前页跳转，也可能开新标签/弹窗。只操作 accounts.google.com
        # 的 Google 页；不输入密码、不创建账号、不切换启动卡未列出的身份。
        def google_pages():
            found=[]
            for pg in session.context.pages:
                try:
                    h=(urlsplit(pg.url).hostname or '').lower()
                    if not pg.is_closed() and (h=='accounts.google.com' or (op=='oauth_continue' and h.endswith('.google.com'))):
                        found.append(pg)
                except Exception:
                    continue
            return found
        gp=google_pages()
        if not gp:
            return {'state':'not_google','url':clean(session.page.url).split('?')[0]}
        oauth=gp[-1]
        if op=='oauth_account':
            accounts=session.card.login()
            email=item.get('email') or (accounts[0] if len(accounts)==1 else '')
            if not email or email not in accounts:
                raise ValueError('仅允许启动卡列出的品牌 Google 账号')
            oauth.wait_for_timeout(1000)
            body=oauth.locator('body').inner_text(timeout=4000)
            if email not in body:
                return {'state':'account_not_listed','url':clean(oauth.url).split('?')[0]}
            options=[x for x in oauth.get_by_text(email,exact=True).all() if x.is_visible()]
            if len(options)!=1:
                return {'state':'account_not_unique','count':len(options)}
            before=clean(oauth.url).split('?')[0]
            try:
                options[0].click(timeout=4000)
            except Exception as ex:
                oauth.wait_for_timeout(1400)
                if oauth.is_closed() or clean(oauth.url).split('?')[0]!=before:
                    pass
                else:
                    return {'state':'click_unconfirmed','detail':type(ex).__name__,'url':before}
            oauth.wait_for_timeout(1600)
            remaining=google_pages()
            if not remaining:
                result={'state':'popup_closed','url':clean(session.page.url).split('?')[0]}
                try:result['fields']=session.fields()
                except Exception:pass
                return result
            return {'state':'waiting','url':clean(remaining[-1].url).split('?')[0]}
        # oauth_continue
        oauth.wait_for_timeout(700)
        sensitive=oauth.locator('input[type="password"], input[name="passwd"], input[autocomplete="one-time-code"], iframe[src*="recaptcha"], iframe[src*="captcha"]')
        if any(x.is_visible() for x in sensitive.all()):
            return {'state':'manual_required','reason':'Google 页面出现密码、验证码或一次性验证码，需人工处理','url':clean(oauth.url).split('?')[0]}
        pattern=re.compile(r"^(?:continue|allow|confirm|yes,?\s*(?:i'?m in|continue)|accept|approve|grant access|i agree|ok|got it|继续|允许|确认|授权|同意)$",re.I)
        choices=oauth.locator('button, [role="button"], input[type="submit"], a[role="button"]')
        chosen=None;label=''
        for i in range(min(choices.count(),40)):
            el=choices.nth(i)
            try:
                if not el.is_visible() or el.is_disabled():continue
                label=(el.inner_text(timeout=800) or el.get_attribute('aria-label') or el.get_attribute('value') or '').strip()
            except Exception:
                continue
            if pattern.fullmatch(label):chosen=el;break
        if chosen is None:
            return {'state':'no_action','url':clean(oauth.url).split('?')[0]}
        before=clean(oauth.url).split('?')[0]
        try:
            chosen.click(timeout=4000)
        except Exception as ex:
            oauth.wait_for_timeout(1400)
            if not oauth.is_closed() and clean(oauth.url).split('?')[0]==before:
                return {'state':'click_unconfirmed','action':label[:40],'detail':type(ex).__name__,'url':before}
        oauth.wait_for_timeout(1600)
        remaining=google_pages()
        if not remaining:
            result={'state':'popup_closed','action':label[:40],'url':clean(session.page.url).split('?')[0]}
            try:result['fields']=session.fields()
            except Exception:pass
            return result
        return {'state':'waiting','action':label[:40],'url':clean(remaining[-1].url).split('?')[0]}
    if op=='advance_selector':
        # 仅推进多步表单的中间 Continue/Next/Proceed/Back 按钮；不是最终提交动作，
        # 不写提交尝试、不改变状态为 unknown。提交仍必须走 submit_selector。
        selector=item.get('selector')
        if not isinstance(selector,str) or not selector:
            raise ValueError('advance_selector 需要明确 selector')
        session._ordinary()
        loc=session.page.locator('css='+selector)
        if loc.count()!=1 or not loc.is_visible() or loc.is_disabled():
            raise ValueError('中间步骤按钮不是唯一可用可见控件: '+selector)
        tag=(loc.evaluate('e=>e.tagName') or '').upper()
        typ=(loc.get_attribute('type') or '').lower()
        if tag not in ('BUTTON','A') and not (tag=='INPUT' and typ in ('submit','button')):
            raise ValueError('advance_selector 只允许按钮或链接')
        label=(loc.inner_text(timeout=1200) or loc.get_attribute('value') or loc.get_attribute('aria-label') or '').strip()
        label=' '.join(label.split())
        allowed=re.compile(r'^(?:continue(?:\s*(?:>|→|»))?|next(?:\s+step)?|proceed(?:\s*(?:>|→|»))?|save\s*(?:and|&)\s*continue|继续(?:\s*(?:>|→|»))?|下一步|上一步|back|previous)$',re.I)
        if not allowed.fullmatch(label):
            raise ValueError('advance_selector 仅用于中间 Continue/Next/Proceed/Back 等按钮，不能点击最终提交: '+label[:40])
        before=clean(session.page.url).split('?')[0]
        try:
            loc.click(timeout=4500)
        except Exception as ex:
            session.page.wait_for_timeout(1400)
            if clean(session.page.url).split('?')[0]!=before:
                hostnow=(urlsplit(session.page.url).hostname or '').lower()
                result={'state':'advanced','label':label[:50],'url':clean(session.page.url).split('?')[0]}
                if same(hostnow,session.job['domain']):result['fields']=session.fields()
                return result
            return {'state':'click_unconfirmed','label':label[:50],'detail':type(ex).__name__,'url':before}
        session.page.wait_for_timeout(1600)
        hostnow=(urlsplit(session.page.url).hostname or '').lower()
        result={'state':'advanced','label':label[:50],'url':clean(session.page.url).split('?')[0]}
        if same(hostnow,session.job['domain']):result['fields']=session.fields()
        return result
    if op=='click_selector':
        # 通用普通控件点击：仅当前任务域内的非最终、非交易、非账号动作。
        # 不写提交尝试/回执状态；最终提交必须走 submit_selector。
        selector=item.get('selector')
        if not isinstance(selector,str) or not selector:
            raise ValueError('click_selector 需要明确 selector')
        session._ordinary()
        host=(urlsplit(session.page.url).hostname or '').lower()
        if not same(host,session.job['domain']):
            raise ValueError('click_selector 只允许当前任务域页面')
        loc=session.page.locator('css='+selector)
        if loc.count()!=1 or not loc.is_visible() or loc.is_disabled():
            raise ValueError('点击控件不是唯一可用可见控件: '+selector)
        meta=loc.evaluate("e=>[e.tagName,(e.getAttribute('role')||''),e.type||'']")
        tag=str(meta[0]).upper();role=str(meta[1]).upper();typ=str(meta[2]).lower()
        if tag not in ('BUTTON','A','INPUT','LABEL') and role not in ('BUTTON','LINK','OPTION'):
            raise ValueError('click_selector 只允许按钮、链接、label 或选项控件')
        label=(loc.inner_text(timeout=1200) or loc.get_attribute('value') or loc.get_attribute('aria-label') or '').strip()
        label=' '.join(label.split())
        deny=re.compile(r'(?i)(?:\b(?:pay|payment|checkout|purchase|buy|subscribe|upgrade|billing|credit\s*card|order|donate|login|log\s*in|sign\s*in|sign\s*up|register|logout|delete|remove|unsubscribe|revoke|disconnect|send\s+(?:email|message)|submit|publish|launch|finish|apply|post\s+now|confirm\s+submission|save\s+account)\b|支付|付款|购买|订阅|升级|结账|登录|注册|注销|删除|退订|提交|发布|发送)')
        if not label or deny.search(label):
            raise ValueError('click_selector 不用于空白/付款/账号/删除/最终提交类控件: '+label[:40])
        before=clean(session.page.url).split('?')[0]
        try:
            loc.click(timeout=4500)
        except Exception as ex:
            session.page.wait_for_timeout(1400)
            if clean(session.page.url).split('?')[0]!=before:
                hostnow=(urlsplit(session.page.url).hostname or '').lower()
                result={'state':'clicked','label':label[:50],'url':clean(session.page.url).split('?')[0]}
                if same(hostnow,session.job['domain']):result['fields']=session.fields()
                return result
            return {'state':'click_unconfirmed','label':label[:50],'detail':type(ex).__name__,'url':before}
        session.page.wait_for_timeout(1600)
        hostnow=(urlsplit(session.page.url).hostname or '').lower()
        result={'state':'clicked','label':label[:50],'url':clean(session.page.url).split('?')[0]}
        if same(hostnow,session.job['domain']):result['fields']=session.fields()
        return result
    if op=='category':
        return session.choose_category(item['selector'],item['option'])
    if op=='control_finish':
        # An unverified/abandoned observation must not inflate the resolution rate.
        return {'resolved':session.finish_category(item.get('method'))}
    if op=='fill_selectors':
        values=item.get('values')
        if not isinstance(values,dict) or not values:
            raise ValueError('values 必须是非空对象')
        ensure_form_started(session)
        for selector,value in values.items():
            if not isinstance(selector,str) or not isinstance(value,str):
                raise ValueError('选择器和值必须是文字')
            loc=session.page.locator('css='+selector)
            if loc.count()!=1 or not loc.is_visible():
                raise ValueError('选择器不是唯一可见字段: '+selector)
            if loc.get_attribute('type')=='password':
                raise ValueError('禁止通过通用填充命令填写密码')
            kind=loc.evaluate("e=>({tag:e.tagName,editable:!!e.isContentEditable})")
            if kind.get('editable'):
                loc.fill(value,timeout=3000)
                actual=' '.join((loc.evaluate("e=>(e.innerText||e.textContent||'')") or '').split())
                if actual!=' '.join(value.split()):
                    raise ValueError('富文本字段回读不一致: '+selector)
            elif kind.get('tag')=='SELECT':
                loc.select_option(label=value,timeout=3000)
                if loc.locator('option:checked').inner_text().strip()!=value:
                    raise ValueError('下拉字段回读不一致: '+selector)
            else:
                loc.fill(value,timeout=3000)
                if loc.input_value()!=value:
                    raise ValueError('字段回读不一致: '+selector)
        session.write({'Fields entered':'、'.join(values.keys()),'Exact result':'已填写并回读已核实表单字段','Evidence reference':session.evidence('字段回读完成','form')})
        return {'state':'filled','fields':list(values)}
    if op=='check_selector':
        selector=item.get('selector')
        if not isinstance(selector,str) or not selector:
            raise ValueError('缺少勾选控件选择器')
        ensure_form_started(session)
        loc=session.page.locator('css='+selector)
        if loc.count()!=1 or not loc.is_visible() or loc.is_disabled():
            raise ValueError('勾选控件不是唯一可用可见控件: '+selector)
        typ=(loc.get_attribute('type') or '').lower()
        if typ not in ('checkbox','radio'):
            raise ValueError('该控件不是复选框或单选框: '+selector)
        want=item.get('checked',True)
        if not isinstance(want,bool):
            raise ValueError('checked 必须为布尔值')
        loc.check(timeout=3000) if want else loc.uncheck(timeout=3000)
        if loc.is_checked()!=want:
            raise ValueError('勾选状态回读不一致: '+selector)
        return {'state':'checked','checked':want}
    if op=='upload_selector':
        selector=item.get('selector');path=item.get('path')
        if not isinstance(selector,str) or not selector or not isinstance(path,str):
            raise ValueError('上传需要 selector 与 path')
        ensure_form_started(session)
        file=Path(path).expanduser().resolve()
        if not file.is_file() or file.stat().st_size>20*1024*1024:
            raise ValueError('上传文件不存在或超过 20MB')
        loc=session.page.locator('css='+selector)
        if loc.count()!=1:
            raise ValueError('上传控件不是唯一控件: '+selector)
        if (loc.get_attribute('type') or '').lower()!='file':
            raise ValueError('该控件不是文件上传控件: '+selector)
        loc.set_input_files(str(file),timeout=8000)
        count=loc.evaluate('e=>e.files?e.files.length:0')
        # 有些上传组件异步接管后清空原生 input.files；此时必须结合页面预览/提示核实，不能仅据返回值断言失败或成功。
        return {'state':'uploaded' if count>=1 else 'upload_pending_confirmation','files':count,
                'next':'若 files=0，请只读核对页面缩略图、预览、文件名或“上传成功/Replace/Remove”提示；确认可见后再继续。'}
    if op=='submit_selector':
        selector=item.get('selector','button[type="submit"]')
        target=item.get('target',session.conf['pages'][0] if session.conf.get('pages') else session.conf['home'])
        button=session.page.locator('css='+selector)
        if button.count()!=1 or not button.is_visible():
            raise ValueError('提交按钮不是唯一可见控件')
        if not button.is_enabled():
            raise ValueError('提交按钮当前不可用（disabled），未调用最终提交，请先完成必填项/条款/验证')
        try:
            # 只做动作性预检（滚动、可见、稳定、可接收事件），不触发点击。
            button.click(trial=True,timeout=4500)
        except Exception as ex:
            raise ValueError('提交按钮动作性预检未通过，未调用最终提交：'+type(ex).__name__)
        # 允许站点自己的已核实后端函数（例如同站 JS 调用的 Supabase Function）计入业务请求；
        # 仅接受页面实际调用的明确 HTTPS URL，不接受通配符或第三方无关域。
        match_urls=item.get('match_urls') or []
        if not isinstance(match_urls,list) or len(match_urls)>4 or any(not isinstance(u,str) or not u.startswith('https://') or not urlsplit(u).hostname or urlsplit(u).username or urlsplit(u).password or '*' in u for u in match_urls):
            raise ValueError('match_urls 必须是至多4个明确的 https 后端函数 URL')
        allowed_endpoints=[u.split('?')[0].rstrip('/') for u in match_urls]
        def matches(req):
            if req.method.upper() not in ('POST','PUT','PATCH'):return False
            if req.method.upper()=='POST' and req.is_navigation_request():return True
            if session.job['domain'] in req.url:return True
            actual=req.url.split('?')[0].rstrip('/')
            return any(actual==u or actual.startswith(u+'/') for u in allowed_endpoints)
        result=session.send_form(target,button,matches)
        return result
    if op=='prepare':
        ensure_form_started(session)
        vals=material(session.card,item['values'])
        return session.prepare_playbook(vals,free_evidence=item.get('free_evidence'))
    if op=='send':
        return session.send_playbook()
    if op=='note':
        # 不能在这里合成提交回执、伪造次数或更换实际任务入口。
        fields=item['fields']
        allowed={'Status','Target URL','Duplicate check','Exact result','Evidence reference',
                 'Platform reuse','Barrier kind','Follow-up','Handover page','Fields entered',
                 'Prefill limitation','Direct-attempt authorization','Expected public','Free path evidence',
                 'Problem type','Steps attempted','Steps remaining','Current status','Can continue',
                 'Resume URL','Resolution owner','Last page readback'}
        if not set(fields)<=allowed:raise ValueError('请使用专用取证或只读核验入口')
        if fields.get('Status') not in (None,'form in progress','ineligible','paid-only','unavailable',
            'blocked — account or email policy','blocked — missing verified data','duplicate — no action'):
            raise ValueError('该状态需有独立的网站证据')
        if 'Evidence reference' not in fields and fields.get('Exact result'):
            fields['Evidence reference']=session.evidence(fields['Exact result'])
        if 'Free path evidence' in fields:
            proof=fields['Free path evidence']
            if not free_path_matches(session.page,proof):
                raise ValueError('免费依据须与本品牌当前页面可见内容匹配')
            fields['Free path evidence']=session.evidence('已核实原站免费入口。','free')
        if session.t.get('resolution_protocol')==2:
            validate_resolution(fields)
        session.write(fields)
        return {'saved':True}
    if op=='defer':return session.defer(item['kind'],item['reason'])
    if op=='desktop':
        result=session.defer_desktop(item['reason'])
        return result if isinstance(result,dict) else {'deferred':result,'retained':True}
    if op=='verification':
        result=session.verification(fields=item.get('fields',''),limitation=item.get('limitation',''),reason=item.get('reason',''))
        return result if isinstance(result,dict) else {'deferred':bool(result),'retained':True}
    if op=='av_result':return session.av_result(item.get('reason','recheck'))
    if op=='leave':
        session.leave()
        return {'saved':True}
    raise ValueError('未知操作')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('brand');p.add_argument('owner');p.add_argument('--batch',required=True)
    args=p.parse_args()
    record_start(args.batch,'session_cli')
    with BrandSession(args.brand,args.owner,args.batch) as session:
        for line in sys.stdin:
            try:
                item=json.loads(line)
                if item.get('op')=='quit':break
                result=perform(session,item)
            except PlaybookMismatch as ex:result={'ready':False,'differences':ex.differences}
            except (KeyError,ValueError) as ex:
                result={'error':scrub(str(ex)) if not isinstance(ex,KeyError) else '缺少必填命令字段'}
            except Exception as ex:
                result={'error':type(ex).__name__,'detail':scrub(str(ex)),'next':'核对当前页面和原次操作结果，勿盲目重试'}
            print(json.dumps(result,ensure_ascii=False),flush=True)
if __name__=='__main__':main()

"""向前台交接前，按原品牌和原文档修复普通产品字段。这里没有提交操作。"""
from hashlib import sha256
import re, time

import desktop_closing as close
from desktop_closing import check
import visual_queue as visual
import workflow as w
from budget import guard, now

# 不输出已填值，排除账号、身份、付款、验证与隐藏控件。
_METADATA = r"""el => ({
    type: el.type, id: el.id, name: el.name, tag: el.tagName, max: el.maxLength,
    required: !!el.required, enabled: !el.disabled && !el.readOnly,
    empty: !String(el.value || '').trim(), autocomplete:el.autocomplete,
    label: [...(el.labels||[])].map(x=>x.innerText).join(' ').slice(0,120),
    hint:[el.getAttribute('aria-label'),el.placeholder].filter(Boolean).join(' ').slice(0,120)
})"""
_PRIVATE = re.compile(r'captcha|verification|security|pass(word|code)?\b|otp|one.time|token|secret|address|'
                      r'login|sign.?in|credit|cc-|bank|cvc|cvv|card|billing|identity|phone|tel\b|email|'
                      r'验证码|账号|密码|手机|邮箱|支付|银行卡|身份',re.I)
_PRODUCT = re.compile(r'url|site|link|tool|product|category|tagline|name|title|description|intro|resource|'
                      r'feature|summary|about|category|logo|产品|名称|网址|网站|链接|分类|功能|描述|介绍|标题',re.I)

def ordinary(meta):
    desc=' '.join(str(meta.get(k) or '') for k in ('name','id','label','autocomplete','hint'))
    return (meta['tag'] in ('INPUT','TEXTAREA','SELECT') and meta['enabled'] and
            meta['type'] in ('text','textarea','select-one','url') and
            bool(_PRODUCT.search(desc)) and not _PRIVATE.search(desc))

def inspect_and_prepare(s,p,j,f,payload,hosts=()):
    guard()
    stamp,start=now(),time.monotonic()
    t=w.batch(s.c,j['batch'])
    check(w.round_mode(t) and t['current_stage']=='closing' and t['current_round']==j['round'],'不属于当前轮次收尾')
    check(set(payload)<= {'target','fields','free_evidence'},'仅支持补齐普通字段、目标与免费路径证据')
    check(not visual.desktop_reserved(),'设备正在交接')
    conf=t['brands'][j['brand']]
    close.validate(p,j['id'],f,conf,allow_missing=True)
    page=visual.original_page(s.browser,f,conf['profile'])
    check(page is not None,'未找到原品牌原页')
    def bound():
        guard()
        check(not (w.DATA/'desktop-control.json').exists() and visual.fields(p,j['id'])==f,'原页状态已变化')
        close.foreground(page,f,j['domain'])
    bound()
    fields=payload.get('fields',{})
    check(isinstance(fields,dict),'fields 必须是对象')
    verified=[conf['home'],*conf.get('pages',[])]
    target=payload.get('target',f.get('Target URL'))
    if target:
        check(target in verified and f.get('Target URL',target)==target,'目标不在启动卡内或试图替换原目标')
    if fields:check(target in verified,'先核对品牌目标')
    free=payload.get('free_evidence')
    if free is not None:
        from worker import free_path_matches
        check(free_path_matches(page,free),'未核实免费提示')
    plan=[]
    for css,value in fields.items():
        check(isinstance(css,str) and 0<len(css)<=192 and isinstance(value,str) and value.strip(),'字段映射无效')
        el=page.locator('css='+css)
        check(el.count()==1 and el.is_visible(),'只有唯一可见普通控件可修复')
        meta=el.evaluate(_METADATA,timeout=1250)
        check(ordinary(meta) and (meta['max'] is None or meta['max']<0 or len(value)<=meta['max']),'字段类型、内容或长度不合规')
        if meta['type']=='url' or re.match('https?://',value,re.I):
            check(value==target,'网址只能使用已核实的本品牌目标')
        check(meta['empty'] or meta['type']=='select-one' or el.input_value()==value,'原值冲突，未覆盖')
        plan.append((el,meta,value))
    for el,meta,value in plan:
        bound()
        check(el.is_visible() and el.evaluate(_METADATA,timeout=1250)==meta,'字段已改变')
        if meta['type']=='select-one':
            el.select_option(label=value,timeout=2500)
            check(el.locator('option:checked').inner_text().strip()==value,'选项回读失败')
        elif meta['empty']:
            el.fill(value,timeout=2500)
            check(el.input_value()==value,'原字段回读不一致')
    bound()
    ready=bool(target and close.current_target(page,target,hosts))
    if payload:
        check(ready,'网页实际目标与启动卡不一致')
        with w.record_lock(p):
            raw,site=w.find_site(p,j['id'])
            check(site['fields']==f,'接管前记录已变化')
            changes={'Target URL':target,'Closing started at':f.get('Closing started at') or stamp,
                     'Closing preparation seconds':str(round(float(f.get('Closing preparation seconds') or 0)+time.monotonic()-start,2)),
                     'Closing prepared':now(),'Last checked':now()}
            if free:changes['Free path evidence']='visible / '+sha256(free.encode()).hexdigest()[:16]
            if plan:changes['Fields entered']=f.get('Fields entered') or '已回读普通产品字段'
            guard()
            w.save_site(p,raw,site,changes)
    fields_out=[]
    for el in page.locator('form input,form select,form textarea').all()[:80]:
        if not el.is_visible():continue
        meta=el.evaluate(_METADATA,timeout=1100)
        if ordinary(meta):
            fields_out.append({k:meta[k] for k in ('tag','type','required','empty','max')} |
                              {k:v for k in ('name','id') if re.fullmatch('[A-Za-z_][A-Za-z0-9_-]{0,48}',v:=meta.get(k,''))})
    return dict(state='prepared' if ready else 'needs_preparation',id=j['id'],round=j['round'],
                target_verified=ready,fields=fields_out,updated=len(plan))

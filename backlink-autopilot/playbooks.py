"""三个站点公开表单的字段与按钮。资料由调用者在内存中提供。"""
from urllib.parse import urlsplit
import re

BOOKS={
 'allaipedia.com':{
  'path':'/submit','button':'Submit for review',
  'fields':{'contact_name':'[name="name"],#name','email':'[name="email"],#email',
   'tool_name':'[name="toolName"],#toolName','website':'[name="websiteUrl"],#websiteUrl',
   'category':'[name="category"],#category','description':'[name="description"],#description'}},
 'aitoolsclub.com':{
  'path':'/submit','button':'Send request',
  'fields':{'tool_name':'#tool_name','website':'#website','email':'#email','note':'#note'}},
 'aitoolsdive.com':{
  'path':'/submit-a-tool','button':'Submit Message',
  'fields':{'tool_name':'[name="name"],#name,[placeholder="Enter Website Name"]',
   'email':'[name="email"],#email,[placeholder="Enter your Email"]',
   'website':'[name="url"],#url,[placeholder="Enter Website\'s url"]',
   'short_description':'[name="short_description"],#short_description,[placeholder="Enter Product\'s Description"]',
   'pricing_model':'[name="pricing_model"],#pricing_model',
   'tags':'[name="tags"],#tags,[placeholder="Enter Tags"]',
   'description':'[name="description"],#description,[placeholder="Enter Product\'s Detailed Description"]'}},
}

class PlaybookMismatch(ValueError):
    def __init__(self,differences):
        self.differences=list(differences)
        super().__init__('；'.join(self.differences))

def book_for(url):
    u=urlsplit(url)
    host=(u.hostname or '').removeprefix('www.')
    book=BOOKS.get(host)
    if u.scheme!='https' or not book or u.path.rstrip('/')!=book['path']:
        raise PlaybookMismatch(['站点或表单入口与已核实经验不同'])
    return host,book

def visible(loc):
    return [e for e in loc.all() if e.is_visible()]

def fee_differences(page):
    text=page.locator('body').inner_text(timeout=2000)
    # 产品定价选项与目录收录费用分别判断。
    text=re.sub(r'(?i)\b(?:no|without|zero)\s+(?:a\s+)?(?:submission|listing|review)\s+fees?\b','',text)
    patterns=[
      r'\b(?:submission|listing|review)\s+fee\s*(?:is|required|of|:|\$)',
      r'\b(?:pay(?:ment)? required|payment is required|proceed to checkout|pay to (?:submit|list)|paid submission only)\b',
      r'(?:提交|收录|审核)(?:需要付费|费用为|收费|须付款)',
    ]
    if any(re.search(p,text,re.I) for p in patterns):return ['页面出现提交或收录收费条件']
    return []

def inspect(page,values):
    host,book=book_for(page.url)
    dif=[]
    buttons=visible(page.get_by_role('button',name=re.compile('^'+re.escape(book['button'])+'$',re.I)))
    if len(buttons)!=1:return host,book,{},None,['提交按钮未唯一出现']
    button=buttons[0]
    dest=button.evaluate("e=>(e.getAttribute('formaction')?e.formAction:e.form?.action)||location.href")
    try:
        u=urlsplit(dest)
        if u.scheme!='https' or (u.hostname or '').removeprefix('www.')!=host or u.username or u.password:
            dif.append('提交地址不属于本站或未使用安全连接')
        if re.search(r'(?i)(?:^|/)(?:placeholder|your[-_]?form[-_]?id|replace[-_]?me)(?:/|$)',u.path):
            dif.append('提交地址为占位符')
    except ValueError:dif.append('提交地址格式有误')
    mapped={}
    for key,selector in book['fields'].items():
        els=visible(page.locator(selector))
        if len(els)!=1:
            dif.append('字段未唯一出现：'+key);continue
        el=els[0]
        typ=el.evaluate('e=>e.type')
        if not el.evaluate('(e,b)=>!b.form || e.form===b.form',button.element_handle()):
            dif.append('字段不属于当前提交表单：'+key);continue
        if typ in ('password','file','hidden','submit','checkbox','radio') or not el.is_editable():
            dif.append('字段控件类型已变化：'+key);continue
        if not isinstance(values.get(key),str) or not values[key].strip():
            dif.append('缺少字段资料：'+key);continue
        mapped[key]=el
    # 表单所属范围内新增必填项必须显式处理。
    all_controls=page.locator('input[required],textarea[required],select[required]').all()
    selectors=list(book['fields'].values())
    for el in all_controls:
        if not el.is_visible():continue
        # 只检查提交按钮所属表单。无表单时检查页面可见必填控件。
        if not el.evaluate('(e, b)=> !b.form || e.form===b.form',button.element_handle()):continue
        if not el.evaluate('(e,ss)=>ss.some(s=>e.matches(s))',selectors):
            dif.append('出现未处理的必填控件');break
    dif.extend(fee_differences(page))
    return host,book,mapped,button,list(dict.fromkeys(dif))

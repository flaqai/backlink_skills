"""从公开页面的表单和相邻说明提取证据。缺证据时标明未核实。"""
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

VOID = set('area base br col embed hr img input link meta param source track wbr'.split())
HIDDEN = set('script style noscript template svg'.split())
AUX = set('nav footer aside'.split())
AUX_CLASS = re.compile(r'\b(?:related|sidebar|sponsored|advertisement|recommendations|other-tools|similar)\b', re.I)
PRODUCT = re.compile(r'\b(?:tool|product|app(?:lication)?|website|site|startup|software|project|business|listing|directory|url)\b|工具|产品|网站|项目|收录|目录', re.I)
SUBMIT = re.compile(r'\b(?:submit|add|list|suggest|recommend|publish|get listed|submission|listing)\b|提交|收录|推荐|添加|掲載', re.I)
FREE = re.compile(r'\b(?:free (?:basic )?(?:(?:tool|product|website|site|app) )?(?:listing|submission|submissions|listing submission)|(?:submit|list|listing|submission|publish|publish your (?:tool|product|site))\b.{0,45}\b(?:for free|at no (?:cost|charge)|is free)|no (?:fee|charge|payment) (?:to|for) (?:submit|list|submission|listing))\b|免费(?:提交|收录|投稿|上架)|(?:提交|收录|投稿|上架).{0,8}免费', re.I)
PAID = re.compile(r'\b(?:only paid (?:listings?|submissions?)|paid (?:listings?|submissions?) only|no free (?:listing|submission)|(?:payment|a fee|payment of .{1,16}) (?:is )?required (?:to|for) (?:submit|submission|list|listing|publish)|(?:must|have to) pay (?:to|for) (?:submit|submission|list|listing|publish)|pay once to (?:submit|publish|list)|pay \$\s*[1-9]\d*(?:\.\d+)? to (?:submit|publish|list))\b|(?:必须付费|仅支持付费|不提供免费)(?:提交|收录|投稿|发布)?', re.I)
BACKLINK = re.compile(r'\b(?:must|need to|required to|have to)\b.{0,65}\b(?:link back|backlink|link to (?:us|our)|add (?:our|a) (?:link|badge))\b|\b(?:backlink|link back|reciprocal link|our badge)\b.{0,28}\b(?:required|mandatory|must be added)\b|必须.{0,18}(?:回链|反链|友链|链接到本站)', re.I)
AFFILIATE = re.compile(r'\b(?:affiliate|referral partner)\b|联盟|推广计划', re.I)
NEGATIVE = re.compile(r'\b(?:not required|not mandatory|no need|not necessary|optional|if you (?:want|wish)|may (?:add|join)|recommended|recommend that|not need|without (?:a |any )?backlink)\b|无需|不必|不要求|可选|建议', re.I)
TEXT_ONLY = re.compile(r'\b(?:text.only (?:listings?|submissions?)|(?:listings?|submissions?) (?:are |must be |must contain )?text.only|(?:links?|urls?) (?:are |will be )?(?:not (?:allowed|accepted|included)|prohibited)|no (?:outbound|website|external) links? (?:allowed|accepted|included))\b|仅限纯文本|不允许(?:外链|网址链接)', re.I)
ARTICLE = re.compile(r'\b(?:must (?:write|submit|provide|include)|required to (?:write|submit|provide)|minimum|at least)\b.{0,80}\b(?:article|guest post|blog post|words?)\b|\b(?:article|guest post|blog post)\b.{0,65}\b(?:required|minimum|at least)\b|必须.{0,15}(?:撰写|提交).{0,12}(?:长文|文章)', re.I)
OPTIONAL_PRICE = re.compile(r'\b(?:optional|upgrade|premium|featured|expedite|fast.track|priority|faster|additional|starting at)\b|可选|升级|加急', re.I)

def safe_text(s, n=240):
    s=' '.join(str(s or '').split())
    s=re.sub(r'[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}', '[邮箱]', s)
    s=re.sub(r'https?://\S+', '[链接]', s)
    return s[:n]

class Node:
    def __init__(self, tag='', attrs=(), parent=None):
        self.tag=tag; self.a=dict(attrs); self.parent=parent; self.children=[]
    def ancestors(self):
        n=self.parent
        while n:
            yield n
            n=n.parent
    def text(self, limit=1200):
        parts=[]; size=0; todo=list(reversed(self.children))
        while todo and size<limit:
            v=todo.pop()
            if isinstance(v,str):
                parts.append(v[:limit-size]);size+=len(v)+1
            else:todo.extend(reversed(v.children))
        return ' '.join(parts)

class Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root=Node(); self.stack=[self.root]; self.nodes=[]; self.skip=0
    def handle_starttag(self, tag, attrs):
        a=dict(attrs); hidden=(tag in HIDDEN or 'hidden' in a or a.get('aria-hidden')=='true'
                              or bool(re.search(r'display\s*:\s*none|visibility\s*:\s*hidden',a.get('style') or '',re.I)))
        n=Node(tag,attrs,self.stack[-1])
        if not self.skip and not hidden:
            self.stack[-1].children.append(n);self.nodes.append(n)
        if tag not in VOID:
            self.stack.append(n)
            if self.skip or hidden:self.skip+=1; n.skipped=True
    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag,attrs)
        if tag not in VOID:self.handle_endtag(tag)
    def handle_endtag(self,tag):
        i=len(self.stack)-1
        while i>0 and self.stack[i].tag!=tag:i-=1
        if not i:return
        for n in self.stack[i:]:
            if getattr(n,'skipped',False):self.skip=max(0,self.skip-1)
        del self.stack[i:]
    def handle_data(self,data):
        if not self.skip and data.strip():self.stack[-1].children.append(data)

def auxiliary(n):
    return any(x.tag in AUX or AUX_CLASS.search((x.a.get('class') or '')+' '+(x.a.get('id') or ''))
               for x in (n,*n.ancestors()))

def label(n):
    return safe_text(' '.join(str(v or '') for v in
        (n.a.get('aria-label'), n.a.get('title'), n.text(160), n.a.get('value') if n.tag=='input' and n.a.get('type')=='submit' else '')),200)

def action_kind(action, url):
    a=(action or '').strip()
    if not a:return 'same_page'
    if a.startswith(('#','javascript:')) or re.search(r'(?:placeholder|example\.com|your[-_]?endpoint|^/submit-here)',a,re.I):return 'placeholder'
    u=urlsplit(urljoin(url,a))
    if u.scheme not in ('http','https') or not u.hostname:return 'placeholder'
    return 'same_page' if u.hostname==urlsplit(url).hostname and u.path==urlsplit(url).path else ('external' if u.hostname!=urlsplit(url).hostname else 'url')

def route_path(href):
    # 证据无需保存查询参数、邮箱或会话信息。
    try:
        u=urlsplit(href)
        if u.scheme and u.scheme not in ('http','https'):return ''
        if u.username or u.password:return ''
        return urlunsplit((u.scheme,u.hostname or '',u.path,'',''))[:300]
    except ValueError:return ''

def access_from(s):
    found=[]
    for k,p in (
        ('google',r'(?:sign.?in|log.?in|continue|connect|register|login).{0,22}google|google.{0,16}(?:sign.?in|login|account)'),
        ('email_link',r'(?:magic|sign.?in|login|log.?in|access|verification) (?:email )?link|(?:email|send).{0,18}(?:login|sign.?in|magic) link|通过邮件链接'),
        ('password',r'\b(?:password|sign.?in with (?:email|password)|log.?in with (?:email|password))\b|密码'),
        ('register',r'\b(?:sign.?up|register|create (?:an? )?account|registration)\b|注册'),
        ('guest',r'\b(?:continue as guest|guest submission|submit as guest|no (?:account|login) (?:is )?required)\b|访客提交|无需登录'),
    ):
        if re.search(p,s,re.I):found.append(k)
    return found

def inspect_html(html, url):
    doc=Document();doc.feed(html)
    nodes=doc.nodes
    ids={}
    for n in nodes:
        if n.tag=='label' and n.a.get('for'):
            ids[n.a['for']]=safe_text(n.text(180),180)
    forms=[]; routes=[]; statements=[]; access=set(); nav_access=set()
    for n in nodes:
        if auxiliary(n):
            if n.tag=='a' and any(p.tag=='nav' for p in n.ancestors()):
                nav_access.update(access_from(label(n)))
            continue
        if n.tag=='form':
            field=[]; buttons=[]
            # 只看属于这个表单的控件，避免串入别的表单。
            todo=list(n.children)
            while todo:
                v=todo.pop()
                if isinstance(v,str):continue
                if v.tag=='button' or (v.tag=='input' and v.a.get('type')=='submit'):
                    buttons.append(safe_text(label(v),100))
                if v.tag in ('input','select','textarea'):
                    a=v.a;typ=(a.get('type') or (v.tag if v.tag in ('textarea','select') else 'text')).lower()
                    if typ in ('hidden','submit','button','reset','image'):continue
                    wrap=next((p.text(150) for p in v.ancestors() if p.tag=='label'),'')
                    desc=safe_text(' '.join(str(x or '') for x in
                        (ids.get(a.get('id')),wrap,a.get('aria-label'),a.get('placeholder'),a.get('name'))),180)
                    field.append({'label':desc,'type':typ,'required':'required' in a or a.get('aria-required')=='true'})
                todo.extend(v.children)
            text=safe_text(n.text(2600),2600)
            parent=n.parent
            # 只合并包含该表单的短说明区，不把全站导航与广告当作表单条件。
            if parent and parent.tag in ('div','section','article','main') and len(parent.text(3601))<=3600:
                context=parent.text(3600)
            else:context=text
            labels=' '.join(f['label'].replace('_',' ').replace('-',' ') for f in field)
            login=any(f['type']=='password' for f in field)
            named_product=re.search(r'\b(?:tool|product|app|project|business|startup|software|listing|directory)\b|工具|产品|项目|目录|收录',labels+' '+context,re.I)
            site_submit=PRODUCT.search(labels+' '+context) and SUBMIT.search(context)
            product=bool((named_product or site_submit) and
                         (re.search(r'\b(?:url|website|domain|homepage|link)\b|网址|网站',labels,re.I)
                          or re.search(r'\b(?:tool|product|app|project) (?:name|description)\b|产品名称|工具名称',labels,re.I))) and not login
            acts=access_from(text)
            if login and 'password' not in acts:acts.append('password')
            forms.append({'buttons':buttons[:16],'product':product,'action':action_kind(n.a.get('action'),url),
                          'invalid_target':bool(re.search(r'(?i)(?:^|/)(?:placeholder|your[-_]?form[-_]?id|replace[-_]?me|your[-_]?endpoint)(?:[/?#]|$)',n.a.get('action') or '')),
                          'fields':field[:45], 'context':safe_text(context,3600),'access':acts})
        if n.tag in ('a','button','input'):
            if n.tag=='input' and (n.a.get('type') or '').lower() not in ('submit','button'):continue
            name=label(n); href=n.a.get('href') or ''
            if not name:continue
            if SUBMIT.search(name) or access_from(name):
                p=n.parent
                ctx=name
                if p and p.tag in ('p','li','label','button','div','section') and len(p.text(401))<=400:
                    ctx=p.text(400)
                routes.append({'label':name,'href':route_path(href), 'context':safe_text(ctx,400)})
        if n.tag in ('p','li','label','legend','h1','h2','h3','h4'):
            s=safe_text(n.text(500),500)
            if s and any(p.search(s) for p in (FREE,PAID,BACKLINK,AFFILIATE,TEXT_ONLY,ARTICLE)):
                statements.append(s)
    product_forms=[f for f in forms if f['product']]
    relevant=product_forms if product_forms else forms
    for f in relevant:access.update(f['access'])
    for route in routes:
        if SUBMIT.search(route['label']) or not product_forms:
            access.update(access_from(route['label']))
    if product_forms:
        if 'guest' not in access and not access.intersection({'google','email_link','password','register'}):
            access.add('open')
    elif not access:
        access.update(nav_access)
    if not access:access.add('unknown')
    return {'version':1,'forms':forms[:12], 'routes':routes[:25],
            'statements':list(dict.fromkeys(statements))[:35], 'access':sorted(access)}

def sentences(s):
    return [x.strip() for x in re.split(r'(?<=[.!?。！？;；])\s+|[\n\r]+',s) if x.strip()]

def evaluate(screen):
    forms=screen.get('forms') or []
    for f in forms:
        if f.get('product') and f.get('invalid_target') and not any(x.get('product') and not x.get('invalid_target') for x in forms):
            return 'exclude','收件地址尚未配置',screen.get('access',[]),'表单提交地址含占位标识'

    good=[f for f in forms if f.get('product') and f.get('action')!='placeholder']
    access=screen.get('access') or ['unknown']
    texts=list(screen.get('statements') or [])
    for f in forms:
        if f.get('product'):
            texts.extend(sentences(f.get('context','')))
            for field in f.get('fields',[]):
                if field.get('required') and AFFILIATE.search(field.get('label','')):
                    return 'exclude','提交表单必填联盟信息',access,safe_text(field['label'])
                if field.get('required') and re.search(r'\b(?:backlink|reciprocal link|link to our (?:site|website)|our badge url)\b|回链地址|反链地址',field.get('label',''),re.I):
                    return 'exclude','提交要求强制回链',access,safe_text(field['label'])
                if field.get('required') and field.get('type')=='textarea' and re.search(r'\b(?:article|guest post|blog post)\b|文章正文',field.get('label',''),re.I):
                    return 'exclude','提交要求撰写文章',access,safe_text(field['label'])
    texts.extend(r.get('context','') for r in screen.get('routes',[]) if SUBMIT.search(r.get('label','')))
    found_free=[]; found_hard=[]
    payment_button=re.compile(r'(?i)continue to payment|proceed to checkout|pay (?:and|to) (?:submit|list)|^pay(?: now| [€$£])|前往支付|继续付款|确认支付')
    relevant=[name for f in good for name in f.get('buttons',[]) if name and (SUBMIT.search(name) or payment_button.search(name))]
    if relevant and all(payment_button.search(name) for name in relevant):
        found_hard.append(('提交必须付费',relevant[0]))
    for text in texts:
        for s in sentences(text):
            if FREE.search(s) and not re.search(r'\b(?:no free (?:listing|submission)|not free|free (?:listing|submission) (?:is )?(?:unavailable|disabled|not available))\b|不提供免费',s,re.I):
                found_free.append(s)
            if NEGATIVE.search(s):continue
            if re.search(r'(?i)(?:submission|listing) fee(?: is| of|:)?\s*[$€£]\s*[1-9]|\bpay to (submit|list)\b',s) and not OPTIONAL_PRICE.search(s):
                found_hard.append(('提交必须付费',s))
            if re.search(r'(?i)(?:submit|write|send|provide).{0,60}\b(?:[1-9]\d{3}|\d,\d{3})(?:[-– ]+[\d,]+)?[- ]*words?\s+(?:article|review|post)',s):
                found_hard.append(('提交要求撰写文章',s))
            if re.search(r'(?i)free (?:plan|listing|tier).{0,65}(?:no (?:clickable |outbound )?links?|without (?:a )?(?:clickable |outbound )?links?|text.only)|免费.{0,26}(?:无可点击|不含外链|只有文字)',s):
                found_hard.append(('免费收录不含可点击外链',s))
            if re.search(r'(?i)^(?:continue to payment|pay and submit|proceed to checkout)$',s.strip()) or re.search(r'(?i)(?:one.time payment|payment required).{0,50}(?:for (?:every |each )?submission|at final submission)',s):
                found_hard.append(('提交必须付费',s))
            if PAID.search(s) and not OPTIONAL_PRICE.search(s):found_hard.append(('提交必须付费',s))
            if BACKLINK.search(s):found_hard.append(('提交要求强制回链',s))
            if TEXT_ONLY.search(s) and not re.search(r'\b(?:descriptions?|comments?|bios?|spam)\b',s,re.I):
                found_hard.append(('只接收无链接的文字条目',s))
            if ARTICLE.search(s) and re.search(r'\b(?:article|guest post|blog post)\b|长文|文章',s,re.I):
                found_hard.append(('提交要求撰写文章',s))
            if AFFILIATE.search(s) and re.search(r'\b(?:must|required|mandatory|need to|(?:ask|require) (?:every|all|each) tools?)\b|必须',s,re.I):
                found_hard.append(('提交要求加入联盟',s))
    if found_hard:
        why,ev=found_hard[0]
        if found_free and why=='提交必须付费':
            return 'review','免费与付费说明冲突，需核对具体提交档位',access,safe_text(ev)
        return 'exclude',why,access,safe_text(ev)
    if good and found_free:
        return 'candidate','发现产品表单及明确免费提交说明',access,safe_text(found_free[0])
    if any(f.get('product') and f.get('action')=='placeholder' for f in forms):
        return 'review','表单提交地址为占位内容，需核对',access,'表单 action 为占位内容'
    if good:return 'review','发现产品表单，提交费用尚未明确',access,''
    return 'review','尚未确认可用的产品提交表单',access,''

def legacy_screen(record):
    # 旧记录只保存截断摘要，不能把全页关键词当作表单证据。
    s=record.get('excerpt') or ''
    fields=record.get('fields') or []
    labels=' '.join(str(x) for x in fields)
    product=bool(re.search(r'\b(?:url|website|domain|homepage|tool name|product name)\b|网址|网站',labels,re.I))
    # 旧摘要缺少表单作用域，仅用于显式条件和保守判断。
    return {'forms':[{'product':product,'action':'url','fields':[],'context':''}] if product else [],
            'routes':[], 'statements':sentences(s), 'access':access_from(s) or ['unknown']}

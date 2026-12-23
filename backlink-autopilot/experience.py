"""跨品牌仅携带站点公开字段和步骤。与个人信息、提交内容和收件证明分开。"""
from workflow import *
NOTES={
 'artaitools.com':'登录后进入产品表单。提交后到 Dashboard 的 Submissions 核对产品名称与 pending 状态。只返回后台首页不足以证明收件。',
 'allaipedia.com': '免费表单。联系人、邮箱、工具名、网址、类别、推荐理由。视频工具选 Video Tools。按钮 Submit for review。提交后在原页读取新增提示。',
 'aitoolsclub.com':'免费推荐入口。可见字段 #tool_name、#website、#email、#note，按钮 Send request。表单内不可见的 company_website 留空。提交后在原页读取确认。',
 'aitoolsdive.com':'免费工具申请。名称、邮箱、网址、短描述、定价模式、标签、详细描述。产品定价和收录费用分别判断。提交后先等跳转结束，再查看表单上方新增的收件提示。'
}
def public_entry(url):
    a=urlsplit(clean(url))
    if not a.hostname or a.username or a.password:return ''
    return urlunsplit((a.scheme,a.hostname,a.path,'',''))

def for_second_round(b,domain):
    """只返回原站通用操作。复用不传第一品牌的账户、目标、回执和页面身份。"""
    for hint in read(DATA/b/'站点操作经验.json',[]) or ():
        if hint.get('platform')!=domain:continue
        return {key:hint[key] for key in ('platform','available_fields','notes','observed','route_verified') if key in hint}
    return {}

def shared(c,t):
    guard();sync(c,t,True);ds=results();out=[]
    for j in rows(c,t['id']):
        if j['round']!=1 or j['status'] not in POSITIVE|{'duplicate','ineligible'} or j.get('reuse') not in ('yes','brand'):continue
        r=ds.get(j['domain'],{})
        controls=list(dict.fromkeys(v for v in r.get('fields',[]) if re.fullmatch('[a-zA-Z][a-zA-Z_0-9-]{0,39}',v) and not re.search('pass|secret|token|captcha|csrf|session|nonce',v,re.I)))
        out.append(dict(platform=j['domain'],url=public_entry(j['entry']),observed=now()[:10],route_verified=j.get('reuse')=='yes',available_fields=controls,notes=NOTES.get(j['domain'],'请直接核对当前页面的免费入口。')))
    atomic(DATA/t['id']/'站点操作经验.json',out);return out
if __name__=='__main__':
    c=db();print('可复用的公开入口',len(shared(c,batch(c))))

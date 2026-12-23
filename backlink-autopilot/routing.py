"""按品牌和本站的实际可用路径派单。这里的能力标记只决定优先级，不代表授权。"""
from collections import Counter

def suitability(conf, site):
    caps = conf.get('capabilities', {})
    access = set(site.get('access') or ['unknown'])
    host = site['domain']
    if conf.get('available') is False or host in conf.get('excluded_domains', ()):
        return -1, '本批不可用'
    if host in conf.get('session_domains', ()):
        return 6, '本站已有已核实的品牌会话'
    if 'open' in access or 'guest' in access:
        return 3, '可直接填写或走访客入口'
    if 'google' in access and caps.get('google'):
        return 5, '卡片有 Google 登录身份'
    if 'email_link' in access and caps.get('email_link'):
        return 5, '有登录邮箱可接收本站链接'
    if 'password' in access and host in conf.get('credential_domains', ()):
        return 5, '已确认有本站凭据'
    if 'register' in access and caps.get('register'):
        return 4, '卡片有本品牌注册资料可核对'
    if access.intersection({'google','email_link','password','register'}):
        return 0, '登录条件待核对，先查本品牌会话'
    return 2, '入口需现场核对'

def grade(conf, site):
    tier, reason = suitability(conf, site)
    if tier < 0:
        return tier, reason
    # 垂直行业优先。通用平台仍可在多个品牌之间均衡。
    if set(conf.get('categories', ())) & set(site.get('categories', ())):
        return tier + 10, '产品类别匹配，' + reason
    return tier, reason

def assign(brands, sites):
    """先排唯一或受限任务，再分通用平台；返回值与原始清单同序。"""
    plans = []
    for i, site in enumerate(sites):
        fit = site.get('fit', list(brands))
        if not fit or not set(fit) <= set(brands):
            raise ValueError('没有可匹配的品牌或品牌未登记')
        routes = {name: grade(brands[name], site) for name in brands if name in fit}
        routes = {k:v for k,v in routes.items() if v[0] >= 0}
        if not routes:
            raise ValueError('没有本批可用品牌')
        best = max(a[0] for a in routes.values())
        preferred = [k for k in routes if routes[k][0] == best]
        plans.append((len(preferred), i, preferred, routes))
    counts = Counter()
    result = [None] * len(sites)
    for _, i, eligible, routes in sorted(plans):
        name = min(eligible, key=lambda k:counts[k])
        counts[name] += 1
        reason = routes[name][1]
        if len(eligible) > 1:
            reason += '，按当前任务量均分'
        result[i] = (name, reason)
    return result

def fallback_allowed(j):
    """只有品牌特有的、尚未发生对外动作的障碍可进入一次替补。"""
    if j.get('reuse') != 'brand' or j.get('status') not in ('blocked', 'ineligible'):
        return False
    if j.get('original') not in ('blocked — account or email policy', 'blocked — missing verified data','ineligible'):
        return False
    if any(j.get(k) for k in ('attempts','registration','login','observation','submission_run','pending_action','native_receipt','verification_pending')):
        return False
    if j.get('dedup') in ('duplicate confirmed','user-confirmed duplicate'):
        return False
    if j.get('barrier') not in ('brand-fit', 'brand-login', 'brand-data'):
        return False
    import re
    return not re.search(r'审批|拒绝|付费|互链|验证码|安全验证|禁止|未授权|限流|结果不明|payment|denied|captcha',j['reason'],re.I)

def alternatives(j,site,brands,seen,load):
    remaining = [k for k in site['fit'] if (site['domain'],k) not in seen and grade(brands[k], site)[0]>=0]
    if fallback_allowed(j):
        if any((site['domain'], k) in seen for k in brands if k != j['brand']):
            return []
        if j.get('barrier')=='brand-login':
            remaining=[k for k in remaining if suitability(brands[k],site)[0]>=4]
        if not remaining:return []
        return [max(remaining,key=lambda k:(grade(brands[k],site)[0],-load[k]))]
    # 一站已经验证可用，可复用于其余合适品牌；另一个品牌的账号与投递证据不复制。
    if j.get('status') in {'accepted','pending','scheduled','published','duplicate'} and j.get('reuse')=='yes':
        return remaining
    return []

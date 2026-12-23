"""站内去重辅助。生成固定查询集，只认明确更新的结果和实际出站网址。"""
from urllib.parse import urlsplit
from workflow import clean,match_target

def queries(brand,home,target,title='',aliases=()):
    if not clean(home) or not clean(target):raise ValueError('查询网址无效')
    forms=[brand,home.rstrip('/'),home.rstrip('/')+'/',urlsplit(home).hostname.removeprefix('www.')]
    if target.rstrip('/')!=home.rstrip('/'):forms.extend((target.rstrip('/'),target.rstrip('/')+'/'))
    forms.extend([title,*aliases])
    return list(dict.fromkeys(s.strip() for s in forms if isinstance(s,str) and s.strip()))

def read_result(container,home,target):
    """只读站内搜索结果的可见链接，保留精确命中和同域其他路径，标题只作线索。"""
    if container.count()!=1 or not container.is_visible():
        return {'state':'inconclusive','reason':'结果区域不唯一或尚未显示'}
    data=container.evaluate("""e=>[...e.querySelectorAll('a[href]')].filter(a=>a.getClientRects().length)
                        .map(a=>a.href).slice(0,80)""")
    exact=[];related=[]
    for u in data:
        dest=clean(u)
        if not dest:continue
        if match_target(target,dest):exact.append(dest.split('?')[0])
        elif urlsplit(home).hostname.removeprefix('www.')==urlsplit(dest).hostname.removeprefix('www.'):
            related.append(dest.split('?')[0])
    return {'state':'matched-outbound' if exact else 'inconclusive','exact':list(dict.fromkeys(exact)),
            'same_domain':list(dict.fromkeys(related)),'link_count':len(data)}

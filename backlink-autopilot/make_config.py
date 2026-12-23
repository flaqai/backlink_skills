"""从指定品牌卡提取非敏感字段。不会打开浏览器、注册、发信或提交。"""
import argparse,re,math,sys
from brand_card import load_card,capabilities
from pathlib import Path
from budget import DATA,atomic
from control import CARDS
import av_scope
from discover import clean
def config_item(name,profile=None):
    if not re.fullmatch(r'[a-zA-Z0-9_-]+',name):raise ValueError('品牌别名不合法')
    matches=[p for p in CARDS.glob('*.md') if p.name.casefold()==(name+'启动卡_优化版.md').casefold()]
    if len(matches)!=1:raise ValueError(name+' 缺少唯一可用的优化启动卡')
    path=matches[0]
    card=load_card(path)
    lines=card.lines
    def urls(prefix):
        return list(dict.fromkeys(clean(url) for x in lines if x.startswith(prefix) for url in re.findall('https?://[A-Za-z0-9_./%-]+',x) if clean(url)))
    homes=urls('官网首页');pages=urls('产品子页') or urls('候选子页')
    num=next((m[1] for x in lines if x.startswith('品牌浏览器') and (m:=re.search(r'BitBrowser\s*(\d+)',x,re.I))),None)
    if not profile:profile=num
    if num and int(num)!=int(profile):raise ValueError(name+' 编号与卡片不一致')
    if len(homes)!=1 or not profile:raise ValueError(name+' 的官网或指定浏览器编号需核对')
    limit=1 if any('默认一次提交' in x for x in lines) else 4
    return dict(profile=int(profile),home=homes[0],pages=pages,card=path.name,form_limit=limit,capabilities=capabilities(card))
def credit_config(threshold=None):
    if threshold is None:return dict(mode='observe',threshold=None)
    if isinstance(threshold,bool) or not math.isfinite(threshold) or threshold<0:
        raise ValueError('额度停止线必须是非负有限数字')
    return dict(mode='limit',threshold=threshold)
def main():
    p=argparse.ArgumentParser()
    p.add_argument('--batch',required=True);p.add_argument('--target',type=int,required=True)
    p.add_argument('--brands',nargs='+',required=True);p.add_argument('--authorization',required=True)
    limit=p.add_mutually_exclusive_group()
    limit.add_argument('--observe-only',action='store_true',help='只记录余额，不设停止线（新批次默认）')
    limit.add_argument('--credit-threshold',type=float,help='明确指定本批额度停止线')
    verification=p.add_mutually_exclusive_group()
    verification.add_argument('--verification-test',action='store_true',help='仅限指定的验证实测，禁止提交、注册和发信')
    verification.add_argument('--no-verification-ui',dest='verification_ui',action='store_false',help='本批仅观察，不操作验证')
    verification.set_defaults(verification_ui=None)
    verification.add_argument('--verification-ui',action='store_true',default=None,help='本批已明确允许使用原站可见验证控件，工具原生审批仍生效')
    p.add_argument('--verification-mode',choices=('default','av_first','av_then_skydive'),default=None,
                   help='本批验证策略，默认保持普通流程')
    p.add_argument('--web-search',action='store_true',help='本批候选只使用公开网络搜索核验记录，不导入旧 Semrush 原表')
    a=p.parse_args()
    if not re.fullmatch('[a-zA-Z0-9_-]{1,60}',a.batch) or a.target<1:raise ValueError('无效批次或目标')
    target=DATA/(a.batch+'.json')
    if target.exists() or (DATA/a.batch).exists():raise ValueError('已有同名任务，请从原记录继续')
    brands={}
    for pair in a.brands:
        name,_,number=pair.partition('=')
        brands[name]=config_item(name,number)
    if len({v['profile'] for v in brands.values()})!=len(a.brands):raise ValueError('品牌或浏览器重复')
    verification_mode=a.verification_mode or ('av_first' if a.verification_test else 'default')
    cfg=av_scope.resolve(dict(id=a.batch,target=a.target,authorization=a.authorization,brands=brands,
                       verification_ui=a.verification_ui,verification_test=a.verification_test,
                       verification_mode=verification_mode,
                       resolution_protocol=2,discovery_source='web_search' if a.web_search else 'legacy',
                       credit=credit_config(a.credit_threshold),
                       **({} if a.verification_test else {'round_workflow':1})))
    atomic(target,cfg)
    message={'batch_text':'已继承本批明确授权','explicit':'本批已显式允许','test_only':'仅验证测试，不投递',
             'restricted':'本批有限制，仅观察','observe':'未识别本批验证许可，仅观察'}[cfg['verification_ui_source']]
    print('原生验证权限 · '+message,file=sys.stderr)
    print(target)
if __name__=='__main__':main()

"""只读访问本机品牌浏览器。仅保存当前安装目录的设备映射和检查结果。"""
import argparse, json, os, re, shutil, sys
from urllib.request import build_opener, ProxyHandler, Request, HTTPRedirectHandler
from urllib.parse import urlsplit
from pathlib import Path
from budget import atomic, DATA, BASE
from make_config import config_item
from control import validate_card
from device_preflight import ensure_link
from playwright.sync_api import sync_playwright
import openpyxl
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args): return None
http=build_opener(ProxyHandler({}),NoRedirect())
def query(path,body=None):
    req=Request('http://127.0.0.1:'+path,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json'})
    with http.open(req,timeout=5) as r: v=json.load(r)
    if body is None:return v
    if v.get('success') is not True: raise ValueError('管理服务未确认')
    return v['data']
def check(brand,seq,items,ports):
    if type(seq)!=int or seq<1:raise ValueError('浏览器档号无效')
    card=config_item(brand)
    if card['profile']!=seq: raise ValueError('卡片档号不符')
    validate_card(brand,card)
    a=[v for v in items if int(v['seq'])==seq]
    if len(a)!=1 or re.sub('[^a-z0-9]','',brand.lower()) not in re.sub('[^a-z0-9]','',a[0]['name'].lower()):raise ValueError('浏览器名称或档号不符')
    port=int(ports.get(a[0]['id']) or 0)
    if not 0<port<65536:raise ValueError('未打开品牌档')
    version=query(f'{port}/json/version')
    ws=urlsplit(version['webSocketDebuggerUrl'])
    if ws.hostname not in ('127.0.0.1','localhost') or ws.port!=port or ws.scheme!='ws' or not version.get('Browser'):raise ValueError('调试地址不符')
    if not any(p.get('type')=='page' for p in query(f'{port}/json/list')):raise ValueError('缺少页面')
    return dict(profile=seq,port=port)
def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--link',action='store_true')
    args=parser.parse_args()
    if not (DATA/'brands.json').exists() and (BASE/'brands.example.json').is_file():
        print('配置示例见 brands.example.json')
    if args.link:
        link=ensure_link(BASE/'skill/spd-idp',Path.home()/'.dsh/skills')
        if not link.get('ok'):print('已有同名技能，保留原链接，本批按包内路径读取。')
    print('工作目录',BASE,'Orca',shutil.which('orca') or '请在 Orca 内检查')
    file=DATA/'brands.json'
    if not file.is_file():sys.exit('环境安装已完成。请参照「先读我.md」准备 data/brands.json 后重跑预检。')
    brands=json.loads(file.read_text())
    if not isinstance(brands,dict) or not brands or len(set(brands.values()))!=len(brands) or len(set(k.lower() for k in brands))!=len(brands):sys.exit('品牌或档号重复、缺失')
    items=query('54345/browser/list',dict(page=0,pageSize=100))['list']
    ports=query('54345/browser/ports',{})
    ready={}
    for brand,seq in brands.items():
        try:ready[brand]=check(brand,seq,items,ports)
        except Exception as exc: print(brand,'未通过',str(exc) if type(exc)==ValueError else type(exc).__name__)
    if len({v['port'] for v in ready.values()})!=len(ready):sys.exit('端口冲突，未写入')
    atomic(DATA/'profiles.json',ready)
    if json.loads((DATA/'profiles.json').read_text())!=ready:sys.exit('档号回读不符')
    print('可用品牌',list(ready),'未通过的品牌不启动。预检未投递。')
    return 0 if len(ready)==len(brands) else 2
if __name__=='__main__':sys.exit(main())

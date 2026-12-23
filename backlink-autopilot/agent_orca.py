import subprocess,json,shutil
from pathlib import Path
from budget import BASE
def orca(*args):
    x=subprocess.run(['orca',*args,'--environment','local','--json'],capture_output=True,text=True,timeout=65)
    try: body=json.loads(x.stdout)
    except ValueError:raise RuntimeError('Orca 没有返回可解析的结果，请检查 Orca 是否已打开。')
    if x.returncode or not body.get('ok'):raise RuntimeError(str(body.get('error',{}).get('code','Orca 请求失败')))
    return body['result']
def workspace():
    if not shutil.which('orca'):raise RuntimeError('请安装 Orca 命令行工具或选择已安装的其他接口。')
    if not orca('status').get('app',{}).get('running',True):
        subprocess.run(['orca','open'],check=True,timeout=45,stdout=subprocess.DEVNULL)
    for turn in range(2):
        for w in orca('worktree','ps')['worktrees']:
            a=w.get('address') or {}
            if a.get('environment')=='local' and Path(w.get('path','/')).resolve()==BASE and not w.get('isArchived'):
                return a['worktree']
        if not turn:orca('repo','add','--path',str(BASE),'--kind','folder')
    raise RuntimeError('请先在 Orca 中打开解压目录。')

def catalog(tree):
    result={}
    args=['--worktree',tree] if tree else []
    for item in orca('agent','models',*args):
        models={}
        for m in item.get('models') or []:
            if not m.get('id'):continue
            levels=[x['value'] for k in ('efforts','chatEfforts') for x in m.get(k) or [] if x.get('value')]
            models[m['id']]=dict(label=m.get('label') or m['id'],levels=list(dict.fromkeys(levels)))
        if models:result[item['agent']]=models
    return result

def ensure_idle(tree,ids):
    listing=orca('agent','list')
    if listing.get('truncated') or any(a.get('state')!='done' and (a.get('worktreeId')==tree.removeprefix('id:') or a.get('orcaSessionId') in ids.values()) for a in listing['agents']):
        raise RuntimeError('已有活动对话或会话列表不完整，未重复派单。')

def state(tree,route,sid):
    places=orca('agent','show','orca_session_id:'+sid)['places']
    if not places or any(p.get('agent')!=route['agent'] or p.get('worktreeId')!=tree.removeprefix('id:') for p in places):return 'unknown'
    if all(p.get('state')=='done' for p in places):return 'done'
    return 'working' if any(p.get('state')=='working' for p in places) else 'unknown'

def launch(tree,route,text,focus):
    args=['agent','launch','--worktree',tree,'--agent',route['agent'],'--surface','chat','--model',route['model']]
    if route['effort']:args+=['--effort',route['effort']]
    if focus:args+=['--focus']
    r=orca(*args,'--prompt',text)
    if r['outcome']['kind']!='structured' or r['prompt']['outcome']!='journaled':raise RuntimeError('未确认对话创建及指令送达，请先核对实际会话。')
    return r['outcome']['sessionId']

def message(sid,text,urgent):
    r=orca('agent','send','--id','orca_session_id:'+sid,*(['--now'] if urgent else []),'--text',text)
    if r.get('status')!='accepted':raise RuntimeError('没有确认送达')

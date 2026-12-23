"""批次额度策略、监测读数和手动停止标记。"""
import json
import math
import os
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

BASE=Path(__file__).resolve().parent
DATA=Path(os.environ.get('SPD_RUN_DATA',BASE/'data'))
DATA.mkdir(parents=True,exist_ok=True,mode=0o700)
DEFAULT_THRESHOLD=20000

def now():
    return datetime.now().astimezone().isoformat(timespec='seconds')

def read(path,fallback=None):
    try:return json.loads(Path(path).read_text())
    except (ValueError,OSError):return fallback

def atomic(path,obj):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    tmp=path.with_suffix(f'.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    tmp.write_text(json.dumps(obj,ensure_ascii=False,indent=2))
    tmp.replace(path)

def observe_only(record):
    return (isinstance(record,dict) and record.get('threshold',DEFAULT_THRESHOLD) is None
            and record.get('mode')=='observe' and bool(record.get('batch')))

def _option(name):
    for i,arg in enumerate(sys.argv[1:],1):
        if arg==name:
            if i+1>=len(sys.argv):raise ValueError('缺少批次参数')
            return sys.argv[i+1]
        if arg.startswith(name+'='):return arg[len(name)+1:]
    return None

def _batch_name(value):
    if value is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,60}',str(value)):
        raise ValueError('批次编号无效')
    return str(value) if value is not None else None

def _context(batch_id=None):
    """命令行指定的批次优先，环境变量只用于把批次传给子进程。"""
    if batch_id is not None:return _batch_name(batch_id),None
    cli_batch=_option('--batch');cli_config=_option('--config')
    if cli_config:
        cfg=read(cli_config)
        if not isinstance(cfg,dict) or not cfg.get('id'):raise ValueError('批次配置无法读取')
        config_batch=_batch_name(cfg['id'])
        if cli_batch and _batch_name(cli_batch)!=config_batch:raise ValueError('批次与配置不一致')
        return config_batch,str(Path(cli_config).resolve())
    if cli_batch:return _batch_name(cli_batch),None
    inherited=_batch_name(os.environ.get('SPD_BATCH') or None)
    config=os.environ.get('SPD_BATCH_CONFIG')
    if inherited and config:
        cfg=read(config)
        if isinstance(cfg,dict) and cfg.get('id')==inherited:return inherited,config
    return inherited,None

def _threshold(value):
    if isinstance(value,bool) or not isinstance(value,(float,int)) or not math.isfinite(value) or value<0:
        raise ValueError('额度停止线必须是非负有限数字')
    return value

def policy(batch_id=None):
    b,explicit=_context(batch_id)
    cfg=None
    if b:
        paths=([Path(explicit)] if explicit else [])+[DATA/b/'config.json',DATA/(b+'.json')]
        for p in paths:
            if not p.exists():continue
            cfg=read(p)
            if not isinstance(cfg,dict) or cfg.get('id')!=b:raise ValueError('批次额度配置无法读取或编号不符')
            break
    rule=(cfg or {}).get('credit',{})
    if 'credit_threshold' in (cfg or {}) and 'credit' not in cfg:rule={'threshold':cfg['credit_threshold']}
    if not cfg or ('credit' not in cfg and 'credit_threshold' not in cfg):
        legacy=read(DATA/'credit.json',{}) or {}
        if isinstance(legacy,dict) and legacy.get('batch')==b and b and observe_only(legacy):
            rule={'mode':'observe','threshold':None}
        elif isinstance(legacy,dict) and legacy.get('batch')==b and legacy.get('threshold') is not None:
            rule={'threshold':legacy['threshold']}
    if rule is None:rule={'threshold':None}
    if not isinstance(rule,dict):raise ValueError('额度配置格式无效')
    threshold=rule.get('threshold',DEFAULT_THRESHOLD)
    mode=rule.get('mode','observe' if threshold is None else 'limit')
    if mode=='observe' and threshold is None and b:
        return dict(batch=b,mode='observe',threshold=None)
    if mode!='limit' or threshold is None:raise ValueError('额度模式与停止线不一致')
    return dict(batch=b,mode='limit',threshold=_threshold(threshold))

def credit(batch_id=None):
    p=policy(batch_id);b=p['batch'];f=DATA/'credit.json'
    t=f.stat().st_mtime if f.exists() else 0
    raw=read(f,{}) or {}
    if not isinstance(raw,dict):raw={}
    # 旧文件没有批次编号，只能作为历史读数展示，不能授权另一批次。
    matched=raw.get('batch')==b
    d=dict(raw) if matched else {}
    balance=d.get('balance')
    stale=(isinstance(balance,bool) or not isinstance(balance,(int,float)) or
           not math.isfinite(balance) or not 0<=time.time()-t<90)
    d.update(p,updated=datetime.fromtimestamp(t).astimezone().isoformat(timespec='seconds') if t and matched else None,
             stale=stale)
    return d

review_balance=None
review_observe=False
review_threshold=DEFAULT_THRESHOLD

def halt(ignore_pause=False,batch_id=None,*,readonly=False):
    if (DATA/'STOP').exists():return '已停止，不能自动恢复'
    if not ignore_pause and (DATA/'PAUSE').exists():return '已暂停'
    if os.environ.get('SPD_VERIFY_ONLY')=='1':
        if review_observe:return ''
        global review_balance
        if review_balance is None:return '复查额度待核实'
        if time.time()-review_balance[1]>25:
            from credit_watch import query
            try:review_balance=(query(),time.time())
            except Exception:return '复查额度待核实'
        threshold=review_threshold
        balance=review_balance[0]
    else:
        try:c=credit(batch_id)
        except ValueError:return '批次额度配置无效，暂停执行'
        if observe_only(c):return ''
        if (DATA/'END_MONITOR').exists() or c['stale']:return '余额监测未运行，暂停执行'
        threshold=c['threshold'];balance=c.get('balance')
    if threshold is not None and balance is not None and balance<=threshold:
        if not readonly:(DATA/'STOP').touch()
        return f'已到 {threshold:g} credits 停止线'
    return ''

def guard(batch_id=None):
    msg=halt(batch_id=batch_id)
    if msg:raise SystemExit(msg)
    # 子进程继承明确的批次，避免无参数步骤误用其它批次的额度模式。
    if batch_id is None:
        b,config=_context()
        if b:
            os.environ['SPD_BATCH']=b
            if config:os.environ['SPD_BATCH_CONFIG']=config
            else:os.environ.pop('SPD_BATCH_CONFIG',None)

if __name__=='__main__':
    guard()
    print('余额',credit().get('balance'))

"""单个监测进程记录余额，按本批明确设置的停止线处理。"""
import argparse,json,math,os,time,subprocess,select,sys,fcntl,shutil
from datetime import datetime
from budget import DATA,atomic,read,policy,observe_only
def query():
    if os.environ.get('SPD_OFFLINE')=='1':raise RuntimeError('离线模式禁止查询账户')
    cli=shutil.which('codex') or str(next((__import__('pathlib').Path.home()/'.nvm/versions/node').glob('*/bin/codex')))
    env=os.environ.copy();env['PATH']=str(__import__('pathlib').Path(cli).parent)+':'+env.get('PATH','')
    p=subprocess.Popen([cli,'app-server','--listen','stdio://'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=env)
    def send(obj):
        p.stdin.write(json.dumps(obj).encode()+b'\n');p.stdin.flush()
    try:
        send(dict(id=1,method='initialize',params={'clientInfo':{'name':'spd_watch','version':'1.0'}}))
        deadline=time.monotonic()+18
        buf=b''
        while time.monotonic()<deadline:
            if not select.select([p.stdout],[],[],1)[0]:continue
            block=os.read(p.stdout.fileno(),65536)
            if not block:break
            buf+=block
            while b'\n' in buf:
                ln,buf=buf.split(b'\n',1)
                m=json.loads(ln)
                if m.get('id')==1:
                    send(dict(method='initialized'))
                    send(dict(id=2,method='account/rateLimits/read',params={'excludeResetCreditDetails':True}))
                if m.get('id')==2:
                    if m.get('error'):raise ValueError('账户接口错误 '+str(m['error'].get('code'))+' '+str(m['error'].get('message','')).split('http')[0][:120])
                    d=m['result']; val=(d.get('rateLimitsByLimitId') or {}).get('codex') or d.get('rateLimits')
                    b=float(val['credits']['balance'])
                    if math.isfinite(b):return b
        raise TimeoutError('账户查询超时')
    finally:
        p.terminate()
        try:p.wait(timeout=2)
        except subprocess.TimeoutExpired:p.kill();p.wait()
def _log(value):
    with (DATA/'credit.log').open('a') as f:print(int(time.time()),value if value is not None else 'null',file=f)

def _archive_session():
    # 仅在明确启动新批时归档正常结束标记和旧读数，绝不移除 STOP 或 PAUSE。
    suffix=datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    for name in ('credit.json','credit.log','END_MONITOR'):
        old=DATA/name
        if old.exists():old.rename(DATA/(name+'.'+suffix))

def watch(batch_id=None,*,new_session=False,fallback=False):
    with (DATA/'credit.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if (DATA/'STOP').exists() or (new_session and (DATA/'PAUSE').exists()):
            raise SystemExit('存在停止或暂停标记，保留现场')
        p=policy(batch_id);b=p['batch'];credit_file=DATA/'credit.json'
        record=read(credit_file) if credit_file.exists() else {}
        if not isinstance(record,dict):raise SystemExit('余额记录无法读取，保留现场')
        same_batch=record.get('batch')==b
        ended=(DATA/'END_MONITOR').exists()
        if new_session:
            if b and record and same_batch:
                raise SystemExit('本批已有额度记录，请去掉 --new-session 续监测')
            try:value=query()
            except Exception:
                if not observe_only(p):raise SystemExit('余额查询失败，保留原监测记录')
                value=None
            _archive_session()
            record=dict(p,balance=value,initial=value)
            atomic(DATA/'credit.json',record);_log(value)
            if value is not None and p['threshold'] is not None and value<=p['threshold']:
                (DATA/'STOP').touch();return
        else:
            if ended:return
            if record and not same_batch:
                raise SystemExit('监测记录属于其它批次，请用 --new-session 开启本批')
        start=time.monotonic()
        # 暂停期间只监测余额，不解除暂停。这样长时间暂停后仍能安全恢复。
        while not any((DATA/name).exists() for name in ('STOP','END_MONITOR')):
            if fallback and time.monotonic()-start>10800:return
            if fallback:
                f=DATA/'credit.json'
                if f.exists() and time.time()-f.stat().st_mtime<42:
                    time.sleep(7);continue
            p=policy(b) if b else policy()
            try:value=query()
            except Exception:value=None
            if value is not None:
                previous=read(DATA/'credit.json',{}) or {}
                initial=previous.get('initial') if previous.get('batch')==b else None
                if initial is None:initial=value
                atomic(DATA/'credit.json',dict(p,balance=value,initial=initial))
                if p['threshold'] is not None and value<=p['threshold']:
                    (DATA/'STOP').touch();_log(value);return
            _log(value)
            time.sleep(20 if value is not None else 9)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--watch',action='store_true');parser.add_argument('--batch')
    parser.add_argument('--new-session',action='store_true');parser.add_argument('--fallback',action='store_true')
    args=parser.parse_args()
    if args.watch:watch(args.batch,new_session=args.new_session,fallback=args.fallback)
    else:print(query())

if __name__=='__main__':main()

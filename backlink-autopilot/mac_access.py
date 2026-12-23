"""只读检查当前宿主，绝不修改 macOS 权限数据库。"""
import ctypes as c
import json,os,shutil,subprocess,sys
from pathlib import Path
from device_preflight import resolve_codex,resolve_skydive,ROOT
from budget import atomic,DATA
PANELS={'1':'Accessibility','2':'ScreenCapture','3':'Automation'}
def apple_events():
    # 仅检查向 System Events 发送 Apple Events 的权限，不弹出请求，不发送事件。
    lib=c.CDLL('/System/Library/Frameworks/CoreServices.framework/CoreServices')
    class Desc(c.Structure):
        _fields_=[('kind',c.c_uint32),('handle',c.c_void_p)]
    d=Desc()
    name=b'com.apple.systemevents'
    if lib.AECreateDesc(int.from_bytes(b'bund','big'),name,c.c_long(len(name)),c.byref(d)):return '未确认'
    try:
        any_event=int.from_bytes(b'****','big')
        code=lib.AEDeterminePermissionToAutomateTarget(c.byref(d),any_event,any_event,c.c_bool(False))
        return {0:'允许',-1743:'未允许',-1744:'尚未询问',-600:'目标未运行'}.get(code,'未确认')
    finally:lib.AEDisposeDesc(c.byref(d))
def permissions():
    flags={}
    for key,framework,fn in [('accessibility','ApplicationServices','AXIsProcessTrusted'),('screen','CoreGraphics','CGPreflightScreenCaptureAccess')]:
        try:
            f=getattr(c.CDLL(f'/System/Library/Frameworks/{framework}.framework/{framework}'),fn)
            f.restype=c.c_bool
            flags[key]=bool(f())
        except (OSError,AttributeError): flags[key]=None
    try:flags['automation']=apple_events()
    except (OSError,AttributeError):flags['automation']='未确认'
    return flags
def status(cli):
    if not cli:return '未找到命令行工具'
    try:
        p=subprocess.run([cli,'status'],capture_output=True,text=True,timeout=6)
        v=json.loads(p.stdout)
        if not isinstance(v,dict) or p.returncode or v.get('error'):return '状态异常，请检查应用和辅助功能权限'
        if v.get('state')!='idle':return '忙碌或未确认空闲'
        if v.get('screen_access') is not True:return '未确认屏幕访问'
        if v.get('composer') is not True:return '输入框未就绪'
        return '就绪'
    except (OSError,ValueError,subprocess.TimeoutExpired):return '无法读取状态'
def inspect_host():
    cli=next((v for v in (resolve_skydive(ROOT/'skill/spd-idp'),shutil.which('skydive'),str(Path.home()/'.local/bin/skydive'),str(Path.home()/'.local/share/spd/skydive')) if v and Path(v).is_file() and os.access(v,os.X_OK)),None)
    codex=resolve_codex()
    plugin=any((Path.home()/'.codex/plugins/cache/agent-verify/agent-verify').glob('*/skills/solve-verification-challenge/SKILL.md'))
    facts=permissions()
    facts.update(skydive=status(cli),codex=bool(codex and os.access(codex,os.X_OK)),agent_verify_files=plugin)
    facts['ready']=facts['accessibility'] is True and facts['screen'] is True and facts['skydive']=='就绪'
    return facts,cli
def show():
    v,_=inspect_host()
    label={True:'允许',False:'未允许',None:'未确认'}
    print('当前宿主 · 辅助功能',label[v['accessibility']],'· 屏幕录制',label[v['screen']],'· 自动化控制 System Events',v['automation'],'（按需）')
    print('Skydive',v['skydive'],'· Agent Verify 指引', '存在' if v['agent_verify_files'] else '缺失','· Codex CLI','可执行' if v['codex'] else '缺失','（不代表实际调用成功）')
    print('视觉收尾预检', '通过' if v['ready'] else '未通过，普通流程可继续')
    return v
def interactive():
    while True:
        v=show()
        print('1 辅助功能  2 屏幕录制  3 自动化  R 重新检查  回车继续')
        k=input('输入编号打开系统设置，按 macOS 提示为实际运行的应用授权：').strip().lower()
        if not k:return v
        if k in PANELS:
            subprocess.run(['/usr/bin/open','x-apple.systempreferences:com.apple.preference.security?Privacy_'+PANELS[k]],check=False)
            input('授权后回车自动复检。如系统要求重启应用，请重新打开后复检：')
if __name__=='__main__':
    if '--interactive' in sys.argv:interactive()
    else:show()

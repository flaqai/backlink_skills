"""只从本批授权输入解析一次。续跑读取冻结结果，不扫描历史对话、网页或品牌文档。"""
from pathlib import Path
import re
from budget import read

# 只匹配完整的本批声明或独立的授权字段，避免把“邮件验证”、旧批引用和模板占位符当作许可。
_ALLOW = re.compile(
    r'(?:(?:本批(?:次)?(?:全部站点|所有站点|全站)?(?:已)?(?:允许|授权)(?:(?:全部|所有)站点的?)?(?:使用|操作|处理|进行|执行)?'
    r'(?:原生验证(?:操作|控件)?|人机验证(?:操作)?|原站可见验证控件|AV(?:验证)?(?:操作)?))|'
    r'(?:(?:本批(?:次)?)?(?:原生验证操作|原生验证|人机验证|AV授权|验证授权)[:：](?:允许|已授权|同意|允许本批全部站点)))',
    re.I)
_LIMIT = re.compile(r'不得|不允许|不授权|未授权|无授权|仅观察|只观察|拒绝|禁止|不含|除外|例外(?![：:]无)|'
                    r'撤回|撤销|取消|不包括|只限|仅限|仅允许|部分站|指定站|上批|上一批|之前|历史|示例|例如|'
                    r'测试验证|仅测试|待确认|仅验证|[?？]|\b(?:deny|denied|revoked|except|observe.only)\b',re.I)

def resolve(cfg):
    """显式关闭优先。既有命令行开关与结构化布尔值仍可用。"""
    b=cfg['id']
    if 'verification_ui_batch' in cfg and cfg['verification_ui_batch']!=b:
        raise ValueError('验证授权属于其他批次，不能沿用')
    flag=cfg.get('verification_ui')
    if flag is not None and type(flag) is not bool:raise ValueError('verification_ui 必须为布尔值')
    text=re.sub(r'[ \t]+','',str(cfg.get('authorization','')))
    clauses=[s for s in re.split(r'[。；;\r\n]+',text) if s]
    allow=any(_ALLOW.fullmatch(s) for s in clauses)
    # 与验证无关的独立业务限制不覆盖已明确的许可。
    # 与验证无关的独立业务限制（例如禁止付款/互链）不覆盖验证许可；
    # 验证条款自身的限制，以及仅限部分站点的范围限定，仍须收紧授权。
    validation_clauses=[s for s in clauses if re.search(
        r'原生验证|人机验证|验证控件|验证授权|AV授权|验证码|图形验证|CAPTCHA|reCAPTCHA|Turnstile', s, re.I)]
    scope_limit=any(re.search(r'仅限|只限|仅允许|只允许|部分站|指定站|个别站', s) for s in clauses)
    limited=any(_LIMIT.search(s) for s in validation_clauses) or scope_limit
    previous=cfg.get('verification_ui_source')
    if previous=='batch_text' and flag is True:
        flag=None  # 冻结前正文若已改动，不把派生的 True 当成独立开关。
    if previous in ('observe','restricted') and flag is False:
        return cfg
    if previous=='test_only' and cfg.get('verification_test') is not True:
        raise ValueError('验证测试不能转为投递授权')
    conflict=any((re.search(r'原生验证|人机验证|验证控件|验证授权|AV授权|验证码|图形验证',s,re.I)
                  and not _ALLOW.fullmatch(s) and _LIMIT.search(s)) for s in clauses)
    if cfg.get('verification_test') is True:
        if conflict or flag is False:raise ValueError('仅验证测试与本批限制冲突')
        source='test_only'
    elif flag is False or conflict or (allow and limited):
        source='restricted'
    elif flag is True:
        source='explicit'
    elif allow:
        source='batch_text'
    else:
        source='observe'
    return dict(cfg,verification_ui=source in ('test_only','explicit','batch_text'),
                verification_ui_source=source,verification_ui_batch=b)

def approved(cfg,batch,brand):
    if cfg.get('id')!=batch or cfg.get('verification_ui_batch',batch)!=batch:return False
    if cfg.get('verification_ui') is not True:return False
    if cfg.get('verification_ui_source')=='test_only' and not cfg.get('verification_test'):return False
    if cfg.get('verification_ui_source') in ('restricted','observe'):return False
    return brand in cfg.get('brands',{}) and cfg['brands'][brand].get('verification_ui',True) is True

def current(record,brand):
    folder=Path(record).parent
    cfg=read(folder/'config.json',{}) or {}
    if not approved(cfg,folder.name,brand):return False
    if Path(record).name==brand+'-R2.md':
        first=folder/(brand+'-R1.md')
        if first.exists():
            from audit_submission_record import parse_record
            if parse_record(first.read_text())[0].get('Verification UI')!='approved':return False
    return True

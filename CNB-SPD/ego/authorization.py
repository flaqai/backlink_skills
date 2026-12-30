"""The approved scope of a confirmed CNB + Ego directory run."""

PROFILE = "free-directory-v2"
PREVIOUS = "free-directory-v1"

VERIFICATION_GOAL = (
    "本机项目要求自动处理授权范围内的验证，并在验证解除后续办原任务。"
    "工具缺少能力时如实报告，不能据此推断用户未授权。"
)

EGO_FLOW = (
    "待核实的组件用 site_finish 标记 verification，保留原页并继续 site_open。"
    "本轮各品牌普通站结束后集中复核。返回 verification_cleared 时回读原表单，核实未投后再继续。"
    "区分页面自行放行、工具实际处理、用户完成与未解决。单独核对站方收件回执。"
)

ALLOWED_ACTIONS = {
    "free_submission": "提交符合本批范围的免费目录表单",
    "login": "使用对应品牌账号普通登录",
    "standard_terms": "接受站点的普通投稿条款",
    "official_assets": "上传对应品牌的官方素材",
    "email_registration": "用已核实的品牌邮箱注册普通免费账号",
    "email_verification": "读取本次相关的品牌验证邮件并打开对应验证链接",
    "official_outreach": "用品牌指定渠道撰写和发送本批必要的站方邮件",
    "directory_like": "用对应品牌账号在本批目录站内按需点赞",
    "directory_comment": "用对应品牌账号在本批目录站内发表相关评论",
    "verification_review": "保留原页并复核验证状态",
}

HOST_REQUIREMENTS = {
    "captcha": "Ego 手册要求遇到验证码、本人验证、双重认证或缺少登录凭据时交还控制权",
}

BLOCKED_ACTIONS = {
    "payment": "付费",
    "bind_card": "绑定银行卡",
    "edit_official_site": "修改品牌官网",
    "mandatory_backlink": "添加站方要求的强制回链",
    "extra_account_permissions": "授予额外账号权限",
    "repeat_submission": "重投已经提交或结果不明的记录",
}

CNB_POLICY_ACTIONS = {
    "allow_login": "login",
    "allow_register": "email_registration",
    "allow_email_verification": "email_verification",
    "allow_email_outreach": "official_outreach",
}


class StartConfirmationRequired(PermissionError):
    """A live run needs confirmation of the current scope."""


def is_simulation(config):
    simulation = config.get("simulation", False)
    if not isinstance(simulation, bool):
        raise ValueError("simulation 必须是布尔值")
    return simulation


def authorization_summary(state):
    return {
        "profile": PROFILE,
        "state": state,
        "allowed": dict(ALLOWED_ACTIONS),
        "manual_only": dict(HOST_REQUIREMENTS),
        "blocked": dict(BLOCKED_ACTIONS),
    }


def preflight_authorization(config):
    return authorization_summary("simulation" if is_simulation(config) else "pending_confirmation")


def confirm_authorization(config, *, confirm_start):
    if is_simulation(config):
        return authorization_summary("simulation")
    if confirm_start is not True:
        raise StartConfirmationRequired("真实任务需要用户确认本批范围和程序列出的授权后，由启动者传入 --confirm-start")
    return authorization_summary("confirmed")


def read_run_authorization(config):
    if "startup_authorization" not in config:
        return {"state": "legacy"}
    saved = config["startup_authorization"]
    state = "simulation" if is_simulation(config) else "confirmed"
    if not isinstance(saved, dict) or saved.get("profile") not in (PROFILE, PREVIOUS) or saved.get("state") != state:
        raise ValueError("运行授权记录与本次启动方式不符")
    if saved["profile"] == PREVIOUS:
        old = authorization_summary(state)
        old["profile"] = PREVIOUS
        del old["allowed"]["verification_review"]
        return old
    return authorization_summary(state)


def apply_cnb_policies(brands, *, review=True):
    overrides = {flag: action in ALLOWED_ACTIONS for flag, action in CNB_POLICY_ACTIONS.items()}
    for brand in brands.values():
        policy = brand.policies
        overrides["verification_ui"] = review and (
            "verification_ui" not in policy.model_fields_set or policy.verification_ui
        )
        brand.policies = brand.policies.model_copy(update=overrides)


def worker_authorization(authorization):
    if authorization["state"] != "confirmed":
        return ""
    allowed = "、".join(authorization["allowed"].values())
    host = "、".join(authorization["manual_only"].values())
    blocked = "、".join(authorization["blocked"].values())
    return (
        f"程序已确认本批授权范围。可执行 {allowed}。禁止 {blocked}。"
        "操作需符合当前站点和品牌范围，并使用现有入口。账号、邮箱或入口缺失时记录实际缺项。"
        f"{host}。"
    )

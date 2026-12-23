"""SPD 问题处理状态机的公共校验。"""
from __future__ import annotations


PROBLEM_TYPES = {"captcha", "login", "account_approval", "missing_data", "free_conditions", "page_access", "duplicate_check", "unknown_submission"}
BLOCKED_STATUSES = {"blocked — manual verification", "blocked — account or email policy", "blocked — missing verified data", "unavailable", "ineligible", "paid-only"}


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " / ".join(str(x) for x in value)
    return str(value).strip()


def _has(value, *terms) -> bool:
    text = _text(value).casefold()
    return any(term.casefold() in text for term in terms)


def validate_resolution(fields: dict) -> None:
    status = _text(fields.get("Status"))
    problem = _text(fields.get("Problem type"))
    if status not in BLOCKED_STATUSES and not problem:
        return
    if problem not in PROBLEM_TYPES:
        raise ValueError("阻塞记录必须填写受支持的问题类型")
    attempted = _text(fields.get("Steps attempted"))
    remaining = _text(fields.get("Steps remaining"))
    current = _text(fields.get("Current status"))
    if not attempted:
        raise ValueError("阻塞记录必须保存已执行步骤")
    if not remaining:
        raise ValueError("阻塞记录必须保存剩余步骤，全部完成时填写 none")
    if not current:
        raise ValueError("阻塞记录必须保存当前页面或任务状态")
    if problem == "captcha" and not _has(attempted, "agent verify", "原生验证", "视觉验证"):
        raise ValueError("验证码问题必须先记录 Agent Verify 或原生验证步骤")
    if problem == "login" and not _has(attempted, "会话", "登录", "oauth", "邮箱", "注册"):
        raise ValueError("登录问题必须先记录已尝试的登录路径")
    if problem == "missing_data" and not _has(attempted, "启动卡", "官网", "资料", "相邻"):
        raise ValueError("资料问题必须先记录启动卡或官网资料回查")
    if problem == "free_conditions" and not _has(attempted, "套餐", "免费", "pricing", "费用"):
        raise ValueError("免费条件问题必须先记录套餐和费用核对")
    if _text(fields.get("Can continue")).casefold() not in ("false", "no", "否", "0"):
        raise ValueError("最终阻塞必须明确写入 Can continue=false")

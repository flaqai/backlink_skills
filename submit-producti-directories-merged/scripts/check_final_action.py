#!/usr/bin/env python3
"""Check a batch record before performing a final action."""

from argparse import ArgumentParser
from pathlib import Path
import re

from audit_submission_record import (
    NO_ACTION_CONTENT_SURFACES, OFFICIAL_CONTACT_EMAIL_CHANNEL, WEB_FORM_CHANNEL,
    UNCONFIRMED_SUBMIT_OBSERVATIONS, missing_handover_fields, parse_record,
)


ACTION_FIELDS = {
    "submit": ("Form submit attempts", "Form retry evidence"),
    "send-email": ("Email send attempts", "Email retry evidence"),
    "request-login-link": ("Login-link requests", "Login-link retry evidence"),
    "register": ("Registration attempts", "Registration retry evidence"),
}
OPEN_STATUSES = {"not attempted", "form in progress", "draft saved"}
ACTIONS = (*ACTION_FIELDS, "verify", "close-handover")


def require_allowed(record_path: Path, queue_id: str, action: str) -> None:
    """Raise ValueError before a disallowed action. Read the record afresh."""
    if action not in ACTIONS:
        raise ValueError("未知的动作类型")
    controls, sites = parse_record(Path(record_path).read_text(encoding="utf-8"))
    matches = [site for site in sites if site["fields"].get("Queue ID") == queue_id]
    if len(matches) != 1:
        raise ValueError("队列编号必须对应唯一站点")
    site = matches[0]
    fields = site["fields"]
    if len(re.findall(r"^- Status:", str(site["body"]), re.MULTILINE)) != 1:
        raise ValueError("站点状态字段缺失或重复")
    if fields.get("Handover mode") == "live takeover":
        raise ValueError("用户正在接管，等待归还控制")
    if fields.get("Skydive pending") == "yes":
        raise ValueError("Skydive 尚未交还原页面，待确认空闲并切回 CDP")
    if action == "verify":
        return
    if action == "close-handover":
        if fields.get("Content surface") in NO_ACTION_CONTENT_SURFACES:
            raise ValueError("跳过的内容编辑器无需人工发布交接")
        gaps = missing_handover_fields(fields)
        if gaps:
            raise ValueError("交接记录缺少：" + "、".join(gaps))
        return
    if fields.get("Verification handoff") in {"awaiting user", "awaiting site proof"}:
        raise ValueError("验证交接尚未取得站方通过证据")
    if (fields.get("Action pending") or fields.get("Status") not in OPEN_STATUSES
            or fields.get("Submit observation") in UNCONFIRMED_SUBMIT_OBSERVATIONS
            or fields.get("Submit observation") == "receipt matched"):
        raise ValueError("此站状态只允许只读核验")
    if controls.get("Automation authorization") != "authorized":
        raise ValueError("批次未启用自动化")
    if action == "submit" and controls.get("Form authorization") != "submit allowed":
        raise ValueError("批次未启用表单最终提交")

    if fields.get("Content surface") in NO_ACTION_CONTENT_SURFACES:
        raise ValueError("短贴或长文编辑器不执行最终动作")
    missing_values = {"", "none", "not applicable", "not checked", "n/a"}
    direct_attempt = fields.get("Direct-attempt authorization", "").lower() not in missing_values
    channel = fields.get("Action channel", WEB_FORM_CHANNEL)
    if action == "submit":
        if channel != WEB_FORM_CHANNEL:
            raise ValueError("此记录未选用目录表单渠道")
        duplicate = fields.get("Duplicate check")
        if duplicate != "cleared" and not (
            duplicate in {"inconclusive", "not available",
                          "inconclusive — user-authorized direct attempt",
                          "not available — user-authorized direct attempt"}
            and direct_attempt
        ):
            raise ValueError("目录表单去重未通过")
    if action == "send-email":
        if channel != OFFICIAL_CONTACT_EMAIL_CHANNEL:
            raise ValueError("此记录未选用官方联络邮件渠道")
        mailbox_check = fields.get("Mailbox pre-send check")
        if mailbox_check != "cleared" and not (
            mailbox_check == "inconclusive — user-authorized direct attempt"
            and direct_attempt
        ):
            raise ValueError("联络邮件发送前去重未通过")

    if action == "request-login-link" and fields.get("Login-link stage") in {
        "waiting for mail", "mail received", "signed in",
    }:
        raise ValueError("登录邮件已在等待、收到或使用，请先从当前阶段继续")

    attempts_field, evidence_field = ACTION_FIELDS[action]
    match = re.fullmatch(r"(\d+)\s*/\s*(\d+)", fields.get(attempts_field, "0/4"))
    if match is None:
        raise ValueError("动作次数应使用实际次数/总上限")
    attempts, limit = map(int, match.groups())
    if attempts >= min(limit, 4):
        raise ValueError("该动作已达到尝试上限")
    if action == "submit" and "Form interaction attempts" in fields:
        interaction = re.fullmatch(r"(\d+)\s*/\s*(\d+)", fields["Form interaction attempts"])
        if interaction is None:
            raise ValueError("表单操作次数应使用实际次数/总上限")
        interaction_count, interaction_limit = map(int, interaction.groups())
        if interaction_count < attempts or interaction_count >= min(interaction_limit, 4):
            raise ValueError("表单操作次数已达上限或与业务次数不一致")
        attempts = interaction_count
    if attempts:
        evidence = fields.get(evidence_field, "")
        previous, separator, detail = evidence.partition("|")
        if not separator or previous.strip() != str(attempts) or detail.strip().lower() in missing_values:
            raise ValueError("缺少与上一次尝试匹配的未生效证据及修正记录")


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("record", type=Path)
    parser.add_argument("queue_id")
    parser.add_argument("action", choices=ACTIONS)
    args = parser.parse_args()
    try:
        require_allowed(args.record, args.queue_id, args.action)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"动作未放行：{exc}\n")
    print("动作检查通过")


if __name__ == "__main__":
    main()

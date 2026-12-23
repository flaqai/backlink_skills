#!/usr/bin/env python3
"""Check a batch record before performing a final action."""

from argparse import ArgumentParser
from pathlib import Path
import re

from audit_submission_record import (
    NO_ACTION_CONTENT_SURFACES, OFFICIAL_CONTACT_EMAIL_CHANNEL, WEB_FORM_CHANNEL,
    UNCONFIRMED_SUBMIT_OBSERVATIONS, email_send_restricted, missing_handover_fields, parse_record,
)


ACTION_FIELDS = {
    "submit": ("Form submit attempts", "Form retry evidence"),
    "send-email": ("Email send attempts", "Email retry evidence"),
    "request-login-link": ("Login-link requests", "Login-link retry evidence"),
    "register": ("Registration attempts", "Registration retry evidence"),
}
OPEN_STATUSES = {"not attempted", "form in progress", "draft saved"}
ACTIONS = (*ACTION_FIELDS, "verify", "close-handover")


def require_allowed(record_path: Path, queue_id: str, action: str, *, disconnect_recovery: bool = False, desktop_closing: bool = False) -> None:
    """Raise ValueError before a disallowed action. Read the record afresh."""
    if action not in ACTIONS:
        raise ValueError("未知的动作类型")
    controls, sites = parse_record(Path(record_path).read_text(encoding="utf-8"))
    matches = [site for site in sites if site["fields"].get("Queue ID") == queue_id]
    if len(matches) != 1:
        raise ValueError("队列编号必须对应唯一站点")
    site = matches[0]
    fields = site["fields"]
    if controls.get("Verification test")=="yes" and action in ACTION_FIELDS:
        raise ValueError("本批仅测试验证，不能执行投稿、发信、注册或请求登录邮件")
    if len(re.findall(r"^- Status:", str(site["body"]), re.MULTILINE)) != 1:
        raise ValueError("站点状态字段缺失或重复")
    if fields.get("Handover mode") == "live takeover":
        raise ValueError("用户正在接管，等待归还控制")
    if fields.get("Skydive pending") == "yes":
        raise ValueError("Skydive 尚未交还原页面，待确认空闲并切回 CDP")
    if action == "verify":
        return
    if action == "close-handover":
        if (fields.get("Handover page required") == "yes"
                or fields.get("Verification handoff") in {"awaiting user", "awaiting site proof"}):
            raise ValueError("恢复仍依赖原页，保留该页")
        if fields.get("Content surface") in NO_ACTION_CONTENT_SURFACES:
            raise ValueError("跳过的内容编辑器无需人工发布交接")
        gaps = missing_handover_fields(fields)
        if gaps:
            raise ValueError("交接记录缺少：" + "、".join(gaps))
        return
    if fields.get("Verification handoff") in {"awaiting user", "awaiting site proof"}:
        raise ValueError("验证交接尚未取得站方通过证据")
    if fields.get("AV stage") in {"offered", "running"}:
        raise ValueError("AV 尚未回读原页，禁止并发操作")
    if fields.get("AV stage") in {"blocked","unavailable","readonly"}:
        raise ValueError("验证已停止，仅允许只读核验")
    if fields.get("AV stage")=="desktop" and not desktop_closing:
        raise ValueError("本轮只允许主控接回原页，普通执行者仅可只读核验")
    closing_gate = False
    if desktop_closing:
        closing_gate = (fields.get("Status") == "blocked — manual verification"
                        and bool(fields.get("Verification queued at"))
                        and fields.get("Visual stage") == "queued"
                        and controls.get("Verification UI") == "approved"
                        and not fields.get("Closing state"))
        prepared = (fields.get("Closing owner") == "lead" and fields.get("Closing state") == "ready"
                    and fields.get("Status") == "form in progress" and not fields.get("Verification queued at"))
        if closing_gate and fields.get("AV stage") and (
                fields.get("AV stage") != "desktop" or
                fields.get("AV outcome") not in {"interaction_failed","attempted","challenge_opened"} or
                not re.fullmatch(r"[1-9]\d*",fields.get("Visual agent reviews",""))):
            raise ValueError("没有本轮 AV 已核实的交互障碍")
        if (action != "submit" or disconnect_recovery or not (closing_gate or prepared)
                or fields.get("Submission run") or fields.get("Submit observation")
                or not all(fields.get(k) for k in ("Closing origin","Closing window","Visual profile","Visual target","Visual url hash"))
                or any(not re.fullmatch(r"0/\d+", fields.get(k,"0/1")) for k in ("Form submit attempts","Email send attempts"))):
            raise ValueError("仅限主控在原页执行已排队的首次操作")
    elif fields.get("Closing owner") or fields.get("Closing state"):
        raise ValueError("主控收尾任务只允许后台取证，不复派普通执行者")
    if not closing_gate and fields.get("Verification queued at") and fields.get("Verification handoff") != "verified":
        raise ValueError("验证已排队，只读核验原页的站方验证结果")
    if disconnect_recovery and (fields.get("Verification baseline") or fields.get("Verification evidence")):
        raise ValueError("验证交接后只核验原动作，不通过断网例外重投")
    if disconnect_recovery:
        if (action != "submit" or fields.get("Action pending")
                or fields.get("Status") != "submission outcome unknown"
                or fields.get("Submit observation") not in UNCONFIRMED_SUBMIT_OBSERVATIONS
                or fields.get("Submit interruption") != "connection lost"
                or fields.get("Disconnect retry used") == "yes"):
            raise ValueError("此站不符合断网重连补投条件")
    elif (fields.get("Action pending") or (not closing_gate and fields.get("Status") not in OPEN_STATUSES)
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
        if email_send_restricted(controls, fields):
            raise ValueError("邮件只允许草拟或本批禁止发送")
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
    if attempts and not disconnect_recovery:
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

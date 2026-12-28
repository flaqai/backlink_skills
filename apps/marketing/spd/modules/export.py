"""One-way redacted export from local SQLite ledger to Markdown, CSV, JSON, and optional static HTML."""

from __future__ import annotations

import argparse
import csv
import html
import io
import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .config import SecretRedactor, load_env
from .ledger import Ledger, POSITIVE_STATUSES, batch_stage, now_iso
from .paths import SPD_ROOT, resolve_inside, to_rel_posix, validate_safe_id
from .verification import verification_summary

STATUS_LABELS = {
    "queued": "排队中", "in_progress": "进行中", "submitted": "已提交(有回执)",
    "awaiting_approval": "待审核(有回执)", "published": "已公开展示", "email_sent": "已发邮件待核",
    "verification": "待人机核验", "retry": "网络冷却重试", "outcome_unknown": "结果未明(禁重投)",
    "not_dispatched": "未发出", "duplicate": "站内已存在", "paid_only": "仅付费",
    "unavailable": "站不可达", "ineligible": "不符条件", "blocked": "已受阻", "skipped": "已跳过",
}
CSV_COLUMNS = [
    "job_id", "round", "brand", "domain", "status", "status_label", "native_receipt",
    "submit_attempts", "email_attempts", "login_attempts", "reusable", "target_url",
    "entry_url", "public_url", "outbound_url", "evidence_relpath", "reason", "updated_at",
    "stage", "duplicate_checked", "duplicate_found", "submit_observation", "problem_type",
    "verification_kind", "av_stage", "av_outcome", "closing_state", "follow_up", "last_checked",
    "av_calls", "av_passed", "skydive_dispatches", "skydive_passes",
]
FORMULA_LEADING_RE = re.compile(r"^[\s\u00a0\u1680\u2000-\u200b\u202f\u205f\u3000\ufeff]+")


def safe_cell(value: Any, redactor: SecretRedactor | None = None) -> str:
    """Neutralize CSV formula injection (including Unicode whitespace/newlines) and redact secrets (P2-05)."""
    s = "" if value is None else str(value)
    if redactor is not None:
        s = redactor.scrub(s)
    stripped = FORMULA_LEADING_RE.sub("", s)
    if stripped and stripped[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _md_escape(text: Any, redactor: SecretRedactor | None = None) -> str:
    s = "" if text is None else str(text)
    if redactor is not None:
        s = redactor.scrub(s)
    return s.replace("|", "\\|").replace("\n", " ").strip()


def _summarize(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    by_status = Counter(j["status"] for j in jobs)
    by_brand: dict[str, dict[str, int]] = {}
    total_turns = 0
    total_submits = 0
    max_turns_job = {"job_id": "", "domain": "", "turns": 0}
    for j in jobs:
        b = by_brand.setdefault(j["brand"], {"total": 0, "positive": 0, "unknown": 0, "blocked": 0})
        b["total"] += 1
        turns = int(j.get("turn_count") or 0)
        total_turns += turns
        total_submits += int(j.get("submit_attempts") or 0)
        if turns > max_turns_job["turns"]:
            max_turns_job = {"job_id": j["id"], "domain": j["domain"], "turns": turns}
        if j["status"] in POSITIVE_STATUSES:
            b["positive"] += 1
        elif j["status"] == "outcome_unknown":
            b["unknown"] += 1
        elif j["status"] in ("blocked", "verification", "paid_only", "ineligible", "unavailable"):
            b["blocked"] += 1
    total = len(jobs)
    executed = sum(1 for j in jobs if j["status"] != "queued" or int(j.get("turn_count") or 0) > 0)
    submitted_any = sum(1 for j in jobs if int(j.get("submit_attempts") or 0) > 0 or j["native_receipt"])
    positive = sum(1 for j in jobs if j["status"] in POSITIVE_STATUSES)
    native = sum(1 for j in jobs if j["native_receipt"])
    return {
        "total_jobs": total,
        "native_receipts": native,
        "positive": positive,
        "published": by_status.get("published", 0),
        "indexed_verified": sum(1 for j in jobs if bool((j.get("detail") or {}).get("indexed"))),
        "outcome_unknown": by_status.get("outcome_unknown", 0),
        "verification": by_status.get("verification", 0),
        "by_status": dict(sorted(by_status.items())),
        "by_brand": by_brand,
        "efficiency": {
            "executed_jobs": executed,
            "coverage_rate": round(executed / total, 3) if total else 0.0,
            "total_turns": total_turns,
            "avg_turns_executed": round(total_turns / executed, 2) if executed else 0.0,
            "avg_turns_per_job": round(total_turns / total, 2) if total else 0.0,
            "total_submit_attempts": total_submits,
            "submitted_receipt_rate": round(native / submitted_any, 3) if submitted_any else 0.0,
            "receipt_rate": round(native / total, 3) if total else 0.0,
            "turns_per_receipt": round(total_turns / native, 2) if native else 0.0,
            "max_turns_job": max_turns_job,
        },
    }


def export_batch(
    ledger: Ledger,
    batch_id: str,
    *,
    redactor: SecretRedactor | None = None,
    exports_dir_rel: str = "data/exports",
    with_html: bool = False,
    base: Path = SPD_ROOT,
) -> dict[str, Any]:
    safe_bid = validate_safe_id(batch_id, label="batch_id")
    batch = ledger.get_batch(safe_bid)
    jobs = ledger.list_jobs(safe_bid)
    checks = ledger.list_checks(safe_bid)
    counts = _summarize(jobs)
    stage = batch_stage(batch, jobs)
    verification = verification_summary(jobs)
    out_dir = resolve_inside(exports_dir_rel, base=base) / safe_bid
    out_dir.mkdir(parents=True, exist_ok=True)

    eff = counts["efficiency"]
    md_lines = [
        f"# SPD 批次复盘 — {safe_bid}", "",
        f"- **导出时间**: {now_iso()}", f"- **阶段**: `{batch['phase']}` | **流程阶段**: `{stage}`",
        f"- **品牌**: {', '.join(batch['brands'])}", f"- **单批目标**: {batch['target']}",
        f"- **总任务**: {counts['total_jobs']} | **有效提交/公开**: {counts['positive']} | **原生回执**: {counts['native_receipts']} | **结果未明(禁重投)**: {counts['outcome_unknown']}",
        f"- **效率与油耗**: 覆盖 `{eff['executed_jobs']}/{counts['total_jobs']}` ({eff['coverage_rate'] * 100:.1f}%) | 已执行平均 `{eff['avg_turns_executed']}` 轮 | 提交回执率 `{eff['submitted_receipt_rate'] * 100:.1f}%` | 每回执 `{eff['turns_per_receipt']}` 轮（浏览器轮次，非模型 Token）",
        "", "## 分品牌汇总", "", "| 品牌 | 总任务 | 有效提交 | 结果未明 | 受阻/跳过 |", "|---|---:|---:|---:|---:|",
    ]
    for bname, bstat in sorted(counts["by_brand"].items()):
        md_lines.append(f"| {_md_escape(bname, redactor)} | {bstat['total']} | {bstat['positive']} | {bstat['unknown']} | {bstat['blocked']} |")
    md_lines.extend([
        "", "## 验证与收尾统计", "", "| 指标 | 值 |", "|---|---:|",
        f"| AV 发现 | {verification['av_detected']} |",
        f"| AV 调用 | {verification['av_calls']} |",
        f"| AV 交互尝试 | {verification['av_interaction_attempts']} |",
        f"| AV 交互 | {verification['av_interactions']} |",
        f"| AV 通过 | {verification['av_passed']} |",
        f"| AV 耗时(秒) | {verification['av_seconds']} |",
        f"| Skydive 派发 | {verification['skydive_dispatches']} |",
        f"| Skydive 通过 | {verification['skydive_passes']} |",
        f"| Skydive 耗时(秒) | {verification['skydive_seconds']} |",
    ])
    md_lines.extend(["", "## 逐站明细", "", "| 任务 ID | 轮次 | 品牌 | 站点 | 状态 | 原生回执 | 尝试 | 证据 | 说明 |", "|---|---:|---|---|---|---|---:|---|---|"])
    for j in jobs:
        reason = j["detail"].get("reason") or j["detail"].get("observation") or ""
        md_lines.append(
            f"| `{_md_escape(j['id'], redactor)}` | R{j['round']} | {_md_escape(j['brand'], redactor)} | "
            f"{_md_escape(j['domain'], redactor)} | {STATUS_LABELS.get(j['status'], j['status'])} | "
            f"{'是' if j['native_receipt'] else '否'} | {j['submit_attempts']} | "
            f"`{_md_escape(j['evidence_relpath'], redactor)}` | {_md_escape(reason, redactor)[:120]} |"
        )
    if checks:
        md_lines.extend(["", "## 公开核验计划", "", "| 计划日期 | 类型 | 状态 |", "|---|---|---|"])
        for c in checks:
            md_lines.append(f"| {c['due_date']} | {c['kind']} | {c['status']} |")
    md_path = out_dir / "复盘.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    csv_buf = io.StringIO()
    writer = csv.DictWriter(csv_buf, fieldnames=CSV_COLUMNS)
    writer.writeheader()
    for j in jobs:
        detail = j["detail"] or {}
        reason = detail.get("reason") or detail.get("observation") or ""
        writer.writerow({
            "job_id": safe_cell(j["id"], redactor), "round": j["round"], "brand": safe_cell(j["brand"], redactor),
            "domain": safe_cell(j["domain"], redactor), "status": j["status"], "status_label": STATUS_LABELS.get(j["status"], j["status"]),
            "native_receipt": "yes" if j["native_receipt"] else "no", "submit_attempts": j["submit_attempts"],
            "email_attempts": j["email_attempts"], "login_attempts": j["login_attempts"], "reusable": safe_cell(j["reusable"], redactor),
            "target_url": safe_cell(j["target_url"], redactor), "entry_url": safe_cell(j["entry_url"], redactor),
            "public_url": safe_cell(j["public_url"], redactor), "outbound_url": safe_cell(j["outbound_url"], redactor),
            "evidence_relpath": safe_cell(j["evidence_relpath"], redactor), "reason": safe_cell(reason, redactor),
            "updated_at": j["updated_at"],
            "stage": stage,
            "duplicate_checked": "yes" if detail.get("duplicate_checked") else ("no" if "duplicate_checked" in detail else ""),
            "duplicate_found": "yes" if detail.get("duplicate_found") else ("no" if "duplicate_found" in detail else ""),
            "submit_observation": safe_cell(detail.get("submit_observation") or detail.get("observation") or "", redactor),
            "problem_type": safe_cell(detail.get("problem_type") or "", redactor),
            "verification_kind": safe_cell(detail.get("verification_kind") or detail.get("av_stage") or "", redactor),
            "av_stage": safe_cell(detail.get("av_stage") or "", redactor),
            "av_outcome": safe_cell(detail.get("av_outcome") or "", redactor),
            "closing_state": safe_cell(detail.get("closing_state") or "", redactor),
            "follow_up": safe_cell(detail.get("follow_up") or "", redactor),
            "last_checked": j["updated_at"],
            "av_calls": int(detail.get("av_calls") or 0),
            "av_passed": int(detail.get("av_passed") or 0),
            "skydive_dispatches": int(detail.get("skydive_dispatches") or 0),
            "skydive_passes": int(detail.get("skydive_passes") or 0),
        })
    csv_path = out_dir / "逐站明细.csv"
    csv_path.write_text("\ufeff" + csv_buf.getvalue(), encoding="utf-8")

    files = {"markdown": to_rel_posix(md_path, base=base), "csv": to_rel_posix(csv_path, base=base)}
    if with_html:
        rows_html = "".join(
            f"<tr><td>{html.escape(safe_cell(j['id'], redactor))}</td><td>R{j['round']}</td>"
            f"<td>{html.escape(safe_cell(j['brand'], redactor))}</td><td>{html.escape(safe_cell(j['domain'], redactor))}</td>"
            f"<td>{html.escape(STATUS_LABELS.get(j['status'], j['status']))}</td>"
            f"<td>{'yes' if j['native_receipt'] else 'no'}</td></tr>"
            for j in jobs
        )
        html_path = out_dir / "看板.html"
        html_path.write_text(
            "<!doctype html><meta charset='utf-8'><title>SPD Batch Report</title>"
            "<style>body{font-family:-apple-system,sans-serif;max-width:1080px;margin:24px auto;padding:0 16px}"
            "table{border-collapse:collapse;width:100%}th,td{border:1px solid #ddd;padding:6px 8px;font-size:13px}"
            "th{background:#f5f5f7;text-align:left}</style>"
            f"<h1>SPD 批次看板 — {html.escape(safe_bid)}</h1>"
            f"<p>总任务: {counts['total_jobs']} | 有效提交: {counts['positive']} | 原生回执: {counts['native_receipts']}</p>"
            f"<table><thead><tr><th>Job</th><th>Round</th><th>Brand</th><th>Domain</th><th>Status</th><th>Receipt</th></tr></thead><tbody>{rows_html}</tbody></table>",
            encoding="utf-8",
        )
        files["html"] = to_rel_posix(html_path, base=base)

    summary = {"batch_id": safe_bid, "exported_at": now_iso(), "phase": batch["phase"], "stage": stage, "counts": counts, "verification": verification, "files": files}
    sum_path = out_dir / "summary.json"
    sum_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    files["summary"] = to_rel_posix(sum_path, base=base)
    return summary


def run_export(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd export", description="Export redacted Markdown/CSV/JSON from local SQLite.")
    parser.add_argument("--batch", required=True)
    parser.add_argument("--env", default=None)
    parser.add_argument("--html", action="store_true")
    args = parser.parse_args(list(argv))
    try:
        env = load_env(args.env, base=base, strict_permissions=True)
        redactor = SecretRedactor.from_env(env)
        ledger = Ledger(env.global_.paths.db_file, base=base, readonly=True, redactor=redactor)
        result = export_batch(ledger, args.batch, redactor=redactor, exports_dir_rel=env.global_.paths.exports_dir, with_html=args.html, base=base)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


__all__ = ["CSV_COLUMNS", "STATUS_LABELS", "export_batch", "run_export", "safe_cell"]

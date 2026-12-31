"""Local CNB + Ego command entry."""

import argparse
import json
import os
import subprocess
import sys
import time

import httpx

from authorization import EGO_FLOW, StartConfirmationRequired, authorization_summary, preflight_authorization
from preparation import prepare, PreparationError
from startup import busy_profiles, missing_fields
from runtime import Run, Stopped, read_json, write_json
from provision import check_device, provision, resolve_config, all_profiles
import scout
import scout_batch
import rolling
from brand import call_brand, serve_brand
from driver import coordinate, scout_wait, serve_checks, stop, stop_status
from ego import DEFAULT_EGO, EgoUnavailable, verify_profiles
from workflow import Campaign, SetupError, brand_readiness, inspect_assets, setup_summary


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", help="本次运行的独立目录")
    commands = parser.add_subparsers(dest="op", required=True)
    commands.add_parser("authorization", help="查看真实启动需一次确认的固定授权范围")
    commands.add_parser("verification", help="查看当前人机验证处理方式")
    commands.add_parser("guide", help="原样输出本机 Ego 官方手册")
    setup = commands.add_parser("setup-ego", help="初始化专用实例，核对或创建品牌档案和空间，不开批")
    setup.add_argument("--config", required=True)
    commands.add_parser("prepare", help="离线检查启动卡、历史、素材和占用，不连接浏览器").add_argument("--config", required=True)
    setup.add_argument("--with-scout",action="store_true",help="另外准备独立挖站档案")
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--config", required=True)
    preflight.add_argument("--ensure-ego", action="store_true", help="仅启动或复用已配置的 Ego 实例并核对档案，不启动投递")
    init = commands.add_parser("init")
    init.add_argument("--config", required=True)
    init.add_argument("--confirm-start", action="store_true")
    intake = commands.add_parser("intake")
    intake.add_argument("--file", required=True)
    intake.add_argument("--source", required=True)
    launch = commands.add_parser("launch", help="在新目录一次完成滚动开批、派单和收尾")
    launch.add_argument("--config", required=True)
    launch.add_argument("--goal", type=int, required=True)
    launch.add_argument("--previous", action="append", default=[])
    launch.add_argument("--reserve", help="已核实来源的独立候选清单，不带入旧回执或账号")
    launch.add_argument("--confirm-start", action="store_true")
    commands.add_parser("report", help="只读汇总原始收件与停机记录")
    loop = commands.add_parser("coordinate")
    loop.add_argument("--orca", action="store_true")
    loop.add_argument("--cycles", type=int)
    serve = commands.add_parser("serve")
    serve.add_argument("--brand", required=True)
    commands.add_parser("serve-checks")
    call = commands.add_parser("call")
    call.add_argument("--brand", required=True)
    call.add_argument("--request", required=True)
    call.add_argument("--wait", type=float, default=0)
    read = commands.add_parser("scout-read",help="只读公开页，必要时使用已登记的专用挖站档案")
    read.add_argument("--source",required=True)
    read.add_argument("--url",required=True)
    check = commands.add_parser("scout-filter",help="按排除表和在池目录批量筛选公开入口，不访问网页")
    check.add_argument("--source",required=True)
    check.add_argument("urls",nargs="+")
    batch = commands.add_parser("scout-batch",help="从公开搜索批量提取投稿入口、排重及初筛，不投稿")
    batch.add_argument("--source", required=True)
    mode = batch.add_mutually_exclusive_group(required=True)
    mode.add_argument("--query",help="仅公开关键词，发送至 searxng.world")
    mode.add_argument("--file",help="公开搜索结果文本文件")
    mode.add_argument("--next",action="store_true",help="处理剩余入口，不再搜索")
    demand = commands.add_parser("scout-wait")
    demand.add_argument("--after", type=int, required=True)
    demand.add_argument("--wait", type=float, default=45)
    commands.add_parser("stop")
    commands.add_parser("catalog", help="只读汇总跨品牌机会、未决记录和未领取任务")
    reuse = commands.add_parser("reuse-from",help="从已停止的历史批次提取可复用的公开入口")
    reuse.add_argument("--previous",required=True)
    commands.add_parser("status")
    args = parser.parse_args()
    if args.op == "guide":
        subprocess.run(["ego-browser", "skill"], check=True, timeout=10)
        return None
    if args.op == "verification":
        return {"verification_mode": "none", "guide": EGO_FLOW}
    if args.op == "authorization":
        return authorization_summary("pending_confirmation")
    if args.op == "setup-ego":
        if args.run:
            parser.error("setup-ego 不接受任务目录")
        return provision(read_json(args.config), with_scout=args.with_scout)
    if args.op in {"prepare","preflight"}:
        offline = args.op == "prepare"
        started = time.monotonic()
        config = resolve_config(prepare(read_json(args.config)))
        check_device(config)
        env, histories, excluded = Campaign._prepare(config)
        brands = env.enabled_brands()
        assets = inspect_assets(config, brands)
        simulated = config.get("simulation", False)
        if not offline and args.ensure_ego and args.run:
            parser.error("浏览器预检不接受已有任务目录，不可用于恢复任务")
        instance = {}
        requested = all_profiles(config)
        matches = dict.fromkeys(requested, None)
        connection_error = None
        busy = busy_profiles(config)
        if not simulated and not offline and not busy:
            try:
                matches = verify_profiles(requested, ego_cli=config.get("ego_cli", DEFAULT_EGO),
                                          ensure=args.ensure_ego, report=instance)
            except EgoUnavailable as exc:
                connection_error = str(exc)
        checked = {b:brand_readiness(cfg) for b,cfg in brands.items()}
        gaps = {b:missing_fields(checked[b],assets[b]) for b in brands}
        valid = not busy and (simulated or all(matches.get(b) for b in requested))
        orca = config.get("orca") or {}
        return {
            **setup_summary(config, brands),
            "ok": offline or valid, "simulation": simulated,
            "live_preflight_passed": not offline and not simulated and valid,
            "startup_state": "occupied" if busy else "offline" if offline else "blocked" if not valid
                            else "limited" if any(gaps.values()) else "preflight_passed",
            "scout": scout.policy(config,matches),
            "busy_brands": busy, "history_added":config["history_added"],
            "orca_requested": {"agent": orca.get("agent","codex"), "model":orca.get("model") or "inherited",
                               "effort": (orca.get("effort") if orca.get("model") else None) or "inherited"},
            "unconnected_actions":["official_outreach","directory_like","directory_comment"],
            "ego_instance": instance,
            "ego_connection_error": connection_error,
            "excluded_root_domains": len(excluded),
            "history_coverage": "not_verified",
            "candidate_mode": "auto" if config.get("sources") else "manual_intake",
            "verification_mode": "none",
            "authorization": preflight_authorization(config),
            "brands": {
                brand: {"ego_profile_matches": matches.get(brand),
                        "history_csv_checked": brand in histories,
                        "history_domains": len(histories.get(brand, ())),
                        "available_assets": assets[brand],
                        "card":config["card_check"].get(brand,{}),
                        "missing": gaps[brand],
                        "capture_pending":bool(config.get("capture_missing") and not assets[brand]["screenshot"] and not simulated),
                        **checked[brand]}
                for brand, cfg in brands.items()
            },
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    if not args.run:
        parser.error("此命令需要 --run")
    run = Run(args.run)
    if args.op == "report":
        summary = rolling.report(Campaign(run, readonly=True), stop_status(run))
        if not run.stop_file.exists():
            summary["stopped_confirmed"] = None
        return summary
    if args.op == "launch":
        return launch_rolling(run, args)
    if args.op == "scout-wait":
        return scout_wait(run, args.after, wait=args.wait)
    if args.op == "scout-filter":
        return scout.filter_candidates(run,args.source,args.urls)
    if args.op == "scout-batch":
        return scout_batch.batch(run,args.source,query=args.query,file=args.file)
    if args.op == "scout-read":
        try:
            return scout.read(run,args.source,args.url)
        except PreparationError:
            raise
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            return {"ok": False, "state": "unavailable", "reason": scout.read_failure(exc)}
    if args.op == "init":
        config = resolve_config(prepare(read_json(args.config)))
        check_device(config)
        if busy_profiles(config):
            raise PreparationError("本批档案仍在运行，未建立新任务")
        try:
            campaign = Campaign.initialize(run, config, confirm_start=args.confirm_start)
        except StartConfirmationRequired as exc:
            parser.error(str(exc))
        return {
            **setup_summary(campaign.config, campaign.brands),
            "scout": scout.policy(config),
            "ready": True, "simulation": bool(config.get("simulation")),
            "authorization": campaign.authorization,
            "brand_readiness": {brand: campaign.brand_readiness(brand) for brand in campaign.brands},
        }
    if args.op == "stop":
        run.mark_stopped()
    if args.op == "catalog":
        return rolling.catalog(Campaign(run, readonly=True))
    campaign = Campaign(run)
    if args.op == "reuse-from":
        if campaign.config.get("new_only") or not campaign.rolling:
            raise PreparationError("仅允许在开放历史复用的滚动批次导入，纯新站批次不导入")
        return rolling.import_routes(campaign, Campaign(Run(args.previous), readonly=True))
    if args.op == "intake":
        count = campaign.add_candidates(read_json(args.file), args.source)
        return {"imported": count, "skipped": dict(campaign.intake_skipped)}
    if args.op == "coordinate":
        return coordinate(campaign, use_orca=args.orca, cycles=args.cycles)
    if args.op == "serve":
        serve_brand(campaign, args.brand)
        return {"stopped": True}
    if args.op == "serve-checks":
        serve_checks(campaign)
        return {"stopped": True}
    if args.op == "call":
        return call_brand(campaign, args.brand, json.loads(args.request), wait=args.wait)
    if args.op == "stop":
        return stop(campaign)
    return {**campaign.status(), "scout":scout.policy(campaign.config), "stop_result": stop_status(run)}


def launch_rolling(run, args):
    start = time.time()
    if run.path.exists() and any(run.path.iterdir()):
        raise PreparationError("launch 只接受新的空目录，已停任务不恢复")
    config = resolve_config(prepare(read_json(args.config)))
    if config.get("simulation") or not args.confirm_start or args.goal < 1:
        raise PreparationError("launch 仅用于已确认的真实新批，目标须为正数")
    if (args.previous or args.reserve) and config.get("new_only"):
        raise PreparationError("纯新站配置不能导入历史入口")
    config.update(dispatch_mode="rolling", target_confirmed_receipts_per_brand=args.goal)
    check_device(config)
    if busy_profiles(config):
        raise PreparationError("品牌档案已占用")
    Campaign.validate_setup(config)
    prior = [Campaign(Run(path), readonly=True) for path in args.previous]
    for old in prior:
        if old.config.get("simulation") or not old.run.stop_file.exists() or not (stop_status(old.run) or {}).get("stopped_confirmed"):
            raise PreparationError("来源必须为已确认停止的真实任务")
    matches = verify_profiles(all_profiles(config), ego_cli=config.get("ego_cli", DEFAULT_EGO), ensure=True)
    if not all(matches.get(b) for b in all_profiles(config)):
        raise PreparationError("品牌或挖站档案不符")
    c = Campaign.initialize(run, config, confirm_start=True)
    try:
        # Even if the earlier run lacks a shared history folder, protect its actions.
        for old in prior:
            rolling.protect_actions(c, old)
        imports = [rolling.import_routes(c, old, carry=True) for old in prior]
        if args.reserve:
            leads = read_json(args.reserve)
            if not isinstance(leads,list) or any(not row.get("eligible_brands") for row in leads):
                raise PreparationError("补充清单必须逐站标明适用品牌")
            imports.append({"reserve":c.add_candidates(leads,"reserve_list")})
        write_json(run.local/"launch.json", {"started":start, "coordinator":time.time(), "imports":imports})
        coordinate(c, use_orca=True)
    finally:
        if not run.stop_file.exists():
            stop(c)
    result = rolling.report(c, stop_status(run))
    write_json(run.path/"report.json",result)
    return result


if __name__ == "__main__":
    try:
        result = main()
        if result is None:
            sys.exit(0)
        print(json.dumps(result, ensure_ascii=False))
        if result.get("ok") is False or result.get("stopped_confirmed") is False:
            sys.exit(2)
    except (PreparationError, SetupError, EgoUnavailable, Stopped) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        # The CNB library handles redaction for browser RPCs. Configuration
        # errors can contain input values, so don't dump validation details.
        print(json.dumps({"ok": False, "error": type(exc).__name__}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)

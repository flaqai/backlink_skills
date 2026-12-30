"""Local CNB + Ego command entry."""

import argparse
import json
import os
import subprocess
import sys
import time

from authorization import EGO_FLOW, StartConfirmationRequired, authorization_summary, preflight_authorization
from runtime import Run, Stopped, read_json
from provision import check_device, provision, resolve_config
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
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--config", required=True)
    preflight.add_argument("--ensure-ego", action="store_true", help="仅启动或复用已配置的 Ego 实例并核对档案，不启动投递")
    init = commands.add_parser("init")
    init.add_argument("--config", required=True)
    init.add_argument("--confirm-start", action="store_true")
    intake = commands.add_parser("intake")
    intake.add_argument("--file", required=True)
    intake.add_argument("--source", required=True)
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
    demand = commands.add_parser("scout-wait")
    demand.add_argument("--after", type=int, required=True)
    demand.add_argument("--wait", type=float, default=45)
    commands.add_parser("stop")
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
        return provision(read_json(args.config))
    if args.op == "preflight":
        started = time.monotonic()
        config = resolve_config(read_json(args.config))
        check_device(config)
        env, histories, excluded = Campaign._prepare(config)
        brands = env.enabled_brands()
        assets = inspect_assets(config, brands)
        simulated = config.get("simulation", False)
        if args.ensure_ego and args.run:
            parser.error("浏览器预检不接受已有任务目录，不可用于恢复任务")
        instance = {}
        matches = dict.fromkeys(brands, None)
        connection_error = None
        if not simulated:
            try:
                matches = verify_profiles(config["ego"], ego_cli=config.get("ego_cli", DEFAULT_EGO),
                                          ensure=args.ensure_ego, report=instance)
            except EgoUnavailable as exc:
                connection_error = str(exc)
        return {
            **setup_summary(config, brands),
            "ok": simulated or all(matches.get(b) for b in brands), "simulation": simulated,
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
                        **brand_readiness(cfg)}
                for brand, cfg in brands.items()
            },
            "elapsed_seconds": round(time.monotonic() - started, 3),
        }
    if not args.run:
        parser.error("此命令需要 --run")
    run = Run(args.run)
    if args.op == "init":
        config = resolve_config(read_json(args.config))
        check_device(config)
        try:
            campaign = Campaign.initialize(run, config, confirm_start=args.confirm_start)
        except StartConfirmationRequired as exc:
            parser.error(str(exc))
        return {
            **setup_summary(campaign.config, campaign.brands),
            "ready": True, "simulation": bool(config.get("simulation")),
            "authorization": campaign.authorization,
            "brand_readiness": {brand: campaign.brand_readiness(brand) for brand in campaign.brands},
        }
    if args.op == "stop":
        run.mark_stopped()
    campaign = Campaign(run)
    if args.op == "intake":
        return {"imported": campaign.add_candidates(read_json(args.file), args.source)}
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
    if args.op == "scout-wait":
        return scout_wait(run, args.after, wait=args.wait)
    if args.op == "stop":
        return stop(campaign)
    return {**campaign.status(), "stop_result": stop_status(run)}


if __name__ == "__main__":
    try:
        result = main()
        if result is None:
            sys.exit(0)
        print(json.dumps(result, ensure_ascii=False))
        if result.get("ok") is False or result.get("stopped_confirmed") is False:
            sys.exit(2)
    except (SetupError, EgoUnavailable, Stopped) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        # The CNB library handles redaction for browser RPCs. Configuration
        # errors can contain input values, so don't dump validation details.
        print(json.dumps({"ok": False, "error": type(exc).__name__}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)

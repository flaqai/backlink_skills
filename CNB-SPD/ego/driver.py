"""Control loop. Agent conversations handle sites, never the round transitions."""

from __future__ import annotations

import contextlib
import shlex
import subprocess
import sys
import time

from runtime import HERE, Stopped, owned_running, read_json, write_json
from brand import call_brand
from startup import reserve_profiles
from provision import check_device, all_profiles
import scout
import rolling
from ego import DEFAULT_EGO, verify_profiles, release_ego
from modules.orchestrator import verify_public_links
from workers import Workers
from workflow import OPEN, SetupError


def stop_status(run):
    path = run.local / "stop-result.json"
    if not path.exists():
        return None
    try:
        with run.lock("driver", blocking=False):
            return read_json(path)
    except BlockingIOError:
        return {**read_json(path), "stopped_confirmed": False, "coordinator_pending": True}


def stop_spaces(campaign, busy):
    run = campaign.run
    if campaign.config.get("simulation") or not (run.local/"scout-route.json").exists():
        return []
    pending = []
    bindings = dict(campaign.bindings)
    for i, _ in enumerate(campaign.config.get("sources", []), 1):
        role = f"scout-{i}"
        try:
            with run.lock(role, blocking=False):
                pass
        except BlockingIOError:
            pending.append(role)
            continue
        if campaign.config.get("scout_binding"):
            bindings["@"+role] = campaign.config["scout_binding"]
    for role,binding in bindings.items():
        if not (run.local/f"space-{role}.json").exists():
            continue
        if busy:
            pending.append(role)
            continue
        try:
            check_device(campaign.config)
            preserve = False
            if role in campaign.brands:
                with contextlib.closing(campaign.ledger.connect(readonly=True)) as db:
                    preserve = bool(db.execute(
                        "SELECT 1 FROM jobs WHERE brand=? AND (status='outcome_unknown' OR "
                        "(status IN ('in_progress','retry') AND submit_attempts>0)) LIMIT 1", (role,)).fetchone())
            release_ego(run,role,binding,ego_cli=campaign.config.get("ego_cli",DEFAULT_EGO),preserve=preserve)
        except Exception:
            pending.append(role)
    return pending


def stop(campaign, *, workers=None, from_driver=False):
    run = campaign.run
    run.mark_stopped()
    with run.lock("stop"):
        prior = run.local / "stop-result.json"
        # A previous result cannot account for a late startup acknowledgement.
        processes = run.stop_browsers()
        agents = (workers or Workers(campaign)).stop() if (run.local / "orca.json").exists() else []
        # A pre-upgrade job might still be external. Never poll or restart it.
        legacy_pending = (run.local / "desktop-pending.json").exists()
        spaces = stop_spaces(campaign, processes or agents)
        result = {"stopped_confirmed": not (processes or agents or legacy_pending or spaces),
                  "space_pending":spaces,
                  "browser_pending": processes, "orca_pending": agents, "legacy_pending": legacy_pending}
        if result["stopped_confirmed"] and getattr(campaign, "rolling", False):
            try:
                with run.lock("schedule"):
                    rolling.finalize_history(campaign)
            except (OSError, ValueError):
                result["history_warning"] = "历史拆分未完成，保留派单时的保守去重"
        write_json(prior, result)
    if not from_driver:
        deadline = time.monotonic() + 4
        while True:
            result = stop_status(run)
            if not result.get("coordinator_pending") or time.monotonic() >= deadline:
                return result
            time.sleep(0.1)
    return result


def browser_process(campaign, brand=None):
    # STOP is set before taking this lock, so a child is either refused or registered.
    with campaign.run.lock("stop"):
        campaign.run.active()
        return _spawn(campaign.run, brand)


def _spawn(run, brand):
    role = brand or "checks"
    path = run.local / f"browser-{role}.json"
    if path.exists() and owned_running(read_json(path), run.path):
        return None
    run.active()
    command = ["serve", "--brand", brand] if brand else ["serve-checks"]
    with (run.local / f"{role}.log").open("ab") as output:
        process = subprocess.Popen(
            [sys.executable, "-B", str(HERE / "index.py"), "--run", str(run.path), *command],
            stdout=output, stderr=output, start_new_session=True,
        )
    run.register_process(role, process.pid)
    return process


def background_checks(campaign, brand_names):
    campaign.run.active()
    for brand in brand_names:
        campaign.run.active()
        try:
            call_brand(campaign, brand, {"op": "poll_readbacks"}, wait=0)
        except OSError:
            campaign.run.active()
    if campaign.config.get("simulation"):
        return

    def guarded_fetch(url):
        import asyncio
        from modules.orchestrator import _default_public_fetch

        campaign.run.active()
        result = asyncio.run(_default_public_fetch(url))
        campaign.run.active()
        return result

    for batch in campaign.ledger.list_batches(limit=1000000):
        campaign.run.active()
        if batch["phase"] == "awaiting_checks":
            verify_public_links(campaign.ledger, batch["id"], fetch_fn=guarded_fetch, check_index=False)


def serve_checks(campaign):
    while not campaign.run.stop_file.exists():
        background_checks(campaign, [b for b in campaign.brands if (campaign.run.local / f"browser-{b}.json").exists()])
        time.sleep(5)


def scout_wait(run, after, *, wait=45):
    until = time.monotonic() + wait
    while True:
        run.active()
        event = read_json(run.local / "scout-demand.json")
        if event["generation"] > after and event.get("brands") != []:
            return {"state": "find_candidates", **event}
        if time.monotonic() >= until:
            return {"state": "waiting_demand"}
        time.sleep(0.5)


def coordinate(campaign, *, use_orca=False, cycles=None, tick_interval=0.4):
    run = campaign.run
    if cycles is not None and not campaign.config.get("simulation"):
        raise ValueError("限制轮数只用于模拟")
    if not use_orca and not campaign.config.get("simulation"):
        raise ValueError("生产运行需要可停止的 Orca 托管工作者")
    run.active()
    if campaign.config.get("simulation") and use_orca:
        if any(not src.get("fixture") for src in campaign.config.get("sources", [])):
            raise SetupError("模拟挖站需要本地 fixture 文件，示例配置仅供预检")
    if not campaign.config.get("simulation"):
        if not campaign.config.get("sources") and not campaign.ledger.list_sites(decision="candidate", limit=1):
            raise SetupError("缺少挖站来源 sources，也没有已导入的候选")
        if campaign.authorization["state"] != "confirmed":
            raise SetupError("本次运行未确认启动，不恢复浏览器")
    workers = Workers(campaign) if use_orca else None
    children = {}
    command = shlex.join([sys.executable, "-B", str(HERE / "index.py"), "--run", str(run.path)])
    last = None
    demand_path = run.local / "scout-demand.json"
    started_brands = set()
    refill_delay = 60
    refill_at = time.monotonic() + refill_delay
    # The supervisor is a single owner. Nothing should spawn after stop.
    with run.lock("driver", blocking=False), reserve_profiles(campaign):
        run.active()
        if not campaign.config.get("simulation"):
            check_device(campaign.config)
            report = {}
            requested = all_profiles(campaign.config)
            matches = verify_profiles(requested, ego_cli=campaign.config.get("ego_cli", DEFAULT_EGO),
                                      ensure=True, run=run, report=report)
            run.active()
            if not all(matches.get(b) for b in requested):
                raise SetupError("Ego 档案不符，未启动调度")
            scout.publish_route(campaign,matches)
            write_json(run.local / "instance.json", report)
        try:
            children["checks"] = browser_process(campaign)
            scouts_started = 0
            if workers and not campaign.rolling:
                workers.scouts(command)
            while True:
                run.active()
                checker = children["checks"]
                if checker is not None and checker.poll() is not None:
                    raise RuntimeError("回查进程已退出，保留原账本")
                if campaign.rolling:
                    for role, child in list(children.items()):
                        if role != "checks" and child is not None and child.poll() is not None:
                            rolling.mark_offline(campaign, role, "browser_service_exited")
                            del children[role]
                state = campaign.tick(limit_cycles=cycles)
                if state != last:
                    write_json(run.local / "last-stage.json", state)
                    last = state
                if state["state"] in {"simulation_done", "goal_reached"}:
                    break
                if state["state"] == "rolling":
                    # Request replenishment even if another brand has a queued or busy site.
                    now = time.monotonic()
                    demand = read_json(demand_path)
                    changed = set(state["need"]) != set(demand.get("brands", []))
                    if changed or (state["need"] and now >= refill_at):
                        run.active()
                        write_json(demand_path, {"generation":demand["generation"]+1,
                                   "batch":state["batch"], "brands":state["need"],
                                   "gaps":state["gaps"], "stock":state["stock"]})
                        refill_delay = 60 if changed or demand.get("stock") != state["stock"] else min(900,refill_delay*2)
                        refill_at = now + refill_delay
                if state["state"] == "waiting_candidates":
                    now = time.monotonic()
                    if now >= refill_at:
                        run.active()
                        demand = read_json(demand_path)
                        write_json(demand_path, {**demand, "generation": demand["generation"] + 1})
                        refill_delay = min(900, refill_delay * 2)
                        refill_at = now + refill_delay
                    time.sleep(max(tick_interval, 2))
                    continue
                batch = run.current()
                if batch and state["state"] in {"round1", "round2", "rolling"}:
                    demand = read_json(demand_path)
                    if state["state"] == "round1" and demand["batch"] != batch:
                        run.active()
                        write_json(demand_path, {"generation": demand["generation"] + 1, "batch": batch})
                        refill_delay = 60
                        refill_at = time.monotonic() + refill_delay
                    needed = state["active"] if campaign.rolling else {
                        j["brand"] for j in campaign.ledger.list_jobs(batch) if j["status"] in OPEN}
                    for brand in sorted(needed):
                        run.active()
                        if brand not in children:
                            children[brand] = browser_process(campaign, brand)
                        process = children[brand]
                        if process is not None and process.poll() is not None:
                            if campaign.rolling:
                                rolling.mark_offline(campaign, brand, "browser_service_exited")
                                continue
                            raise RuntimeError(f"{brand} 的浏览器服务已退出，保留原账本")
                        if workers and brand not in started_brands and not campaign.config.get("simulation"):
                            try:
                                workers.brand(brand, command)
                            except (RuntimeError, OSError, subprocess.SubprocessError):
                                if not campaign.rolling:
                                    raise
                                run.active()
                                rolling.mark_offline(campaign, brand, "dispatch_unconfirmed")
                                continue
                            started_brands.add(brand)
                if workers and state["state"] == "rolling" and state["need"]:
                    count = min(len(campaign.config.get("sources", [])), sum(state["gaps"].values()))
                    if count > scouts_started:
                        workers.scouts(command, limit=count)
                        scouts_started = count
                time.sleep(tick_interval)
        except (Stopped, KeyboardInterrupt):
            pass
        finally:
            if (run.local / "current.json").exists():
                stop(campaign, workers=workers, from_driver=True)
            for child in children.values():
                if child is not None:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        child.wait(timeout=1)
    return read_json(run.local / "stop-result.json")

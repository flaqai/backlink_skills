"""Control loop. Agent conversations handle sites, never the round transitions."""

from __future__ import annotations

import contextlib
import shlex
import subprocess
import sys
import time

from runtime import HERE, Stopped, owned_running, read_json, write_json
from brand import call_brand
from provision import check_device
from ego import DEFAULT_EGO, verify_profiles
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
        result = {"stopped_confirmed": not (processes or agents or legacy_pending),
                  "browser_pending": processes, "orca_pending": agents, "legacy_pending": legacy_pending}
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
        if event["generation"] > after:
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
    with run.lock("driver", blocking=False):
        run.active()
        if not campaign.config.get("simulation"):
            check_device(campaign.config)
            report = {}
            matches = verify_profiles(campaign.bindings, ego_cli=campaign.config.get("ego_cli", DEFAULT_EGO),
                                      ensure=True, run=run, report=report)
            run.active()
            if not all(matches.get(b) for b in campaign.brands):
                raise SetupError("Ego 档案不符，未启动调度")
            write_json(run.local / "instance.json", report)
        try:
            children["checks"] = browser_process(campaign)
            if workers:
                workers.scouts(command)
            while True:
                run.active()
                checker = children["checks"]
                if checker is not None and checker.poll() is not None:
                    raise RuntimeError("回查进程已退出，保留原账本")
                state = campaign.tick(limit_cycles=cycles)
                if state != last:
                    write_json(run.local / "last-stage.json", state)
                    last = state
                if state["state"] in {"simulation_done", "goal_reached"}:
                    break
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
                if batch and state["state"] in {"round1", "round2"}:
                    demand = read_json(demand_path)
                    if state["state"] == "round1" and demand["batch"] != batch:
                        run.active()
                        write_json(demand_path, {"generation": demand["generation"] + 1, "batch": batch})
                        refill_delay = 60
                        refill_at = time.monotonic() + refill_delay
                    jobs = campaign.ledger.list_jobs(batch)
                    for brand in sorted({j["brand"] for j in jobs if j["status"] in OPEN}):
                        run.active()
                        if brand not in children:
                            children[brand] = browser_process(campaign, brand)
                        process = children[brand]
                        if process is not None and process.poll() is not None:
                            raise RuntimeError(f"{brand} 的浏览器服务已退出，保留原账本")
                        if workers and brand not in started_brands and not campaign.config.get("simulation"):
                            workers.brand(brand, command)
                            started_brands.add(brand)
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

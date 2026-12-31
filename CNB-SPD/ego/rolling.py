"""Opt-in rolling dispatch. SQLite remains the only source of submission facts."""
from collections import Counter
from contextlib import closing
from datetime import datetime
import time

from runtime import read_json, write_json
from modules.ledger import POSITIVE_STATUSES
from modules.recon import root_domain
from modules.orchestrator import schedule_public_checks


def mark_offline(campaign, brand, reason):
    if campaign.rolling:
        campaign.run.active()
        write_json(campaign.run.local / f"offline-{brand}.json", {"reason": reason})


def offline(campaign):
    return {b: read_json(p)["reason"] for b in campaign.brands
            if (p := campaign.run.local / f"offline-{b}.json").exists()}


def opportunities(campaign, jobs, sites):
    """Cross-brand routes only. Discard previous identity, form data and evidence."""
    pairs = {(root_domain(j["domain"]), j["brand"]) for j in jobs}
    for j in jobs:
        if (not j["native_receipt"] or j["status"] not in POSITIVE_STATUSES
                or j["reusable"] in {"no", "wait", "brand"}):
            continue
        site = sites.get(j["domain"])
        if not site:
            continue
        for b in sorted(campaign._eligible(site)):
            key = (root_domain(site["domain"]), b)
            if key in pairs or campaign.ledger.has_history(b, site["domain"]):
                continue
            pairs.add(key)
            yield b, site, {"receipt_job": j["id"]}


def snapshot(campaign, jobs, sites):
    confirmed = [j for j in jobs if j["native_receipt"] and j["status"] in POSITIVE_STATUSES]
    return {
        "receipts": len(confirmed),
        "reuse_assigned": sum(j["detail"].get("source") in {"reuse","prior_receipt"} for j in jobs),
        "reuse_confirmed": sum(j["detail"].get("source") in {"reuse","prior_receipt"} for j in confirmed),
        "reuse_candidates": [{"brand": b, "domain": s["domain"], **proof}
                             for b, s, proof in opportunities(campaign, jobs, sites)],
        "read_only": [j["id"] for j in jobs if j["status"] == "outcome_unknown"],
        "not_claimed": [j["id"] for j in jobs if j["status"] == "queued"],
        "offline": offline(campaign),
    }


def tick(campaign, open_states):
    """Called under the existing scheduling lock. At most one open job per brand."""
    c, run, db = campaign, campaign.run, campaign.ledger
    batch = run.current() or "C000001"
    if run.current() and db.get_batch(batch)["config"].get("mode") != "rolling":
        raise ValueError("旧批次不能切换调度方式")
    if not run.current():
        if not db.list_batches(limit=1):
            db.create_batch(batch, brands=list(c.brands), target=c.goal or 1,
                            verification_mode="none", verification_ui_frozen=False,
                            authorized=True, config={"target_mode":"per_brand" if c.goal else "continuous",
                                                     "mode":"rolling"})
        if db.get_batch(batch)["config"].get("mode") != "rolling":
            raise ValueError("不能将旧批次切换为滚动运行")
        run.select_batch(batch)
    # No history scans on idle polls. Also check brand failures independently of SQLite.
    disconnected = offline(c)
    with closing(db.connect(readonly=True)) as con:
        version = tuple(con.execute("SELECT (SELECT max(id) FROM job_events), (SELECT count(*) FROM sites)").fetchone())
    now = time.monotonic()
    key = (version, tuple(disconnected))
    prior = getattr(c, "_rolling_cache", None)
    if prior and prior[0] == key and now < prior[1]:
        return prior[2]
    jobs = db.list_jobs(batch)
    active = {j["brand"] for j in jobs if j["status"] in open_states}
    quotas = c._quotas()
    if not any(quotas.values()):
        db.release_excess_queued_jobs(batch)
        if not any(j["status"] in open_states - {"queued"} for j in jobs):
            if db.get_batch(batch)["phase"] == "round1":
                schedule_public_checks(db, batch)
            return {"state":"goal_reached", "batch":batch}
    ready = {b:1 for b in c.brands if quotas[b] and b not in active and b not in disconnected}
    sites = {s["domain"]:s for s in db.list_sites(decision="candidate", limit=1000000)}
    if getattr(c, "_pool_size", None) != len(sites):
        write_json(run.local/"scout-pool.json",sorted({root_domain(d) for d in sites}))
        c._pool_size = len(sites)
    reused = []
    available = list(opportunities(c, jobs, sites))
    for b, site, proof in available:
        if ready.get(b):
            reused.append((b, site, proof))
            ready[b] = 0
    used = {root_domain(j["domain"]) for j in jobs}
    fresh = list(c._new_sites(ready, used)) if any(ready.values()) else []
    if reused or fresh:
        for number, rows in ((2, reused), (1, fresh)):
            if rows:
                run.active()
                c._insert(batch, number, rows)
                active.update(b for b,_,_ in rows)
        c._update_origins()
    # Count an in-flight job once. A proven route may serve multiple brands,
    # but a fresh domain only supplies one first visit until a receipt arrives.
    stock = Counter(active)
    stock.update(b for b, _, _ in available)
    stock.subtract(b for b, _, _ in reused)
    fresh_options = []
    for site in sites.values():
        if root_domain(site["domain"]) in used:
            continue
        options = [b for b in c._eligible(site, honor_assignment=True)
                   if b not in disconnected and quotas[b] and not db.has_history(b, site["domain"])]
        if site["source_meta"].get("source") == "prior_receipt":
            stock.update(options)
        elif options:
            fresh_options.append(options)
    for options in sorted(fresh_options, key=len):
        stock[max(options, key=lambda b: quotas[b] - stock[b])] += 1
    gaps = {b: quotas[b] - stock[b] for b in c.brands if b not in disconnected and quotas[b] > stock[b]}
    need = sorted(gaps, key=gaps.get, reverse=True)
    stalled = [j["brand"] for j in jobs if j["status"] == "queued" and
               time.time() - datetime.fromisoformat(j["updated_at"]).timestamp() > 120]
    state = {"state":"rolling","batch":batch,"active":sorted(active - disconnected.keys()),
             "offline":disconnected,"unclaimed_over_2m":stalled,"need":need, "gaps":gaps,
             "stock":{b:stock[b] for b in c.brands}}
    c._rolling_cache = (key, now + 30, state)
    return state


def catalog(campaign):
    """Read-only projection, including receipts that arrived after their original round."""
    db = campaign.ledger
    with closing(db.connect(readonly=True)) as con:
        jobs = [db._row_to_job(row) for row in con.execute("SELECT * FROM jobs ORDER BY rowid")]
    sites = {s["domain"]:s for s in db.list_sites(decision="candidate", limit=1000000)}
    report = snapshot(campaign, jobs, sites)
    report["unresolved_open"] = [j["id"] for j in jobs if j["status"] == "unavailable"
                                 and not (j["submit_attempts"] or j["login_attempts"] or j["email_attempts"])]
    report["distinct_sites"] = len(sites)
    report["brand_assignments"] = dict(Counter(j["brand"] for j in jobs))
    report["submission_attempts"] = sum(j["submit_attempts"] for j in jobs)
    report["confirmed_by_brand"] = dict(Counter(j["brand"] for j in jobs
                if j["native_receipt"] and j["status"] in POSITIVE_STATUSES))
    return report


def import_routes(current, previous, *, carry=False):
    """Explicit handover. Never carry old authorization, identity, counts or payloads."""
    current.run.active()
    if not current.rolling or current.config.get("new_only"):
        raise ValueError("仅开放历史复用的滚动批次可导入")
    if current.config.get("simulation") != previous.config.get("simulation"):
        raise ValueError("模拟与真实批次不能混用")
    if not previous.run.stop_file.exists() or not read_json(previous.run.local/"stop-result.json").get("stopped_confirmed"):
        raise ValueError("来源批次尚未确认停止")
    from urllib.parse import urlsplit
    from preparation import host
    grouped = {}
    # Unclaimed public leads are not proof. Only carry explicitly requested,
    # unused, evidence-backed scout discoveries from a cleanly stopped run.
    unused = []
    visited = previous._domains_used() if carry else set()
    for route in catalog(previous)["reuse_candidates"]:
        b = route["brand"]
        if b not in current.brands or host(current.brands[b].public.home_url) != host(previous.brands[b].public.home_url):
            continue
        grouped.setdefault(route["domain"], set()).add(b)
    rows = []
    for site in previous.ledger.list_sites(decision="candidate", limit=1000000):
        domain = site["domain"]
        meta = site["source_meta"]
        if (carry and root_domain(domain) not in visited
                and (str(meta.get("source","")).startswith("scout-") or meta.get("source")=="backlog")
                and meta.get("free_evidence") and not meta.get("assigned_brand")):
            brands = [b for b in previous._eligible(site) if b in current.brands and
                      host(current.brands[b].public.home_url)==host(previous.brands[b].public.home_url)
                      and not current.ledger.has_history(b, domain)]
            u = urlsplit(site["entry_url"])
            if brands and not u.query and not u.fragment and (u.hostname or "").removeprefix("www.") == domain:
                unused.append({"entry_url":site["entry_url"],"eligible_brands":brands,
                               "categories":site["categories"],"free_evidence":meta["free_evidence"],
                               "requires_registration_email":meta.get("requires_registration_email",False)})
        if domain not in grouped:
            continue
        url = urlsplit(site["entry_url"])
        if url.query or url.fragment or (url.hostname or "").removeprefix("www.") != domain:
            continue
        rows.append({"entry_url":site["entry_url"],"eligible_brands":sorted(grouped[domain]),
                     "categories":site["categories"],"requires_registration_email":
                     site["source_meta"].get("requires_registration_email",False)})
    count = current.add_candidates(rows,"prior_receipt")
    stats = {"imported":count, "skipped":dict(current.intake_skipped)}
    if carry:
        stats["backlog"] = current.add_candidates(unused, "backlog")
        stats["backlog_skipped"] = dict(current.intake_skipped)
    return stats


def finalize_history(campaign):
    """After a clean stop, separate discovery from submission risk. Never rewrite legacy runs."""
    from preparation import remember_history
    from urllib.parse import urlsplit
    from hashlib import sha256
    from pathlib import Path
    cfg, run = campaign.config, campaign.run
    if not (campaign.rolling and run.stop_file.exists() and cfg.get("history_dir") and not cfg.get("simulation")):
        return
    with closing(campaign.ledger.connect(readonly=True)) as con:
        discovered = [r[0] for r in con.execute("SELECT domain FROM sites ORDER BY domain")]
        held = {b:set() for b in campaign.brands}
        for brand,url in con.execute("""SELECT brand,entry_url FROM jobs WHERE native_receipt=1
                OR submit_attempts>0 OR login_attempts>0 OR email_attempts>0
                OR status NOT IN ('queued','unavailable','blocked','ineligible','paid_only','skipped')"""):
            u=urlsplit(url)
            held[brand].add(f"{u.scheme}://{u.netloc}")
    folder=Path(cfg["history_dir"]).expanduser()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    name=sha256(str(run.path).encode()).hexdigest()[:24]
    write_json(folder/f"discovered-{name}.json",discovered)
    remember_history(cfg,run,held)


def protect_actions(current, previous):
    from preparation import host
    with closing(previous.ledger.connect(readonly=True)) as db:
        for b, domain in db.execute("""SELECT DISTINCT brand,domain FROM jobs WHERE
                submit_attempts>0 OR login_attempts>0 OR email_attempts>0 OR native_receipt=1
                OR status NOT IN ('queued','unavailable','blocked','ineligible','paid_only','skipped')"""):
            if b in current.brands and host(current.brands[b].public.home_url)==host(previous.brands[b].public.home_url):
                current.ledger.add_history(b,domain,route="prior_action")


def report(c, stopped):
    """Small projection for the operator. Never include config, actions or form contents."""
    sites = {s["domain"]:s["source_meta"].get("source","") for s in
             c.ledger.list_sites(decision="candidate", limit=1000000)}
    jobs = [j for batch in c.ledger.list_batches(limit=1000000) for j in c.ledger.list_jobs(batch["id"])]
    receipts = [j for j in jobs if j["native_receipt"] and j["status"] in POSITIVE_STATUSES]
    progress = c.progress()
    goal = all(v["remaining"]==0 for v in progress.values())
    clean = bool(stopped and stopped.get("stopped_confirmed")
                 and c.run.stop_file.exists() and not any(stopped.get(k) for k in
                 ("space_pending","browser_pending","orca_pending","legacy_pending","coordinator_pending")))
    result = {"goal_met":goal, "stopped_confirmed":clean, "progress":progress,
              "jobs":dict(Counter(j["status"] for j in jobs)),
              "domains":len({j["domain"] for j in receipts}),
              "receipts_by_origin":dict(Counter(sites.get(j["domain"],"unknown") for j in receipts)),
              "intake":dict(Counter(sites.values())),
              "cross_brand":sum(j["detail"].get("source")=="reuse" for j in receipts),
              "attempts":sum(j["submit_attempts"] for j in jobs),
              "unknown":[j["id"] for j in jobs if j["status"]=="outcome_unknown"],
              "offline":offline(c)}
    if stopped:
        result["pending"] = {key:stopped[key] for key in
            ("space_pending","browser_pending","orca_pending","legacy_pending","coordinator_pending","history_warning")
            if stopped.get(key)}
    path = c.run.local/"launch.json"
    if path.exists():
        info=read_json(path)
        saved = c.run.path/"report.json"
        if saved.exists():
            end = info["started"] + read_json(saved)["elapsed_seconds"]
        elif stopped:
            end = (c.run.local/"stop-result.json").stat().st_mtime
        else:
            end = time.time()
        result.update(elapsed_seconds=round(end-info["started"],1),
                      preparation_seconds=round(info["coordinator"]-info["started"],1))
    return result

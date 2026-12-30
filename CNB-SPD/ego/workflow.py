"""Small continuous scheduler on CNB's existing site, batch and job ledger."""

from __future__ import annotations

import csv
import hashlib
import ipaddress
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from authorization import apply_cnb_policies, confirm_authorization, is_simulation, read_run_authorization
from runtime import read_json, write_json
from modules.config import EnvConfig, SecretRedactor
from modules.ledger import Ledger, POSITIVE_STATUSES
from modules.orchestrator import schedule_public_checks, score_site_for_brand
from modules.paths import validate_safe_id
from modules.recon import assert_public_host, clean_url, root_domain

OPEN = {"queued", "in_progress", "retry", "verification"}


def has_configured_email(*addresses):
    for address in addresses:
        address = address.strip()
        local, separator, domain = address.partition("@")
        if separator and local and domain and "@" not in domain and not any(char.isspace() for char in address):
            return True
    return False


def brand_readiness(cfg):
    secrets = cfg.secrets
    return {
        "registration_email_available": has_configured_email(secrets.login_email, secrets.business_email),
        "registration_authorized": cfg.policies.allow_register,
        "verification_review_enabled": cfg.policies.verification_ui,
        "contact_email_configured": has_configured_email(
            secrets.public_contact_email, secrets.general_contact_email, secrets.business_email,
        ),
        "outreach_sender_configured": has_configured_email(secrets.feishu_sender_email, secrets.gmail_sender_email),
        "mailbox_access": "not_checked",
    }


class Campaign:
    def __init__(self, run):
        self.run = run
        self.config = read_json(run.local / "config.json")
        self.authorization = read_run_authorization(self.config)
        self.env = EnvConfig.model_validate(self.config["cnb"])
        self.brands = self.env.enabled_brands()
        self.review = "verification_review" in self.authorization.get("allowed", {})
        if self.authorization["state"] == "confirmed":
            apply_cnb_policies(self.brands, review=self.review)
        self.bindings = self.config["ego"]
        self.width = self.config.get("sites_per_brand", 2)
        self.ledger = Ledger(self.env.global_.paths.db_file, base=run.path, redactor=SecretRedactor.from_env(self.env))

    @classmethod
    def validate_setup(cls, config):
        simulation = is_simulation(config)
        env = EnvConfig.model_validate(config["cnb"])
        bindings = config["ego"]
        brands = env.enabled_brands()
        if not brands or set(bindings) != set(brands):
            raise ValueError("每个启用品牌都需要独立的 Ego 档案")
        if len({item["profile_id"] for item in bindings.values()}) != len(bindings):
            raise ValueError("两个品牌不能使用同一个 Ego 档案")
        width = config.get("sites_per_brand", 2)
        if type(width) is not int or width <= 0:
            raise ValueError("sites_per_brand 必须为正整数")
        if not simulation:
            # A fresh isolated ledger must not stand in for the existing brand history.
            if set(config.get("history_csv", {})) != set(brands):
                raise ValueError("每品牌必须指定已核对的历史 CSV，含在审和未决提交")
            apply_cnb_policies(brands)
        histories = config.get("history_csv", {})
        if not set(histories) <= set(brands):
            raise ValueError("历史 CSV 含未启用品牌")
        for path in histories.values():
            with Path(path).open(encoding="utf-8-sig") as stream:
                if "domain" not in (csv.DictReader(stream).fieldnames or ()):
                    raise ValueError("历史 CSV 缺 domain 列")
        return brands

    @classmethod
    def initialize(cls, run, config, *, confirm_start=False):
        authorization = confirm_authorization(config, confirm_start=confirm_start)
        validated_brands = cls.validate_setup(config)
        if authorization["state"] == "confirmed":
            cnb = config["cnb"]
            brands = dict(cnb["brands"])
            for name, brand in validated_brands.items():
                brands[name] = {**brands[name], "policies": brand.policies.model_dump()}
            config = {**config, "cnb": {**cnb, "brands": brands}}
        run.initialize()
        write_json(run.local / "config.json", {**config, "startup_authorization": authorization})
        campaign = cls(run)
        for brand, path in config.get("history_csv", {}).items():
            with Path(path).open(encoding="utf-8-sig") as stream:
                for row in csv.DictReader(stream):
                    value = str(row.get("domain") or "").strip()
                    host = urlsplit(value if "://" in value else f"https://{value}").hostname
                    if host and "." in host:
                        campaign.ledger.add_history(brand, host, route="provided_history")
        return campaign

    def add_candidates(self, rows, source):
        added = 0
        with self.run.lock("schedule"):
            known = {site["domain"] for site in self.ledger.list_sites(limit=1000000)}
            for row in rows:
                self.run.active()
                url = clean_url(str(row["entry_url"]))
                parsed = urlsplit(url)
                domain = (parsed.hostname or "").removeprefix("www.")
                brands = row.get("eligible_brands", row.get("brands", list(self.brands)))
                if not isinstance(brands, list) or not brands or not set(brands) <= set(self.brands):
                    raise ValueError("候选品牌与本次运行范围不符")
                assigned = row.get("assigned_brand")
                if assigned is not None and assigned not in brands:
                    raise ValueError("首轮领取品牌必须在适用品牌内")
                needs_email = row.get("requires_registration_email", False)
                if not isinstance(needs_email, bool):
                    raise ValueError("注册邮箱要求必须为布尔值")
                if not domain or parsed.username or parsed.password:
                    raise ValueError("候选入口无效")
                self._check_source_url(parsed)
                evidence = row.get("free_evidence")
                meta = {"source": source, "eligible_brands": brands, "assigned_brand": assigned,
                        "requires_registration_email": needs_email}
                if evidence is not None:
                    if not isinstance(evidence, dict) or not isinstance(evidence.get("url"), str) or not isinstance(evidence.get("excerpt"), str):
                        raise ValueError("免费依据需要站方链接和简短摘录")
                    link = urlsplit(evidence["url"])
                    excerpt = evidence["excerpt"].strip()
                    if not link.hostname or root_domain(link.hostname) != root_domain(domain) or link.username or link.password or not excerpt:
                        raise ValueError("免费依据须来自同一目录的站方页面")
                    self._check_source_url(link)
                    meta["free_evidence"] = {"url": evidence["url"], "excerpt": excerpt[:280]}
                self.run.active()
                if domain in known:
                    continue
                self.ledger.upsert_site(
                    domain, entry_url=url, decision="candidate", reason="candidate_intake",
                    categories=row.get("categories", []), source_meta=meta,
                )
                known.add(domain)
                added += 1
        return added

    def _check_source_url(self, parsed):
        host = parsed.hostname
        if self.config.get("simulation"):
            local = host == "localhost" or host.endswith(".test")
            try:
                local |= ipaddress.ip_address(host).is_loopback
            except ValueError:
                pass
            if not local or parsed.scheme not in {"http", "https"}:
                raise ValueError("模拟只接受本地地址和保留测试域名")
        else:
            if parsed.scheme != "https":
                raise ValueError("目录入口必须使用 HTTPS")
            assert_public_host(host, parsed.port or 443)

    def _domains_used(self):
        return {
            root_domain(job["domain"])
            for batch in self.ledger.list_batches(limit=1000000)
            for job in self.ledger.list_jobs(batch["id"])
        }

    def brand_readiness(self, brand):
        return brand_readiness(self.brands[brand])

    def _eligible(self, site, *, honor_assignment=False):
        meta = site["source_meta"]
        possible = meta.get("eligible_brands", meta.get("brands", self.brands))
        assigned = meta.get("assigned_brand") if honor_assignment else None
        for brand in possible:
            if brand not in self.brands or (assigned is not None and assigned != brand):
                continue
            if meta.get("requires_registration_email"):
                readiness = self.brand_readiness(brand)
                if not (readiness["registration_email_available"] and readiness["registration_authorized"]):
                    continue
            yield brand

    def _new_sites(self, quotas, used):
        for site in self.ledger.list_sites(decision="candidate", limit=1000000):
            domain = root_domain(site["domain"])
            if domain in used:
                continue
            options = [b for b in self._eligible(site, honor_assignment=True)
                       if quotas.get(b, 0) > 0 and not self.ledger.has_history(b, site["domain"])]
            if not options:
                continue
            brand = min(options, key=lambda b: (-score_site_for_brand(site, self.brands[b]), -quotas[b], b))
            quotas[brand] -= 1
            used.add(domain)
            yield brand, site, {}
            if not any(quotas.values()):
                return

    def _reuse_sites(self, jobs, quotas):
        pairs = {(root_domain(j["domain"]), j["brand"]) for j in jobs}
        sites = {s["domain"]: s for s in self.ledger.list_sites(limit=1000000)}
        for job in jobs:
            if job["round"] != 1 or not job["native_receipt"] or job["status"] not in POSITIVE_STATUSES:
                continue
            # A valid receipt proves a route, while brand-specific restrictions still apply.
            if job["reusable"] in {"no", "wait", "brand"} or job["domain"] not in sites:
                continue
            site = sites[job["domain"]]
            if site["decision"] != "candidate":
                continue
            for brand in sorted(self._eligible(site)):
                key = (root_domain(site["domain"]), brand)
                if quotas.get(brand, 0) <= 0 or key in pairs or self.ledger.has_history(brand, site["domain"]):
                    continue
                quotas[brand] -= 1
                pairs.add(key)
                yield brand, site, {"receipt_job": job["id"]}

    def _insert(self, batch, round_no, picks):
        existing = {job["id"] for job in self.ledger.list_jobs(batch)}
        for brand, site, proof in picks:
            self.run.active()
            source = "reuse" if proof else ("reserve" if round_no == 2 else "discovered")
            domain = site["domain"]
            marker = hashlib.sha256(root_domain(domain).encode()).hexdigest()[:14]
            job_id = f"{batch}-{brand}-{marker}"
            # Replaying a partially persisted cycle must not create another job.
            if job_id in existing:
                continue
            existing.add(job_id)
            public = self.brands[brand].public
            meta = site["source_meta"]
            self.ledger.create_job(
                job_id=job_id, batch_id=batch, brand=brand, domain=domain, round_num=round_no,
                target_url=(public.target_pages or [public.home_url])[0],
                entry_url=site["entry_url"], detail={
                    "source": source, "assigned_brand": brand,
                    "requires_registration_email": bool(meta.get("requires_registration_email")),
                    "free_evidence": meta.get("free_evidence"), **proof,
                },
            )

    def _update_origins(self, brand):
        # Include only origins ever assigned to this brand in the local run. The
        # CNB job additionally checks the specific site's domain and target.
        seen = set()
        for batch in self.ledger.list_batches(limit=1000000):
            for job in self.ledger.list_jobs(batch["id"], brand=brand):
                parsed = urlsplit(job["entry_url"])
                seen.add(f"{parsed.scheme}://{parsed.netloc}")
        write_json(self.run.local / f"origins-{brand}.json", sorted(seen))

    def _commit_plan(self, path):
        plan = read_json(path)
        batch_id, round_no, picks = plan["batch"], plan["round"], plan["picks"]
        self.run.active()
        known = {b["id"] for b in self.ledger.list_batches(limit=1000000)}
        if batch_id not in known:
            self.ledger.create_batch(
                batch_id, brands=list(self.brands), target=2 * self.width,
                verification_mode="deferred_av_then_skydive" if self.review else "none",
                verification_ui_frozen=self.review,
                authorized=True, config={"target_mode": "per_brand", "mode": "continuous_ego"},
            )
        self._insert(batch_id, round_no, picks)
        for brand in self.brands:
            self._update_origins(brand)
        self.run.active()
        if round_no == 2:
            self.ledger.set_batch_phase(batch_id, "round2", actor="cnb-ego")
        self.run.select_batch(batch_id)
        path.unlink()
        return {"state": f"round{round_no}", "batch": batch_id, "jobs": len(picks)}

    def tick(self, *, limit_cycles=None):
        with self.run.lock("schedule"):
            self.run.active()
            pending = self.run.local / "plan.json"
            if pending.exists():
                return self._commit_plan(pending)
            batch_id = self.run.current()
            if batch_id:
                batch = self.ledger.get_batch(batch_id)
                jobs = self.ledger.list_jobs(batch_id)
                if any(j["status"] in OPEN for j in jobs):
                    waiting = any(j["status"] == "verification" for j in jobs)
                    ordinary = any(j["status"] in {"queued", "in_progress", "retry"} for j in jobs)
                    return {"state": batch["phase"], "batch": batch_id,
                            "stage": "verification" if waiting and not ordinary else "ordinary"}
                if batch["phase"] == "round1":
                    quotas = dict.fromkeys(self.brands, self.width)
                    reused = list(self._reuse_sites(jobs, quotas))
                    reserves = list(self._new_sites(quotas, self._domains_used())) if any(quotas.values()) else []
                    write_json(pending, {"batch": batch_id, "round": 2, "picks": reused + reserves})
                    return {**self._commit_plan(pending), "reuse": len(reused), "reserve": len(reserves)}
                if batch["phase"] == "round2":
                    self.run.active()
                    checks = schedule_public_checks(self.ledger, batch_id)
                    if not checks:
                        self.ledger.set_batch_phase(batch_id, "completed", actor="cnb-ego")
                    return {"state": "cycle_closed", "batch": batch_id, "checks": len(checks)}
            count = len(self.ledger.list_batches(limit=1000000))
            if limit_cycles is not None and count >= limit_cycles:
                return {"state": "simulation_done"}
            picks = list(self._new_sites(dict.fromkeys(self.brands, self.width), self._domains_used()))
            if not picks:
                return {"state": "waiting_candidates"}
            next_id = f"C{count + 1:06d}"
            self.run.active()
            write_json(pending, {"batch": next_id, "round": 1, "picks": picks})
            return self._commit_plan(pending)

    def status(self):
        batches = []
        for b in self.ledger.list_batches(limit=1000000):
            jobs = self.ledger.list_jobs(b["id"])
            batches.append({
                "batch": b["id"], "phase": b["phase"],
                "jobs": dict(Counter(j["status"] for j in jobs)),
                "confirmed": sum(1 for j in jobs if j["native_receipt"] and j["status"] in POSITIVE_STATUSES),
                "unknown": [j["id"] for j in jobs if j["status"] == "outcome_unknown"],
                "verification_unresolved": [
                    {"job_id": j["id"], "brand": j["brand"], "domain": j["domain"],
                     "reason": j["detail"].get("reason", "")}
                    for j in jobs if j["detail"].get("verification_unresolved")
                ],
            })
        return {
            "stopped": self.run.stop_file.exists(), "current": self.run.current(), "batches": batches,
            "candidate_count": len(self.ledger.list_sites(decision="candidate", limit=1000000)),
            "authorization": self.authorization,
            "brand_readiness": {brand: self.brand_readiness(brand) for brand in self.brands},
        }

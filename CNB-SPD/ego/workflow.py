"""Small continuous scheduler on CNB's existing site, batch and job ledger."""

from __future__ import annotations

import csv
import hashlib
import ipaddress
import shutil
import rolling
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from authorization import apply_cnb_policies, confirm_authorization, is_simulation, read_run_authorization
from runtime import read_json, write_json
from preparation import merge_history, remember_history
from modules.config import EnvConfig, SecretRedactor
from modules.ledger import Ledger, POSITIVE_STATUSES
from modules.orchestrator import schedule_public_checks, score_site_for_brand
from modules.paths import MAX_UPLOAD_BYTES, resolve_brand_assets_dir
from modules.recon import assert_public_host, clean_url, root_domain

HUMAN_CHECK = "需要人机验证，未提交"
OPEN = {"queued", "in_progress", "retry", "verification"}


GOAL = "target_confirmed_receipts_per_brand"


class SetupError(ValueError):
    """Only static operator guidance may be printed to the terminal."""


def csv_domains(path, columns=("domain",)):
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        key = next((k for k in columns if k in (rows.fieldnames or [])), None)
        if not key:
            raise SetupError("CSV 需要 " + " / ".join(columns) + " 列")
        for row in rows:
            value = (row.get(key) or "").strip()
            host = urlsplit(value if "://" in value else f"https://{value}").hostname
            if not host or "." not in host or any(c.isspace() for c in host):
                raise SetupError("CSV 含无效目录域名")
            yield host


def inspect_assets(config, brands, *, run=None):
    """Only explicitly supplied files. Expose short upload names, never source paths."""
    files = config.get("asset_files", {})
    if not isinstance(files, dict) or not set(files) <= set(brands):
        raise SetupError("asset_files 只能指定本批启用的品牌")
    roles = ("logo", "screenshot")
    report = {}
    for name, brand in brands.items():
        requested = files.get(name, {})
        if not isinstance(requested, dict) or not set(requested) <= set(roles):
            raise SetupError("素材仅支持 logo 和 screenshot")
        report[name] = dict.fromkeys(roles, None)
        for role, path in requested.items():
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise SetupError("素材请填写本机绝对路径")
            src = Path(path)
            suffix = src.suffix.lower()
            if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
                raise SetupError("素材只接受 PNG、JPEG 或 WebP")
            try:
                if src.is_symlink() or not src.is_file() or not 0 < src.stat().st_size <= MAX_UPLOAD_BYTES:
                    continue
                with src.open("rb") as stream:
                    header = stream.read(12)
            except OSError:
                continue
            valid = ((suffix == ".png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
                     or (suffix == ".webp" and header[:4] == b"RIFF" and header[8:] == b"WEBP")
                     or (suffix in {".jpg", ".jpeg"} and header.startswith(b"\xff\xd8\xff")))
            if not valid:
                continue
            dest = role + suffix
            if run:
                folder = resolve_brand_assets_dir(name, brand.public.assets_dir or f"assets/{name.lower()}", base=run.path)
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                with src.open("rb") as stream, (folder / dest).open("xb") as out:
                    shutil.copyfileobj(stream, out)
            report[name][role] = dest
    return report


def setup_summary(config, brands):
    return {
        "browser": "ego", "sites_per_brand": config.get("sites_per_brand", 2),
        GOAL: config.get(GOAL), "new_only": config.get("new_only", False),
        "scout_count": len(config.get("sources", [])),
        "target_urls": {b: (v.public.target_pages or [v.public.home_url])[0] for b, v in brands.items()},
    }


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
        "verification_review_enabled": False,
        "contact_email_configured": has_configured_email(
            secrets.public_contact_email, secrets.general_contact_email, secrets.business_email,
        ),
        "outreach_sender_configured": has_configured_email(secrets.feishu_sender_email, secrets.gmail_sender_email),
        "mailbox_access": "not_checked",
        "logged_in_identity": "not_checked",
        "login_email_configured": has_configured_email(secrets.login_email),
        "registration_password_configured": bool(secrets.register_password or secrets.password_options),
        "phone_configured": bool(secrets.phone),
        "description_configured": bool(cfg.public.short_description.strip()),
        "categories_configured": bool(cfg.public.categories),
        "brand_policy": cfg.policies.model_dump(),
    }


class Campaign:
    def __init__(self, run, *, readonly=False):
        self.run = run
        self.config = read_json(run.local / "config.json")
        self.authorization = read_run_authorization(self.config)
        self.env = EnvConfig.model_validate(self.config["cnb"])
        self.brands = self.env.enabled_brands()
        if self.authorization["state"] == "confirmed":
            apply_cnb_policies(self.brands)
        self.bindings = self.config["ego"]
        self.goal = self.config.get(GOAL)
        self.rolling = self.config.get("dispatch_mode") == "rolling"
        self.width = self.config.get("sites_per_brand", 2)
        self.ledger = Ledger(self.env.global_.paths.db_file, base=run.path, readonly=readonly, redactor=SecretRedactor.from_env(self.env))

    @classmethod
    def validate_setup(cls, config):
        return cls._prepare(config)[0].enabled_brands()

    @staticmethod
    def _prepare(config):
        if config.get("dispatch_mode", "rounds") not in ("rolling", "rounds"):
            raise SetupError("dispatch_mode 只支持 rolling 或 rounds")
        simulation = is_simulation(config)
        # The shared schema still needs a unique integer. It never selects Ego profiles.
        if not config.get("ego") or not config.get("cnb", {}).get("brands"):
            raise SetupError("缺少 ego 档案或 cnb.brands 品牌信息")
        raw = {name: dict(row) for name, row in config["cnb"]["brands"].items()}
        serial = max([0] + [int(row.get("bitbrowser_seq") or 0) for row in raw.values()])
        for name in sorted(raw):
            if raw[name].get("bitbrowser_seq") is None:
                serial += 1
                raw[name]["bitbrowser_seq"] = serial
        env = EnvConfig.model_validate({**config["cnb"], "brands":raw})
        bindings = config["ego"]
        brands = env.enabled_brands()
        if not brands or set(bindings) != set(brands) or len({b.lower() for b in brands}) != len(brands):
            raise SetupError("每个启用品牌都需要独立的 Ego 档案")
        if any(not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip()
               for k in ("profile_id", "profile_name")) for item in bindings.values()):
            raise SetupError("Ego 档案编号和名称不能为空")
        if len({item["profile_id"] for item in bindings.values()}) != len(bindings):
            raise SetupError("两个品牌不能使用同一个 Ego 档案")
        width = config.get("sites_per_brand", 2)
        if type(width) is not int or width <= 0:
            raise SetupError("sites_per_brand 必须为正整数")
        if GOAL in config and (type(config[GOAL]) is not int or config[GOAL] <= 0):
            raise SetupError("每品牌回执目标必须为正整数")
        sources = config.get("sources", [])
        if not isinstance(sources, list) or any(
            not isinstance(src, dict) or not (simulation and src.get("fixture") or
            isinstance(src.get("brief"), str) and src["brief"].strip()) for src in sources
        ):
            raise SetupError("sources 需要逐项填写挖站范围 brief")
        if type(config.get("new_only", False)) is not bool:
            raise SetupError("new_only 应为布尔值")
        exclusions = config.get("exclude_csv", [])
        if not isinstance(exclusions, list) or (config.get("new_only") and not exclusions):
            raise SetupError("只挖新站需要提供旧候选排除清单 exclude_csv")
        if config.get("new_only") and not sources:
            raise SetupError("只挖新站需要填写 sources 挖站范围")
        if "target_urls" in config:
            if not isinstance(config["target_urls"], dict) or set(config["target_urls"]) != set(brands):
                raise SetupError("本批目标页必须覆盖全部启用品牌")
            for name, brand in brands.items():
                brand.public.target_pages = [config["target_urls"][name]]
        for brand in brands.values():
            url = (brand.public.target_pages or [brand.public.home_url])[0]
            home = urlsplit(brand.public.home_url)
            if not isinstance(url, str) or any(ch.isspace() or ord(ch) < 32 for ch in url) or "\\" in url:
                raise SetupError("目标页格式无效")
            target = urlsplit(url)
            if (not target.hostname or target.hostname.removeprefix("www.") != (home.hostname or "").removeprefix("www.")
                    or target.username is not None or target.password is not None
                    or target.port != home.port or target.scheme != "https" and not simulation):
                raise SetupError("目标页必须使用品牌官网域名及 HTTPS")
        if not simulation:
            # A fresh isolated ledger must not stand in for the existing brand history.
            if set(config.get("history_csv", {})) != set(brands):
                raise SetupError("每品牌必须指定已核对的历史 CSV，含在审和未决提交")
            apply_cnb_policies(brands)
        histories = config.get("history_csv", {})
        if not set(histories) <= set(brands):
            raise SetupError("历史 CSV 含未启用品牌")
        histories = {b: set(csv_domains(path)) for b, path in histories.items()}
        excluded = {root_domain(d) for path in exclusions for d in csv_domains(path, ("domain", "url", "entry_url"))}
        merge_history(config, histories, excluded)
        if config.get("new_only"):
            excluded.update(root_domain(d) for domains in histories.values() for d in domains)
        return env, histories, excluded

    @classmethod
    def initialize(cls, run, config, *, confirm_start=False):
        authorization = confirm_authorization(config, confirm_start=confirm_start)
        env, histories, excluded = cls._prepare(config)
        config = {**config, "cnb": env.model_dump(by_alias=True, mode="json")}
        inspect_assets(config, env.enabled_brands())
        if (run.path / "assets").exists() or (run.path / "assets").is_symlink():
            raise SetupError("本次运行需要全新目录，已有素材不能混用")
        run.initialize()
        config["available_assets"] = inspect_assets(config, env.enabled_brands(), run=run)
        config.pop("asset_files", None)
        if config.get("exclude_csv"):
            write_json(run.local / "excluded.json", sorted(excluded))
        write_json(run.local / "config.json", {**config, "startup_authorization": authorization})
        campaign = cls(run)
        for brand, domains in histories.items():
            for host in domains:
                campaign.ledger.add_history(brand, host, route="provided_history")
        return campaign

    def add_candidates(self, rows, source):
        added = 0
        self.intake_skipped = Counter()
        with self.run.lock("schedule"):
            with closing(self.ledger.connect(readonly=True)) as db:
                known = {root_domain(row[0]) for row in db.execute("SELECT domain FROM sites")}
            existing = set(known)
            if self.config.get("exclude_csv"):
                known.update(read_json(self.run.local / "excluded.json"))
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
                root = root_domain(domain)
                if root in known:
                    self.intake_skipped["in_pool" if root in existing else "excluded"] += 1
                    continue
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
                self.ledger.upsert_site(
                    domain, entry_url=url, decision="candidate", reason="candidate_intake",
                    categories=row.get("categories", []), source_meta=meta,
                )
                known.add(root)
                existing.add(root)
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

    def progress(self):
        # Read one snapshot across rounds. A public check alone is not a receipt.
        params = tuple(POSITIVE_STATUSES)
        marks = ",".join("?" for _ in params)
        with closing(self.ledger.connect(readonly=True)) as db:
            counts = dict(db.execute(
                f"SELECT brand, count(DISTINCT domain) FROM jobs WHERE native_receipt=1 "
                f"AND status IN ({marks}) GROUP BY brand", params))
        return {brand: {"confirmed": counts.get(brand, 0),
                        "remaining": max(0, self.goal - counts.get(brand, 0)) if self.goal else None}
                for brand in self.brands}

    def _quotas(self):
        if self.goal is None:
            return dict.fromkeys(self.brands, self.width)
        return {b: min(self.width, p["remaining"]) for b, p in self.progress().items()}

    def _domains_used(self):
        with closing(self.ledger.connect(readonly=True)) as db:
            return {root_domain(row[0]) for row in db.execute("SELECT DISTINCT domain FROM jobs")}

    def brand_readiness(self, brand):
        return {**brand_readiness(self.brands[brand]),
                "available_assets": self.config.get("available_assets", {}).get(brand, {})}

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
        with closing(self.ledger.connect(readonly=True)) as db:
            loads = Counter(dict(db.execute("SELECT brand, COUNT(*) FROM jobs GROUP BY brand")))
        candidates = self.ledger.list_sites(decision="candidate", limit=1000000)
        if self.rolling:
            candidates.sort(key=lambda row:(row["source_meta"].get("source") != "prior_receipt", row["updated_at"]))
        for site in candidates:
            domain = root_domain(site["domain"])
            if domain in used:
                continue
            options = [b for b in self._eligible(site, honor_assignment=True)
                       if quotas.get(b, 0) > 0 and not self.ledger.has_history(b, site["domain"])]
            if not options:
                continue
            def priority(b):
                score = score_site_for_brand(site, self.brands[b])
                if self.rolling:
                    return (loads[b], -score, b)
                return (-score, loads[b], -quotas[b], b)
            brand = min(options, key=priority)
            loads[brand] += 1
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
            if self.rolling and not proof and site["source_meta"].get("source") == "prior_receipt":
                source = "prior_receipt"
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

    def _update_origins(self):
        # One compact scan for every brand, including earlier rounds.
        seen = {b:set() for b in self.brands}
        with closing(self.ledger.connect(readonly=True)) as db:
            for brand, url in db.execute("SELECT DISTINCT brand, entry_url FROM jobs"):
                parsed = urlsplit(url)
                seen[brand].add(f"{parsed.scheme}://{parsed.netloc}")
        remember_history(self.config, self.run, seen)
        for brand, origins in seen.items():
            write_json(self.run.local / f"origins-{brand}.json", sorted(origins))

    def _commit_plan(self, path):
        plan = read_json(path)
        batch_id, round_no, picks = plan["batch"], plan["round"], plan["picks"]
        self.run.active()
        known = {b["id"] for b in self.ledger.list_batches(limit=1000000)}
        if batch_id not in known:
            self.ledger.create_batch(
                batch_id, brands=list(self.brands), target=2 * self.width,
                verification_mode="none",
                verification_ui_frozen=False,
                authorized=True, config={"target_mode": "per_brand", "mode": "continuous_ego"},
            )
        self._insert(batch_id, round_no, picks)
        self._update_origins()
        self.run.active()
        if round_no == 2:
            self.ledger.set_batch_phase(batch_id, "round2", actor="cnb-ego")
        self.run.select_batch(batch_id)
        path.unlink()
        return {"state": f"round{round_no}", "batch": batch_id, "jobs": len(picks)}

    def tick(self, *, limit_cycles=None):
        with self.run.lock("schedule"):
            self.run.active()
            if self.rolling:
                if limit_cycles is not None:
                    raise SetupError("滚动投递不使用轮次上限")
                return rolling.tick(self, OPEN)
            pending = self.run.local / "plan.json"
            if pending.exists():
                return self._commit_plan(pending)
            batch_id = self.run.current()
            if batch_id:
                batch = self.ledger.get_batch(batch_id)
                jobs = self.ledger.list_jobs(batch_id)
                if any(j["status"] in OPEN for j in jobs):
                    return {"state": batch["phase"], "batch": batch_id, "stage": "ordinary"}
                if batch["phase"] == "round1":
                    quotas = self._quotas()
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
            quotas = self._quotas()
            if not any(quotas.values()):
                return {"state": "goal_reached"}
            count = len(self.ledger.list_batches(limit=1000000))
            if limit_cycles is not None and count >= limit_cycles:
                return {"state": "simulation_done"}
            picks = list(self._new_sites(quotas, self._domains_used()))
            if not picks:
                return {"state": "waiting_candidates"}
            next_id = f"C{count + 1:06d}"
            self.run.active()
            write_json(pending, {"batch": next_id, "round": 1, "picks": picks})
            return self._commit_plan(pending)

    def status(self):
        progress = self.progress()
        stage = self.run.local / "last-stage.json"
        registry = self.run.local / "orca.json"
        roles = read_json(registry)["roles"] if registry.exists() else {}
        assigned, waiting = Counter(), Counter()
        batches = []
        for b in self.ledger.list_batches(limit=1000000):
            jobs = self.ledger.list_jobs(b["id"])
            assigned.update(j["brand"] for j in jobs)
            waiting.update(j["brand"] for j in jobs if j["status"] == "queued")
            batches.append({
                "batch": b["id"], "phase": b["phase"],
                "jobs": dict(Counter(j["status"] for j in jobs)),
                "confirmed": sum(1 for j in jobs if j["native_receipt"] and j["status"] in POSITIVE_STATUSES),
                "unknown": [j["id"] for j in jobs if j["status"] == "outcome_unknown"],
                "verification_unresolved": [
                    {"job_id": j["id"], "brand": j["brand"], "domain": j["domain"],
                     "reason": j["detail"].get("reason", "")}
                    for j in jobs if j["detail"].get("verification_unresolved") or j["detail"].get("reason") == HUMAN_CHECK
                ],
            })
        return {
            **setup_summary(self.config, self.brands),
            "dispatch_mode": self.config.get("dispatch_mode","rounds"),
            **({"rolling":rolling.snapshot(self, self.ledger.list_jobs(self.run.current()),
                 {s["domain"]:s for s in self.ledger.list_sites(decision="candidate",limit=1000000)})}
               if self.rolling and self.run.current() else {}),
            "dispatch": {b: {"assigned": assigned[b], "queued": waiting[b],
                  "preview": read_json(self.run.local/f"preview-{b}.json").get("state") if (self.run.local/f"preview-{b}.json").exists() else None,
                  "worker": ("dispatch_ack" if roles.get("brand-"+b, {}).get("dispatch_id")
                             else "requested" if "brand-"+b in roles else "no_dispatch")}
                 for b in self.brands},
            "progress": progress, "goal_met": all(p["remaining"] == 0 for p in progress.values()),
            "last_stage": read_json(stage) if stage.exists() else None,
            "startup_instance": read_json(self.run.local / "instance.json")
                                if (self.run.local / "instance.json").exists() else None,
            "stopped": self.run.stop_file.exists(), "current": self.run.current(), "batches": batches,
            "candidate_count": len(self.ledger.list_sites(decision="candidate", limit=1000000)),
            "authorization": self.authorization,
            "brand_readiness": {brand: self.brand_readiness(brand) for brand in self.brands},
        }

"""Batch lifecycle, routing, Round-2 reuse/replenish, public-link & index verification, audit, and Orca dispatch."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlsplit
from uuid import uuid4

import httpx

from .bitbrowser import BitBrowserClient, detect_proxy, save_profiles_cache
from .config import BrandConfig, EnvConfig, SecretRedactor, load_env
from .export import export_batch
from .ledger import Ledger, POSITIVE_STATUSES, batch_stage, now_iso
from .paths import SPD_ROOT, append_local_log, ensure_local_dirs, resolve_evidence_path, resolve_inside, to_rel_posix, validate_safe_id
from .receipt import url_matches_target
from .recon import UA, _stream_fetch_hop_safe, clean_url, probe_many, root_domain, same_domain
from .verification import verification_summary

NON_DETAIL_PATH_RE = re.compile(r"(?i)(^|/)(?:submit|add-tool|search|category|tag|login|register|dashboard|admin|account|api|oauth|auth|checkout)([/.-]|$)")
RELATED_LABEL_RE = re.compile(r"(?i)recommended|related|sponsored|alternative|similar|相关推荐|类似产品")
STAGE_BLOCKING_STATUSES = frozenset({"queued", "in_progress", "retry", "verification"})


def score_site_for_brand(site: dict[str, Any], brand: BrandConfig) -> int:
    score = 3 * len({c.lower() for c in (site.get("categories") or [])} & {c.lower() for c in brand.public.categories})
    access = set(site.get("access") or [])
    if "guest" in access: score += 3
    if "google" in access and "google" in brand.public.login_methods: score += 2
    if "register" in access and not brand.policies.allow_register: score -= 5
    if site.get("free_signal"): score += 2
    return score


def _select_target_url(site: dict[str, Any], bcfg: BrandConfig) -> str:
    """Match directory category/topic against brand target_pages before falling back (P1-02)."""
    pages = list(bcfg.public.target_pages or [])
    if not pages:
        return bcfg.public.home_url
    if len(pages) == 1:
        return pages[0]
    haystack = " ".join([
        " ".join(site.get("categories") or []),
        str(site.get("domain") or ""),
        str(site.get("entry_url") or ""),
        str(site.get("reason") or ""),
    ]).lower()
    tokens = {t for t in re.split(r"[^a-z0-9]+", haystack) if len(t) >= 3 and t not in {"http", "https", "www", "com", "org", "net", "submit", "tool", "tools", "free"}}
    best_url, best_score = "", 0
    for url in pages:
        path_tokens = {t for t in re.split(r"[^a-z0-9]+", urlsplit(url).path.lower()) if len(t) >= 3}
        overlap = len(tokens & path_tokens)
        if overlap > best_score:
            best_url, best_score = url, overlap
    return best_url if best_score > 0 else pages[0]


def assign_round1(
    ledger: Ledger,
    env: EnvConfig,
    brands: Sequence[str],
    target: int,
    *,
    existing_domains: set[str] | None = None,
    target_mode: str = "total",
    brand_quotas: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Assign Round-1 domains; supports unified total cap OR independent per_brand quotas (BP-01)."""
    if target_mode not in ("total", "per_brand"):
        raise ValueError(f"Unsupported target_mode: {target_mode}")
    quotas = (
        {b: max(0, int(brand_quotas[b])) for b in brands if b in env.brands and b in brand_quotas}
        if brand_quotas is not None
        else ({b: int(target) for b in brands if b in env.brands} if target_mode == "per_brand" else None)
    )
    total_cap = sum(quotas.values()) if quotas is not None else int(target)
    if total_cap <= 0:
        return []
    # Scan full candidate pool (up to 5000) and deduplicate by registrable root_domain so apex + submit subdomain never collide in the same batch (P0-01/P0-04)
    used_roots = {root_domain(d) for d in (existing_domains or set()) if d}
    candidates = [s for s in ledger.list_sites(decision="candidate", limit=max(total_cap * 20, 5000)) if s["domain"] not in (existing_domains or set())]
    brand_counts: Counter[str] = Counter()
    chosen: list[dict[str, Any]] = []
    for site in candidates:
        if len(chosen) >= total_cap:
            break
        rdom = root_domain(site["domain"])
        if rdom and rdom in used_roots:
            continue
        eligible = [
            b for b in brands
            if b in env.brands
            and not ledger.has_history(b, site["domain"])
            and (quotas is None or brand_counts[b] < quotas.get(b, 0))
        ]
        if not eligible:
            continue
        eligible.sort(key=lambda b: (-score_site_for_brand(site, env.brands[b]), brand_counts[b], b))
        winner = eligible[0]
        brand_counts[winner] += 1
        if rdom:
            used_roots.add(rdom)
        bcfg = env.brands[winner]
        chosen.append({"brand": winner, "domain": site["domain"], "entry_url": site["entry_url"], "target_url": _select_target_url(site, bcfg), "score": score_site_for_brand(site, bcfg)})
    return chosen


def create_batch_with_jobs(
    ledger: Ledger,
    env: EnvConfig,
    *,
    batch_id: str,
    brands: Sequence[str],
    target: int,
    target_mode: str = "total",
    verification_mode: str = "none",
    verification_ui_frozen: bool = False,
    authorized: bool = False,
) -> dict[str, Any]:
    assignments = assign_round1(ledger, env, brands, target, target_mode=target_mode)
    config: dict[str, Any] = {"default_effort": env.global_.default_effort, "target_mode": target_mode}
    if verification_mode == "deferred_av_then_skydive":
        config["stage"] = "ordinary" if assignments else "discovering"
        config["stage_updated_at"] = now_iso()
    batch = ledger.create_batch(
        batch_id,
        brands=brands,
        target=target,
        verification_mode=verification_mode,
        verification_ui_frozen=verification_ui_frozen,
        authorized=authorized,
        config=config,
    )
    seq: Counter[str] = Counter()
    for item in assignments:
        seq[item["brand"]] += 1
        ledger.create_job(job_id=f"{batch_id}-{item['brand']}-R1-{seq[item['brand']]:03d}", batch_id=batch_id, brand=item["brand"], domain=item["domain"], round_num=1, target_url=item["target_url"], entry_url=item["entry_url"], detail={"routing_score": item["score"]})
    return {"batch": batch, "assigned_jobs": len(assignments), "target_mode": target_mode}


def replenish_brand_jobs(
    ledger: Ledger,
    env: EnvConfig,
    batch_id: str,
    *,
    discover_fn: Callable[[], int] | None = None,
) -> int:
    """Replenish Round-1 jobs strictly against verified native_receipts + active pipeline (NEVER counting outcome_unknown; P0-01)."""
    batch = ledger.get_batch(batch_id)
    if batch["phase"] in ("archived", "completed"):
        raise ValueError(f"Batch {batch_id} is terminal ({batch['phase']}); cannot replenish")
    ledger.release_excess_queued_jobs(batch_id, actor="replenish")
    all_jobs = ledger.list_jobs(batch_id)
    r1_jobs = [j for j in all_jobs if j["round"] == 1]
    used_domains = {j["domain"] for j in all_jobs}
    mode = str((batch.get("config") or {}).get("target_mode") or "total")

    def _compute_need() -> tuple[dict[str, int] | None, int]:
        if mode == "per_brand":
            q: dict[str, int] = {}
            for b in batch["brands"]:
                b_jobs = [j for j in all_jobs if j["brand"] == b]
                # Count ONLY verified native receipts + currently runnable jobs (NOT outcome_unknown or non-native rows!)
                verified_native = sum(1 for j in b_jobs if j["native_receipt"] and j["status"] in POSITIVE_STATUSES)
                active_open = sum(1 for j in b_jobs if j["status"] in STAGE_BLOCKING_STATUSES)
                deficit = max(0, int(batch["target"]) - (verified_native + active_open))
                if deficit > 0:
                    q[b] = deficit
            return q, sum(q.values())
        verified_native = sum(1 for j in all_jobs if j["native_receipt"] and j["status"] in POSITIVE_STATUSES)
        active_open = sum(1 for j in all_jobs if j["status"] in STAGE_BLOCKING_STATUSES)
        need_tot = max(0, int(batch["target"]) - (verified_native + active_open))
        return None, need_tot

    quotas, total_need = _compute_need()
    if total_need <= 0:
        return 0

    def _pick() -> list[dict[str, Any]]:
        if mode == "per_brand" and quotas is not None:
            return assign_round1(ledger, env, list(quotas), int(batch["target"]), existing_domains=used_domains, target_mode="per_brand", brand_quotas=quotas)
        return assign_round1(ledger, env, batch["brands"], total_need, existing_domains=used_domains)

    picks = _pick()
    if len(picks) < total_need and discover_fn is not None:
        if discover_fn() > 0:
            picks = _pick()

    seq_by_brand = Counter(j["brand"] for j in r1_jobs)
    for item in picks:
        seq_by_brand[item["brand"]] += 1
        ledger.create_job(job_id=f"{batch_id}-{item['brand']}-R1-{seq_by_brand[item['brand']]:03d}", batch_id=batch_id, brand=item["brand"], domain=item["domain"], round_num=1, target_url=item["target_url"], entry_url=item["entry_url"], detail={"routing_reason": "batch_replenishment"})
    return len(picks)


def expand_round2(ledger: Ledger, env: EnvConfig, batch_id: str) -> int:
    batch = ledger.get_batch(batch_id)
    if batch["phase"] in ("archived", "completed"):
        raise ValueError(f"Batch {batch_id} is terminal ({batch['phase']}); Round-2 expansion blocked")
    ledger.release_excess_queued_jobs(batch_id, actor="expand_round2")
    jobs = ledger.list_jobs(batch_id)
    r1 = [j for j in jobs if j["round"] == 1]
    if not r1 or any(j["status"] in STAGE_BLOCKING_STATUSES for j in r1):
        raise ValueError("Round 1 must finish (no queued/in_progress/retry/verification jobs) before Round 2")
    mode = str((batch.get("config") or {}).get("target_mode") or "total")
    existing_pairs = {(j["domain"], j["brand"]) for j in jobs}
    brands_by_domain: dict[str, set[str]] = {}
    for j in jobs:
        brands_by_domain.setdefault(j["domain"], set()).add(j["brand"])
    sites_by_dom = {s["domain"]: s for s in ledger.list_sites(limit=5000)}
    # P0-02: Track remaining quota per brand (including already-active jobs) so R2 never over-queues past target
    brand_remaining: dict[str, int] = {}
    if mode == "per_brand":
        for b in batch["brands"]:
            b_jobs = [x for x in jobs if x["brand"] == b]
            cur_native = sum(1 for x in b_jobs if x["native_receipt"] and x["status"] in POSITIVE_STATUSES)
            cur_open = sum(1 for x in b_jobs if x["status"] in STAGE_BLOCKING_STATUSES)
            brand_remaining[b] = max(0, int(batch["target"]) - (cur_native + cur_open))
    created, seq_no = 0, sum(1 for j in jobs if j["round"] == 2)
    for j in r1:
        eligible_reuse = j["status"] in (POSITIVE_STATUSES | {"duplicate"}) and j["reusable"] == "yes"
        brand_fallback = j["reusable"] == "brand" and j["status"] in ("blocked", "ineligible") and j["submit_attempts"] == 0 and j["email_attempts"] == 0 and j["login_attempts"] == 0 and not j["native_receipt"]
        if not (eligible_reuse or brand_fallback) or (brand_fallback and len(brands_by_domain.get(j["domain"], set())) > 1):
            continue
        site_info = sites_by_dom.get(j["domain"]) or {"domain": j["domain"], "entry_url": j["entry_url"], "categories": []}
        for brand in batch["brands"]:
            if (j["domain"], brand) in existing_pairs or brand not in env.brands or ledger.has_history(brand, j["domain"]):
                continue
            if mode == "per_brand" and brand_remaining.get(brand, 0) <= 0:
                continue
            seq_no += 1
            bcfg = env.brands[brand]
            ledger.create_job(job_id=f"{batch_id}-{brand}-R2-{seq_no:03d}", batch_id=batch_id, brand=brand, domain=j["domain"], round_num=2, target_url=_select_target_url(site_info, bcfg), entry_url=j["entry_url"], detail={"routing_reason": "Round-2 cross-brand reuse" if eligible_reuse else "Round-2 single brand fallback"})
            existing_pairs.add((j["domain"], brand)); brands_by_domain.setdefault(j["domain"], set()).add(brand); created += 1
            if mode == "per_brand":
                brand_remaining[brand] = max(0, brand_remaining.get(brand, 0) - 1)
            if brand_fallback: break
    has_open_r2 = created > 0 or any(j["status"] in STAGE_BLOCKING_STATUSES for j in ledger.list_jobs(batch_id, round_num=2))
    ledger.set_batch_phase(batch_id, "round2" if has_open_r2 else "ready_to_schedule")
    return created


def schedule_public_checks(ledger: Ledger, batch_id: str) -> list[dict[str, Any]]:
    ledger.release_excess_queued_jobs(batch_id, actor="schedule_public_checks")
    batch = ledger.get_batch(batch_id)
    jobs = ledger.list_jobs(batch_id)
    if any(j["status"] in STAGE_BLOCKING_STATUSES for j in jobs):
        raise ValueError("Cannot schedule checks while queued, in_progress, retry, or verification jobs remain")
    if not jobs:
        # BP-02: Zero-job batch cannot masquerade as completed; mark exhausted explicitly.
        ledger.set_batch_phase(batch_id, "exhausted")
        return []
    positive = [j for j in jobs if j["status"] in (POSITIVE_STATUSES | {"email_sent", "outcome_unknown"})]
    if not positive:
        # P0-06: Only transition to terminal 'completed' if exhausted_acknowledged; otherwise keep open ('ready_to_schedule') for replenishment!
        next_phase = "completed" if (batch.get("config") or {}).get("exhausted_acknowledged") else "ready_to_schedule"
        ledger.set_batch_phase(batch_id, next_phase)
        return []
    expected_dates: list[date] = []
    estimated = 0
    for j in positive:
        exp = str(j["detail"].get("expected_public") or "").strip()
        if exp:
            expected_dates.append(date.fromisoformat(exp[:10]))
        else:
            estimated += 1; expected_dates.append(date.fromisoformat(j["updated_at"][:10]) + timedelta(days=30))
    checks = ledger.schedule_checks(batch_id, max(expected_dates).isoformat(), estimated_count=estimated)
    ledger.set_batch_phase(batch_id, "awaiting_checks")
    return checks


def _valid_detail_url(link: str, domain: str) -> bool:
    u = urlsplit(clean_url(link))
    return bool(u.hostname and same_domain(u.hostname, domain) and u.path.strip("/") and not NON_DETAIL_PATH_RE.search(u.path))


async def _default_public_fetch(url: str, *, proxy: str | None = None) -> tuple[str, str]:
    kwargs: dict[str, Any] = {"headers": {"User-Agent": UA}, "timeout": httpx.Timeout(15.0), "follow_redirects": False, "http2": True, "trust_env": False}
    if proxy: kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**kwargs) as client:
        return await _stream_fetch_hop_safe(client, url, ssrf_check=True, require_html=True)


def _page_matches_brand_identity(raw_html: str, brand: str) -> bool:
    heads = " ".join(re.findall(r"(?is)<(?:h1|h2|title)[^>]*>(.*?)</(?:h1|h2|title)>", raw_html))
    clean = re.sub(r"<[^>]+>", " ", heads)
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(brand) + r"(?:ai)?(?![a-z0-9])", clean, re.I))


def verify_public_links(
    ledger: Ledger, batch_id: str, *, force: bool = False, check_index: bool = False,
    proxy: str | None = None, fetch_fn: Callable[[str], tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Anonymous public-link + optional search-index verification using parsed URLs & brand identity (P0-R3-05)."""
    today = date.today().isoformat()
    due = [
        c for c in ledger.list_checks(batch_id)
        if (c["status"] == "pending" and c["due_date"] <= today)
        or (c["status"] == "retry" and str(c["detail"].get("retry_on") or c["due_date"]) <= today)
    ]
    if not due and not force:
        return {"batch_id": batch_id, "checked": 0, "verified": 0, "failed": 0}
    loader = fetch_fn or (lambda u: asyncio.run(_default_public_fetch(u, proxy=proxy)))
    checked = verified = failed_cnt = 0
    failed_ids: list[str] = []

    for j in ledger.list_jobs(batch_id):
        if j["status"] not in (POSITIVE_STATUSES | {"email_sent", "outcome_unknown"}) or not j["target_url"]:
            continue
        checked += 1
        try:
            urls = [j["public_url"]] if _valid_detail_url(j["public_url"], j["domain"]) else []
            if not urls:
                h_url, h_html = loader(f"https://{j['domain']}/")
                bkey = re.sub(r"[^a-z0-9]", "", j["brand"].lower())
                for href in re.findall(r"""href=["']([^"']+)["']""", h_html, re.I):
                    dest = clean_url(urljoin(h_url, href))
                    if _valid_detail_url(dest, j["domain"]) and bkey in re.sub(r"[^a-z0-9]", "", dest.lower()) and dest not in urls:
                        urls.append(dest)
                urls = urls[:3]
            matched_ok = False
            for u in urls:
                p_url, p_html = loader(u)
                if not _valid_detail_url(p_url, j["domain"]) or not _page_matches_brand_identity(p_html, j["brand"]):
                    continue
                for raw_href, raw_lbl in re.findall(r"""(?is)<a[^>]+href=["'](https?://[^"']+)["'][^>]*>(.*?)</a>""", p_html):
                    if RELATED_LABEL_RE.search(re.sub(r"<[^>]+>", " ", raw_lbl)):
                        continue
                    link = clean_url(urljoin(p_url, raw_href))
                    if link and url_matches_target(link, j["target_url"]):
                        idx_hit: bool | None = None
                        if check_index:
                            try:
                                _, s_html = loader(f"https://search.brave.com/search?q={quote_plus('site:' + j['domain'] + ' ' + j['brand'])}")
                                idx_hit = p_url.rstrip("/") in s_html
                            except Exception:
                                idx_hit = None
                        ev_p = resolve_evidence_path(batch_id, j["brand"], f"{j['id']}-public-verify.json", base=ledger.base)
                        ev_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        ev_p.write_text(json.dumps({"at": now_iso(), "kind": "public_verify", "job_id": j["id"], "listing_url": p_url, "outbound_url": link, "indexed": idx_hit}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                        ev_rel = to_rel_posix(ev_p, base=ledger.base)
                        ledger.record_public_check(j["id"], ok=True, listing_url=p_url, outbound_url=link, note="Verified outbound link on public detail page", indexed=idx_hit, evidence_relpath=ev_rel)
                        matched_ok = True; verified += 1; break
                if matched_ok:
                    break
            if not matched_ok:
                ledger.record_public_check(j["id"], ok=False, note="No matching brand detail page & outbound target found")
        except Exception as exc:
            failed_cnt += 1; failed_ids.append(j["id"])
            ledger.record_public_check(j["id"], ok=False, error=True, note=f"Public page unreachable: {type(exc).__name__}")

    for row in due:
        meta = dict(row["detail"])
        if failed_ids:
            fc = int(meta.get("failure_count", 0)) + 1
            meta.update({"failure_count": fc, "retry_jobs": failed_ids, "retry_on": (date.today() + timedelta(days=1)).isoformat()})
            ledger.update_check(batch_id, row["due_date"], row["kind"], status="retry" if fc <= 3 else "manual_review", detail=meta)
        else:
            meta["retry_jobs"] = []
            ledger.update_check(batch_id, row["due_date"], row["kind"], status="done", detail=meta)
    return {"batch_id": batch_id, "checked": checked, "verified": verified, "failed": failed_cnt}


def audit_batch(ledger: Ledger, env: EnvConfig, batch_id: str, *, final: bool = False, pre_schedule: bool = False, base: Path = SPD_ROOT) -> dict[str, Any]:
    """Strict final delivery audit: authorization, evidence existence, parsed published URLs & phase (P1-R3-08)."""
    batch = ledger.get_batch(batch_id)
    jobs = ledger.list_jobs(batch_id)
    errors: list[str] = []; warnings: list[str] = []
    if final and not batch["authorized"]:
        errors.append("Batch was never START-authorized")
    if final and not jobs and not (batch.get("config") or {}).get("exhausted_acknowledged"):
        errors.append("Batch has 0 jobs; replenish candidates or record explicit exhaustion before final delivery")
    if final and not (batch.get("config") or {}).get("exhausted_acknowledged"):
        if (batch.get("config") or {}).get("target_mode") == "per_brand":
            for b in batch["brands"]:
                b_native = sum(1 for j in jobs if j["brand"] == b and j["native_receipt"] and j["status"] in POSITIVE_STATUSES)
                if b_native < int(batch["target"]):
                    errors.append(f"Brand {b} has {b_native}/{batch['target']} verified new native receipts; replenish or acknowledge exhaustion")
        else:
            total_native = sum(1 for j in jobs if j["native_receipt"] and j["status"] in POSITIVE_STATUSES)
            if total_native < int(batch["target"]):
                errors.append(f"Batch has {total_native}/{batch['target']} verified new native receipts; replenish or acknowledge exhaustion")
    if len({(j["brand"], j["domain"]) for j in jobs}) != len(jobs):
        errors.append("Duplicate (brand, domain) pair detected in batch")
    primary = {j["domain"]: j for j in jobs if j["round"] == 1}
    if len(primary) != sum(1 for j in jobs if j["round"] == 1):
        errors.append("Duplicate domain detected in Round 1")
    for j in jobs:
        if final and j["status"] in STAGE_BLOCKING_STATUSES:
            errors.append(f"{j['id']} still unfinished ({j['status']})")
        if j["brand"] not in batch["brands"]:
            errors.append(f"{j['id']} brand not authorized in batch")
        if j["round"] == 2:
            prior = primary.get(j["domain"])
            if not prior or not ((prior["reusable"] == "yes" and prior["status"] in (POSITIVE_STATUSES | {"duplicate"})) or (prior["reusable"] == "brand" and prior["status"] in ("blocked", "ineligible") and prior["submit_attempts"] == 0)):
                errors.append(f"{j['id']} lacks valid Round-1 reuse/fallback basis")
        if (j["submit_attempts"] > 0 or j["email_attempts"] > 0) and not j["target_url"]:
            errors.append(f"{j['id']} performed external action without frozen target_url")
        if j["status"] == "published" and not (j["public_url"] and j["outbound_url"] and _valid_detail_url(j["public_url"], j["domain"]) and urlsplit(j["public_url"]).scheme in ("http", "https") and url_matches_target(j["outbound_url"], j["target_url"])):
            errors.append(f"{j['id']} marked published without verified public detail & outbound URL")
        if j["evidence_relpath"]:
            ev_path = resolve_inside(j["evidence_relpath"], base=base)
            if not ev_path.is_file() or ev_path.stat().st_size == 0:
                errors.append(f"{j['id']} missing evidence file {j['evidence_relpath']}")
            elif ev_path.parent.name != j["brand"]:
                errors.append(f"{j['id']} references evidence outside its brand directory")
            elif final and j["status"] == "published":
                try:
                    ev_doc = json.loads(ev_path.read_text(encoding="utf-8"))
                    if ev_doc.get("kind") != "public_verify" or not ev_doc.get("listing_url"):
                        errors.append(f"{j['id']} published evidence is not a public_verify proof")
                except Exception:
                    errors.append(f"{j['id']} published evidence JSON unreadable")
        elif j["native_receipt"] or j["status"] == "published":
            if final:
                errors.append(f"{j['id']} missing persisted evidence file for {j['status']}/native_receipt")
            else:
                warnings.append(f"{j['id']} missing evidence_relpath")
        detail = j.get("detail") or {}
        if final and detail.get("closing_state") in ("resolved", "verification_cleared", "still_gated", "outcome_unknown") and not j["evidence_relpath"]:
            errors.append(f"{j['id']} missing persisted evidence for closing state {detail['closing_state']}")
        if final and detail.get("verification_unresolved") and j["status"] not in ("blocked", "skipped"):
            errors.append(f"{j['id']} verification_unresolved flag set but status={j['status']}")
    if final and not pre_schedule and batch["phase"] in ("preflight", "round1", "round2", "exhausted"):
        if not (batch["phase"] == "exhausted" and (batch.get("config") or {}).get("exhausted_acknowledged")):
            errors.append(f"Batch phase '{batch['phase']}' is not ready for final delivery")
    return {"ok": not errors, "batch_id": batch_id, "final": final, "stage": batch_stage(batch, jobs), "verification": verification_summary(jobs), "errors": errors, "warnings": warnings, "job_count": len(jobs)}


def _orca_json(orca_bin: str, *args: str, timeout: int = 45) -> dict[str, Any]:
    proc = subprocess.run([orca_bin, *args, "--environment", "local", "--json"], capture_output=True, text=True, timeout=timeout, check=False)
    body = json.loads(proc.stdout or "{}")
    if proc.returncode or not body.get("ok"):
        raise RuntimeError(str(body.get("error", {}).get("code", "orca_failed")))
    return body.get("result") or {}


def ensure_orca_worktree(orca_bin: str, *, base: Path = SPD_ROOT, orca_call: Callable[..., dict[str, Any]] = _orca_json) -> str:
    resolved = base.resolve()
    for attempt in range(2):
        for wt in (orca_call(orca_bin, "worktree", "ps").get("worktrees") or []):
            addr = wt.get("address") or {}
            if addr.get("environment") == "local" and Path(wt.get("path", "/")).resolve() == resolved and not wt.get("isArchived"):
                return str(addr["worktree"])
        if attempt == 0:
            orca_call(orca_bin, "repo", "add", "--path", str(resolved), "--kind", "folder")
    raise RuntimeError("Could not locate or register local Orca worktree for SPD")


def _select_dsh_model(orca_bin: str, *, orca_call: Callable[..., dict[str, Any]] = _orca_json) -> tuple[str, list[str]]:
    models = next((p.get("models") or [] for p in orca_call(orca_bin, "agent", "models") if p.get("agent") == "dsh"), [])
    ds = [m for m in models if "deepseek" in str(m.get("id", "")).lower()]
    if not ds:
        raise RuntimeError("No DeepSeek model configured under DSH in Orca")
    chosen = next((m for m in ds if "deepseek-v4.1-flash" in str(m.get("id", ""))), ds[0])
    return str(chosen["id"]), [str(e.get("value", "")) for e in (chosen.get("efforts") or []) if e.get("value")]


def _select_agent_model(orca_bin: str, agent: str, preferred: str = "", *, orca_call: Callable[..., dict[str, Any]] = _orca_json) -> tuple[str, list[str]]:
    providers = orca_call(orca_bin, "agent", "models")
    models = next((p.get("models") or [] for p in providers if p.get("agent") == agent), [])
    if not models:
        raise RuntimeError(f"No models configured under {agent} in Orca")
    chosen = next((m for m in models if preferred and str(m.get("id", "")) == preferred), None)
    if chosen is None and preferred:
        chosen = next((m for m in models if preferred.lower() in str(m.get("id", "")).lower()), None)
    chosen = chosen or models[0]
    return str(chosen["id"]), [str(e.get("value", "")) for e in (chosen.get("efforts") or []) if e.get("value")]


def dispatch_orca_session(ledger: Ledger, env: EnvConfig, batch_id: str, role: str, *, brand: str | None = None, base: Path = SPD_ROOT, orca_call: Callable[..., dict[str, Any]] = _orca_json) -> dict[str, Any]:
    """Strict brand-scope & safe timeout reconciliation (never falls through to duplicate launch) (P0-R3-03/P1-R3-03)."""
    orca_bin = env.global_.tools.orca_bin or shutil.which("orca")
    if not orca_bin:
        raise RuntimeError("orca CLI not found in PATH or env.json")
    if role == "master" and brand is not None:
        raise ValueError("role='master' does not accept a brand parameter")
    if role != "master" and not brand:
        raise ValueError("brand is required for non-master Orca dispatch")
    ledger.assert_batch_authorized(batch_id, brand=brand)

    session_key = f"{role}:{brand}" if brand else role
    lease = ledger.acquire_lease(f"orca:{batch_id}:{session_key}", f"dispatch:{os.getpid()}", ttl_seconds=90.0)
    agent = str(getattr(env.global_, "dispatch_agent", "dsh") or "dsh").strip() or "dsh"
    try:
        wt_addr = ensure_orca_worktree(orca_bin, base=base, orca_call=orca_call)
        wt_id = wt_addr.removeprefix("id:")
        if agent == "dsh":
            model_id, efforts = _select_dsh_model(orca_bin, orca_call=orca_call)
        else:
            model_id, efforts = _select_agent_model(orca_bin, agent, str(getattr(env.global_, "dispatch_model", "") or ""), orca_call=orca_call)
        effort = env.global_.default_effort if env.global_.default_effort in efforts else (efforts[0] if efforts else "")
        saved = (ledger.get_batch(batch_id)["config"].get("sessions") or {}).get(session_key) or {}
        dispatch_tag = f"[spd-dispatch:{batch_id}:{session_key}:{uuid4().hex[:8]}]"
        prompt = f"{dispatch_tag} Load $spd-skill (`run` workflow) and follow apps/marketing/spd/AGENTS.md. Execute SPD batch {batch_id} role={session_key}. " + (f"Ensure daemon via `python3 -B index.py session serve --batch {batch_id} --brand {brand}`, then use `python3 -B index.py session call --brand {brand} --json ...`. Never inspect env.json or SQLite directly." if brand else f"Coordinate batch {batch_id} via `python3 -B index.py batch status --batch {batch_id}`.")

        if saved.get("session_id"):
            sid = str(saved["session_id"])
            send_timed_out = False
            try:
                places = orca_call(orca_bin, "agent", "show", sid).get("places") or []
                if any(p.get("state") == "working" for p in places):
                    return {"role": session_key, "session_id": sid, "action": "already_working"}
                if places:
                    try:
                        orca_call(orca_bin, "agent", "send", sid, "--message", prompt)
                        return {"role": session_key, "session_id": sid, "action": "sent_existing"}
                    except (TimeoutError, subprocess.TimeoutExpired) as send_exc:
                        send_timed_out = True
                        try:
                            after = orca_call(orca_bin, "agent", "show", sid).get("places") or []
                        except Exception as show_exc:
                            raise RuntimeError(f"Existing session send timed out and reconciliation failed: {show_exc}") from send_exc
                        if any(p.get("state") == "working" for p in after):
                            return {"role": session_key, "session_id": sid, "action": "reconciled_existing_send"}
                        raise
            except Exception as exc:
                if send_timed_out:
                    raise
                append_local_log("orca_errors", {"op": "show_existing", "role": session_key, "error": str(exc)[:140]}, batch_id=batch_id, error_code="orca_show_failed", base=base)

        before_ids = {a.get("orcaSessionId") for a in (orca_call(orca_bin, "agent", "list").get("agents") or []) if a.get("orcaSessionId")}
        cmd = ["agent", "launch", "--worktree", wt_addr, "--agent", agent, "--model", model_id, "--prompt", prompt]
        if effort:
            cmd.extend(["--effort", effort])
        try:
            launched = orca_call(orca_bin, *cmd, timeout=90)
            outcome = launched.get("outcome") if isinstance(launched.get("outcome"), dict) else {}
            sid, action = str(launched.get("orcaSessionId") or launched.get("sessionId") or outcome.get("sessionId") or ""), "launched"
        except Exception:
            agents = orca_call(orca_bin, "agent", "list").get("agents") or []
            matches = [a for a in agents if a.get("agent") == agent and a.get("worktreeId") == wt_id and a.get("orcaSessionId") and a.get("orcaSessionId") not in before_ids and dispatch_tag in json.dumps(a, ensure_ascii=False)]
            if len(matches) == 1:
                sid, action = str(matches[0]["orcaSessionId"]), "reconciled_after_timeout"
            else:
                raise
        ledger.update_batch_session(batch_id, session_key, {"session_id": sid, "agent": agent, "model": model_id, "effort": effort, "tag": dispatch_tag, "updated_at": now_iso()})
        return {"role": session_key, "session_id": sid, "agent": agent, "model": model_id, "effort": effort, "action": action}
    finally:
        ledger.release_lease(f"orca:{batch_id}:{session_key}", f"dispatch:{os.getpid()}", epoch=lease["epoch"])


def stop_orca_sessions(ledger: Ledger, env: EnvConfig, batch_id: str, *, orca_call: Callable[..., dict[str, Any]] = _orca_json) -> list[dict[str, Any]]:
    orca_bin = env.global_.tools.orca_bin or shutil.which("orca")
    if not orca_bin:
        return []
    notified: list[dict[str, Any]] = []
    for role, info in (ledger.get_batch(batch_id)["config"].get("sessions") or {}).items():
        sid = info.get("session_id")
        if not sid: continue
        try:
            orca_call(orca_bin, "agent", "send", sid, "--now", "--message", f"STOP requested for SPD batch {batch_id}. Halt immediately and close cleanly.")
            notified.append({"role": role, "session_id": sid, "notified": True})
        except Exception as exc:
            notified.append({"role": role, "session_id": sid, "notified": False, "error": str(exc)[:120]})
    return notified


def recover_cooldowns(ledger: Ledger, env: EnvConfig, batch_id: str, *, probe_fn: Callable[[list[tuple[str, str]]], list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    now_dt = datetime.now().astimezone()
    due = [j for j in ledger.list_jobs(batch_id, status="retry") if j["submit_attempts"] == 0 and j["email_attempts"] == 0 and j["login_attempts"] == 0 and not j["native_receipt"] and (not j["cooldown_due"] or datetime.fromisoformat(j["cooldown_due"]) <= now_dt)]
    if not due:
        return {"batch_id": batch_id, "checked": 0, "restored": [], "still_retry": [], "blocked": []}
    results = probe_fn([(j["domain"], j["entry_url"]) for j in due]) if probe_fn is not None else asyncio.run(probe_many([(j["domain"], j["entry_url"]) for j in due], concurrency=16, proxy=detect_proxy(env.global_.proxy)))
    by_dom = {r["domain"]: r for r in results}
    restored: list[str] = []; still_retry: list[str] = []; blocked: list[str] = []
    for j in due:
        r = by_dom.get(j["domain"], {})
        if r.get("probe_ok") is True and r.get("decision") in ("candidate", "review") and not r.get("transient"):
            ledger.transition_job(j["id"], actor="recovery", new_status="queued", detail_patch={"cooldown_recovered_at": now_iso(), "reason": "Recovered after network probe"})
            restored.append(j["id"])
        else:
            upd = ledger.schedule_cooldown(j["id"], minutes=10, reason=str(r.get("reason") or "Still unreachable or probe failed"))
            (blocked if upd["status"] == "blocked" else still_retry).append(j["id"])
    return {"batch_id": batch_id, "checked": len(due), "restored": restored, "still_retry": still_retry, "blocked": blocked}


def _batch_status_summary(ledger: Ledger, batch_id: str) -> dict[str, Any]:
    batch = ledger.get_batch(batch_id)
    jobs = ledger.list_jobs(batch_id)
    per_brand = {
        b: {
            "total": sum(1 for j in jobs if j["brand"] == b),
            "positive": sum(1 for j in jobs if j["brand"] == b and j["status"] in POSITIVE_STATUSES),
            "target": int(batch["target"]),
        }
        for b in batch["brands"]
    }
    return {"batch_id": batch_id, "phase": batch["phase"], "stage": batch_stage(batch, jobs), "authorized": batch["authorized"], "brands": batch["brands"], "target": batch["target"], "target_mode": (batch.get("config") or {}).get("target_mode", "total"), "per_brand": per_brand, "verification_mode": batch["verification_mode"], "stopped": ledger.is_stopped(batch_id), "total_jobs": len(jobs), "by_status": dict(sorted(Counter(j["status"] for j in jobs).items())), "checks": len(ledger.list_checks(batch_id))}


def advance_batch(ledger: Ledger, env: EnvConfig, batch_id: str, *, base: Path = SPD_ROOT) -> dict[str, Any]:
    """Deterministically close the current two-pass stage and report the next action (idempotent)."""
    batch = ledger.get_batch(batch_id)
    if batch["phase"] in ("archived", "completed"):
        raise ValueError(f"Batch {batch_id} is terminal ({batch['phase']}); cannot advance")
    jobs = ledger.list_jobs(batch_id)
    stage = batch_stage(batch, jobs)

    def _counts() -> dict[str, int]:
        return dict(sorted(Counter(j["status"] for j in ledger.list_jobs(batch_id)).items()))

    if stage == "discovering":
        if not jobs:
            replenish_brand_jobs(ledger, env, batch_id)
            jobs = ledger.list_jobs(batch_id)
        if jobs:
            ledger.set_batch_stage(batch_id, "ordinary", actor="batch_advance")
            return {"ok": True, "batch_id": batch_id, "stage": "ordinary", "state": "advanced", "next_action": "process_ordinary_jobs", "counts": _counts()}
        return {"ok": True, "batch_id": batch_id, "stage": "discovering", "state": "waiting", "next_action": "recon_or_replenish", "reason": "No jobs assigned and candidate pool produced none", "counts": _counts()}

    if stage == "ordinary":
        active = [j for j in jobs if j["status"] in ("queued", "in_progress", "retry")]
        if active:
            return {"ok": True, "batch_id": batch_id, "stage": "ordinary", "state": "waiting", "next_action": "process_ordinary_jobs", "active_ordinary": len(active), "counts": _counts()}
        verification_jobs = [j for j in jobs if j["status"] == "verification"]
        if verification_jobs:
            ledger.set_batch_stage(batch_id, "verification", actor="batch_advance")
            return {"ok": True, "batch_id": batch_id, "stage": "verification", "state": "advanced", "next_action": "process_verification_queue", "verification_queue": len(verification_jobs), "counts": _counts()}
        ledger.set_batch_stage(batch_id, "wrapup", actor="batch_advance")
        return {"ok": True, "batch_id": batch_id, "stage": "wrapup", "state": "advanced", "next_action": "batch_advance", "counts": _counts()}

    if stage == "verification":
        from .closing import list_closing_candidates
        pending = list_closing_candidates(ledger, batch_id)
        if pending:
            nxt = pending[0]
            return {"ok": True, "batch_id": batch_id, "stage": "verification", "state": "waiting", "next_action": "closing_next", "next_job": {"job_id": nxt["id"], "brand": nxt["brand"], "domain": nxt["domain"]}, "pending_verification": len(pending), "counts": _counts()}
        unresolved = [j for j in jobs if j["status"] == "verification"]
        blocked_ids: list[str] = []
        for j in unresolved:
            detail = j.get("detail") or {}
            attempted = bool(detail.get("closing_attempts") or detail.get("av_stage") or detail.get("closing_state"))
            reason = "Verification unresolved after authorized attempt; requires manual verification" if attempted else "Verification unresolved before submission; requires manual verification"
            ledger.transition_job(j["id"], actor="batch_advance", new_status="blocked", detail_patch={"reason": reason, "verification_unresolved": True, "verification_terminalized_at": now_iso()})
            blocked_ids.append(j["id"])
        ledger.set_batch_stage(batch_id, "wrapup", actor="batch_advance")
        return {"ok": True, "batch_id": batch_id, "stage": "wrapup", "state": "advanced", "next_action": "batch_advance", "blocked_unresolved": blocked_ids, "counts": _counts()}

    jobs = ledger.list_jobs(batch_id)
    blocking = [j["id"] for j in jobs if j["status"] in STAGE_BLOCKING_STATUSES]
    if blocking:
        return {"ok": True, "batch_id": batch_id, "stage": "wrapup", "state": "waiting", "next_action": "resolve_blocking_jobs", "blocking_jobs": blocking[:10], "counts": _counts()}
    aud = audit_batch(ledger, env, batch_id, final=True, pre_schedule=True, base=base)
    if aud["ok"]:
        return {"ok": True, "batch_id": batch_id, "stage": "wrapup", "state": "ready", "ready_for_finish": True, "next_action": "batch_finish", "audit": aud, "counts": _counts()}
    return {"ok": True, "batch_id": batch_id, "stage": "wrapup", "state": "waiting", "ready_for_finish": False, "next_action": "replenish_or_exhaust", "audit": aud, "counts": _counts()}


def run_batch(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd batch", description="Manage SPD batches, routing, verification, and audit.")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_c = sub.add_parser("create"); p_c.add_argument("--batch", default=None); p_c.add_argument("--brands", default=""); p_c.add_argument("--target", type=int, default=3); p_c.add_argument("--target-mode", choices=("per_brand", "total"), default="per_brand"); p_c.add_argument("--verification-mode", choices=("none", "av_first", "av_then_skydive", "deferred_av_then_skydive"), default="none"); p_c.add_argument("--env", default=None)
    p_st = sub.add_parser("status"); p_st.add_argument("--batch", default=None); p_st.add_argument("--env", default=None)
    p_go = sub.add_parser("start"); p_go.add_argument("--batch", default=None); p_go.add_argument("--brands", default=""); p_go.add_argument("--target", type=int, default=3); p_go.add_argument("--target-mode", choices=("per_brand", "total"), default="per_brand"); p_go.add_argument("--verification-mode", choices=("none", "av_first", "av_then_skydive", "deferred_av_then_skydive"), default="none"); p_go.add_argument("--non-interactive", action="store_true"); p_go.add_argument("--confirm-start", action="store_true"); p_go.add_argument("--no-dispatch", action="store_true"); p_go.add_argument("--env", default=None)
    p_sp = sub.add_parser("stop"); p_sp.add_argument("--batch", default=None); p_sp.add_argument("--global-stop", action="store_true"); p_sp.add_argument("--reason", default="User requested graceful stop"); p_sp.add_argument("--env", default=None)
    p_rs = sub.add_parser("resume"); p_rs.add_argument("--batch", required=True); p_rs.add_argument("--clear-global-stop", action="store_true"); p_rs.add_argument("--env", default=None)
    p_ex = sub.add_parser("expand"); p_ex.add_argument("--batch", required=True); p_ex.add_argument("--env", default=None)
    p_rp = sub.add_parser("replenish"); p_rp.add_argument("--batch", required=True); p_rp.add_argument("--auto-discover", action="store_true"); p_rp.add_argument("--env", default=None)
    p_xh = sub.add_parser("exhaust"); p_xh.add_argument("--batch", required=True); p_xh.add_argument("--reason", required=True); p_xh.add_argument("--env", default=None)
    p_ar = sub.add_parser("archive"); p_ar.add_argument("--batch", required=True); p_ar.add_argument("--env", default=None)
    p_sc = sub.add_parser("schedule"); p_sc.add_argument("--batch", required=True); p_sc.add_argument("--env", default=None)
    p_vf = sub.add_parser("verify"); p_vf.add_argument("--batch", required=True); p_vf.add_argument("--now", action="store_true"); p_vf.add_argument("--indexed", action="store_true"); p_vf.add_argument("--env", default=None)
    p_au = sub.add_parser("audit"); p_au.add_argument("--batch", required=True); p_au.add_argument("--final", action="store_true"); p_au.add_argument("--env", default=None)
    p_rc = sub.add_parser("recover"); p_rc.add_argument("--batch", required=True); p_rc.add_argument("--env", default=None)
    p_ds = sub.add_parser("dispatch"); p_ds.add_argument("--batch", required=True); p_ds.add_argument("--role", default="master"); p_ds.add_argument("--brand", default=None); p_ds.add_argument("--env", default=None)
    p_fn = sub.add_parser("finish"); p_fn.add_argument("--batch", required=True); p_fn.add_argument("--html", action="store_true"); p_fn.add_argument("--env", default=None)
    p_adv = sub.add_parser("advance", help="Deterministically close the current two-pass stage and report the next action."); p_adv.add_argument("--batch", required=True); p_adv.add_argument("--env", default=None)
    args = parser.parse_args(list(argv))

    try:
        env = load_env(args.env, base=base, strict_permissions=True)
        redactor = SecretRedactor.from_env(env)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 2

    if args.subcmd in ("status", "audit"):
        try:
            ro = Ledger(env.global_.paths.db_file, base=base, readonly=True, redactor=redactor)
            if args.subcmd == "audit":
                res = audit_batch(ro, env, args.batch, final=args.final, base=base)
                print(json.dumps(res, ensure_ascii=False, indent=2)); return 0 if res["ok"] else 2
            print(json.dumps({"ok": True, **(_batch_status_summary(ro, args.batch) if args.batch else {"batches": [_batch_status_summary(ro, b["id"]) for b in ro.list_batches()]})}, ensure_ascii=False, indent=2)); return 0
        except FileNotFoundError:
            if args.subcmd == "audit":
                print(json.dumps({"ok": False, "error": "Local ledger DB does not exist; cannot pass audit."}, ensure_ascii=False), file=sys.stderr); return 2
            print(json.dumps({"ok": True, "batches": [], "message": "No local ledger DB initialized yet."}, ensure_ascii=False, indent=2)); return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 2

    # P1-R3-02: `batch start` uses strictly read-only inspection BEFORE START confirmation!
    if args.subcmd == "start":
        brands = [b.strip() for b in args.brands.split(",") if b.strip()] or sorted(env.enabled_brands())
        existing_bid = args.batch
        ro_summary: dict[str, Any] | None = None
        try:
            ro = Ledger(env.global_.paths.db_file, base=base, readonly=True, redactor=redactor)
            if not existing_bid:
                existing = [b for b in ro.list_batches(limit=20) if b["phase"] not in ("completed", "archived")]
                existing_bid = existing[0]["id"] if existing else None
            if existing_bid:
                ro_summary = _batch_status_summary(ro, existing_bid)
        except FileNotFoundError:
            ro_summary = None

        if args.non_interactive:
            if not existing_bid or ro_summary is None:
                print(json.dumps({"ok": False, "error": "No existing batch found; pass --batch or run `batch create` first."}, ensure_ascii=False), file=sys.stderr); return 2
            if not args.confirm_start:
                print(json.dumps({"ok": True, "dry_run": True, **ro_summary}, ensure_ascii=False, indent=2)); return 0
        else:
            disp_brands = ro_summary["brands"] if ro_summary is not None else brands
            disp_target = ro_summary["target"] if ro_summary is not None else args.target
            print("\n=== SPD v2 Batch Preflight (Zero-Write Dry-Run Until You Type START) ===")
            print(f"Batch   : {existing_bid or '(will create on START)'}\nBrands  : {', '.join(disp_brands)}\nTarget  : {disp_target}")
            if input("\nPress Enter to exit dry-run, or type START to authorize execution: ").strip() != "START":
                print("Dry-run only. Zero local state written."); return 0

        # P0-06: Verify Orca availability BEFORE authorizing/mutating batch when dispatch is required!
        if not args.no_dispatch and not (env.global_.tools.orca_bin or shutil.which("orca")):
            print(json.dumps({"ok": False, "authorized": False, "error": "Orca CLI not found; install orca or pass --no-dispatch to authorize without dispatching."}, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        ledger = Ledger(env.global_.paths.db_file, base=base, redactor=redactor)
        if not existing_bid or ro_summary is None:
            existing_bid = validate_safe_id(existing_bid or f"B-{datetime.now().strftime('%Y%m%d-%H%M')}", label="batch_id")
            create_batch_with_jobs(ledger, env, batch_id=existing_bid, brands=brands, target=args.target, target_mode=args.target_mode, verification_mode=args.verification_mode, verification_ui_frozen=(args.verification_mode != "none"), authorized=True)
        else:
            ledger.authorize_batch(existing_bid, actor="cli:--confirm-start" if args.non_interactive else "user:START")
        try:
            save_profiles_cache(BitBrowserClient(env.global_.bitbrowser_api, redactor=redactor).resolve_brand_profiles(env), base=base)
        except Exception as exc:
            append_local_log("start_warnings", {"op": "profiles_cache", "error": str(exc)[:140]}, batch_id=existing_bid, error_code="bitbrowser_warn", redactor=redactor, base=base)
        master_dispatch: dict[str, Any] | None = None
        dispatch_failed = False
        if not args.no_dispatch:
            try:
                master_dispatch = dispatch_orca_session(ledger, env, existing_bid, role="master", base=base)
            except Exception as exc:
                dispatch_failed = True
                master_dispatch = {"dispatched": False, "error": redactor.scrub(exc, max_len=160)}
        out = {"ok": not dispatch_failed, "authorized": True, "master_dispatch": master_dispatch, **_batch_status_summary(ledger, existing_bid)}
        print(json.dumps(out, ensure_ascii=False, indent=2), file=sys.stderr if dispatch_failed else sys.stdout)
        return 2 if dispatch_failed else 0

    ledger = Ledger(env.global_.paths.db_file, base=base, redactor=redactor)
    try:
        if args.subcmd == "create":
            brands = [b.strip() for b in args.brands.split(",") if b.strip()] or sorted(env.enabled_brands())
            bid = validate_safe_id(args.batch or f"B-{datetime.now().strftime('%Y%m%d-%H%M')}", label="batch_id")
            res = create_batch_with_jobs(ledger, env, batch_id=bid, brands=brands, target=args.target, target_mode=args.target_mode, verification_mode=args.verification_mode, verification_ui_frozen=(args.verification_mode != "none"), authorized=False)
            print(json.dumps({"ok": True, "batch_id": bid, "assigned_jobs": res["assigned_jobs"], "target_mode": res["target_mode"], "authorized": False}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "stop":
            local_dir = ensure_local_dirs(base)["local"]
            marker_name = f"STOP-{validate_safe_id(args.batch, label='batch_id')}" if (args.batch and not args.global_stop) else "STOP"
            (local_dir / marker_name).write_text(f"stopped_at={now_iso()}\nreason={redactor.scrub(args.reason)}\n", encoding="utf-8")
            print(json.dumps({"ok": True, "stop_marker": f"data/local/{marker_name}", "notified": stop_orca_sessions(ledger, env, args.batch) if args.batch else []}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "resume":
            safe_bid = validate_safe_id(args.batch, label="batch_id")
            ledger.get_batch(safe_bid)
            local_dir = base.resolve() / "data" / "local"
            batch_stop = local_dir / f"STOP-{safe_bid}"
            if batch_stop.exists():
                batch_stop.unlink()
            global_stop = local_dir / "STOP"
            if args.clear_global_stop and global_stop.exists():
                global_stop.unlink()
            print(json.dumps({"ok": True, "resumed": True, "global_stop_active": global_stop.exists(), "reclaimed_leases": ledger.reclaim_stale_leases(), "outcome_unknown_jobs": [j["id"] for j in ledger.list_jobs(safe_bid, status="outcome_unknown")], **_batch_status_summary(ledger, safe_bid)}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "expand":
            print(json.dumps({"ok": True, "batch_id": args.batch, "round2_jobs_created": expand_round2(ledger, env, args.batch)}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "replenish":
            discover_cb = None
            if args.auto_discover:
                from .recon import DEFAULT_SEARCH_QUERIES, harvest_curated_lists, probe_many, search_brave_async
                proxy = detect_proxy(env.global_.proxy)
                def _auto_disc() -> int:
                    found = asyncio.run(harvest_curated_lists(batch_id=args.batch, proxy=proxy, base=base))
                    found.extend(asyncio.run(search_brave_async(DEFAULT_SEARCH_QUERIES[:3], batch_id=args.batch, proxy=proxy, base=base)))
                    for item in found:
                        ledger.upsert_site(item["domain"], entry_url=item["entry_url"], decision="review", reason="auto_replenish_discovered", source_meta={"query": item.get("query", ""), "evidence": item.get("evidence_rel", "")})
                    to_probe = [s for s in ledger.list_sites(limit=200) if s["decision"] in ("review", "retry")][:40]
                    if to_probe:
                        for res in asyncio.run(probe_many([(s["domain"], s["entry_url"]) for s in to_probe], concurrency=16, proxy=proxy)):
                            ledger.upsert_site(res["domain"], entry_url=res["entry_url"], resolved_url=res["resolved_url"], decision=res["decision"], reason=res["reason"], access=res["access"], free_signal=res["free_signal"], source_meta={"probe_ok": res["probe_ok"]})
                    return len(found)
                discover_cb = _auto_disc
            print(json.dumps({"ok": True, "batch_id": args.batch, "replenished_jobs": replenish_brand_jobs(ledger, env, args.batch, discover_fn=discover_cb)}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "exhaust":
            b_upd = ledger.acknowledge_batch_exhausted(args.batch, reason=args.reason, actor="cli:exhaust")
            print(json.dumps({"ok": True, "batch_id": args.batch, "exhausted_acknowledged": True, "reason": b_upd["config"].get("exhausted_reason", "")}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "archive":
            b_arc = ledger.archive_batch(args.batch, actor="cli:archive")
            print(json.dumps({"ok": True, "batch_id": args.batch, "phase": b_arc["phase"]}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "schedule":
            print(json.dumps({"ok": True, "batch_id": args.batch, "checks": schedule_public_checks(ledger, args.batch)}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "verify":
            print(json.dumps({"ok": True, **verify_public_links(ledger, args.batch, force=args.now, check_index=args.indexed, proxy=detect_proxy(env.global_.proxy))}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "recover":
            print(json.dumps({"ok": True, **recover_cooldowns(ledger, env, args.batch)}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "advance":
            print(json.dumps(advance_batch(ledger, env, args.batch, base=base), ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "dispatch":
            print(json.dumps({"ok": True, **dispatch_orca_session(ledger, env, args.batch, role=args.role, brand=args.brand, base=base)}, ensure_ascii=False, indent=2)); return 0
        if args.subcmd == "finish":
            # P0-06: Release excess queued jobs and run final audit BEFORE locking phase via schedule_public_checks!
            ledger.release_excess_queued_jobs(args.batch, actor="cli:finish")
            pre_aud = audit_batch(ledger, env, args.batch, final=True, pre_schedule=True, base=base)
            if not pre_aud["ok"]:
                print(json.dumps({"ok": False, "audit": pre_aud}, ensure_ascii=False, indent=2), file=sys.stderr); return 2
            checks = schedule_public_checks(ledger, args.batch)
            aud = audit_batch(ledger, env, args.batch, final=True, base=base)
            if not aud["ok"]:
                print(json.dumps({"ok": False, "audit": aud}, ensure_ascii=False, indent=2), file=sys.stderr); return 2
            print(json.dumps({"ok": True, "backup": ledger.backup_snapshot(args.batch), "checks": len(checks), "audit": aud, "export": export_batch(ledger, args.batch, redactor=redactor, exports_dir_rel=env.global_.paths.exports_dir, with_html=args.html, base=base)}, ensure_ascii=False, indent=2)); return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": redactor.scrub(exc, max_len=240)}, ensure_ascii=False), file=sys.stderr); return 2
    return 2


__all__ = ["advance_batch", "assign_round1", "audit_batch", "create_batch_with_jobs", "dispatch_orca_session", "ensure_orca_worktree", "expand_round2", "recover_cooldowns", "replenish_brand_jobs", "run_batch", "schedule_public_checks", "score_site_for_brand", "stop_orca_sessions", "verify_public_links"]

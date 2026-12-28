"""Declarative Operator Zone extension loader, validator, explainer, and deterministic playbook runner (BP-12)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .paths import SPD_ROOT, resolve_inside, to_rel_posix, validate_safe_id

ALLOWED_STEP_ACTIONS = (
    "site.navigate",
    "site.check_duplicate",
    "form.fill",
    "form.advance",
    "form.submit",
)


def _validate_regex(pattern: str) -> str:
    s = str(pattern or "").strip()
    if not s or len(s) > 240:
        raise ValueError("Regex pattern must be 1..240 chars")
    try:
        re.compile(s, re.I)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern {s!r}: {exc}") from exc
    return s


class SourceExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    queries: list[str] = Field(default_factory=list)
    exclude_hosts: list[str] = Field(default_factory=list)
    curated_html: dict[str, str] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        return validate_safe_id(v, label="extension_id")


class ScreeningExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    free_patterns: list[str] = Field(default_factory=list)
    exclude_patterns: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        return validate_safe_id(v, label="extension_id")

    @field_validator("free_patterns", "exclude_patterns")
    @classmethod
    def _v_pats(cls, vals: list[str]) -> list[str]:
        return [_validate_regex(p) for p in vals]


class ReceiptExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    domain: str = ""
    submitted_patterns: list[str] = Field(default_factory=list)
    awaiting_approval_patterns: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        return validate_safe_id(v, label="extension_id")

    @field_validator("submitted_patterns", "awaiting_approval_patterns")
    @classmethod
    def _v_pats(cls, vals: list[str]) -> list[str]:
        return [_validate_regex(p) for p in vals]


class PlaybookReceiptConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    submitted_patterns: list[str] = Field(default_factory=list)
    awaiting_approval_patterns: list[str] = Field(default_factory=list)

    @field_validator("submitted_patterns", "awaiting_approval_patterns")
    @classmethod
    def _v_pats(cls, vals: list[str]) -> list[str]:
        return [_validate_regex(p) for p in vals]


class PlaybookStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["site.navigate", "site.check_duplicate", "form.fill", "form.advance", "form.submit"]
    url: str = ""
    selector: str = ""
    fields: dict[str, str] = Field(default_factory=dict)
    checks: dict[str, bool] = Field(default_factory=dict)
    uploads: dict[str, str] = Field(default_factory=dict)
    submit_selector: str = 'button[type="submit"]'
    match_urls: list[str] = Field(default_factory=list)


class PlaybookEligibility(BaseModel):
    model_config = ConfigDict(extra="forbid")
    categories: list[str] = Field(default_factory=list)
    require_free_listing: bool = True


class PlaybookExtension(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    version: int = Field(default=1, ge=1)
    domain: str
    entry_path: str = "/submit"
    eligibility: PlaybookEligibility = Field(default_factory=PlaybookEligibility)
    steps: list[PlaybookStep] = Field(min_length=1, max_length=20)
    receipt: PlaybookReceiptConfig = Field(default_factory=PlaybookReceiptConfig)

    @field_validator("id")
    @classmethod
    def _v_id(cls, v: str) -> str:
        return validate_safe_id(v, label="playbook_id")

    @field_validator("domain")
    @classmethod
    def _v_dom(cls, v: str) -> str:
        d = v.strip().lower().removeprefix("www.")
        if not d or "." not in d or "/" in d or " " in d:
            raise ValueError(f"Invalid playbook domain: {v}")
        return d


@dataclass
class ExtensionRegistry:
    sources: list[SourceExtension] = field(default_factory=list)
    screening: list[ScreeningExtension] = field(default_factory=list)
    receipts: list[ReceiptExtension] = field(default_factory=list)
    playbooks: dict[str, PlaybookExtension] = field(default_factory=dict)
    loaded_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def receipt_patterns_for(self, domain: str) -> list[tuple[str, str]]:
        dom = domain.strip().lower().removeprefix("www.")
        pats: list[tuple[str, str]] = []
        for rec in self.receipts:
            rdom = rec.domain.strip().lower().removeprefix("www.")
            if not rdom or rdom == dom or dom.endswith("." + rdom):
                for p in rec.awaiting_approval_patterns:
                    pats.append(("review", p))
                for p in rec.submitted_patterns:
                    pats.append(("submitted", p))
        pb = self.playbooks.get(dom)
        if pb is not None:
            for p in pb.receipt.awaiting_approval_patterns:
                pats.append(("review", p))
            for p in pb.receipt.submitted_patterns:
                pats.append(("submitted", p))
        return pats


def _has_symlink_component(path: Path, root: Path) -> bool:
    """Return True if path or any ancestor below root is a symlink (checked BEFORE resolve())."""
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return True
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def load_extensions(base: Path = SPD_ROOT, *, strict: bool = False) -> ExtensionRegistry:
    """Discover and validate all declarative JSON extensions under `extensions/{sources,screening,receipts,playbooks}/`."""
    reg = ExtensionRegistry()
    base_root = base.resolve()
    ext_root = base_root / "extensions"
    if ext_root.is_symlink():
        reg.errors.append("extensions/: symlinked extensions directory rejected")
        if strict:
            raise ValueError("Extension validation failed:\n" + "\n".join(reg.errors))
        return reg
    if not ext_root.is_dir():
        return reg

    seen_ids: dict[tuple[str, str], str] = {}
    loaders: list[tuple[str, type[BaseModel]]] = [
        ("sources", SourceExtension),
        ("screening", ScreeningExtension),
        ("receipts", ReceiptExtension),
        ("playbooks", PlaybookExtension),
    ]
    for folder, model_cls in loaders:
        sub = ext_root / folder
        if sub.is_symlink():
            reg.errors.append(f"extensions/{folder}/: symlinked extension folder rejected")
            continue
        if not sub.is_dir():
            continue
        for jf in sorted(sub.glob("*.json")):
            rel = f"extensions/{folder}/{jf.name}"
            try:
                # P0-09: Reject symlinked parent dirs or leaf files BEFORE calling resolve()
                if _has_symlink_component(jf, base_root) or not jf.resolve().is_relative_to(sub.resolve()):
                    raise ValueError(f"Symlink or escaped extension file rejected: {rel}")
                resolve_inside(rel, base=base_root)
                raw = json.loads(jf.read_text(encoding="utf-8"))
                obj = model_cls.model_validate(raw)
            except Exception as exc:
                reg.errors.append(f"{rel}: {type(exc).__name__}")
                continue
            eid = getattr(obj, "id")
            if (folder, eid) in seen_ids:
                reg.errors.append(f"{rel}: duplicate {folder} id {eid!r} (already in {seen_ids[(folder, eid)]})")
                continue
            seen_ids[(folder, eid)] = rel
            reg.loaded_files.append(rel)
            if folder == "sources":
                reg.sources.append(obj)  # type: ignore[arg-type]
            elif folder == "screening":
                reg.screening.append(obj)  # type: ignore[arg-type]
            elif folder == "receipts":
                reg.receipts.append(obj)  # type: ignore[arg-type]
            elif folder == "playbooks":
                pb: PlaybookExtension = obj  # type: ignore[assignment]
                if pb.domain in reg.playbooks:
                    reg.errors.append(f"{rel}: duplicate playbook domain {pb.domain!r}")
                else:
                    reg.playbooks[pb.domain] = pb

    if strict and reg.errors:
        raise ValueError("Extension validation failed: " + "; ".join(reg.errors))
    return reg


def explain_domain(registry: ExtensionRegistry, domain: str) -> dict[str, Any]:
    dom = domain.strip().lower().removeprefix("www.")
    pb = registry.playbooks.get(dom)
    return {
        "domain": dom,
        "has_playbook": pb is not None,
        "playbook": pb.model_dump() if pb is not None else None,
        "receipt_patterns": registry.receipt_patterns_for(dom),
        "screening_extensions": [s.id for s in registry.screening],
        "source_extensions": [s.id for s in registry.sources],
    }


def _resolve_brand_token(session: Any, job: dict[str, Any], raw: str) -> str:
    """Resolve declarative brand/campaign tokens without touching secrets; fail closed on unknown placeholders."""
    s = str(raw)
    if s.startswith("@secret:"):
        return s
    pub = session.brand.public
    mapping = {
        "brand.display_name": pub.display_name,
        "brand.home_url": pub.home_url,
        "brand.tagline": pub.tagline,
        "brand.short_description": pub.short_description,
        "brand.contact_name": pub.contact_name,
        "brand.contact_role": pub.contact_role,
        "brand.company_name": pub.company_name,
        "brand.company_region": pub.company_region,
        "brand.pricing_url": pub.pricing_url,
        "brand.terms_url": pub.terms_url,
        "brand.privacy_url": pub.privacy_url,
        "brand.docs_url": pub.docs_url,
        "brand.primary_category": pub.categories[0] if pub.categories else "",
        "campaign.target_url": job.get("target_url") or pub.home_url,
    }
    stripped = s.strip()
    if stripped in mapping:
        return mapping[stripped]
    # Fail closed on unresolved {{...}} placeholders or unknown brand.*/campaign.* tokens instead of submitting literal tokens!
    if re.search(r"\{\{[^}]+\}\}", s) or re.fullmatch(r"(?:brand|campaign)\.[a-zA-Z0-9_.-]+", stripped):
        raise ValueError(f"Unresolved declarative brand/campaign token in playbook: {stripped!r}")
    return s


def execute_declarative_playbook(
    session: Any,
    job_id: str,
    playbook: PlaybookExtension,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deterministically execute a validated Operator Zone playbook through Frozen Core guarded primitives (0 LLM calls)."""
    job = session.ledger.get_job(job_id)
    if job["domain"].lower().removeprefix("www.") != playbook.domain:
        raise ValueError(f"Playbook domain {playbook.domain} does not match job domain {job['domain']}")
    if playbook.eligibility.categories:
        pb_cats = {c.strip().casefold() for c in playbook.eligibility.categories if str(c).strip()}
        brand_cats = {c.strip().casefold() for c in (session.brand.public.categories or []) if str(c).strip()}
        if pb_cats and brand_cats and not (pb_cats & brand_cats):
            raise ValueError(f"Playbook {playbook.id} categories {sorted(pb_cats)} do not match brand categories {sorted(brand_cats)}")
    receipt_pats = [
        *[("review", p) for p in playbook.receipt.awaiting_approval_patterns],
        *[("submitted", p) for p in playbook.receipt.submitted_patterns],
    ]
    step_results: list[dict[str, Any]] = []
    # P0-03: dry_run=True MUST perform ZERO navigations, ZERO fills, ZERO clicks, and ZERO secret resolutions!
    if dry_run:
        # Validate token resolution even during dry_run so unknown tokens fail before execution
        for step in playbook.steps:
            for v in step.fields.values():
                _resolve_brand_token(session, job, v)
        plan = [
            {
                "step": idx,
                "action": step.action,
                "url": step.url or (f"https://{playbook.domain}{playbook.entry_path}" if step.action == "site.navigate" else ""),
                "selector": step.selector or (step.submit_selector if step.action == "form.submit" else ""),
                "fields": list(step.fields),
            }
            for idx, step in enumerate(playbook.steps, 1)
        ]
        return {"job_id": job_id, "playbook_id": playbook.id, "version": playbook.version, "status": "dry_run_ok", "dry_run": True, "planned_steps": plan}

    dup_checked = bool(job["detail"].get("duplicate_checked"))
    for idx, step in enumerate(playbook.steps, 1):
        if step.action == "site.navigate":
            url = step.url or f"https://{playbook.domain}{playbook.entry_path}"
            res = session.site_navigate(job_id, url)
        elif step.action == "site.check_duplicate":
            res = session.check_duplicates(job_id, container_selector=step.selector or "main")
            dup_checked = True
            # P0-02: Match exact key returned by check_duplicates (`duplicate_found`)
            if res.get("duplicate_found") or res.get("duplicate"):
                step_results.append({"step": idx, "action": step.action, "result": res})
                return {"job_id": job_id, "playbook_id": playbook.id, "version": playbook.version, "status": "duplicate", "steps": step_results}
        elif step.action == "form.fill":
            resolved_fields = {k: _resolve_brand_token(session, job, v) for k, v in step.fields.items()}
            res = session.form_fill(job_id, fields_map=resolved_fields, checks=step.checks or None, uploads=step.uploads or None)
        elif step.action == "form.advance":
            res = session.interact_step(job_id, step.selector)
        elif step.action == "form.submit":
            # P0-03: Ensure in-site duplicate check ran before submitting a playbook
            if not dup_checked:
                dup_res = session.check_duplicates(job_id, container_selector="main")
                dup_checked = True
                if dup_res.get("duplicate_found"):
                    step_results.append({"step": idx, "action": "site.check_duplicate(auto)", "result": dup_res})
                    return {"job_id": job_id, "playbook_id": playbook.id, "version": playbook.version, "status": "duplicate", "steps": step_results}
            resolved_fields = {k: _resolve_brand_token(session, job, v) for k, v in step.fields.items()}
            res = session.form_submit(
                job_id,
                fields_map=resolved_fields or None,
                checks=step.checks or None,
                uploads=step.uploads or None,
                submit_selector=step.submit_selector,
                match_urls=step.match_urls or None,
                dry_run=False,
                extra_positive_patterns=receipt_pats,
                require_duplicate_check=True,
                require_free_listing=playbook.eligibility.require_free_listing,
            )
        else:
            raise ValueError(f"Unsupported declarative step action: {step.action}")
        step_results.append({"step": idx, "action": step.action, "result": res})
    final_status = session.ledger.get_job(job_id)["status"]
    return {"job_id": job_id, "playbook_id": playbook.id, "version": playbook.version, "status": final_status, "steps": step_results}


def run_ext(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd ext", description="List, validate, or explain Operator Zone declarative extensions.")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    sub.add_parser("list", help="List loaded declarative extensions under extensions/.")
    sub.add_parser("validate", help="Validate all declarative JSON extensions.")
    p_exp = sub.add_parser("explain", help="Explain which extensions apply to a given domain.")
    p_exp.add_argument("domain")
    args = parser.parse_args(list(argv))

    reg = load_extensions(base=base, strict=False)
    if args.subcmd == "list":
        payload = {
            "ok": not reg.errors,
            "loaded_files": reg.loaded_files,
            "sources": [s.id for s in reg.sources],
            "screening": [s.id for s in reg.screening],
            "receipts": [r.id for r in reg.receipts],
            "playbooks": {d: {"id": p.id, "version": p.version, "steps": len(p.steps)} for d, p in reg.playbooks.items()},
            "errors": reg.errors,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if not reg.errors else 2
    if args.subcmd == "validate":
        payload = {"ok": not reg.errors, "loaded_count": len(reg.loaded_files), "errors": reg.errors}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if not reg.errors else 2
    payload = {"ok": not reg.errors, **explain_domain(reg, args.domain), "errors": reg.errors}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not reg.errors else 2


__all__ = [
    "ALLOWED_STEP_ACTIONS",
    "ExtensionRegistry",
    "PlaybookEligibility",
    "PlaybookExtension",
    "PlaybookReceiptConfig",
    "PlaybookStep",
    "ReceiptExtension",
    "ScreeningExtension",
    "SourceExtension",
    "execute_declarative_playbook",
    "explain_domain",
    "load_extensions",
    "run_ext",
]

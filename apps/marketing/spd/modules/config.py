"""Unified env.json loader, strict physical path confinement, normalized @secret resolver, and redactor."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .paths import SPD_ROOT, resolve_brand_assets_dir, resolve_brand_doc_file, resolve_inside, resolve_local_db_path, validate_safe_id

SECRET_PREFIX = "@secret:"
ENV_DEFAULT_REL = "env.json"
ALLOWED_SECRET_FIELDS = frozenset({
    "login_email", "business_email", "public_contact_email", "general_contact_email",
    "feishu_inbox_email", "feishu_sender_email", "gmail_sender_email", "register_password", "phone",
})
GENERIC_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(Bearer)\s+([A-Za-z0-9._~+/=-]{8,})"),
    re.compile(r"""(?i)(["']?(?:password|passwd|pwd|token|secret|api[_-]?key|authorization|cookie)["']?\s*[:=]\s*)(?:"[^"\n]{1,200}"|'[^'\n]{1,200}'|[^\s,;'\"&]+)"""),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    re.compile(r"(?<!\d)\+\d{1,3}[\s.-]?\d{2,4}[\s.-]?\d{3,4}(?:[\s.-]?\d{2,4})?(?!\d)"),
)


class PathsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data_dir: str = "data"
    db_file: str = "data/local/spd.sqlite3"
    exports_dir: str = "data/exports"
    assets_root: str = "assets"
    brands_doc_dir: str = "brands"

    @field_validator("data_dir", "db_file", "exports_dir", "assets_root", "brands_doc_dir")
    @classmethod
    def _must_be_relative(cls, v: str) -> str:
        s = v.strip()
        if not s or s.startswith(("/", "~", "\\")) or (len(s) >= 2 and s[1] == ":"):
            raise ValueError(f"Config path must be relative: {v}")
        return s

    @model_validator(mode="after")
    def _enforce_fixed_roots(self) -> "PathsConfig":
        if Path(self.data_dir).as_posix().rstrip("/") != "data":
            raise ValueError(f"data_dir must be 'data': {self.data_dir}")
        if Path(self.assets_root).as_posix().rstrip("/") != "assets":
            raise ValueError(f"assets_root must be 'assets': {self.assets_root}")
        if Path(self.brands_doc_dir).as_posix().rstrip("/") != "brands":
            raise ValueError(f"brands_doc_dir must be 'brands': {self.brands_doc_dir}")
        exp = Path(self.exports_dir).as_posix().rstrip("/")
        if exp != "data/exports" and not exp.startswith("data/exports/"):
            raise ValueError(f"exports_dir must stay inside data/exports: {self.exports_dir}")
        return self


class ToolsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    orca_bin: str | None = None
    skydive_bin: str | None = None
    codex_bin: str | None = None
    dsh_bin: str | None = None


class GlobalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bitbrowser_api: str = "http://127.0.0.1:54345"
    proxy: str = "auto"
    default_effort: Literal["low", "medium", "high"] = "medium"
    max_turns_per_site: int = Field(default=16, ge=1, le=30)
    credit_mode: Literal["observe", "limit"] = "observe"
    credit_threshold: float | None = None
    dispatch_agent: str = "dsh"
    dispatch_model: str = ""
    paths: PathsConfig = Field(default_factory=PathsConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)


class BrandPolicies(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allow_register: bool = True
    allow_login: bool = True
    allow_email_verification: bool = True
    allow_email_outreach: bool = False
    verification_ui: bool = False


class BrandPublic(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str
    home_url: str
    target_pages: list[str] = Field(default_factory=list)
    candidate_pages: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=list)
    tagline: str = ""
    short_description: str = ""
    pricing_url: str = ""
    terms_url: str = ""
    privacy_url: str = ""
    docs_url: str = ""
    social: dict[str, str] = Field(default_factory=dict)
    contact_name: str = ""
    contact_role: str = ""
    company_name: str = ""
    company_region: str = ""
    company_address: str = ""
    company_facts: dict[str, str] = Field(default_factory=dict)
    login_methods: list[str] = Field(default_factory=list)
    doc_file: str = ""
    assets_dir: str = ""


class BrandSecrets(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_email: str = ""
    business_email: str = ""
    public_contact_email: str = ""
    general_contact_email: str = ""
    feishu_inbox_email: str = ""
    feishu_sender_email: str = ""
    gmail_sender_email: str = ""
    register_password: str = ""
    password_options: list[str] = Field(default_factory=list)
    phone: str = ""

    def iter_nonempty_values(self) -> Iterable[str]:
        for f in ALLOWED_SECRET_FIELDS:
            v = getattr(self, f, "")
            if isinstance(v, str) and len(v.strip()) >= 4:
                yield v.strip()
        for opt in self.password_options:
            if isinstance(opt, str) and len(opt.strip()) >= 4:
                yield opt.strip()


class BrandConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    bitbrowser_seq: int = Field(ge=1)
    form_limit: int = Field(default=4, ge=1, le=20)
    policies: BrandPolicies = Field(default_factory=BrandPolicies)
    public: BrandPublic
    secrets: BrandSecrets = Field(default_factory=BrandSecrets)

    def allowed_targets(self) -> list[str]:
        seen: list[str] = []
        for u in [self.public.home_url, *self.public.target_pages]:
            s = (u or "").strip()
            if s and s not in seen:
                seen.append(s)
        return seen


class EnvConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    schema_version: Literal[2] = 2
    global_: GlobalConfig = Field(alias="global", default_factory=GlobalConfig)
    brands: dict[str, BrandConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_invariants(self) -> "EnvConfig":
        seqs: dict[int, str] = {}
        resolve_local_db_path(self.global_.paths.db_file, base=SPD_ROOT)
        resolve_inside(self.global_.paths.exports_dir, base=SPD_ROOT)
        for name, cfg in self.brands.items():
            validate_safe_id(name, label="brand")
            if cfg.bitbrowser_seq in seqs:
                raise ValueError(f"Duplicate bitbrowser_seq {cfg.bitbrowser_seq} between {seqs[cfg.bitbrowser_seq]} and {name}")
            seqs[cfg.bitbrowser_seq] = name
            resolve_brand_assets_dir(name, cfg.public.assets_dir or f"assets/{name.lower()}", assets_root=self.global_.paths.assets_root, base=SPD_ROOT)
            if cfg.public.doc_file:
                resolve_brand_doc_file(cfg.public.doc_file, brands_doc_dir=self.global_.paths.brands_doc_dir, base=SPD_ROOT)
        return self

    def enabled_brands(self) -> dict[str, BrandConfig]:
        return {k: v for k, v in self.brands.items() if v.enabled}


class SecretRedactor:
    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._literals = sorted({s.strip() for s in secrets if isinstance(s, str) and len(s.strip()) >= 4}, key=len, reverse=True)

    @classmethod
    def from_env(cls, env: EnvConfig) -> "SecretRedactor":
        return cls([v for b in env.brands.values() for v in b.secrets.iter_nonempty_values()])

    def scrub(self, text: Any, *, max_len: int | None = None) -> str:
        out = "" if text is None else str(text)
        for secret in self._literals:
            if secret in out:
                out = out.replace(secret, "[REDACTED]")
        out = GENERIC_SECRET_PATTERNS[0].sub(r"\1 [REDACTED]", out)
        out = GENERIC_SECRET_PATTERNS[1].sub(r"\1[REDACTED]", out)
        out = GENERIC_SECRET_PATTERNS[2].sub("[REDACTED_EMAIL]", out)
        out = GENERIC_SECRET_PATTERNS[3].sub("[REDACTED_PHONE]", out)
        return (out[: max(0, max_len - 3)] + "...") if (max_len is not None and len(out) > max_len) else out

    def scrub_obj(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.scrub(obj)
        if isinstance(obj, dict):
            return {self.scrub(str(k)): self.scrub_obj(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.scrub_obj(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(self.scrub_obj(v) for v in obj)
        return obj


def _format_safe_validation_error(exc: ValidationError) -> str:
    return "Invalid env.json: " + "; ".join(
        f"{'.'.join(str(p) for p in e.get('loc', ())) or '<root>'}: {e.get('msg', 'invalid')} ({e.get('type', 'error')})"
        for e in exc.errors()[:10]
    )


def check_env_permissions(path: Path) -> tuple[bool, str]:
    if not path.is_file():
        return False, f"Missing env config: {path.name}"
    mode = stat.S_IMODE(os.stat(path).st_mode)
    return (False, f"Insecure permissions on {path.name}: {oct(mode)} (expected 0o600)") if (mode & 0o077) else (True, oct(mode))


def load_env(env_path: str | Path | None = None, *, base: Path = SPD_ROOT, strict_permissions: bool = True) -> EnvConfig:
    path = (base.resolve() / ENV_DEFAULT_REL) if env_path is None else Path(env_path)
    if not path.is_absolute():
        path = resolve_inside(path, base=base)
    if not path.is_file():
        raise FileNotFoundError(f"env.json not found at {path.name}. Copy env.example.json to env.json and chmod 600.")
    if strict_permissions:
        ok, msg = check_env_permissions(path)
        if not ok:
            raise PermissionError(msg)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in {path.name} at line {exc.lineno}, col {exc.colno}") from None
    try:
        return EnvConfig.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(_format_safe_validation_error(exc)) from None


def normalize_secret_placeholder(value: str) -> str | None:
    """Normalize whitespace and key case around `@secret:<key>` so policy checks match resolution (P0-R4-02)."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if s.lower().startswith(SECRET_PREFIX):
        return SECRET_PREFIX + s[len(SECRET_PREFIX) :].strip().lower()
    return None


def resolve_secret_placeholder(brand: BrandConfig, value: str) -> str:
    norm = normalize_secret_placeholder(value)
    if norm is None:
        return value
    key = norm[len(SECRET_PREFIX) :]
    if key.startswith("password_options."):
        idx_str = key.split(".", 1)[1]
        if not idx_str.isdigit():
            raise ValueError(f"Invalid secret placeholder index: {value}")
        idx = int(idx_str)
        opts = brand.secrets.password_options
        if idx < 0 or idx >= len(opts) or not opts[idx].strip():
            raise ValueError(f"Secret placeholder out of range: {value}")
        return opts[idx].strip()
    if key not in ALLOWED_SECRET_FIELDS:
        raise ValueError(f"Unknown secret placeholder: {value}")
    secret_val = str(getattr(brand.secrets, key, "") or "").strip()
    if not secret_val:
        raise ValueError(f"Secret field {key} is empty for brand {brand.public.display_name}")
    return secret_val


def public_brand_payload(env: EnvConfig, brand_name: str, *, base: Path = SPD_ROOT) -> dict[str, Any]:
    if brand_name not in env.brands:
        raise KeyError(f"Unknown brand: {brand_name}. Available: {', '.join(sorted(env.brands))}")
    brand = env.brands[brand_name]
    redactor = SecretRedactor.from_env(env)
    placeholders = [f"{SECRET_PREFIX}{f}" for f in sorted(ALLOWED_SECRET_FIELDS) if str(getattr(brand.secrets, f, "") or "").strip()]
    placeholders.extend(f"{SECRET_PREFIX}password_options.{i}" for i, opt in enumerate(brand.secrets.password_options) if opt.strip())
    doc_excerpt = ""
    if brand.public.doc_file:
        try:
            doc_path = resolve_brand_doc_file(brand.public.doc_file, brands_doc_dir=env.global_.paths.brands_doc_dir, base=base)
            if doc_path.is_file():
                doc_excerpt = redactor.scrub(doc_path.read_text(encoding="utf-8")[:1500])
        except ValueError:
            pass
    return {
        "brand": brand_name, "enabled": brand.enabled, "bitbrowser_seq": brand.bitbrowser_seq, "form_limit": brand.form_limit,
        "policies": brand.policies.model_dump(), "public": redactor.scrub_obj(brand.public.model_dump()),
        "secret_placeholders": placeholders, "doc_excerpt": doc_excerpt,
    }


def run_config(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd config", description="Validate env.json or show public brand metadata.")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_val = sub.add_parser("validate"); p_val.add_argument("--env", default=None); p_val.add_argument("--allow-loose-perms", action="store_true")
    p_show = sub.add_parser("show-public"); p_show.add_argument("brand"); p_show.add_argument("--env", default=None)
    p_list = sub.add_parser("list-brands"); p_list.add_argument("--env", default=None)
    args = parser.parse_args(list(argv))
    try:
        env = load_env(args.env, base=base, strict_permissions=not getattr(args, "allow_loose_perms", False))
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    if args.subcmd == "validate":
        print(json.dumps({"ok": True, "schema_version": env.schema_version, "brand_count": len(env.brands), "enabled_brands": sorted(env.enabled_brands()), "credit_mode": env.global_.credit_mode}, ensure_ascii=False, indent=2))
        return 0
    if args.subcmd == "list-brands":
        print(json.dumps({"ok": True, "brands": [{"brand": k, "enabled": v.enabled, "bitbrowser_seq": v.bitbrowser_seq, "home_url": v.public.home_url, "categories": v.public.categories} for k, v in sorted(env.brands.items())]}, ensure_ascii=False, indent=2))
        return 0
    try:
        print(json.dumps(public_brand_payload(env, args.brand, base=base), ensure_ascii=False, indent=2))
        return 0
    except KeyError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


__all__ = [
    "ALLOWED_SECRET_FIELDS", "BrandConfig", "BrandPolicies", "BrandPublic", "BrandSecrets",
    "EnvConfig", "GlobalConfig", "PathsConfig", "SECRET_PREFIX", "SecretRedactor", "ToolsConfig",
    "check_env_permissions", "load_env", "normalize_secret_placeholder", "public_brand_payload",
    "resolve_secret_placeholder", "run_config",
]

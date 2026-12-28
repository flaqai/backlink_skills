"""BitBrowser local HTTP API client (strict pagination & seq uniqueness, redacted errors) & read-only doctor."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import EnvConfig, SecretRedactor, check_env_permissions, load_env
from .paths import SPD_ROOT, ensure_local_dirs, to_rel_posix


class BitBrowserClient:
    def __init__(self, api_base: str = "http://127.0.0.1:54345", *, timeout: float = 8.0, redactor: SecretRedactor | None = None) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self.redactor = redactor or SecretRedactor()

    def _scrub(self, text: Any) -> str:
        return self.redactor.scrub(str(text), max_len=240)

    def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=self.timeout, trust_env=False) as client:
                resp = client.post(f"{self.api_base}{endpoint}", json=payload)
                resp.raise_for_status()
                body = resp.json()
        except Exception as exc:
            raise RuntimeError(f"BitBrowser API error on {endpoint}: {self._scrub(exc)}") from None
        if not isinstance(body, dict) or not body.get("success", False):
            raise RuntimeError(f"BitBrowser API {endpoint} failed: {self._scrub(body)}")
        return body.get("data") if isinstance(body.get("data"), dict) else {}

    def list_profiles(self, *, page_size: int = 100, max_pages: int = 50) -> list[dict[str, Any]]:
        """Iterate ALL pages; fail loudly on empty intermediate, repeated, truncated, or overflow pages (P2-R3-01)."""
        profiles: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        total: int | None = None
        for page in range(max_pages):
            data = self._post("/browser/list", {"page": page, "pageSize": page_size})
            items = data.get("list") or []
            if total is None and isinstance(data.get("totalNum"), int):
                total = int(data["totalNum"])
            if not items:
                if total is not None and len(profiles) < total:
                    raise RuntimeError(f"BitBrowser pagination returned empty page {page} with {len(profiles)}/{total} profiles")
                break
            added = 0
            for item in items:
                pid = str(item.get("id") or "")
                if pid and pid not in seen_ids:
                    seen_ids.add(pid)
                    profiles.append(item)
                    added += 1
            if total is not None and len(profiles) >= total:
                return profiles
            if added == 0:
                if (total is not None and len(profiles) < total) or (total is None and page > 0):
                    raise RuntimeError(f"BitBrowser pagination repeated page {page} ({len(profiles)}/{total or '?'} profiles)")
                break
            if len(items) < page_size:
                if total is not None and len(profiles) < total:
                    raise RuntimeError(f"BitBrowser pagination truncated at {len(profiles)}/{total} profiles")
                break
        else:
            if total is None or len(profiles) < total:
                raise RuntimeError(f"BitBrowser pagination exceeded max_pages={max_pages} ({len(profiles)}/{total or '?'} profiles)")
        return profiles

    def resolve_brand_profiles(self, env: EnvConfig) -> dict[str, dict[str, Any]]:
        by_seq: dict[int, dict[str, Any]] = {}
        for item in self.list_profiles():
            seq = item.get("seq")
            if isinstance(seq, int):
                if seq in by_seq:
                    raise RuntimeError(f"Duplicate remote BitBrowser profile seq #{seq}")
                by_seq[seq] = item
        resolved: dict[str, dict[str, Any]] = {}
        for name, bcfg in env.enabled_brands().items():
            matched = by_seq.get(bcfg.bitbrowser_seq)
            resolved[name] = (
                {"ready": False, "seq": bcfg.bitbrowser_seq, "error": f"Profile seq #{bcfg.bitbrowser_seq} not found"}
                if matched is None
                else {"ready": True, "seq": bcfg.bitbrowser_seq, "id": str(matched.get("id", "")), "name": str(matched.get("name", ""))}
            )
        return resolved

    def open_profile(self, profile_id: str) -> dict[str, Any]:
        data = self._post("/browser/open", {"id": profile_id})
        http_addr, ws_addr = str(data.get("http") or ""), str(data.get("ws") or "")
        port = urlsplit(http_addr if "://" in http_addr else f"http://{http_addr}").port if http_addr else (urlsplit(ws_addr).port if ws_addr else None)
        if not port:
            raise RuntimeError(f"BitBrowser did not return CDP debug port for profile {profile_id}")
        return {"id": profile_id, "port": port, "http": http_addr, "ws": ws_addr, "pid": data.get("pid")}

    def close_profile(self, profile_id: str) -> None:
        self._post("/browser/close", {"id": profile_id})


def detect_proxy(setting: str = "auto") -> str | None:
    if setting and setting not in ("auto", "none", "direct"):
        return setting
    if setting in ("none", "direct"):
        return None
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return None


def save_profiles_cache(resolved: dict[str, dict[str, Any]], *, base: Path = SPD_ROOT) -> str:
    cache_path = ensure_local_dirs(base)["local"] / "profiles.json"
    cache_path.write_text(json.dumps(resolved, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(cache_path, 0o600)
    except OSError:
        pass
    return to_rel_posix(cache_path, base=base)


def _check_playwright_import() -> tuple[bool, str]:
    try:
        import playwright  # noqa: F401
        return True, "playwright importable (CDP-only mode; no Chromium download required)"
    except Exception as exc:
        return False, f"playwright unavailable: {exc}"


def run_doctor(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd doctor", description="Read-only SPD preflight health check.")
    parser.add_argument("--env", default=None)
    parser.add_argument("--skip-bitbrowser", action="store_true")
    args = parser.parse_args(list(argv))
    env_path = (base.resolve() / "env.json") if args.env is None else Path(args.env)
    if not env_path.is_absolute():
        env_path = (base.resolve() / env_path).resolve()

    checks: dict[str, Any] = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "playwright_cdp": dict(zip(("ok", "detail"), _check_playwright_import())),
        "swiftc": {"ok": bool(shutil.which("swiftc")), "path": shutil.which("swiftc") or ""},
        "orca": {"ok": bool(shutil.which("orca")), "path": shutil.which("orca") or ""},
        "env_permissions": dict(zip(("ok", "detail"), check_env_permissions(env_path))),
        "env_schema": {"ok": False, "detail": ""},
        "bitbrowser": {"ok": False, "skipped": bool(args.skip_bitbrowser), "brands": {}},
    }
    env: EnvConfig | None = None
    try:
        env = load_env(env_path, base=base, strict_permissions=True)
        checks["env_schema"] = {"ok": True, "brands": sorted(env.enabled_brands()), "db_file": env.global_.paths.db_file}
        checks["proxy"] = detect_proxy(env.global_.proxy) or "direct"
    except Exception as exc:
        checks["env_schema"] = {"ok": False, "detail": str(exc)}

    if env is not None and not args.skip_bitbrowser:
        try:
            resolved = BitBrowserClient(env.global_.bitbrowser_api, redactor=SecretRedactor.from_env(env)).resolve_brand_profiles(env)
            checks["bitbrowser"] = {"ok": bool(resolved) and all(v.get("ready") for v in resolved.values()), "skipped": False, "api": env.global_.bitbrowser_api, "brands": resolved}
        except Exception as exc:
            checks["bitbrowser"] = {"ok": False, "skipped": False, "api": env.global_.bitbrowser_api, "error": str(exc)}

    try:
        from .verification import verification_capabilities
        checks["verification_capabilities"] = verification_capabilities(env)
    except Exception as exc:
        checks["verification_capabilities"] = {"error": type(exc).__name__}

    overall_ok = checks["playwright_cdp"]["ok"] and checks["env_permissions"]["ok"] and checks["env_schema"]["ok"] and (checks["bitbrowser"]["ok"] or args.skip_bitbrowser)
    print(json.dumps({"ok": overall_ok, "checks": checks}, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 2


__all__ = ["BitBrowserClient", "detect_proxy", "run_doctor", "save_profiles_cache"]

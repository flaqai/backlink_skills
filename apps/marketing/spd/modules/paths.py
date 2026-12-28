"""Relative path anchoring, flat DB/doc confinement, 20MB upload guard, and hardware desktop lock."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

SPD_ROOT = Path(__file__).resolve().parents[1]
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_UDS_BYTES = 100
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


def validate_safe_id(value: str, *, label: str = "identifier") -> str:
    raw = str(value or "").strip()
    if not raw or not SAFE_ID_RE.match(raw):
        raise ValueError(f"Invalid {label}: must match [A-Za-z0-9][A-Za-z0-9_-]{{0,63}}")
    return raw


def _reject_absolute(raw: str) -> None:
    if raw.startswith(("/", "~", "\\")) or (len(raw) >= 2 and raw[1] == ":"):
        raise ValueError(f"Absolute or home-expanded path rejected: {raw}")


def resolve_inside(rel_path: str | Path, *, base: Path = SPD_ROOT) -> Path:
    raw = str(rel_path).strip()
    if not raw:
        raise ValueError("Empty path is not allowed")
    _reject_absolute(raw)
    base_resolved = base.resolve()
    candidate = (base_resolved / raw).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError(f"Path traversal blocked: {rel_path}") from exc
    return candidate


def resolve_local_db_path(rel_path: str | Path, *, base: Path = SPD_ROOT) -> Path:
    """Confine SQLite DB strictly to flat data/local/<name>.sqlite3 (P2-R3-05)."""
    candidate = resolve_inside(rel_path, base=base)
    local_root = (base.resolve() / "data" / "local").resolve()
    if candidate.parent != local_root or candidate.suffix.lower() != ".sqlite3" or not SAFE_FILENAME_RE.match(candidate.name):
        raise ValueError(f"db_file must be a flat .sqlite3 file directly under data/local/: {rel_path}")
    return candidate


def resolve_evidence_path(batch_id: str, *subparts: str, base: Path = SPD_ROOT) -> Path:
    safe_batch = validate_safe_id(batch_id, label="batch_id")
    ev_root = (base.resolve() / "data" / "local" / "evidence" / safe_batch).resolve()
    cleaned: list[str] = []
    for i, part in enumerate(subparts):
        p = str(part or "").strip()
        if not p or "/" in p or "\\" in p or p in (".", ".."):
            raise ValueError(f"Unsafe evidence path segment: {part!r}")
        if i == len(subparts) - 1:
            if not SAFE_FILENAME_RE.match(p):
                raise ValueError(f"Invalid evidence filename: {part!r}")
        else:
            validate_safe_id(p, label="evidence_segment")
        cleaned.append(p)
    target = ev_root.joinpath(*cleaned).resolve()
    try:
        target.relative_to(ev_root)
    except ValueError as exc:
        raise ValueError("Evidence path traversal blocked") from exc
    return target


def resolve_brand_assets_dir(brand_name: str, assets_dir: str, *, assets_root: str = "assets", base: Path = SPD_ROOT) -> Path:
    safe_brand = validate_safe_id(brand_name, label="brand_name")
    fixed_assets = (base.resolve() / "assets").resolve()
    if resolve_inside(assets_root, base=base) != fixed_assets:
        raise ValueError(f"assets_root must be 'assets': {assets_root}")
    target = resolve_inside(assets_dir, base=base)
    if target.parent != fixed_assets or target.name.casefold() != safe_brand.casefold():
        raise ValueError(f"Brand assets_dir must map to assets/{safe_brand.lower()}: {assets_dir}")
    return target


def resolve_brand_doc_file(doc_file: str, *, brands_doc_dir: str = "brands", base: Path = SPD_ROOT) -> Path:
    fixed_brands = (base.resolve() / "brands").resolve()
    if resolve_inside(brands_doc_dir, base=base) != fixed_brands:
        raise ValueError(f"brands_doc_dir must be 'brands': {brands_doc_dir}")
    target = resolve_inside(doc_file, base=base)
    if target.parent != fixed_brands or target.suffix.lower() != ".md" or not SAFE_FILENAME_RE.match(target.name):
        raise ValueError(f"Brand doc_file must be a direct Markdown file under brands/*.md: {doc_file}")
    return target


def to_rel_posix(path: Path, *, base: Path = SPD_ROOT) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError as exc:
        raise ValueError(f"Path is outside SPD root: {path}") from exc


def validate_upload_path(
    rel_file: str | Path,
    brand_assets_dir: str | Path,
    *,
    brand_name: str | None = None,
    assets_root: str = "assets",
    base: Path = SPD_ROOT,
) -> Path:
    """Verify upload file exists inside assets/<brand>/, has no symlink escape, and is <= 20 MB (P0-R3-02)."""
    raw = str(rel_file).strip()
    if not raw:
        raise ValueError("Empty upload path")
    _reject_absolute(raw)
    if brand_name:
        brand_root = resolve_brand_assets_dir(brand_name, str(brand_assets_dir), assets_root=assets_root, base=base)
    else:
        fixed_assets = (base.resolve() / "assets").resolve()
        brand_root = resolve_inside(brand_assets_dir, base=base)
        if brand_root == base.resolve() or brand_root.parent != fixed_assets:
            raise ValueError(f"brand_assets_dir must be assets/<brand>: {brand_assets_dir}")
    candidate = (base.resolve() / raw).resolve()
    if not candidate.exists():
        candidate = (brand_root / raw).resolve()
    try:
        candidate.relative_to(brand_root)
    except ValueError as exc:
        raise ValueError(f"Upload path escapes brand assets dir ({brand_assets_dir}): {rel_file}") from exc
    if not candidate.is_file():
        raise FileNotFoundError(f"Upload asset not found inside {brand_assets_dir}: {rel_file}")
    if candidate.stat().st_size > MAX_UPLOAD_BYTES:
        raise ValueError(f"Upload asset exceeds 20 MB limit: {rel_file}")
    return candidate


def ensure_local_dirs(base: Path = SPD_ROOT) -> dict[str, Path]:
    base_resolved = base.resolve()
    local = base_resolved / "data" / "local"
    dirs = {"local": local, "evidence": local / "evidence", "logs": local / "logs", "bin": local / "bin", "backups": local / "backups", "exports": base_resolved / "data" / "exports"}
    for key, path in dirs.items():
        path.mkdir(parents=True, exist_ok=True)
        if key != "exports":
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
    return dirs


def append_local_log(
    kind: str,
    payload: dict[str, Any],
    *,
    batch_id: str = "",
    error_code: str = "",
    elapsed_ms: float | None = None,
    redactor: Any = None,
    base: Path = SPD_ROOT,
) -> None:
    """Structured, redacted, batch-scoped JSONL operational log under data/local/logs/ (P2-R3-03)."""
    try:
        safe_kind = validate_safe_id(kind, label="log_kind")
        log_dir = ensure_local_dirs(base)["logs"]
        entry: dict[str, Any] = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "batch_id": batch_id, "error_code": error_code, **payload}
        if elapsed_ms is not None:
            entry["elapsed_ms"] = round(float(elapsed_ms), 2)
        if redactor is not None:
            entry = redactor.scrub_obj(entry)
        fname = f"{validate_safe_id(batch_id, label='batch_id')}-{safe_kind}.jsonl" if batch_id else f"{safe_kind}.jsonl"
        with (log_dir / fname).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        return


def desktop_lock_path(_base: Path = SPD_ROOT) -> Path:
    """Hardware-wide desktop lock at fixed /tmp/spd-hw-desktop.lock across all workspaces/TMPDIRs (P1-R4-04)."""
    tmp = Path("/tmp")
    return (tmp if tmp.is_dir() else Path(tempfile.gettempdir())) / "spd-hw-desktop.lock"


def session_socket_path(brand: str, *, base: Path = SPD_ROOT) -> Path:
    base_hash = hashlib.sha256(str(base.resolve()).encode("utf-8")).hexdigest()[:10]
    brand_hash = hashlib.sha256(brand.strip().casefold().encode("utf-8")).hexdigest()[:16]
    sock = Path(tempfile.gettempdir()) / f"spd-{base_hash}-{brand_hash}.sock"
    return sock if len(str(sock).encode("utf-8")) < MAX_UDS_BYTES else (Path("/tmp") / f"spd-{base_hash[:8]}-{brand_hash[:12]}.sock")


__all__ = [
    "MAX_UDS_BYTES", "MAX_UPLOAD_BYTES", "SAFE_FILENAME_RE", "SAFE_ID_RE", "SPD_ROOT",
    "append_local_log", "desktop_lock_path", "ensure_local_dirs", "resolve_brand_assets_dir",
    "resolve_brand_doc_file", "resolve_evidence_path", "resolve_inside", "resolve_local_db_path",
    "session_socket_path", "to_rel_posix", "validate_safe_id", "validate_upload_path",
]

"""Tests for relative paths, upload traversal guard, UDS length safety, and directory relocation."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.config import load_env
from modules.export import export_batch
from modules.ledger import Ledger
from modules.paths import resolve_inside, session_socket_path, to_rel_posix, validate_upload_path


def test_resolve_inside_blocks_traversal_and_absolute(tmp_path: Path) -> None:
    assert resolve_inside("data/local/spd.sqlite3", base=tmp_path) == (tmp_path / "data/local/spd.sqlite3").resolve()
    with pytest.raises(ValueError, match="Absolute"):
        resolve_inside("/etc/passwd", base=tmp_path)
    with pytest.raises(ValueError, match="traversal"):
        resolve_inside("../../etc/passwd", base=tmp_path)


def test_upload_path_restricted_to_brand_assets_dir(tmp_path: Path) -> None:
    brand_assets = tmp_path / "assets" / "examplebrand"
    brand_assets.mkdir(parents=True)
    ok_file = brand_assets / "logo.png"
    ok_file.write_bytes(b"png-bytes")
    other_file = tmp_path / "env.json"
    other_file.write_text("{}", encoding="utf-8")

    assert validate_upload_path("assets/examplebrand/logo.png", "assets/examplebrand", base=tmp_path) == ok_file.resolve()
    assert validate_upload_path("logo.png", "assets/examplebrand", base=tmp_path) == ok_file.resolve()

    with pytest.raises(ValueError):
        validate_upload_path("env.json", "assets/examplebrand", base=tmp_path)
    with pytest.raises(ValueError):
        validate_upload_path("../env.json", "assets/examplebrand", base=tmp_path)
    with pytest.raises(ValueError):
        validate_upload_path(str(ok_file), "assets/examplebrand", base=tmp_path)


def test_uds_socket_path_respects_macos_104_byte_limit(tmp_path: Path) -> None:
    deep_root = tmp_path / ("very_long_directory_segment_" * 4)
    deep_root.mkdir(parents=True)
    sock = session_socket_path("DemoMusic", base=deep_root)
    assert len(str(sock).encode("utf-8")) < 100


def test_directory_relocation_portability(tmp_path: Path) -> None:
    origin = tmp_path / "origin_spd"
    origin.mkdir()
    env_data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    env_file = origin / "env.json"
    env_file.write_text(json.dumps(env_data), encoding="utf-8")
    os.chmod(env_file, 0o600)

    ledger = Ledger("data/local/spd.sqlite3", base=origin)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-MOVE-01", brands=["ExampleBrand"], target=1)
    ledger.create_job(
        job_id="B-MOVE-01-ExampleBrand-R1-001",
        batch_id="B-MOVE-01",
        brand="ExampleBrand",
        domain="dir.example.org",
        entry_url="https://dir.example.org/submit",
        target_url="https://example.com/",
    )

    # Relocate entire folder to a new path containing spaces and CJK characters
    relocated = tmp_path / "搬迁目录 with spaces" / "spd"
    shutil.move(str(origin), str(relocated))

    env2 = load_env(base=relocated, strict_permissions=True)
    ledger2 = Ledger(env2.global_.paths.db_file, base=relocated)
    assert ledger2.get_batch("B-MOVE-01")["id"] == "B-MOVE-01"
    exported = export_batch(ledger2, "B-MOVE-01", base=relocated, with_html=True)
    assert exported["files"]["markdown"] == "data/exports/B-MOVE-01/复盘.md"
    assert not exported["files"]["csv"].startswith("/")
    assert to_rel_posix(relocated / exported["files"]["markdown"], base=relocated) == exported["files"]["markdown"]

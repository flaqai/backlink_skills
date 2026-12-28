"""Tests for SQLite WAL state machine invariants, routing, Round-2 reuse, checks, and exports."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.config import EnvConfig
from modules.export import export_batch, safe_cell
from modules.ledger import ActionAlreadyReservedError, Ledger, LeaseConflictError, StateTransitionError
from modules.orchestrator import create_batch_with_jobs, expand_round2, schedule_public_checks


def _two_brand_env() -> EnvConfig:
    base = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    b1 = base["brands"]["ExampleBrand"]
    b1["bitbrowser_seq"] = 10
    b1["public"]["display_name"] = "Alpha"
    b1["public"]["categories"] = ["ai-image"]
    b1["public"]["assets_dir"] = "assets/alpha"
    b1["public"]["doc_file"] = "brands/alpha.md"
    b2 = json.loads(json.dumps(b1))
    b2["bitbrowser_seq"] = 20
    b2["public"]["display_name"] = "BrandBeta"
    b2["public"]["home_url"] = "https://beta.example.com/"
    b2["public"]["categories"] = ["ai-video"]
    b2["public"]["assets_dir"] = "assets/beta"
    b2["public"]["doc_file"] = "brands/beta.md"
    base["brands"] = {"Alpha": b1, "Beta": b2}
    return EnvConfig.model_validate(base)


def test_state_machine_blocks_illegal_regressions(tmp_path: Path) -> None:
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    # Seeded default playbooks exist
    assert ledger.get_playbook("allaipedia.com") is not None

    ledger.upsert_site("dir1.example.org", entry_url="https://dir1.example.org/submit", decision="candidate")
    ledger.create_batch("B1", brands=["Alpha"], target=1)
    ledger.create_job(job_id="J1", batch_id="B1", brand="Alpha", domain="dir1.example.org")

    ledger.transition_job("J1", actor="w1", new_status="outcome_unknown", submit_attempts=1, idempotency_key="sub-1")

    # Duplicate idempotency_key MUST raise to block double-clicks / replay (P0-03)
    with pytest.raises(ActionAlreadyReservedError):
        ledger.transition_job("J1", actor="w1", new_status="outcome_unknown", submit_attempts=1, idempotency_key="sub-1")

    # Illegal regressions rejected
    with pytest.raises(StateTransitionError):
        ledger.transition_job("J1", actor="w1", new_status="queued")
    with pytest.raises(StateTransitionError):
        ledger.transition_job("J1", actor="w1", new_status="not_dispatched", zero_requests_proof_token="forged")
    with pytest.raises(StateTransitionError):
        ledger.transition_job("J1", actor="w1", submit_attempts=0)

    # Read-only confirmation succeeds (with trusted_evidence=True) and locks native_receipt
    done = ledger.transition_job("J1", actor="w1", new_status="submitted", native_receipt=True, reusable="yes", trusted_evidence=True)
    assert done["status"] == "submitted"
    assert done["native_receipt"] is True

    with pytest.raises(StateTransitionError):
        ledger.transition_job("J1", actor="w1", native_receipt=False, trusted_evidence=True)
    with pytest.raises(StateTransitionError):
        ledger.transition_job("J1", actor="w1", new_status="in_progress")


def test_round1_routing_round2_reuse_checks_and_export(tmp_path: Path) -> None:
    env = _two_brand_env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("imgdir.org", entry_url="https://imgdir.org/submit", decision="candidate", categories=["ai-image"])
    ledger.upsert_site("viddir.org", entry_url="https://viddir.org/submit", decision="candidate", categories=["ai-video"])

    created = create_batch_with_jobs(ledger, env, batch_id="B2", brands=["Alpha", "Beta"], target=2)
    assert created["assigned_jobs"] == 2
    r1_jobs = ledger.list_jobs("B2", round_num=1)
    by_domain = {j["domain"]: j for j in r1_jobs}
    assert by_domain["imgdir.org"]["brand"] == "Alpha"
    assert by_domain["viddir.org"]["brand"] == "Beta"

    # Mark Round 1 finished with reusable='yes' on imgdir.org
    ledger.transition_job(by_domain["imgdir.org"]["id"], actor="a", new_status="submitted", submit_attempts=1, native_receipt=True, reusable="yes", trusted_evidence=True)
    ledger.transition_job(by_domain["viddir.org"]["id"], actor="b", new_status="paid_only", reusable="no")

    r2_added = expand_round2(ledger, env, "B2")
    assert r2_added == 1
    r2_jobs = ledger.list_jobs("B2", round_num=2)
    assert r2_jobs[0]["brand"] == "Beta"
    assert r2_jobs[0]["domain"] == "imgdir.org"

    ledger.transition_job(r2_jobs[0]["id"], actor="b", new_status="awaiting_approval", submit_attempts=1, native_receipt=True, trusted_evidence=True)
    checks = schedule_public_checks(ledger, "B2")
    assert len(checks) == 4

    exp = export_batch(ledger, "B2", base=tmp_path, with_html=True)
    assert exp["counts"]["native_receipts"] == 2
    assert safe_cell("=CMD()") == "'=CMD()"
    backup_rel = ledger.backup_snapshot("B2")
    assert (tmp_path / backup_rel).is_file()


def test_lease_exclusivity(tmp_path: Path) -> None:
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    lease = ledger.acquire_lease("hardware:desktop", "owner-a", ttl_seconds=60)
    with pytest.raises(LeaseConflictError):
        ledger.acquire_lease("hardware:desktop", "owner-b", ttl_seconds=60)
    assert ledger.release_lease("hardware:desktop", "owner-a", epoch=lease["epoch"]) is True
    lease2 = ledger.acquire_lease("hardware:desktop", "owner-b", ttl_seconds=60)
    assert lease2["owner"] == "owner-b"

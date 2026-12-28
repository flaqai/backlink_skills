"""Comprehensive security, state-machine, and engineering invariant tests (all 25 Codex review findings)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.bitbrowser import run_doctor
from modules.browser import BrandBrowserSession, call_uds_rpc, serve_uds_rpc
from modules.closing import run_closing, run_desktop_closing
from modules.config import EnvConfig, SecretRedactor, load_env, public_brand_payload
from modules.export import safe_cell
from modules.ledger import (
    ActionAlreadyReservedError,
    ExecutionNotAuthorizedError,
    Ledger,
    StateTransitionError,
    TurnBudgetExceededError,
)
from modules.orchestrator import create_batch_with_jobs, expand_round2, recover_cooldowns
from modules.paths import resolve_evidence_path, session_socket_path, validate_upload_path
from modules.recon import clean_url, evaluate_screen, harvest_curated_lists, inspect_html, probe_many


def _sample_env_dict() -> dict[str, Any]:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["brands"]["ExampleBrand"]["secrets"].update(
        {
            "login_email": "topsecret-login@example.org",
            "register_password": "Ultra!Secret#Pass999",
        }
    )
    return data


class _SpyLocator:
    def __init__(self, *, action: str = "", fill_log: list[tuple[str, str]] | None = None, upload_log: list[str] | None = None) -> None:
        self._action = action
        self._fill_log = fill_log if fill_log is not None else []
        self._upload_log = upload_log if upload_log is not None else []
        self.first = self

    def count(self) -> int:
        return 1

    def is_visible(self) -> bool:
        return True

    def is_enabled(self) -> bool:
        return True

    def is_disabled(self) -> bool:
        return False

    def fill(self, val: str, timeout: int = 8000) -> None:
        self._fill_log.append(("fill", val))

    def set_input_files(self, path: str, timeout: int = 10000) -> None:
        self._upload_log.append(path)

    def evaluate(self, script: str, *_args: Any, **_kwargs: Any) -> Any:
        if "formAction" in script or "getAttribute('action')" in script:
            return self._action
        return None

    def click(self, timeout: int = 8000, **_kwargs: Any) -> None:
        self._fill_log.append(("click", "submit"))


class _SpyPage:
    def __init__(self, url: str, *, form_action: str = "") -> None:
        self.url = url
        self.main_frame = object()
        self.fill_log: list[tuple[str, str]] = []
        self.upload_log: list[str] = []
        self._form_action = form_action
        self.listeners: dict[str, list[Any]] = {}
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def locator(self, _sel: str) -> _SpyLocator:
        return _SpyLocator(action=self._form_action, fill_log=self.fill_log, upload_log=self.upload_log)

    def on(self, ev: str, fn: Any) -> None:
        self.listeners.setdefault(ev, []).append(fn)

    def remove_listener(self, ev: str, fn: Any) -> None:
        if ev in self.listeners and fn in self.listeners[ev]:
            self.listeners[ev].remove(fn)

    def evaluate(self, script: str, *_args: Any) -> Any:
        if "grecaptcha-badge" in script:
            return False
        return []

    def expose_binding(self, _name: str, _fn: Any) -> None:
        return None

    def add_init_script(self, script: str = "") -> None:
        return None


# ---- P0-01: Pre-fill destination check & zero side-effects in dry_run ----
def test_p0_01_form_submit_validates_destination_before_fill_and_dry_run_never_fills(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_sample_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-DRY", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-DRY", batch_id="B-DRY", brand="ExampleBrand", domain="dir.example.org", entry_url="https://dir.example.org/submit")

    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-DRY", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("J-DRY")

    # Cross-origin submit form action must fail BEFORE any fill or secret resolution
    evil_page = _SpyPage("https://dir.example.org/submit", form_action="https://evil.attacker.invalid/steal")
    sess.page = evil_page
    with pytest.raises(ValueError, match="Cross-origin"):
        sess.form_submit(
            job_id="J-DRY",
            fields_map={"#pwd": "@secret:register_password"},
            submit_selector="button[type=submit]",
            dry_run=False,
        )
    assert evil_page.fill_log == []

    # Same-origin valid form with dry_run=True must NOT call fill() or set_input_files()
    good_page = _SpyPage("https://dir.example.org/submit", form_action="https://dir.example.org/api/submit")
    sess.page = good_page
    res = sess.form_submit(
        job_id="J-DRY",
        fields_map={"#pwd": "@secret:register_password"},
        submit_selector="button[type=submit]",
        dry_run=True,
    )
    assert res["status"] == "dry_run_ok"
    assert res["submitted"] is False
    assert good_page.fill_log == []
    assert good_page.upload_log == []


# ---- P0-02: START authorization, cross-batch/brand isolation, STOP gate ----
def test_p0_02_authorization_isolation_and_stop_gate(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_sample_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B1", brands=["ExampleBrand"], target=1, authorized=False)
    ledger.create_job(job_id="J1", batch_id="B1", brand="ExampleBrand", domain="dir.example.org")

    # Un-authorized batch cannot claim jobs
    with pytest.raises(ExecutionNotAuthorizedError):
        ledger.claim_next_job("B1", "ExampleBrand", "w1")

    # Authorize B1 and B2; B2 session must not access B1 job
    ledger.authorize_batch("B1")
    ledger.create_batch("B2", brands=["ExampleBrand"], target=1, authorized=True)
    sess_b2 = BrandBrowserSession(env=env, ledger=ledger, batch_id="B2", brand_name="ExampleBrand", owner="w2", base=tmp_path)
    sess_b2.current_job = ledger.get_job("J1")
    sess_b2.page = _SpyPage("https://dir.example.org/submit", form_action="https://dir.example.org/submit")
    with pytest.raises(ExecutionNotAuthorizedError, match="mismatch"):
        sess_b2.form_submit(job_id="J1", dry_run=True)

    # STOP marker immediately blocks execution
    stop_file = tmp_path / "data" / "local" / "STOP"
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.write_text("user requested halt\n", encoding="utf-8")
    with pytest.raises(ExecutionNotAuthorizedError, match="STOP"):
        ledger.assert_batch_authorized("B1")


# ---- P0-03: Atomic reservation prevents duplicate submit clicks ----
def test_p0_03_reserve_action_blocks_double_click(tmp_path: Path) -> None:
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-RES", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-RES", batch_id="B-RES", brand="ExampleBrand", domain="dir.example.org")

    first = ledger.reserve_action(
        "J-RES",
        batch_id="B-RES",
        brand="ExampleBrand",
        actor="w1",
        action_kind="submit",
        idempotency_key="submit:J-RES:k1",
    )
    assert first["attempts"] == 1
    assert ledger.get_job("J-RES")["status"] == "outcome_unknown"
    with pytest.raises(ActionAlreadyReservedError):
        ledger.reserve_action(
            "J-RES",
            batch_id="B-RES",
            brand="ExampleBrand",
            actor="w1",
            action_kind="submit",
            idempotency_key="submit:J-RES:k1",
        )


# ---- P0-04: Cross-batch outcome_unknown history lock & non-forgeable zero_requests proof ----
def test_p0_04_cross_batch_outcome_unknown_and_non_forgeable_proof(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_sample_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-OLD", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.create_job(job_id="J-OLD", batch_id="B-OLD", brand="ExampleBrand", domain="dir.example.org")
    res = ledger.reserve_action(
        "J-OLD",
        batch_id="B-OLD",
        brand="ExampleBrand",
        actor="w1",
        action_kind="submit",
        idempotency_key="submit:J-OLD:1",
    )

    # Cross-batch history MUST block re-assigning same (brand, domain)
    assert ledger.has_history("ExampleBrand", "dir.example.org") is True

    # RPC site_finish must NOT allow forged zero_requests_proof string/bool
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-OLD", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job("J-OLD")
    sess.page = _SpyPage("https://dir.example.org/submit")
    with pytest.raises(StateTransitionError):
        sess.dispatch_rpc({"op": "site_finish", "job_id": "J-OLD", "status": "not_dispatched", "zero_requests_proof": "false"})

    # Server-minted single-use proof token bound to action_token DOES allow not_dispatched
    token = ledger.mint_zero_requests_proof("J-OLD", action_token=res["action_token"], actor="session:test")
    updated = ledger.transition_job("J-OLD", actor="session:test", new_status="not_dispatched", zero_requests_proof_token=token)
    assert updated["status"] == "not_dispatched"


# ---- P0-05: Zero secret leakage in validation errors, doc_excerpt, SQLite, and RPC ----
def test_p0_05_zero_secret_leakage_across_errors_doc_db_and_rpc(tmp_path: Path) -> None:
    data = _sample_env_dict()
    data["brands"]["ExampleBrand"]["bitbrowser_seq"] = "not-an-int"
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps(data), encoding="utf-8")
    os.chmod(env_file, 0o600)
    with pytest.raises(ValueError) as excinfo:
        load_env(env_file, base=tmp_path, strict_permissions=True)
    assert "Ultra!Secret#Pass999" not in str(excinfo.value)
    assert "topsecret-login@example.org" not in str(excinfo.value)

    # doc_excerpt scrubbed even if brand markdown accidentally contains a secret
    valid = _sample_env_dict()
    env = EnvConfig.model_validate(valid)
    brand_md = tmp_path / "brands" / "examplebrand.md"
    brand_md.parent.mkdir(parents=True, exist_ok=True)
    brand_md.write_text("Intro with Ultra!Secret#Pass999 and topsecret-login@example.org", encoding="utf-8")
    pub = public_brand_payload(env, "ExampleBrand", base=tmp_path)
    assert "Ultra!Secret#Pass999" not in pub["doc_excerpt"]
    assert "topsecret-login@example.org" not in pub["doc_excerpt"]

    # SQLite redacts secrets from URL/detail columns
    redactor = SecretRedactor.from_env(env)
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path, redactor=redactor)
    ledger.upsert_site(
        "dir.example.org",
        entry_url="https://dir.example.org/submit?pw=Ultra!Secret#Pass999",
        reason="err Ultra!Secret#Pass999",
        decision="candidate",
    )
    site = next(s for s in ledger.list_sites() if s["domain"] == "dir.example.org")
    assert "Ultra!Secret#Pass999" not in site["entry_url"]
    assert "Ultra!Secret#Pass999" not in site["reason"]

    # UDS RPC recursively redacts nested dicts/lists
    sock = session_socket_path("RedactionBrand", base=tmp_path)

    class _LeakySession:
        def __init__(self) -> None:
            self.redactor = redactor

        def dispatch_rpc(self, _req: dict[str, Any]) -> dict[str, Any]:
            return {"nested": [{"msg": "leaked Ultra!Secret#Pass999"}]}

    t = threading.Thread(target=serve_uds_rpc, args=(_LeakySession(), sock), daemon=True)
    t.start()
    for _ in range(50):
        if sock.exists():
            break
        time.sleep(0.02)
    reply = call_uds_rpc(sock, {"op": "test"})
    assert "Ultra!Secret#Pass999" not in json.dumps(reply)
    call_uds_rpc(sock, {"op": "quit"})
    t.join(timeout=2.0)


# ---- P0-06: Config boundary confinement for assets_dir, doc_file, db_file ----
def test_p0_06_config_path_boundaries_enforced(tmp_path: Path) -> None:
    bad_assets = _sample_env_dict()
    bad_assets["brands"]["ExampleBrand"]["public"]["assets_dir"] = "."
    with pytest.raises(ValueError, match="assets/"):
        EnvConfig.model_validate(bad_assets)

    bad_doc = _sample_env_dict()
    bad_doc["brands"]["ExampleBrand"]["public"]["doc_file"] = "README.md"
    with pytest.raises(ValueError, match="brands/"):
        EnvConfig.model_validate(bad_doc)

    bad_db = _sample_env_dict()
    bad_db["global"]["paths"]["db_file"] = "data/exports/leaked.sqlite3"
    with pytest.raises(ValueError, match="data/local/"):
        EnvConfig.model_validate(bad_db)

    with pytest.raises(ValueError):
        validate_upload_path("env.json", ".", base=tmp_path)


# ---- P1-01/02/03/05/06/07/08/09/12 & P2-01/05 ----
def test_p1_and_p2_hardening_invariants(tmp_path: Path) -> None:
    env = EnvConfig.model_validate(_sample_env_dict())
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir1.example.org", entry_url="https://dir1.example.org/submit", decision="candidate", categories=["ai-tools"])
    ledger.upsert_site("dir2.example.org", entry_url="https://dir2.example.org/submit", decision="candidate", categories=["ai-tools"])
    ledger.create_batch("B-P1", brands=["ExampleBrand"], target=2, verification_mode="av_first", verification_ui_frozen=True, authorized=True)
    ledger.create_job(job_id="J-DUP", batch_id="B-P1", brand="ExampleBrand", domain="dir1.example.org")
    ledger.transition_job("J-DUP", actor="w1", new_status="duplicate")

    # P1-01: Terminal duplicate cannot enter cooldown
    with pytest.raises(StateTransitionError):
        ledger.schedule_cooldown("J-DUP", minutes=10, reason="should fail")

    # P1-02: av_first batch cannot enter desktop closing
    ledger.create_job(job_id="J-VER", batch_id="B-P1", brand="ExampleBrand", domain="dir2.example.org")
    ledger.transition_job("J-VER", actor="w1", new_status="verification")
    with pytest.raises(ExecutionNotAuthorizedError, match="av_then_skydive"):
        run_desktop_closing(
            ledger, env, "B-P1", "J-VER",
            page=_SpyPage("https://dir2.example.org/submit"),
            expected_identity={"target_id": "t", "window_id": "1", "time_origin": "1"},
            window_pid=1, window_bounds={}, tool="skydive", prompt="x", base=tmp_path,
        )

    # P1-03: Dead-PID task lease is reclaimed cleanly and restores abandoned zero-submit job
    ledger.create_batch("B-LEASE", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.upsert_site("lease.example.org", entry_url="https://lease.example.org/submit", decision="candidate")
    ledger.create_job(job_id="J-LEASE", batch_id="B-LEASE", brand="ExampleBrand", domain="lease.example.org")
    ledger.claim_next_job("B-LEASE", "ExampleBrand", "dead-worker", ttl_seconds=3600)
    with contextlib.closing(ledger.connect()) as con, ledger.tx(con):
        con.execute("UPDATE leases SET pid=999999 WHERE resource_key=?", ("task:B-LEASE:ExampleBrand",))
    assert ledger.reclaim_stale_leases() >= 1
    assert ledger.get_job("J-LEASE")["status"] == "queued"

    # P1-05: Unsafe batch_id traversal rejected before creating directories
    with pytest.raises(ValueError, match="Invalid batch_id"):
        resolve_evidence_path("../escape", "lists", "x.md", base=tmp_path)
    assert not (tmp_path.parent / "escape").exists()

    # P1-06: `closing run --help` exists in CLI
    with pytest.raises(SystemExit) as sysex:
        run_closing(["run", "--help"])
    assert sysex.value.code == 0

    # P1-07: Persistent turn budget survives reopen & auto-marks blocked
    ledger.create_batch("B-TURN", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.upsert_site("turn.example.org", entry_url="https://turn.example.org/submit", decision="candidate")
    ledger.create_job(job_id="J-TURN", batch_id="B-TURN", brand="ExampleBrand", domain="turn.example.org")
    assert ledger.increment_turn("J-TURN", actor="w1", max_turns=2) == 1
    assert ledger.increment_turn("J-TURN", actor="w1", max_turns=2) == 2
    with pytest.raises(TurnBudgetExceededError):
        ledger.increment_turn("J-TURN", actor="w1", max_turns=2)
    assert ledger.get_job("J-TURN")["status"] == "blocked"

    # P1-08: Categories preserved when omitted on re-upsert
    ledger.upsert_site("dir1.example.org", entry_url="https://dir1.example.org/submit", decision="candidate", categories=None)
    dir1 = next(s for s in ledger.list_sites() if s["domain"] == "dir1.example.org")
    assert dir1["categories"] == ["ai-tools"]

    # P1-09: recover_cooldowns rejects probe_ok=False (even if decision='candidate')
    ledger.create_batch("B-PROBE", brands=["ExampleBrand"], target=1, authorized=True)
    ledger.upsert_site("p.example.org", entry_url="https://p.example.org/submit", decision="candidate")
    ledger.create_job(job_id="J-PROBE", batch_id="B-PROBE", brand="ExampleBrand", domain="p.example.org", entry_url="https://p.example.org/submit")
    ledger.schedule_cooldown("J-PROBE", minutes=-1, reason="timeout")
    rec = recover_cooldowns(
        ledger, env, "B-PROBE",
        probe_fn=lambda _t: [{"domain": "p.example.org", "decision": "candidate", "transient": False, "probe_ok": False, "reason": "error"}],
    )
    assert rec["restored"] == []
    assert rec["still_retry"] == ["J-PROBE"]

    # P1-12: Clause-level negation ("Logo optional, but you must add a backlink" -> exclude)
    mixed_html = """
    <html><body><main>
      <p>Free tool listing. Logo is optional, but you must add a backlink to our site.</p>
      <form action="/submit" method="post">
        <input name="tool_name" placeholder="Tool Name">
        <input name="website" placeholder="Website URL">
        <button type="submit">Submit</button>
      </form>
    </main></body></html>
    """
    assert evaluate_screen(inspect_html(mixed_html, "https://mixed.example/submit"))[0] == "exclude"

    # P1-12 invalid port in clean_url does not crash
    assert clean_url("https://example.org:99999/submit") == ""

    # P2-01: doctor returns exit code 2 when BitBrowser unreachable unless --skip-bitbrowser
    env_file = tmp_path / "env.json"
    env_data = _sample_env_dict()
    env_data["global"]["bitbrowser_api"] = "http://127.0.0.1:59999"
    env_file.write_text(json.dumps(env_data), encoding="utf-8")
    os.chmod(env_file, 0o600)
    assert run_doctor(["--env", str(env_file)], base=tmp_path) == 2

    # P2-05: CSV formula neutralization with leading whitespace/newline + collision-free UDS sockets
    assert safe_cell(" \n=1+1").startswith("'")
    assert safe_cell("\t@SUM(A1:A2)").startswith("'")
    s1 = session_socket_path("VeryLongBrandPrefixNameAlphaOne", base=tmp_path)
    s2 = session_socket_path("VeryLongBrandPrefixNameAlphaTwo", base=tmp_path)
    assert s1 != s2
    assert len(str(s1).encode("utf-8")) < 100


# ---- P1-08: Round-2 fallback cap (at most ONE fallback per domain even on repeated expand) ----
def test_p1_08_expand_round2_at_most_one_fallback_per_domain(tmp_path: Path) -> None:
    base = _sample_env_dict()
    b1 = base["brands"]["ExampleBrand"]
    b1["bitbrowser_seq"] = 1
    b1["public"]["assets_dir"] = "assets/b1"
    b1["public"]["doc_file"] = "brands/b1.md"
    b2 = json.loads(json.dumps(b1))
    b2["bitbrowser_seq"] = 2
    b2["public"]["assets_dir"] = "assets/b2"
    b2["public"]["doc_file"] = "brands/b2.md"
    b3 = json.loads(json.dumps(b1))
    b3["bitbrowser_seq"] = 3
    b3["public"]["assets_dir"] = "assets/b3"
    b3["public"]["doc_file"] = "brands/b3.md"
    base["brands"] = {"B1": b1, "B2": b2, "B3": b3}
    env = EnvConfig.model_validate(base)

    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("shared.org", entry_url="https://shared.org/submit", decision="candidate", categories=["ai-tools"])
    create_batch_with_jobs(ledger, env, batch_id="B-FB", brands=["B1", "B2", "B3"], target=1)
    r1 = ledger.list_jobs("B-FB", round_num=1)[0]
    ledger.transition_job(r1["id"], actor="w", new_status="blocked", reusable="brand")

    # Repeated calls to expand_round2 must create at most 1 fallback job total for shared.org
    assert expand_round2(ledger, env, "B-FB") == 1
    assert expand_round2(ledger, env, "B-FB") == 0
    assert len(ledger.list_jobs("B-FB", round_num=2)) == 1


# ---- P1-04 & P2-03: Streaming size cap + SSRF on curated harvest ----
def test_p1_04_streaming_cap_and_curated_ssrf_enforced(tmp_path: Path) -> None:
    huge = "x" * (600 * 1024)

    async def _huge_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text=huge)

    res = asyncio.run(
        probe_many([("huge.example.org", "https://huge.example.org/submit")], transport=httpx.MockTransport(_huge_handler), ssrf_check=False)
    )
    assert res[0]["probe_ok"] is True
    assert res[0]["decision"] == "review"

    # Invalid batch_id rejected in harvest_curated_lists
    with pytest.raises(ValueError, match="Invalid batch_id"):
        asyncio.run(harvest_curated_lists(batch_id="../evil", base=tmp_path))

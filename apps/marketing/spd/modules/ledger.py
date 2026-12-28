"""Local-only SQLite WAL ledger: atomic reservations, cross-batch locks, proof columns, enum & lease guards."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from .config import SecretRedactor
from .paths import SPD_ROOT, ensure_local_dirs, resolve_inside, resolve_local_db_path, to_rel_posix, validate_safe_id

POSITIVE_STATUSES = frozenset({"submitted", "awaiting_approval", "published"})
TERMINAL_OR_SUBMITTED = frozenset({"submitted", "awaiting_approval", "published", "duplicate", "paid_only", "ineligible", "unavailable", "skipped", "email_sent"})
CROSS_BATCH_BLOCKED_STATUSES = frozenset({"queued", "in_progress", "submitted", "awaiting_approval", "published", "duplicate", "email_sent", "outcome_unknown"})
COOLDOWN_ELIGIBLE_STATUSES = frozenset({"queued", "in_progress", "retry"})
AGENT_REPORTABLE_STATUSES = frozenset({"blocked", "ineligible", "paid_only", "unavailable", "duplicate", "skipped", "verification", "retry", "email_sent"})
RESERVABLE_SUBMIT_STATUSES = frozenset({"queued", "in_progress", "verification"})
RESERVABLE_OAUTH_STATUSES = frozenset({"queued", "in_progress", "verification"})
ALLOWED_REUSABLE = frozenset({"yes", "no", "brand", "wait", "unknown"})
ALLOWED_STATUSES = frozenset({"queued", "in_progress", "submitted", "awaiting_approval", "published", "email_sent", "verification", "retry", "outcome_unknown", "not_dispatched", "duplicate", "paid_only", "unavailable", "ineligible", "blocked", "skipped"})
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"in_progress", "outcome_unknown", "submitted", "awaiting_approval", "email_sent", "verification", "retry", "duplicate", "paid_only", "unavailable", "ineligible", "blocked", "skipped"}),
    "in_progress": frozenset({"queued", "outcome_unknown", "submitted", "awaiting_approval", "email_sent", "verification", "retry", "duplicate", "paid_only", "unavailable", "ineligible", "blocked", "skipped"}),
    "retry": frozenset({"queued", "in_progress", "blocked", "unavailable", "skipped"}),
    "verification": frozenset({"in_progress", "outcome_unknown", "submitted", "awaiting_approval", "blocked", "skipped", "unavailable", "paid_only", "ineligible"}),
    "outcome_unknown": frozenset({"submitted", "awaiting_approval", "published", "not_dispatched"}),
    "not_dispatched": frozenset({"queued", "in_progress", "blocked", "skipped"}),
    "email_sent": frozenset({"submitted", "awaiting_approval", "published", "blocked"}),
    "submitted": frozenset({"awaiting_approval", "published"}),
    "awaiting_approval": frozenset({"published"}),
    "published": frozenset({"awaiting_approval"}),
    "duplicate": frozenset(), "paid_only": frozenset(), "unavailable": frozenset({"queued"}), "ineligible": frozenset(),
    "blocked": frozenset({"queued", "in_progress"}), "skipped": frozenset({"queued"}),
}

BATCH_STAGES: frozenset[str] = frozenset({"discovering", "ordinary", "verification", "wrapup"})


def batch_stage(batch: dict[str, Any], jobs: Sequence[dict[str, Any]] | None = None) -> str:
    """Return the explicit two-pass workflow stage, or derive it for legacy batches without mutating state."""
    stage = str((batch.get("config") or {}).get("stage") or "").strip()
    if stage in BATCH_STAGES:
        return stage
    if batch.get("phase") in ("awaiting_checks", "completed", "archived"):
        return "wrapup"
    if jobs is None:
        return "ordinary"
    if not jobs:
        return "discovering" if batch.get("phase") in ("preflight", "round1") else "wrapup"
    statuses = {j["status"] for j in jobs}
    if statuses & {"queued", "in_progress", "retry"}:
        return "ordinary"
    if "verification" in statuses:
        return "verification"
    return "wrapup"


def form_shape(fields: Any, upload: bool) -> dict[str, Any]:
    """Only common field names and lengths may travel between brands."""
    result: dict[str, Any] = {}
    if isinstance(fields, dict):
        for key, limit in fields.items():
            if re.fullmatch(r"(?:(?:tool|product|company|website|site|short|long)[_-]?)?"
                            r"(?:name|title|url|link|website|description|tagline|summary|category|pricing|tags)", key):
                result[key] = limit if type(limit) is int and 0 < limit <= 100000 else None
                if len(result) == 12:
                    break
    return {**({"fields": result} if result else {}), **({"upload": True} if upload is True else {})}


DEFAULT_PLAYBOOKS: list[dict[str, Any]] = [
    {"domain": "allaipedia.com", "submit_path": "/submit", "button_text": "Submit for review", "reusable": 1, "fields_map": {"contact_name": '[name="name"],#name', "email": '[name="email"],#email', "tool_name": '[name="toolName"],#toolName', "website": '[name="websiteUrl"],#websiteUrl', "category": '[name="category"],#category', "description": '[name="description"],#description'}, "notes": "Verified free form."},
    {"domain": "aitoolsclub.com", "submit_path": "/submit", "button_text": "Send request", "reusable": 1, "fields_map": {"tool_name": "#tool_name", "website": "#website", "email": "#email", "note": "#note"}, "notes": "Verified free form."},
    {"domain": "aitoolsdive.com", "submit_path": "/submit-a-tool", "button_text": "Submit Message", "reusable": 1, "fields_map": {"tool_name": '[name="name"],#name,[placeholder="Enter Website Name"]', "email": '[name="email"],#email,[placeholder="Enter your Email"]', "website": '[name="url"],#url,[placeholder="Enter Website\'s url"]', "short_description": '[name="short_description"],#short_description,[placeholder="Enter Product\'s Description"]', "pricing_model": '[name="pricing_model"],#pricing_model', "tags": '[name="tags"],#tags,[placeholder="Enter Tags"]', "description": '[name="description"],#description,[placeholder="Enter Product\'s Detailed Description"]'}, "notes": "Verified free form."},
]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS batches (id TEXT PRIMARY KEY, phase TEXT NOT NULL DEFAULT 'preflight', authorized INTEGER NOT NULL DEFAULT 0, brands_json TEXT NOT NULL, target INTEGER NOT NULL, verification_mode TEXT NOT NULL DEFAULT 'none', verification_ui_frozen INTEGER NOT NULL DEFAULT 0, config_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sites (domain TEXT PRIMARY KEY, entry_url TEXT NOT NULL, resolved_url TEXT NOT NULL DEFAULT '', decision TEXT NOT NULL DEFAULT 'review', reason TEXT NOT NULL DEFAULT '', access_json TEXT NOT NULL DEFAULT '["unknown"]', categories_json TEXT NOT NULL DEFAULT '[]', free_signal TEXT NOT NULL DEFAULT '', retry_attempts INTEGER NOT NULL DEFAULT 0, next_retry_at TEXT NOT NULL DEFAULT '', source_meta_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_sites_decision ON sites(decision);
CREATE TABLE IF NOT EXISTS history_domains (brand TEXT NOT NULL, domain TEXT NOT NULL, route TEXT NOT NULL DEFAULT '', source_relpath TEXT NOT NULL DEFAULT '', first_seen_at TEXT NOT NULL, PRIMARY KEY (brand, domain));
CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE, round INTEGER NOT NULL DEFAULT 1, brand TEXT NOT NULL, domain TEXT NOT NULL REFERENCES sites(domain), target_url TEXT NOT NULL DEFAULT '', entry_url TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'queued', owner TEXT NOT NULL DEFAULT '', turn_count INTEGER NOT NULL DEFAULT 0, submit_attempts INTEGER NOT NULL DEFAULT 0, email_attempts INTEGER NOT NULL DEFAULT 0, login_attempts INTEGER NOT NULL DEFAULT 0, native_receipt INTEGER NOT NULL DEFAULT 0, reusable TEXT NOT NULL DEFAULT 'unknown', public_url TEXT NOT NULL DEFAULT '', outbound_url TEXT NOT NULL DEFAULT '', evidence_relpath TEXT NOT NULL DEFAULT '', cooldown_due TEXT NOT NULL DEFAULT '', cooldown_checks INTEGER NOT NULL DEFAULT 0, active_action_token TEXT NOT NULL DEFAULT '', zero_requests_proof_token TEXT NOT NULL DEFAULT '', handover_json TEXT NOT NULL DEFAULT '{}', detail_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL, UNIQUE(batch_id, brand, domain));
CREATE INDEX IF NOT EXISTS idx_jobs_batch_status ON jobs(batch_id, status);
CREATE INDEX IF NOT EXISTS idx_jobs_brand_domain ON jobs(brand, domain);
CREATE INDEX IF NOT EXISTS idx_jobs_site_receipts ON jobs(domain, updated_at DESC) WHERE native_receipt=1;
CREATE INDEX IF NOT EXISTS idx_jobs_cooldown ON jobs(status, cooldown_due);
CREATE TABLE IF NOT EXISTS job_events (id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT NOT NULL, job_id TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL, actor TEXT NOT NULL DEFAULT '', idempotency_key TEXT UNIQUE, payload_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_events_batch_job ON job_events(batch_id, job_id);
CREATE TABLE IF NOT EXISTS leases (resource_key TEXT PRIMARY KEY, owner TEXT NOT NULL, pid INTEGER NOT NULL, epoch INTEGER NOT NULL DEFAULT 1, acquired_at TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS checks (batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE, due_date TEXT NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', detail_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY (batch_id, due_date, kind));
CREATE TABLE IF NOT EXISTS site_playbooks (domain TEXT PRIMARY KEY, submit_path TEXT NOT NULL, button_text TEXT NOT NULL, fields_map_json TEXT NOT NULL, reusable INTEGER NOT NULL DEFAULT 1, notes TEXT NOT NULL DEFAULT '');
"""


class StateTransitionError(ValueError): ...
class LeaseConflictError(RuntimeError): ...
class ActionAlreadyReservedError(RuntimeError): ...
class ExecutionNotAuthorizedError(PermissionError): ...
class TurnBudgetExceededError(RuntimeError): ...


_MULTI_LEVEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "com.cn", "net.cn", "org.cn",
    "co.jp", "ne.jp", "or.jp", "com.br", "co.kr", "com.tw", "com.hk", "com.sg", "co.in", "co.nz",
    "co.za", "com.mx", "com.tr", "com.ar", "com.my", "com.vn", "co.id", "com.ph", "com.ua",
    "github.io", "gitlab.io", "netlify.app", "vercel.app", "pages.dev", "workers.dev", "web.app",
    "firebaseapp.com", "notion.site", "webflow.io", "framer.website", "blogspot.com", "wordpress.com",
    "substack.com", "carrd.co", "herokuapp.com", "onrender.com", "fly.dev",
    "example.org", "example.com", "example.net", "test.local",
})


def _root_domain_key(domain: str) -> str:
    h = domain.lower().strip().rstrip(".").removeprefix("www.")
    if not h or "." not in h:
        return h
    parts = h.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _MULTI_LEVEL_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Ledger:
    def __init__(self, db_rel_path: str | Path = "data/local/spd.sqlite3", *, base: Path = SPD_ROOT, readonly: bool = False, redactor: SecretRedactor | None = None) -> None:
        self.base = base.resolve()
        self.db_path = resolve_local_db_path(db_rel_path, base=self.base)
        self.readonly = readonly
        self.redactor = redactor or SecretRedactor()
        if not readonly:
            ensure_local_dirs(self.base)
            self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._init_db()

    def connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly or self.readonly:
            if not self.db_path.is_file():
                raise FileNotFoundError(f"Local ledger DB does not exist yet: {to_rel_posix(self.db_path, base=self.base)}")
            con = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True, timeout=15.0, isolation_level=None)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=15000"); con.execute("PRAGMA query_only=ON")
            return con
        con = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        for p in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=15000"):
            con.execute(f"PRAGMA {p}")
        return con

    def _init_db(self) -> None:
        with contextlib.closing(self.connect()) as con:
            con.executescript(SCHEMA_SQL)
            if "authorized" not in {r["name"] for r in con.execute("PRAGMA table_info(batches)")}:
                con.execute("ALTER TABLE batches ADD COLUMN authorized INTEGER NOT NULL DEFAULT 0")
            jcols = {r["name"] for r in con.execute("PRAGMA table_info(jobs)")}
            for col, ddl in (("turn_count", "INTEGER NOT NULL DEFAULT 0"), ("active_action_token", "TEXT NOT NULL DEFAULT ''"), ("zero_requests_proof_token", "TEXT NOT NULL DEFAULT ''"), ("handover_json", "TEXT NOT NULL DEFAULT '{}'")):
                if col not in jcols:
                    con.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
            with self.tx(con):
                for pb in DEFAULT_PLAYBOOKS:
                    con.execute("INSERT OR IGNORE INTO site_playbooks(domain, submit_path, button_text, fields_map_json, reusable, notes) VALUES (?, ?, ?, ?, ?, ?)", (pb["domain"], pb["submit_path"], pb["button_text"], json.dumps(pb["fields_map"], ensure_ascii=False), pb["reusable"], pb["notes"]))
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    @contextlib.contextmanager
    def tx(self, con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise

    def _scrub_str(self, value: Any, *, max_len: int = 1100) -> str:
        return self.redactor.scrub(value, max_len=max_len)

    def _scrub_obj(self, obj: Any) -> Any:
        return self.redactor.scrub_obj(obj)

    def _ensure_rel(self, relpath: str) -> str:
        if not relpath:
            return ""
        p = Path(relpath)
        if p.is_absolute():
            return to_rel_posix(p, base=self.base)
        resolve_inside(p, base=self.base)
        return p.as_posix()

    def is_stopped(self, batch_id: str | None = None) -> bool:
        local = self.base / "data" / "local"
        if (local / "STOP").exists():
            return True
        if batch_id:
            try:
                safe_bid = validate_safe_id(batch_id, label="batch_id")
            except ValueError:
                return False
            return (local / f"STOP-{safe_bid}").exists()
        return False

    def assert_no_desktop_conflict(self, *, con: sqlite3.Connection | None = None) -> None:
        """Suspend browser form/OAuth mutations while Stage-2 desktop holds hardware lease (P1-R2-14)."""
        def _chk(c: sqlite3.Connection) -> None:
            hw = c.execute("SELECT owner, pid, expires_at FROM leases WHERE resource_key='hardware:desktop'").fetchone()
            if hw is not None and hw["expires_at"] > time.time() and _pid_alive(int(hw["pid"])):
                raise LeaseConflictError(f"Desktop closing holds hardware lease ({hw['owner']}); browser action suspended")
        if con is not None:
            _chk(con)
        else:
            with contextlib.closing(self.connect(readonly=True)) as c:
                _chk(c)

    def assert_batch_authorized(self, batch_id: str, *, brand: str | None = None, con: sqlite3.Connection | None = None) -> dict[str, Any]:
        if self.is_stopped(batch_id):
            raise ExecutionNotAuthorizedError(f"STOP marker active for batch {batch_id}")
        if con is not None:
            row = con.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        else:
            with contextlib.closing(self.connect(readonly=True)) as c:
                row = c.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if row is None:
            raise KeyError(f"Batch not found: {batch_id}")
        if not bool(row["authorized"]):
            raise ExecutionNotAuthorizedError(f"Batch {batch_id} is not START-authorized; run `batch start --batch {batch_id}` and confirm START.")
        out = self._row_to_batch(row)
        if out["phase"] in ("completed", "archived"):
            raise ExecutionNotAuthorizedError(f"Batch {batch_id} is already {out['phase']}; execution is locked.")
        if brand is not None and brand not in out["brands"]:
            raise ExecutionNotAuthorizedError(f"Brand {brand} is not authorized in batch {batch_id}")
        return out

    def _row_to_batch(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["authorized"] = bool(d["authorized"]); d["brands"] = json.loads(d.pop("brands_json"))
        d["config"] = json.loads(d.pop("config_json")); d["verification_ui_frozen"] = bool(d["verification_ui_frozen"])
        return d

    def _row_to_job(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["detail"] = json.loads(d.pop("detail_json")); d["handover"] = json.loads(d.pop("handover_json") or "{}")
        d["native_receipt"] = bool(d["native_receipt"])
        d.pop("active_action_token", None); d.pop("zero_requests_proof_token", None)
        return d

    def create_batch(self, batch_id: str, *, brands: Sequence[str], target: int, verification_mode: str = "none", verification_ui_frozen: bool = False, authorized: bool = False, config: dict[str, Any] | None = None) -> dict[str, Any]:
        safe_id = validate_safe_id(batch_id, label="batch_id")
        if target < 1:
            raise ValueError("Batch target must be >= 1")
        if verification_mode not in ("none", "av_first", "av_then_skydive", "deferred_av_then_skydive"):
            raise ValueError(f"Invalid verification_mode: {verification_mode}")
        brand_list = [validate_safe_id(b, label="brand") for b in brands]
        ts = now_iso()
        with contextlib.closing(self.connect()) as con, self.tx(con):
            con.execute("INSERT INTO batches(id, phase, authorized, brands_json, target, verification_mode, verification_ui_frozen, config_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (safe_id, "round1" if authorized else "preflight", int(authorized), json.dumps(brand_list, ensure_ascii=False), int(target), verification_mode, int(verification_ui_frozen), json.dumps(self._scrub_obj(config or {}), ensure_ascii=False), ts, ts))
            self._append_event_in_tx(con, batch_id=safe_id, event_type="batch_created", actor="system", payload={"brands": brand_list, "target": target, "authorized": authorized})
        return self.get_batch(safe_id)

    def authorize_batch(self, batch_id: str, *, actor: str = "user:START") -> dict[str, Any]:
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT id, phase FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            new_phase = "round1" if row["phase"] == "preflight" else row["phase"]
            con.execute("UPDATE batches SET authorized=1, phase=?, updated_at=? WHERE id=?", (new_phase, now_iso(), batch_id))
            self._append_event_in_tx(con, batch_id=batch_id, event_type="batch_authorized", actor=actor, payload={"phase": new_phase})
        return self.get_batch(batch_id)

    def update_batch_session(self, batch_id: str, role: str, session_meta: dict[str, Any]) -> dict[str, Any]:
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT config_json FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            cfg = json.loads(row["config_json"] or "{}")
            sessions = dict(cfg.get("sessions") or {})
            sessions[self._scrub_str(role, max_len=80)] = self._scrub_obj(session_meta)
            cfg["sessions"] = sessions
            con.execute("UPDATE batches SET config_json=?, updated_at=? WHERE id=?", (json.dumps(cfg, ensure_ascii=False), now_iso(), batch_id))
        return self.get_batch(batch_id)

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        with contextlib.closing(self.connect(readonly=True)) as con:
            row = con.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            return self._row_to_batch(row)

    def list_batches(self, limit: int = 20) -> list[dict[str, Any]]:
        with contextlib.closing(self.connect(readonly=True)) as con:
            return [self._row_to_batch(r) for r in con.execute("SELECT * FROM batches ORDER BY created_at DESC LIMIT ?", (limit,))]

    def set_batch_phase(self, batch_id: str, phase: str, *, actor: str = "orchestrator") -> None:
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT phase FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            # P0-08: Terminal phases cannot be reopened into active execution phases (only completed -> archived is permitted)
            if row["phase"] == "archived" and phase != "archived":
                raise StateTransitionError(f"Batch {batch_id} is terminal (archived) and cannot transition to {phase}")
            if row["phase"] == "completed" and phase not in ("completed", "archived"):
                raise StateTransitionError(f"Batch {batch_id} is terminal (completed) and cannot transition to {phase}")
            con.execute("UPDATE batches SET phase=?, updated_at=? WHERE id=?", (phase, now_iso(), batch_id))
            self._append_event_in_tx(con, batch_id=batch_id, event_type="phase_changed", actor=actor, payload={"phase": phase})

    def set_batch_stage(self, batch_id: str, stage: str, *, actor: str = "orchestrator") -> dict[str, Any]:
        if stage not in BATCH_STAGES:
            raise ValueError(f"Invalid batch stage: {stage}")
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT phase, config_json FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            if row["phase"] in ("archived", "completed"):
                raise StateTransitionError(f"Batch {batch_id} is terminal ({row['phase']}) and cannot change stage")
            cfg = json.loads(row["config_json"] or "{}")
            if cfg.get("stage") != stage:
                cfg["stage"] = stage
                cfg["stage_updated_at"] = now_iso()
                cfg["stage_actor"] = self._scrub_str(actor, max_len=120)
                con.execute("UPDATE batches SET config_json=?, updated_at=? WHERE id=?", (json.dumps(cfg, ensure_ascii=False), now_iso(), batch_id))
                self._append_event_in_tx(con, batch_id=batch_id, event_type="stage_changed", actor=actor, payload={"stage": stage})
        return self.get_batch(batch_id)

    def acknowledge_batch_exhausted(self, batch_id: str, *, reason: str, actor: str = "operator") -> dict[str, Any]:
        """Record an auditable candidate-exhaustion acknowledgment so final delivery can proceed honestly (P0-01)."""
        clean_reason = self._scrub_str(reason.strip(), max_len=240)
        if not clean_reason:
            raise ValueError("Exhaustion reason is required")
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT phase, config_json FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            if row["phase"] in ("archived", "completed"):
                raise StateTransitionError(f"Batch {batch_id} is already terminal ({row['phase']})")
            cfg = json.loads(row["config_json"] or "{}")
            cfg["exhausted_acknowledged"] = True
            cfg["exhausted_reason"] = clean_reason
            cfg["exhausted_at"] = now_iso()
            con.execute("UPDATE batches SET config_json=?, updated_at=? WHERE id=?", (json.dumps(cfg, ensure_ascii=False), now_iso(), batch_id))
            self._append_event_in_tx(con, batch_id=batch_id, event_type="batch_exhausted_acknowledged", actor=self._scrub_str(actor, max_len=120), payload={"reason": clean_reason})
        return self.get_batch(batch_id)

    def archive_batch(self, batch_id: str, *, actor: str = "operator") -> dict[str, Any]:
        """Formally archive a finished/awaiting_checks batch and release its task leases (P0-06)."""
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT phase FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            if row["phase"] not in ("awaiting_checks", "completed", "ready_to_schedule", "exhausted", "archived"):
                raise StateTransitionError(f"Batch {batch_id} in phase '{row['phase']}' must finish before archiving")
            con.execute("UPDATE batches SET phase='archived', updated_at=? WHERE id=?", (now_iso(), batch_id))
            prefix = f"task:{batch_id}:"
            # Exact case-sensitive prefix match (never SQLite LIKE, which treats '_' as wildcard and ignores case!)
            con.execute("DELETE FROM leases WHERE SUBSTR(resource_key, 1, ?) = ?", (len(prefix), prefix))
            self._append_event_in_tx(con, batch_id=batch_id, event_type="batch_archived", actor=self._scrub_str(actor, max_len=120), payload={"from_phase": row["phase"]})
        return self.get_batch(batch_id)

    def upsert_site(self, domain: str, *, entry_url: str, resolved_url: str = "", decision: str = "review", reason: str = "", access: list[str] | None = None, categories: list[str] | None = None, free_signal: str = "", retry_attempts: int = 0, next_retry_at: str = "", source_meta: dict[str, Any] | None = None) -> None:
        dom = domain.lower().strip().removeprefix("www.")
        clean_cats = [self._scrub_str(c, max_len=60) for c in categories] if categories is not None else None
        with contextlib.closing(self.connect()) as con, self.tx(con):
            prev_cats: list[str] = []
            merged_meta: dict[str, Any] = {}
            prior = con.execute("SELECT categories_json, source_meta_json FROM sites WHERE domain=?", (dom,)).fetchone()
            if prior:
                prev_cats = json.loads(prior["categories_json"] or "[]")
                try:
                    merged_meta = dict(json.loads(prior["source_meta_json"] or "{}"))
                except Exception:
                    merged_meta = {}
            if source_meta:
                clean_meta = self._scrub_obj(source_meta)
                prev_sources = list(merged_meta.get("sources") or []) if isinstance(merged_meta.get("sources"), list) else []
                # Preserve prior file/sheet/query provenance in a deduplicated list before updating top-level keys (P0-04)
                if merged_meta.get("file") and clean_meta.get("file") and merged_meta.get("file") != clean_meta.get("file"):
                    prev_entry = {k: merged_meta[k] for k in ("kind", "file", "sheet", "row_no") if k in merged_meta}
                    if prev_entry and prev_entry not in prev_sources:
                        prev_sources.append(prev_entry)
                if clean_meta.get("file"):
                    new_entry = {k: clean_meta[k] for k in ("kind", "file", "sheet", "row_no") if k in clean_meta}
                    if new_entry and new_entry not in prev_sources:
                        prev_sources.append(new_entry)
                merged_meta.update(clean_meta)
                if prev_sources:
                    merged_meta["sources"] = prev_sources[-20:]
            con.execute(
                "INSERT INTO sites(domain, entry_url, resolved_url, decision, reason, access_json, categories_json, free_signal, retry_attempts, next_retry_at, source_meta_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(domain) DO UPDATE SET entry_url=excluded.entry_url, resolved_url=excluded.resolved_url, decision=excluded.decision, reason=excluded.reason, access_json=excluded.access_json, categories_json=excluded.categories_json, free_signal=excluded.free_signal, retry_attempts=excluded.retry_attempts, next_retry_at=excluded.next_retry_at, source_meta_json=excluded.source_meta_json, updated_at=excluded.updated_at",
                (dom, self._scrub_str(entry_url, max_len=500), self._scrub_str(resolved_url, max_len=500), decision, self._scrub_str(reason, max_len=300), json.dumps(self._scrub_obj(access or ["unknown"]), ensure_ascii=False), json.dumps(clean_cats if clean_cats is not None else prev_cats, ensure_ascii=False), self._scrub_str(free_signal, max_len=240), int(retry_attempts), next_retry_at, json.dumps(merged_meta, ensure_ascii=False), now_iso()),
            )

    def list_sites(self, *, decision: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        with contextlib.closing(self.connect(readonly=True)) as con:
            sql, params = ("SELECT * FROM sites WHERE decision=? ORDER BY updated_at DESC, domain ASC LIMIT ?", [decision, int(limit)]) if decision else ("SELECT * FROM sites ORDER BY updated_at DESC, domain ASC LIMIT ?", [int(limit)])
            return [{**dict(r), "access": json.loads(r["access_json"]), "categories": json.loads(r["categories_json"]), "source_meta": json.loads(r["source_meta_json"])} for r in con.execute(sql, params)]

    def add_history(self, brand: str, domain: str, route: str = "", source_relpath: str = "") -> None:
        dom = domain.lower().strip().removeprefix("www.")
        with contextlib.closing(self.connect()) as con, self.tx(con):
            con.execute("INSERT OR IGNORE INTO history_domains(brand, domain, route, source_relpath, first_seen_at) VALUES (?, ?, ?, ?, ?)", (brand, dom, self._scrub_str(route.strip(), max_len=400), self._ensure_rel(source_relpath), now_iso()))

    def has_history(self, brand: str, domain: str, *, exclude_job_id: str | None = None, con: sqlite3.Connection | None = None) -> bool:
        dom = domain.lower().strip().removeprefix("www.")
        rdom = _root_domain_key(dom)
        # Match exact domain, registrable root domain, OR any submission subdomain sharing the same root domain (P0-04)
        sub_like = f"%.{rdom}" if rdom else ""
        ph = ",".join("?" for _ in CROSS_BATCH_BLOCKED_STATUSES)
        sql = f"SELECT 1 FROM jobs WHERE brand=? AND (domain=? OR domain=? OR domain LIKE ?) AND (status IN ({ph}) OR submit_attempts > 0)"
        params: list[Any] = [brand, dom, rdom, sub_like, *sorted(CROSS_BATCH_BLOCKED_STATUSES)]
        if exclude_job_id:
            sql += " AND id!=?"; params.append(exclude_job_id)
        sql += " LIMIT 1"
        def _chk(c: sqlite3.Connection) -> bool:
            return bool(
                c.execute(
                    "SELECT 1 FROM history_domains WHERE brand=? AND (domain=? OR domain=? OR domain LIKE ?) LIMIT 1",
                    (brand, dom, rdom, sub_like),
                ).fetchone()
                or c.execute(sql, params).fetchone()
            )
        if con is not None:
            return _chk(con)
        with contextlib.closing(self.connect(readonly=True)) as c:
            return _chk(c)

    def create_job(self, *, job_id: str, batch_id: str, brand: str, domain: str, round_num: int = 1, target_url: str = "", entry_url: str = "", detail: dict[str, Any] | None = None) -> dict[str, Any]:
        dom = domain.lower().strip().removeprefix("www.")
        with contextlib.closing(self.connect()) as con, self.tx(con):
            con.execute("INSERT INTO jobs(id, batch_id, round, brand, domain, target_url, entry_url, status, detail_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)", (job_id, batch_id, int(round_num), brand, dom, self._scrub_str(target_url, max_len=500), self._scrub_str(entry_url, max_len=500), json.dumps(self._scrub_obj(detail or {}), ensure_ascii=False), now_iso()))
            self._append_event_in_tx(con, batch_id=batch_id, job_id=job_id, event_type="job_created", actor="orchestrator", payload={"brand": brand, "domain": dom, "round": round_num})
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict[str, Any]:
        with contextlib.closing(self.connect(readonly=True)) as con:
            row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            return self._row_to_job(row)

    def list_jobs(self, batch_id: str, *, brand: str | None = None, round_num: int | None = None, status: str | None = None) -> list[dict[str, Any]]:
        with contextlib.closing(self.connect(readonly=True)) as con:
            clauses, params = ["batch_id=?"], [batch_id]
            if brand is not None:
                clauses.append("brand=?"); params.append(brand)
            if round_num is not None:
                clauses.append("round=?"); params.append(int(round_num))
            if status is not None:
                clauses.append("status=?"); params.append(status)
            return [self._row_to_job(r) for r in con.execute(f"SELECT * FROM jobs WHERE {' AND '.join(clauses)} ORDER BY round, rowid", params)]

    def _acquire_task_lease_in_tx(self, con: sqlite3.Connection, batch_id: str, brand: str, owner: str, ttl_seconds: float) -> int:
        lease_key, now_ts, pid = f"task:{batch_id}:{brand}", time.time(), os.getpid()
        clean_owner = self._scrub_str(owner, max_len=120)
        lrow = con.execute("SELECT * FROM leases WHERE resource_key=?", (lease_key,)).fetchone()
        if lrow is not None and lrow["expires_at"] > now_ts and (lrow["owner"] != clean_owner or int(lrow["pid"]) != pid) and _pid_alive(int(lrow["pid"])):
            raise LeaseConflictError(f"Brand {brand} is held by live owner {lrow['owner']} (pid={lrow['pid']})")
        epoch = (int(lrow["epoch"]) + 1) if lrow is not None else 1
        con.execute("INSERT INTO leases(resource_key, owner, pid, epoch, acquired_at, expires_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(resource_key) DO UPDATE SET owner=excluded.owner, pid=excluded.pid, epoch=excluded.epoch, acquired_at=excluded.acquired_at, expires_at=excluded.expires_at", (lease_key, clean_owner, pid, epoch, now_iso(), now_ts + max(30.0, float(ttl_seconds))))
        return epoch

    def _brand_target_reached_in_tx(self, con: sqlite3.Connection, batch: dict[str, Any], brand: str) -> bool:
        """P0-04: Count only verified new native receipts (native_receipt=1) when enforcing per_brand target."""
        if (batch.get("config") or {}).get("target_mode") != "per_brand":
            return False
        ph = ",".join("?" for _ in POSITIVE_STATUSES)
        done_cnt = int(
            con.execute(
                f"SELECT COUNT(*) FROM jobs WHERE batch_id=? AND brand=? AND native_receipt=1 AND status IN ({ph})",
                (batch["id"], brand, *sorted(POSITIVE_STATUSES)),
            ).fetchone()[0]
        )
        return done_cnt >= int(batch["target"])

    def _release_excess_queued_in_tx(self, con: sqlite3.Connection, batch: dict[str, Any], brand: str, *, actor: str = "orchestrator") -> list[str]:
        """Release excess queued jobs to 'skipped' once a brand reaches its per_brand native_receipt target (P0-02)."""
        if not self._brand_target_reached_in_tx(con, batch, brand):
            return []
        rows = con.execute(
            "SELECT id, detail_json FROM jobs WHERE batch_id=? AND brand=? AND status='queued' ORDER BY round, rowid",
            (batch["id"], brand),
        ).fetchall()
        released: list[str] = []
        clean_actor = self._scrub_str(actor, max_len=120)
        for r in rows:
            detail = json.loads(r["detail_json"] or "{}")
            detail["reason"] = f"Brand {brand} reached per_brand target ({batch['target']}); excess queued job released"
            detail["released_after_target"] = True
            con.execute(
                "UPDATE jobs SET status='skipped', owner='', detail_json=?, updated_at=? WHERE id=?",
                (json.dumps(detail, ensure_ascii=False), now_iso(), r["id"]),
            )
            self._append_event_in_tx(
                con, batch_id=batch["id"], job_id=r["id"], event_type="job_transition", actor=clean_actor,
                payload={"from": "queued", "to": "skipped", "released_after_target": True},
            )
            released.append(str(r["id"]))
        return released

    def release_excess_queued_jobs(self, batch_id: str, brand: str | None = None, *, actor: str = "orchestrator") -> list[str]:
        """Release queued jobs for any brand (or one brand) that already reached its per_brand native_receipt target."""
        released: list[str] = []
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise KeyError(f"Batch not found: {batch_id}")
            batch = self._row_to_batch(row)
            targets = [brand] if brand else list(batch["brands"])
            for b in targets:
                released.extend(self._release_excess_queued_in_tx(con, batch, b, actor=actor))
        return released

    def claim_next_job(self, batch_id: str, brand: str, owner: str, *, ttl_seconds: float = 300.0) -> dict[str, Any] | None:
        clean_owner = self._scrub_str(owner, max_len=120)
        with contextlib.closing(self.connect()) as con, self.tx(con):
            batch = self.assert_batch_authorized(batch_id, brand=brand, con=con)
            if self._brand_target_reached_in_tx(con, batch, brand):
                self._release_excess_queued_in_tx(con, batch, brand, actor=clean_owner)
                return None
            epoch = self._acquire_task_lease_in_tx(con, batch_id, brand, clean_owner, ttl_seconds)
            row = con.execute("SELECT * FROM jobs WHERE batch_id=? AND brand=? AND status IN ('in_progress', 'queued') ORDER BY CASE status WHEN 'in_progress' THEN 0 ELSE 1 END, round, rowid LIMIT 1", (batch_id, brand)).fetchone()
            if row is None:
                return None
            con.execute("UPDATE jobs SET owner=?, status=?, updated_at=? WHERE id=?", (clean_owner, "in_progress" if row["status"] == "queued" else row["status"], now_iso(), row["id"]))
            self._append_event_in_tx(con, batch_id=batch_id, job_id=row["id"], event_type="job_claimed", actor=clean_owner, payload={"brand": brand, "domain": row["domain"], "epoch": epoch})
        return self.get_job(row["id"])

    def claim_job(self, batch_id: str, brand: str, job_id: str, owner: str, *, ttl_seconds: float = 300.0) -> dict[str, Any]:
        clean_owner = self._scrub_str(owner, max_len=120)
        with contextlib.closing(self.connect()) as con, self.tx(con):
            batch = self.assert_batch_authorized(batch_id, brand=brand, con=con)
            row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            if row["batch_id"] != batch_id or row["brand"] != brand:
                raise ExecutionNotAuthorizedError(f"Job {job_id} does not belong to ({batch_id}, {brand})")
            # P0-04: Explicit job_id claim must also enforce per_brand target cap for active/queued/skipped jobs
            if row["status"] in ("queued", "in_progress", "verification", "skipped") and self._brand_target_reached_in_tx(con, batch, brand):
                raise ExecutionNotAuthorizedError(f"Brand {brand} already reached per_brand target ({batch['target']}); refusing to claim extra job {job_id}")
            epoch = self._acquire_task_lease_in_tx(con, batch_id, brand, clean_owner, ttl_seconds)
            con.execute("UPDATE jobs SET owner=?, status=?, updated_at=? WHERE id=?", (clean_owner, "in_progress" if row["status"] == "queued" else row["status"], now_iso(), job_id))
            self._append_event_in_tx(con, batch_id=batch_id, job_id=job_id, event_type="job_claimed", actor=clean_owner, payload={"brand": brand, "domain": row["domain"], "epoch": epoch})
        return self.get_job(job_id)

    def increment_turn(self, job_id: str, *, actor: str, max_turns: int) -> int:
        clean_actor = self._scrub_str(actor, max_len=120)
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT batch_id, status, turn_count, detail_json FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            next_turns = int(row["turn_count"]) + 1
            if next_turns > int(max_turns):
                detail = json.loads(row["detail_json"])
                detail["reason"] = f"Turn budget exceeded ({max_turns} calls); auto-marked blocked"
                target_status = "blocked" if "blocked" in ALLOWED_TRANSITIONS.get(row["status"], frozenset()) else row["status"]
                con.execute("UPDATE jobs SET turn_count=?, status=?, detail_json=?, updated_at=? WHERE id=?", (next_turns, target_status, json.dumps(detail, ensure_ascii=False), now_iso(), job_id))
                self._append_event_in_tx(con, batch_id=row["batch_id"], job_id=job_id, event_type="turn_budget_exceeded", actor=clean_actor, payload={"turn_count": next_turns, "max_turns": max_turns})
                con.commit()
                raise TurnBudgetExceededError(f"Job {job_id} exceeded max_turns_per_site={max_turns} and was marked blocked")
            con.execute("UPDATE jobs SET turn_count=?, updated_at=? WHERE id=?", (next_turns, now_iso(), job_id))
            return next_turns

    def save_handover(self, job_id: str, handover: dict[str, Any]) -> None:
        with contextlib.closing(self.connect()) as con, self.tx(con):
            if con.execute("UPDATE jobs SET handover_json=?, updated_at=? WHERE id=?", (json.dumps(self._scrub_obj(handover), ensure_ascii=False), now_iso(), job_id)).rowcount == 0:
                raise KeyError(f"Job not found: {job_id}")

    def get_handover(self, job_id: str) -> dict[str, Any]:
        with contextlib.closing(self.connect(readonly=True)) as con:
            row = con.execute("SELECT handover_json FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            return json.loads(row["handover_json"] or "{}")

    def reserve_action(self, job_id: str, *, batch_id: str, brand: str, actor: str, action_kind: str, idempotency_key: str, max_attempts: int = 4, detail_patch: dict[str, Any] | None = None) -> dict[str, Any]:
        if action_kind not in ("submit", "desktop", "oauth"):
            raise ValueError(f"Unknown action_kind: {action_kind}")
        clean_idem, clean_actor = self._scrub_str(idempotency_key.strip(), max_len=180), self._scrub_str(actor, max_len=120)
        if not clean_idem:
            raise ValueError("idempotency_key is required")
        token, pid = uuid4().hex, os.getpid()
        with contextlib.closing(self.connect()) as con, self.tx(con):
            self.assert_batch_authorized(batch_id, brand=brand, con=con)
            if con.execute("SELECT 1 FROM job_events WHERE idempotency_key=?", (clean_idem,)).fetchone():
                raise ActionAlreadyReservedError(f"Duplicate action reservation rejected: {clean_idem}")
            if action_kind in ("submit", "oauth"):
                self.assert_no_desktop_conflict(con=con)
                # Require matching live task lease OR atomically acquire/refresh it for (clean_actor, pid) (P1-R4-02)
                self._acquire_task_lease_in_tx(con, batch_id, brand, clean_actor, 300.0)
            row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            if row["batch_id"] != batch_id or row["brand"] != brand:
                raise ExecutionNotAuthorizedError(f"Job {job_id} does not belong to ({batch_id}, {brand})")
            if action_kind != "desktop" and row["owner"] and row["owner"] != clean_actor:
                raise LeaseConflictError(f"Job {job_id} is owned by {row['owner']}, not {clean_actor}")

            cur_status, detail = row["status"], json.loads(row["detail_json"])
            if detail_patch:
                detail.update(self._scrub_obj(detail_patch))
            if action_kind in ("submit", "desktop"):
                if self.has_history(brand, row["domain"], exclude_job_id=job_id, con=con):
                    raise StateTransitionError(f"Cross-batch duplicate blocked for ({brand}, {row['domain']})")
                if action_kind == "submit" and cur_status not in RESERVABLE_SUBMIT_STATUSES:
                    raise StateTransitionError(f"Cannot reserve submit from status {cur_status}")
                if action_kind == "desktop" and (cur_status != "verification" or row["submit_attempts"] > 0):
                    raise StateTransitionError(f"Job {job_id} is not eligible for desktop closing reservation")
                attempts_val = int(row["submit_attempts"]) + 1
                if attempts_val > int(max_attempts):
                    raise StateTransitionError(f"Submit attempt limit exceeded ({max_attempts})")
                con.execute("UPDATE jobs SET owner=?, status='outcome_unknown', submit_attempts=?, active_action_token=?, zero_requests_proof_token='', detail_json=?, updated_at=? WHERE id=?", (clean_actor, attempts_val, token, json.dumps(detail, ensure_ascii=False), now_iso(), job_id))
            else:
                if cur_status not in RESERVABLE_OAUTH_STATUSES:
                    raise StateTransitionError(f"Cannot reserve oauth from status {cur_status}")
                attempts_val = int(row["login_attempts"]) + 1
                if attempts_val > int(max_attempts):
                    raise StateTransitionError(f"OAuth login attempt limit exceeded ({max_attempts})")
                con.execute("UPDATE jobs SET login_attempts=?, detail_json=?, updated_at=? WHERE id=?", (attempts_val, json.dumps(detail, ensure_ascii=False), now_iso(), job_id))
            self._append_event_in_tx(con, batch_id=batch_id, job_id=job_id, event_type=f"reserve:{action_kind}", actor=clean_actor, idempotency_key=clean_idem, payload={"action_token": token, "attempts": attempts_val})
        return {"reserved": True, "action_token": token, "attempts": attempts_val}

    def mint_zero_requests_proof(self, job_id: str, *, action_token: str, actor: str) -> str:
        proof = "zrp-" + uuid4().hex
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT batch_id, status, active_action_token FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["status"] != "outcome_unknown" or not action_token or row["active_action_token"] != action_token:
                raise StateTransitionError("Zero-requests proof token does not match active outcome_unknown action")
            con.execute("UPDATE jobs SET zero_requests_proof_token=?, updated_at=? WHERE id=?", (proof, now_iso(), job_id))
            self._append_event_in_tx(con, batch_id=row["batch_id"], job_id=job_id, event_type="zero_requests_proof_minted", actor=actor, payload={"action_token": action_token})
        return proof

    def transition_job(
        self, job_id: str, *, actor: str, new_status: str | None = None, submit_attempts: int | None = None,
        email_attempts: int | None = None, login_attempts: int | None = None, native_receipt: bool | None = None,
        reusable: str | None = None, public_url: str | None = None, outbound_url: str | None = None,
        evidence_relpath: str | None = None, detail_patch: dict[str, Any] | None = None,
        zero_requests_proof_token: str | None = None, idempotency_key: str | None = None, trusted_evidence: bool = False,
    ) -> dict[str, Any]:
        if native_receipt is not None and not isinstance(native_receipt, bool):
            raise StateTransitionError("native_receipt must be strictly bool")
        if reusable is not None and reusable not in ALLOWED_REUSABLE:
            raise StateTransitionError(f"Invalid reusable value: {reusable!r}; allowed: {sorted(ALLOWED_REUSABLE)}")
        clean_actor = self._scrub_str(actor, max_len=120)
        clean_idem = self._scrub_str(idempotency_key.strip(), max_len=180) if idempotency_key else None
        with contextlib.closing(self.connect()) as con, self.tx(con):
            if clean_idem and con.execute("SELECT 1 FROM job_events WHERE idempotency_key=?", (clean_idem,)).fetchone():
                raise ActionAlreadyReservedError(f"Duplicate idempotency_key: {clean_idem}")
            row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job not found: {job_id}")
            cur_status, target_status = row["status"], (new_status or row["status"])
            if target_status not in ALLOWED_STATUSES:
                raise StateTransitionError(f"Invalid job status: {target_status}")
            if target_status != cur_status and target_status not in ALLOWED_TRANSITIONS.get(cur_status, frozenset()):
                raise StateTransitionError(f"Illegal status transition for {job_id}: {cur_status} -> {target_status}")
            if not trusted_evidence:
                if target_status != cur_status and target_status in POSITIVE_STATUSES:
                    raise StateTransitionError(f"Transition to positive status '{target_status}' requires trusted receipt/verification evidence")
                if native_receipt is True and not bool(row["native_receipt"]):
                    raise StateTransitionError("Setting native_receipt=True requires trusted receipt/verification evidence")
            consumed_proof = False
            if cur_status == "outcome_unknown" and target_status == "not_dispatched":
                expected_tok = str(row["zero_requests_proof_token"] or "")
                if not expected_tok or zero_requests_proof_token != expected_tok:
                    raise StateTransitionError("Transition outcome_unknown -> not_dispatched requires valid server-minted zero_requests_proof_token")
                consumed_proof = True
            if (submit_attempts is not None and submit_attempts < row["submit_attempts"]) or (email_attempts is not None and email_attempts < row["email_attempts"]) or (login_attempts is not None and login_attempts < row["login_attempts"]):
                raise StateTransitionError("Attempt counters are monotonic and cannot decrease")
            if native_receipt is False and bool(row["native_receipt"]):
                raise StateTransitionError("native_receipt=True cannot be revoked")

            detail = json.loads(row["detail_json"])
            if detail_patch:
                detail.update(self._scrub_obj(detail_patch))
            ev_rel = self._ensure_rel(evidence_relpath) if evidence_relpath is not None else row["evidence_relpath"]
            con.execute(
                "UPDATE jobs SET status=?, owner=?, cooldown_due=?, submit_attempts=?, email_attempts=?, login_attempts=?, native_receipt=?, reusable=?, public_url=?, outbound_url=?, evidence_relpath=?, active_action_token=?, zero_requests_proof_token=?, detail_json=?, updated_at=? WHERE id=?",
                (
                    target_status, "" if target_status == "queued" else row["owner"], "" if target_status == "queued" else row["cooldown_due"],
                    row["submit_attempts"] if submit_attempts is None else int(submit_attempts),
                    row["email_attempts"] if email_attempts is None else int(email_attempts),
                    row["login_attempts"] if login_attempts is None else int(login_attempts),
                    int(bool(row["native_receipt"])) if native_receipt is None else int(native_receipt),
                    row["reusable"] if reusable is None else reusable,
                    row["public_url"] if public_url is None else self._scrub_str(public_url, max_len=500),
                    row["outbound_url"] if outbound_url is None else self._scrub_str(outbound_url, max_len=500),
                    ev_rel, "" if consumed_proof else row["active_action_token"], "" if consumed_proof else row["zero_requests_proof_token"],
                    json.dumps(detail, ensure_ascii=False), now_iso(), job_id,
                ),
            )
            if target_status in (POSITIVE_STATUSES | {"duplicate", "email_sent"}):
                con.execute("INSERT OR IGNORE INTO history_domains(brand, domain, route, source_relpath, first_seen_at) VALUES (?, ?, ?, ?, ?)", (row["brand"], row["domain"], row["entry_url"], ev_rel, now_iso()))
            self._append_event_in_tx(con, batch_id=row["batch_id"], job_id=job_id, event_type="job_transition", actor=clean_actor, idempotency_key=clean_idem, payload={"from": cur_status, "to": target_status, "native_receipt": native_receipt})
        return self.get_job(job_id)

    def schedule_cooldown(self, job_id: str, *, minutes: int = 10, reason: str = "", batch_id: str | None = None, brand: str | None = None, owner: str | None = None) -> dict[str, Any]:
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            if batch_id is not None and row["batch_id"] != batch_id:
                raise ExecutionNotAuthorizedError(f"Job {job_id} does not belong to batch {batch_id}")
            if brand is not None and row["brand"] != brand:
                raise ExecutionNotAuthorizedError(f"Job {job_id} does not belong to brand {brand}")
            if owner is not None and row["owner"] and row["owner"] != self._scrub_str(owner, max_len=120):
                raise LeaseConflictError(f"Job {job_id} is owned by {row['owner']}")
            if row["status"] not in COOLDOWN_ELIGIBLE_STATUSES:
                raise StateTransitionError(f"Terminal/non-network status cannot enter cooldown: {row['status']}")
            if row["submit_attempts"] > 0 or row["email_attempts"] > 0 or row["login_attempts"] > 0 or row["native_receipt"]:
                raise StateTransitionError("Cannot schedule network cooldown after submit, email, or login side effects")
            checks = int(row["cooldown_checks"]) + 1
            detail = json.loads(row["detail_json"])
            detail["cooldown_reason"] = self._scrub_str(reason, max_len=240)
            if checks > 3:
                con.execute("UPDATE jobs SET status='blocked', owner='', cooldown_due='', detail_json=?, updated_at=? WHERE id=?", (json.dumps(detail, ensure_ascii=False), now_iso(), job_id))
            else:
                due = (datetime.now().astimezone() + timedelta(minutes=minutes * checks)).isoformat(timespec="seconds")
                con.execute("UPDATE jobs SET status='retry', owner='', cooldown_due=?, cooldown_checks=?, detail_json=?, updated_at=? WHERE id=?", (due, checks, json.dumps(detail, ensure_ascii=False), now_iso(), job_id))
            if row["owner"] and con.execute("SELECT 1 FROM jobs WHERE batch_id=? AND brand=? AND owner=? AND status='in_progress' LIMIT 1", (row["batch_id"], row["brand"], row["owner"])).fetchone() is None:
                con.execute("DELETE FROM leases WHERE resource_key=? AND owner=?", (f"task:{row['batch_id']}:{row['brand']}", row["owner"]))
        return self.get_job(job_id)

    def schedule_checks(self, batch_id: str, anchor_date: str, *, estimated_count: int = 0) -> list[dict[str, Any]]:
        anchor = datetime.fromisoformat(anchor_date).date()
        created: list[dict[str, Any]] = []
        with contextlib.closing(self.connect()) as con, self.tx(con):
            for delta in (1, 7, 30, 90):
                due, kind = (anchor + timedelta(days=delta)).isoformat(), ("public_listing_check" if delta < 90 else "link_survival_check")
                detail = {"anchor": anchor.isoformat(), "estimated": estimated_count}
                con.execute("INSERT OR IGNORE INTO checks(batch_id, due_date, kind, status, detail_json) VALUES (?, ?, ?, 'pending', ?)", (batch_id, due, kind, json.dumps(detail, ensure_ascii=False)))
                created.append({"due_date": due, "kind": kind, "status": "pending", "detail": detail})
        return created

    def list_checks(self, batch_id: str) -> list[dict[str, Any]]:
        with contextlib.closing(self.connect(readonly=True)) as con:
            return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in con.execute("SELECT * FROM checks WHERE batch_id=? ORDER BY due_date", (batch_id,))]

    def update_check(self, batch_id: str, due_date: str, kind: str, *, status: str, detail: dict[str, Any]) -> None:
        with contextlib.closing(self.connect()) as con, self.tx(con):
            con.execute("UPDATE checks SET status=?, detail_json=? WHERE batch_id=? AND due_date=? AND kind=?", (status, json.dumps(self._scrub_obj(detail), ensure_ascii=False), batch_id, due_date, kind))

    def record_public_check(self, job_id: str, *, ok: bool, listing_url: str = "", outbound_url: str = "", note: str = "", error: bool = False, indexed: bool | None = None, evidence_relpath: str | None = None) -> dict[str, Any]:
        patch: dict[str, Any] = {"check_at": now_iso(), "check_note": self._scrub_str(note, max_len=240), "check_state": "verified" if ok else ("unreachable" if error else "inconclusive"), "public_verified": bool(ok)}
        if indexed is not None:
            patch["indexed"] = bool(indexed)
        if ok:
            # BIZ-P0-06: Public listing presence is tracked independently and does NOT overwrite native_receipt.
            return self.transition_job(job_id, actor="verify:public", new_status="published", public_url=listing_url, outbound_url=outbound_url, evidence_relpath=evidence_relpath, detail_patch=patch, trusted_evidence=True)
        job = self.get_job(job_id)
        return self.transition_job(job_id, actor="verify:public", new_status="awaiting_approval" if (not error and job["status"] == "published") else None, evidence_relpath=evidence_relpath, detail_patch=patch, trusted_evidence=True)

    def site_hint(self, domain: str) -> dict[str, Any] | None:
        """Read the last confirmed form as a hint, never as an executable playbook."""
        with contextlib.closing(self.connect(readonly=True)) as con:
            row = con.execute(
                """SELECT entry_url, detail_json, reusable, updated_at FROM jobs
                   WHERE domain=? AND native_receipt=1 AND submit_attempts>0
                   AND status IN ('submitted','awaiting_approval','published')
                   ORDER BY updated_at DESC, rowid DESC LIMIT 1""", (domain,),
            ).fetchone()
        if not row or row["reusable"] not in ("yes", "unknown"):
            return None
        # Older receipts only have an entry URL. Never forward query strings or account paths.
        try:
            entry = urlsplit(row["entry_url"])
            shape = json.loads(row["detail_json"]).get("form_shape", {})
        except (ValueError, AttributeError):
            return None
        hint: dict[str, Any] = {}
        if entry.scheme in ("http", "https") and (entry.hostname or "").removeprefix("www.") == domain.removeprefix("www.") and re.fullmatch(
            r"/(?:[a-z]{2}/)?(?:submit|add|list)(?:-(?:a-|your-)?(?:tool|product|startup|site|listing|ai-tool))?(?:/free)?/?", entry.path
        ):
            hint["entry_path"] = entry.path
        if isinstance(shape, dict):
            hint.update(form_shape(shape.get("fields"), shape.get("upload")))
        return {"as_of": row["updated_at"][:10], **hint} if hint else None

    def get_playbook(self, domain: str) -> dict[str, Any] | None:
        with contextlib.closing(self.connect(readonly=True)) as con:
            row = con.execute("SELECT * FROM site_playbooks WHERE domain=?", (domain.lower().strip(),)).fetchone()
            return None if row is None else {**dict(row), "fields_map": json.loads(row["fields_map_json"]), "reusable": bool(row["reusable"])}

    def acquire_lease(self, resource_key: str, owner: str, *, ttl_seconds: float = 120.0) -> dict[str, Any]:
        now_ts, pid, clean_owner = time.time(), os.getpid(), self._scrub_str(owner, max_len=120)
        with contextlib.closing(self.connect()) as con, self.tx(con):
            row = con.execute("SELECT * FROM leases WHERE resource_key=?", (resource_key,)).fetchone()
            if row is not None and row["expires_at"] > now_ts and (row["owner"] != clean_owner or int(row["pid"]) != pid) and _pid_alive(int(row["pid"])):
                raise LeaseConflictError(f"Resource {resource_key} is held by {row['owner']} (pid={row['pid']})")
            epoch, expires, acquired = (int(row["epoch"]) + 1) if row is not None else 1, now_ts + max(5.0, float(ttl_seconds)), now_iso()
            con.execute("INSERT INTO leases(resource_key, owner, pid, epoch, acquired_at, expires_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(resource_key) DO UPDATE SET owner=excluded.owner, pid=excluded.pid, epoch=excluded.epoch, acquired_at=excluded.acquired_at, expires_at=excluded.expires_at", (resource_key, clean_owner, pid, epoch, acquired, expires))
            return {"resource_key": resource_key, "owner": clean_owner, "pid": pid, "epoch": epoch, "acquired_at": acquired, "expires_at": expires}

    def release_lease(self, resource_key: str, owner: str, *, epoch: int | None = None) -> bool:
        clean_owner = self._scrub_str(owner, max_len=120)
        with contextlib.closing(self.connect()) as con, self.tx(con):
            cur = con.execute("DELETE FROM leases WHERE resource_key=? AND owner=? AND epoch=?", (resource_key, clean_owner, int(epoch))) if epoch is not None else con.execute("DELETE FROM leases WHERE resource_key=? AND owner=?", (resource_key, clean_owner))
            return cur.rowcount > 0

    def reclaim_stale_leases(self) -> int:
        now_ts, reclaimed = time.time(), 0
        with contextlib.closing(self.connect()) as con, self.tx(con):
            for row in con.execute("SELECT resource_key, owner, pid, expires_at FROM leases").fetchall():
                if row["expires_at"] <= now_ts or not _pid_alive(int(row["pid"])):
                    rkey = str(row["resource_key"])
                    con.execute("DELETE FROM leases WHERE resource_key=?", (rkey,))
                    reclaimed += 1
                    if rkey.startswith("task:") and len(rkey.split(":", 2)) == 3:
                        _, b_id, br = rkey.split(":", 2)
                        con.execute("UPDATE jobs SET status='queued', owner='', updated_at=? WHERE batch_id=? AND brand=? AND owner=? AND status='in_progress' AND submit_attempts=0 AND login_attempts=0 AND email_attempts=0", (now_iso(), b_id, br, row["owner"]))
        return reclaimed

    def backup_snapshot(self, label: str = "") -> str:
        dirs = ensure_local_dirs(self.base)
        safe_lbl = validate_safe_id(label, label="label") if label else ""
        dest = dirs["backups"] / f"spd-{datetime.now().strftime('%Y%m%d-%H%M%S')}{('-' + safe_lbl) if safe_lbl else ''}.sqlite3"
        with contextlib.closing(self.connect()) as con:
            con.execute("VACUUM INTO ?", (str(dest),))
        return to_rel_posix(dest, base=self.base)

    def _append_event_in_tx(self, con: sqlite3.Connection, *, batch_id: str, event_type: str, actor: str, job_id: str = "", idempotency_key: str | None = None, payload: dict[str, Any] | None = None) -> None:
        con.execute("INSERT INTO job_events(batch_id, job_id, event_type, actor, idempotency_key, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (batch_id, job_id, event_type, self._scrub_str(actor, max_len=120), self._scrub_str(idempotency_key, max_len=180) if idempotency_key else None, json.dumps(self._scrub_obj(payload or {}), ensure_ascii=False), now_iso()))


__all__ = [
    "AGENT_REPORTABLE_STATUSES", "ALLOWED_REUSABLE", "ALLOWED_STATUSES", "ALLOWED_TRANSITIONS",
    "ActionAlreadyReservedError", "BATCH_STAGES", "CROSS_BATCH_BLOCKED_STATUSES", "DEFAULT_PLAYBOOKS",
    "ExecutionNotAuthorizedError", "Ledger", "LeaseConflictError", "POSITIVE_STATUSES",
    "StateTransitionError", "TERMINAL_OR_SUBMITTED", "TurnBudgetExceededError", "batch_stage", "now_iso",
]

"""Stage-2 desktop visual closing: exact 7-arg Swift adapter, full identity check, hardware lock, and safe restore."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

from .bitbrowser import BitBrowserClient
from .browser import VISIBLE_CAPTCHA_JS, capture_page_identity
from .config import EnvConfig, SecretRedactor, load_env
from .ledger import ExecutionNotAuthorizedError, Ledger, LeaseConflictError, StateTransitionError, batch_stage, now_iso
from .paths import SPD_ROOT, desktop_lock_path, ensure_local_dirs, resolve_evidence_path, to_rel_posix
from .receipt import ReceiptObserver, build_request_matcher, safe_url
from .verification import brand_verification_authorized, ensure_skydive_ready, resolve_skydive_bin, verification_metrics_patch


def ensure_native_binary(swift_filename: str, *, base: Path = SPD_ROOT) -> Path:
    src = (base.resolve() / "native" / swift_filename).resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Swift source not found: native/{swift_filename}")
    digest = hashlib.sha256(src.read_bytes()).hexdigest()[:16]
    dirs = ensure_local_dirs(base)
    bin_path = dirs["bin"] / f"{src.stem}-{digest}"
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path
    swiftc = shutil.which("swiftc")
    if not swiftc:
        raise RuntimeError("swiftc not found in PATH; install Xcode Command Line Tools on macOS")
    tmp_bin = dirs["bin"] / f"{src.stem}-{digest}.{os.getpid()}.tmp"
    proc = subprocess.run([swiftc, "-O", str(src), "-o", str(tmp_bin)], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        tmp_bin.unlink(missing_ok=True)
        raise RuntimeError(f"swiftc failed for {swift_filename}: {proc.stderr[:400]}")
    os.chmod(tmp_bin, 0o700)
    os.replace(tmp_bin, bin_path)
    return bin_path


@contextlib.contextmanager
def desktop_hardware_lock(ledger: Ledger, owner: str, *, ttl_seconds: float = 180.0, base: Path = SPD_ROOT) -> Iterator[dict[str, Any]]:
    fh = desktop_lock_path(base).open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LeaseConflictError("Desktop hardware lock is currently held by another process") from exc
        lease = ledger.acquire_lease("hardware:desktop", owner, ttl_seconds=ttl_seconds)
        try:
            yield lease
        finally:
            ledger.release_lease("hardware:desktop", owner, epoch=lease["epoch"])
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _assert_desktop_closing_allowed(ledger: Ledger, batch_id: str) -> dict[str, Any]:
    batch = ledger.assert_batch_authorized(batch_id)
    mode = batch["verification_mode"]
    if mode not in ("av_then_skydive", "deferred_av_then_skydive"):
        raise ExecutionNotAuthorizedError(f"Batch {batch_id} verification_mode={mode}; desktop closing requires 'av_then_skydive' (or deferred two-pass mode).")
    if not batch["verification_ui_frozen"]:
        raise ExecutionNotAuthorizedError(f"Batch {batch_id} verification UI is not frozen; refusing Stage-2 desktop closing.")
    jobs = ledger.list_jobs(batch_id)
    if mode == "deferred_av_then_skydive":
        stage = batch_stage(batch, jobs)
        if stage != "verification":
            raise ExecutionNotAuthorizedError(f"Batch {batch_id} stage={stage}; desktop closing is only allowed in verification stage.")
    if any(j["status"] in ("queued", "in_progress", "retry") for j in jobs):
        raise ExecutionNotAuthorizedError("Stage-1 not finished (queued/in_progress/retry jobs remain); desktop closing blocked.")
    return batch


def run_skydive_task(bin_path: str, task: str, *, timeout_s: float = 90.0) -> dict[str, Any]:
    """Dispatch one Skydive visual task through the CLI `send`/`wait` protocol (never auto-resend unconfirmed tasks)."""
    clean = str(task or "").strip()
    if not clean or len(clean.encode("utf-16-le")) // 2 > 800 or any(ord(ch) < 32 for ch in clean):
        raise ValueError("Skydive task must be non-empty single-line text <= 800 UTF-16 units")
    started = time.monotonic()
    sent = subprocess.run([bin_path, "send", clean], capture_output=True, text=True, timeout=20, check=False)
    dispatch_s = round(max(0.0, time.monotonic() - started), 2)
    try:
        payload = json.loads(sent.stdout or "{}")
    except json.JSONDecodeError:
        payload = {}
    task_id = str(payload.get("id") or "")
    state = str(payload.get("state") or "")
    if sent.returncode != 0 or state != "working" or not task_id:
        return {
            "id": task_id, "state": state or "dispatch_failed", "warning": str(payload.get("warning") or ""),
            "dispatch_seconds": dispatch_s, "total_seconds": dispatch_s, "rc": sent.returncode,
        }
    try:
        waited = subprocess.run([bin_path, "wait", task_id], capture_output=True, text=True, timeout=max(20.0, float(timeout_s) + 15.0), check=False)
        total_s = round(max(0.0, time.monotonic() - started), 2)
        try:
            result_payload = json.loads(waited.stdout or "{}")
        except json.JSONDecodeError:
            result_payload = {}
        return {
            "id": task_id,
            "state": str(result_payload.get("state") or ("timeout" if waited.returncode else "unknown")),
            "text": str(result_payload.get("text") or ""),
            "source": str(result_payload.get("source") or ""),
            "dispatch_seconds": dispatch_s,
            "total_seconds": total_s,
            "rc": waited.returncode,
        }
    except subprocess.TimeoutExpired:
        total_s = round(max(0.0, time.monotonic() - started), 2)
        return {"id": task_id, "state": "timeout", "text": "", "source": "", "dispatch_seconds": dispatch_s, "total_seconds": total_s, "rc": -1, "timeout": True}


def list_closing_candidates(ledger: Ledger, batch_id: str, *, include_attempted: bool = False) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for j in ledger.list_jobs(batch_id):
        if j["status"] != "verification" or j["submit_attempts"] != 0 or j["native_receipt"]:
            continue
        detail = j.get("detail") or {}
        if not include_attempted and (int(detail.get("closing_attempts") or 0) >= 1 or detail.get("closing_state") == "still_gated"):
            continue
        out.append(j)
    return out


def _verify_page_identity(page: Any, expected: dict[str, Any]) -> dict[str, Any]:
    """Require ALL four persisted handover identity fields and exact match (P0-R2-08)."""
    actual = capture_page_identity(page)
    for k in ("target_id", "window_id", "time_origin", "url_hash"):
        exp_val = str(expected.get(k) or "").strip()
        if not exp_val:
            raise ValueError(f"Missing persisted handover {k}; refusing blind desktop closing")
        if str(actual.get(k) or "") != exp_val:
            raise ValueError(f"Page identity mismatch on {k}: expected {exp_val}, got {actual.get(k)}")
    return actual


def build_closing_window_cmd(exe: Path, pid: int, action: str, bounds: dict[str, Any]) -> list[str]:
    """Build exact 7-arg command matching native/closing_window.swift with finite positive dimensions (P0-R4-05)."""
    if pid <= 0:
        raise ValueError(f"Invalid BitBrowser window PID: {pid}")
    if action not in ("locate", "select", "probe", "state", "enter", "restore"):
        raise ValueError(f"Unsupported closing_window action: {action}")
    try:
        nums = [float(bounds[k]) for k in ("left", "top", "width", "height")]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Valid numeric window bounds (left, top, width, height) are required: {bounds}") from exc
    if not all(math.isfinite(v) for v in nums) or nums[2] <= 0 or nums[3] <= 0:
        raise ValueError(f"Window bounds must be finite with positive width/height: {bounds}")
    return [str(exe), str(int(pid)), action, *(str(v) for v in nums)]


def _run_window_helper(action: str, pid: int, bounds: dict[str, Any], *, stdin_text: str | None = None, base: Path = SPD_ROOT) -> str:
    exe = ensure_native_binary("closing_window.swift", base=base)
    cmd = build_closing_window_cmd(exe, pid, action, bounds)
    proc = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True, timeout=15, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"closing_window {action} failed: {(proc.stderr or proc.stdout)[:240]}")
    return proc.stdout.strip()


def run_desktop_closing(
    ledger: Ledger, env: EnvConfig, batch_id: str, job_id: str, *, page: Any,
    expected_identity: dict[str, Any], window_pid: int, window_bounds: dict[str, Any],
    tool: str = "skydive", prompt: str = "", timeout_s: float = 90.0, base: Path = SPD_ROOT,
    mode: str = "verify_and_submit",
    tool_runner: Callable[[str, float], dict[str, Any]] | None = None,
    window_runner: Callable[[str], str] | None = None,
    allow_retry: bool = False,
) -> dict[str, Any]:
    """Execute Stage-2 closing: decouples verify_only from verify_and_submit so verification never locks unsubmitted jobs (BP-08)."""
    batch = _assert_desktop_closing_allowed(ledger, batch_id)
    if tool not in ("skydive", "computer_use"):
        raise ValueError("tool must be 'skydive' or 'computer_use'")
    if mode not in ("verify_only", "verify_and_submit"):
        raise ValueError("mode must be 'verify_only' or 'verify_and_submit'")
    if tool == "computer_use" and tool_runner is None:
        raise RuntimeError("computer_use requires an explicit host tool_runner callback")
    if tool == "skydive" and tool_runner is None:
        ensure_skydive_ready(env)
    if window_runner is None:
        build_closing_window_cmd(Path("closing_window"), window_pid, "enter", window_bounds)

    job = ledger.get_job(job_id)
    if job["batch_id"] != batch_id:
        raise ExecutionNotAuthorizedError(f"Job {job_id} does not belong to batch {batch_id}")
    if not brand_verification_authorized(batch, env.brands[job["brand"]]):
        raise ExecutionNotAuthorizedError("Brand policy verification_ui is disabled; desktop closing not authorized")
    if job["status"] != "verification" or job["submit_attempts"] > 0:
        raise StateTransitionError(f"Job {job_id} is not eligible for desktop closing (status={job['status']}, attempts={job['submit_attempts']})")
    prior_attempts = int((job.get("detail") or {}).get("closing_attempts") or 0)
    if prior_attempts >= 1 and not allow_retry:
        raise StateTransitionError(f"Job {job_id} already attempted desktop closing {prior_attempts} time(s); pass allow_retry/--retry to repeat")
    closing_attempt = prior_attempts + 1

    brand, redactor = env.brands[job["brand"]], SecretRedactor.from_env(env)
    tab_title = ""
    try:
        tab_title = str(page.title() or "").strip() if callable(getattr(page, "title", None)) else ""
    except Exception:
        tab_title = ""
    win_call = window_runner or (
        lambda act: _run_window_helper(act, window_pid, window_bounds, stdin_text=(f"{tab_title}\n" if act in ("select", "probe") else None), base=base)
    )

    with desktop_hardware_lock(ledger, owner=f"closing:{os.getpid()}", ttl_seconds=timeout_s + 60, base=base):
        ledger.transition_job(job_id, actor="closing:desktop", detail_patch={"closing_attempts": closing_attempt, "closing_state": "attempting", "closing_tool": tool})
        _verify_page_identity(page, expected_identity)
        # Establish foreground tab identity BEFORE reserving any submit attempt so window failures never lock jobs (BIZ-P0-04)
        if callable(getattr(page, "bring_to_front", None)):
            page.bring_to_front()
        if window_runner is None:
            if len(tab_title) < 3:
                raise RuntimeError("Target tab title unavailable (<3 chars); cannot verify selected foreground tab")
            win_call("select")
            if win_call("probe").strip() != "selected":
                raise RuntimeError("Original handover tab is not selected in foreground; aborting desktop closing")
        else:
            win_call("select")

        action_token = ""
        ext_pats: list[tuple[str, str]] = []
        try:
            from .extensions import load_extensions
            ext_pats = load_extensions(base).receipt_patterns_for(job["domain"])
        except Exception:
            ext_pats = []
        matcher = build_request_matcher(job["domain"], target_url=job["target_url"] or brand.public.home_url, tool_name=brand.public.display_name, submit_action_url=safe_url(page.url))
        observer = ReceiptObserver(page, redactor=redactor, matches_request=matcher, extra_positive_patterns=ext_pats)
        restored, entered, tool_result = False, False, {}
        try:
            if tool == "skydive" and tool_runner is None:
                subprocess.run([str(ensure_native_binary("skydive_focus.swift", base=base))], capture_output=True, text=True, timeout=10, check=False)
            # P0-06: Enter fullscreen BEFORE reserving submit_attempts so window failures never lock jobs
            win_call("enter")
            entered = True
            if mode == "verify_and_submit":
                reservation = ledger.reserve_action(job_id, batch_id=batch_id, brand=job["brand"], actor="closing:desktop", action_kind="desktop", idempotency_key=f"closing:{batch_id}:{job_id}:{closing_attempt}", max_attempts=brand.form_limit, detail_patch={"closing_tool": tool, "closing_state": "running"})
                action_token = reservation["action_token"]
            if tool_runner is not None:
                tool_started = time.monotonic()
                tool_result = tool_runner(prompt, timeout_s)
                tool_elapsed = round(max(0.0, time.monotonic() - tool_started), 2)
                tool_dispatch = tool_elapsed
            else:
                skydive_bin = resolve_skydive_bin(env) or "skydive"
                tool_result = run_skydive_task(skydive_bin, prompt, timeout_s=timeout_s)
                tool_elapsed = round(float(tool_result.get("total_seconds") or 0.0), 2)
                tool_dispatch = round(float(tool_result.get("dispatch_seconds") or tool_elapsed), 2)
            verdict, events = observer.wait_verdict(settle_ms=900, max_wait_ms=15000 if mode == "verify_and_submit" else 2500)
        finally:
            if entered:
                try:
                    win_call("restore")
                    restored = True
                except Exception:
                    restored = False
            observer.close()

        ev_path = resolve_evidence_path(batch_id, job["brand"], f"{job_id}-closing-{time.strftime('%Y%m%d-%H%M%S')}.json", base=base)
        ev_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            still_gated_after = bool(page.evaluate(VISIBLE_CAPTCHA_JS))
        except Exception:
            still_gated_after = True
        metric_patch = verification_metrics_patch(
            job, skydive_dispatches=(1 if tool == "skydive" else 0),
            skydive_dispatch_seconds=(tool_dispatch if tool == "skydive" else 0),
            skydive_seconds=(tool_elapsed if tool == "skydive" else 0),
            skydive_passes=(1 if tool == "skydive" and not still_gated_after else 0),
        )
        ev_path.write_text(json.dumps(redactor.scrub_obj({"at": now_iso(), "job_id": job_id, "mode": mode, "attempt": closing_attempt, "action_token": action_token, "tool": tool, "matched_requests": observer.matched_requests, "total_mutating_requests": observer.total_mutating_requests, "verdict": verdict.status, "observation": verdict.observation, "restored": restored, "tool_result": tool_result, "metrics": metric_patch, "signals": events}), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        ev_rel = to_rel_posix(ev_path, base=base)

        if mode == "verify_only":
            still_gated = bool(page.evaluate(VISIBLE_CAPTCHA_JS))
            # P0-06: Only correlated target submit requests (matched_requests > 0), NOT third-party CAPTCHA POSTs, consume a submit attempt!
            if observer.matched_requests > 0:
                ledger.reserve_action(job_id, batch_id=batch_id, brand=job["brand"], actor="closing:desktop", action_kind="desktop", idempotency_key=f"closing:{batch_id}:{job_id}:{closing_attempt}", max_attempts=brand.form_limit, detail_patch={"closing_tool": tool, "closing_state": "unexpected_submit"})
                if verdict.matched:
                    ledger.transition_job(job_id, actor="closing:desktop", new_status=verdict.status, native_receipt=True, evidence_relpath=ev_rel, trusted_evidence=True, detail_patch={"closing_state": "resolved", "observation": verdict.observation, **metric_patch})
                else:
                    ledger.transition_job(job_id, actor="closing:desktop", evidence_relpath=ev_rel, detail_patch={"closing_state": "outcome_unknown", "observation": verdict.observation, **metric_patch})
            elif not still_gated:
                ledger.transition_job(job_id, actor="closing:desktop", new_status="in_progress", evidence_relpath=ev_rel, detail_patch={"closing_state": "verification_cleared", "verification_cleared": True, "reason": "Verification cleared with 0 matched submit requests; ready for form_submit", **metric_patch})
            else:
                ledger.transition_job(job_id, actor="closing:desktop", evidence_relpath=ev_rel, detail_patch={"closing_state": "still_gated", "reason": "Verification still visible after verify_only closing", **metric_patch})
            return {"job_id": job_id, "mode": mode, "status": ledger.get_job(job_id)["status"], "verification_cleared": not still_gated, "submit_attempts": ledger.get_job(job_id)["submit_attempts"], "matched": verdict.matched, "matched_requests": observer.matched_requests, "restored": restored, "observation": verdict.observation, "evidence_relpath": ev_rel}

        if verdict.matched:
            ledger.transition_job(job_id, actor="closing:desktop", new_status=verdict.status, native_receipt=True, evidence_relpath=ev_rel, trusted_evidence=True, detail_patch={"closing_state": "resolved", "observation": verdict.observation, "reason": verdict.quote or verdict.observation, **metric_patch})
        else:
            # P0-R3-04: Once verify_and_submit desktop tool ran, unmatched/challenge outcomes MUST remain outcome_unknown!
            ledger.transition_job(job_id, actor="closing:desktop", evidence_relpath=ev_rel, detail_patch={"closing_state": "outcome_unknown", "observation": verdict.observation, **metric_patch})

        return {"job_id": job_id, "mode": mode, "status": ledger.get_job(job_id)["status"], "matched": verdict.matched, "matched_requests": observer.matched_requests, "restored": restored, "observation": verdict.observation, "evidence_relpath": ev_rel}


def _resume_worker_once(ledger: Ledger, env: EnvConfig, batch_id: str, job_id: str, *, base: Path = SPD_ROOT) -> dict[str, Any]:
    """After verify_only clears the gate, notify the existing brand session once; never launch a hidden new session."""
    job = ledger.get_job(job_id)
    detail = job.get("detail") or {}
    if job["status"] != "in_progress" or not detail.get("verification_cleared"):
        return {"attempted": False, "reason": "job not ready for worker resume"}
    batch = ledger.get_batch(batch_id)
    saved = (batch.get("config", {}).get("sessions") or {}).get(f"brand:{job['brand']}") or {}
    if not saved:
        ledger.transition_job(job_id, actor="closing:resume", detail_patch={"verification_resume_pending": True})
        return {"attempted": False, "reason": "no existing brand session registered", "next_action": "batch dispatch"}
    try:
        from .orchestrator import dispatch_orca_session
        res = dispatch_orca_session(ledger, env, batch_id, role="brand", brand=job["brand"], base=base)
        ledger.transition_job(job_id, actor="closing:resume", detail_patch={"verification_resume_pending": False, "verification_resumed_at": now_iso(), "verification_resume_action": str(res.get("action") or "")})
        return {"attempted": True, "action": res.get("action"), "session_id": res.get("session_id"), "role": res.get("role")}
    except Exception as exc:
        ledger.transition_job(job_id, actor="closing:resume", detail_patch={"verification_resume_pending": True, "verification_resume_error": type(exc).__name__})
        return {"attempted": True, "error": type(exc).__name__, "next_action": "batch dispatch"}


def run_closing(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd closing", description="Stage-2 desktop closing queue and Swift helpers.")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_n = sub.add_parser("next"); p_n.add_argument("--batch", required=True); p_n.add_argument("--env", default=None)
    p_run = sub.add_parser("run"); p_run.add_argument("--batch", required=True); p_run.add_argument("--job", required=True); p_run.add_argument("--tool", choices=("skydive",), default="skydive"); p_run.add_argument("--mode", choices=("verify_only", "verify_and_submit"), default="verify_only"); p_run.add_argument("--prompt", default="Complete the visible verification check only, then stop."); p_run.add_argument("--timeout", type=float, default=90.0); p_run.add_argument("--retry", action="store_true"); p_run.add_argument("--no-resume", action="store_true"); p_run.add_argument("--env", default=None)
    sub.add_parser("prepare-native")
    p_r = sub.add_parser("recover"); p_r.add_argument("--batch", required=True); p_r.add_argument("--env", default=None)
    args = parser.parse_args(list(argv))

    if args.subcmd == "prepare-native":
        try:
            print(json.dumps({"ok": True, "binaries": {f: to_rel_posix(ensure_native_binary(f, base=base), base=base) for f in ("closing_window.swift", "skydive_focus.swift")}}, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 2

    try:
        env = load_env(args.env, base=base, strict_permissions=True)
        redactor = SecretRedactor.from_env(env)
        ledger = Ledger(env.global_.paths.db_file, base=base, readonly=(args.subcmd == "next"), redactor=redactor)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 2

    if args.subcmd == "next":
        cands = list_closing_candidates(ledger, args.batch)
        attempted = [j for j in ledger.list_jobs(args.batch) if j["status"] == "verification" and int((j.get("detail") or {}).get("closing_attempts") or 0) >= 1]
        print(json.dumps({"ok": True, "count": len(cands), "next": cands[0] if cands else None, "attempted_pending": len(attempted)}, ensure_ascii=False, indent=2)); return 0
    if args.subcmd == "recover":
        print(json.dumps({"ok": True, "reclaimed_leases": ledger.reclaim_stale_leases()}, ensure_ascii=False, indent=2)); return 0

    try:
        _assert_desktop_closing_allowed(ledger, args.batch)
        if args.tool == "skydive":
            ensure_skydive_ready(env)
        job, handover = ledger.get_job(args.job), ledger.get_handover(args.job)
        if not handover.get("target_id"):
            raise RuntimeError(f"Job {args.job} has no persisted original handover identity; re-run Stage-1 handoff")
        client = BitBrowserClient(env.global_.bitbrowser_api, redactor=redactor)
        prof = client.resolve_brand_profiles(env).get(job["brand"])
        if not prof or not prof.get("ready"):
            raise RuntimeError(f"BitBrowser profile for {job['brand']} not ready")
        opened = client.open_profile(prof["id"])
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{opened['port']}", timeout=15000)
            try:
                ctx = browser.contexts[0] if browser.contexts else None
                page, live_ident = None, {}
                if ctx is not None:
                    for pg in ctx.pages:
                        if not pg.is_closed():
                            ident = capture_page_identity(pg)
                            if ident.get("target_id") == handover["target_id"]:
                                page, live_ident = pg, ident
                                break
                if page is None:
                    raise RuntimeError(f"Original handover tab (target_id={handover['target_id']}) is no longer open; aborting blind closing")
                bounds = live_ident.get("bounds") or handover.get("bounds") or {}
                res = run_desktop_closing(ledger, env, args.batch, args.job, page=page, expected_identity=handover, window_pid=int(opened.get("pid") or 0), window_bounds=bounds, tool=args.tool, mode=args.mode, prompt=args.prompt, timeout_s=args.timeout, base=base, allow_retry=args.retry)
            finally:
                browser.close()
        payload: dict[str, Any] = {"ok": True, **res}
        if args.mode == "verify_only" and res.get("verification_cleared") and not args.no_resume:
            payload["worker_resume"] = _resume_worker_once(ledger, env, args.batch, args.job, base=base)
        print(json.dumps(payload, ensure_ascii=False, indent=2)); return 0
    except LeaseConflictError as exc:
        print(json.dumps({"ok": True, "state": "queued", "device_busy": True, "batch_id": args.batch, "job": args.job, "reason": "Desktop hardware lock busy; keep job in verification queue and retry later.", "detail": redactor.scrub(exc, max_len=160)}, ensure_ascii=False, indent=2)); return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": redactor.scrub(exc, max_len=240)}, ensure_ascii=False), file=sys.stderr); return 2


__all__ = ["build_closing_window_cmd", "desktop_hardware_lock", "ensure_native_binary", "list_closing_candidates", "run_closing", "run_desktop_closing", "run_skydive_task"]

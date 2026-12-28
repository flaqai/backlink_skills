"""Unified CLI entry and public export map for SPD v2 (`apps/marketing/spd`)."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

SPD_DIR = Path(__file__).resolve().parent
if __package__:
    from .modules.bitbrowser import BitBrowserClient, run_doctor
    from .modules.browser import BrandBrowserSession, call_uds_rpc, run_session, serve_uds_rpc
    from .modules.closing import desktop_hardware_lock, ensure_native_binary, run_closing, run_desktop_closing
    from .modules.config import EnvConfig, SecretRedactor, load_env, public_brand_payload, run_config
    from .modules.export import export_batch, run_export
    from .modules.extensions import execute_declarative_playbook, load_extensions, run_ext
    from .modules.harness import run_harness, run_harness_checks
    from .modules.ledger import ActionAlreadyReservedError, ExecutionNotAuthorizedError, Ledger, StateTransitionError, TurnBudgetExceededError
    from .modules.orchestrator import assign_round1, audit_batch, dispatch_orca_session, expand_round2, recover_cooldowns, replenish_brand_jobs, run_batch, schedule_public_checks, stop_orca_sessions, verify_public_links
    from .modules.paths import SPD_ROOT, resolve_inside, session_socket_path, to_rel_posix, validate_upload_path
    from .modules.receipt import ReceiptObserver, build_request_matcher, evaluate_receipt
    from .modules.recon import assert_public_host, evaluate_screen, harvest_curated_lists, inspect_html, probe_many, run_recon
else:
    if str(SPD_DIR) not in sys.path:
        sys.path.insert(0, str(SPD_DIR))
    from modules.bitbrowser import BitBrowserClient, run_doctor
    from modules.browser import BrandBrowserSession, call_uds_rpc, run_session, serve_uds_rpc
    from modules.closing import desktop_hardware_lock, ensure_native_binary, run_closing, run_desktop_closing
    from modules.config import EnvConfig, SecretRedactor, load_env, public_brand_payload, run_config
    from modules.export import export_batch, run_export
    from modules.extensions import execute_declarative_playbook, load_extensions, run_ext
    from modules.harness import run_harness, run_harness_checks
    from modules.ledger import ActionAlreadyReservedError, ExecutionNotAuthorizedError, Ledger, StateTransitionError, TurnBudgetExceededError
    from modules.orchestrator import assign_round1, audit_batch, dispatch_orca_session, expand_round2, recover_cooldowns, replenish_brand_jobs, run_batch, schedule_public_checks, stop_orca_sessions, verify_public_links
    from modules.paths import SPD_ROOT, resolve_inside, session_socket_path, to_rel_posix, validate_upload_path
    from modules.receipt import ReceiptObserver, build_request_matcher, evaluate_receipt
    from modules.recon import assert_public_host, evaluate_screen, harvest_curated_lists, inspect_html, probe_many, run_recon


@dataclass(frozen=True)
class CommandEntry:
    summary: str
    handler: Callable[[Sequence[str]], int]


COMMANDS: dict[str, CommandEntry] = {
    "doctor": CommandEntry("Read-only device, env.json, proxy, and full-paginated BitBrowser health check.", run_doctor),
    "config": CommandEntry("Validate env.json or inspect non-sensitive public brand metadata.", run_config),
    "recon": CommandEntry("Public search, CSV import, and async HTTP candidate screening.", run_recon),
    "batch": CommandEntry("Create, start, status, expand, replenish, schedule, verify, audit, stop, resume, or finish batches.", run_batch),
    "session": CommandEntry("Serve or call per-brand Playwright/CDP sessions over short-path UDS RPC.", run_session),
    "closing": CommandEntry("Manage Stage-2 desktop closing queue and SHA256-cached Swift helpers.", run_closing),
    "export": CommandEntry("Export redacted Markdown, CSV, JSON, and optional HTML from local SQLite.", run_export),
    "ext": CommandEntry("List, validate, and explain Operator Zone declarative extensions & playbooks.", run_ext),
    "harness": CommandEntry("Run automated hygiene, Frozen Core, token-budget, golden HTML replay checks, metrics, or redacted tickets.", run_harness),
}

__all__ = [
    "ActionAlreadyReservedError", "BitBrowserClient", "BrandBrowserSession", "COMMANDS", "CommandEntry",
    "EnvConfig", "ExecutionNotAuthorizedError", "Ledger", "ReceiptObserver", "SPD_DIR", "SPD_ROOT",
    "SecretRedactor", "StateTransitionError", "TurnBudgetExceededError", "assert_public_host",
    "assign_round1", "audit_batch", "build_request_matcher", "call_uds_rpc", "desktop_hardware_lock",
    "dispatch_orca_session", "ensure_native_binary", "evaluate_receipt", "evaluate_screen",
    "execute_declarative_playbook", "expand_round2", "export_batch", "harvest_curated_lists", "inspect_html", "load_env", "load_extensions", "main",
    "probe_many", "public_brand_payload", "recover_cooldowns", "replenish_brand_jobs",
    "resolve_inside", "run_batch", "run_closing", "run_config", "run_desktop_closing", "run_doctor",
    "run_export", "run_ext", "run_harness", "run_harness_checks", "run_recon", "run_session", "schedule_public_checks", "serve_uds_rpc",
    "session_socket_path", "stop_orca_sessions", "to_rel_posix", "validate_upload_path",
    "verify_public_links",
]


def _print_help() -> None:
    print("Usage: uv run python apps/marketing/spd <command> [args]\n\nCommands:")
    for name, entry in COMMANDS.items():
        print(f"  {name:<12} {entry.summary}")
    print("\nRun '<command> --help' for command-specific options.")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _print_help()
        return 0
    entry = COMMANDS.get(args[0])
    if entry is None:
        print(f"Unknown command: {args[0]}\n", file=sys.stderr)
        _print_help()
        return 2
    return entry.handler(args[1:])


if __name__ == "__main__":
    raise SystemExit(main())

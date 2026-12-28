"""Thin CLI bridge and public export map for `$spd-skill`."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent
if __package__:
    from .modules.check import run_check
    from .modules.common import REPO_ROOT, SPD_ROOT, invoke_spd
    from .modules.ext import run_ext
    from .modules.read import run_read
    from .modules.ticket import run_ticket
else:
    if str(SKILL_DIR) not in sys.path:
        sys.path.insert(0, str(SKILL_DIR))
    from modules.check import run_check
    from modules.common import REPO_ROOT, SPD_ROOT, invoke_spd
    from modules.ext import run_ext
    from modules.read import run_read
    from modules.ticket import run_ticket


@dataclass(frozen=True)
class CommandEntry:
    summary: str
    handler: Callable[[Sequence[str]], int]


COMMANDS: dict[str, CommandEntry] = {
    "check": CommandEntry("Run offline fail-closed SPD harness gate (default operator mode; pass --maintainer for Core edits).", run_check),
    "read": CommandEntry("Run safe read-only SPD queries (doctor, list-brands, show-public, status, recon, metrics).", run_read),
    "ext": CommandEntry("List, validate, or explain declarative Operator Zone extensions.", run_ext),
    "ticket": CommandEntry("Create a redacted escalation ticket for Frozen Core or site issues.", run_ticket),
}

__all__ = [
    "COMMANDS",
    "CommandEntry",
    "REPO_ROOT",
    "SKILL_DIR",
    "SPD_ROOT",
    "invoke_spd",
    "main",
    "run_check",
    "run_ext",
    "run_read",
    "run_ticket",
]


def _print_help() -> None:
    print("Usage: uv run python .agents/skills/spd-skill/index.py <command> [args]\n\nCommands:")
    for name, entry in COMMANDS.items():
        print(f"  {name:<10} {entry.summary}")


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

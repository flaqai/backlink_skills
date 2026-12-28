"""Shared path resolution and safe CLI invocation helpers for `$spd-skill`."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

SKILL_ROOT: Path = Path(__file__).resolve().parents[1]
REPO_ROOT: Path = SKILL_ROOT.parents[2]
SPD_ROOT: Path = REPO_ROOT / "apps" / "marketing" / "spd"


def invoke_spd(args: Sequence[str]) -> int:
    """Invoke `apps/marketing/spd` via current Python interpreter relative to repo root."""
    if not (SPD_ROOT / "index.py").is_file():
        print(f"SPD engine entry not found at {SPD_ROOT / 'index.py'}", file=sys.stderr)
        return 2
    proc = subprocess.run([sys.executable, str(SPD_ROOT), *args], cwd=str(REPO_ROOT), check=False)
    return int(proc.returncode)


__all__ = ["REPO_ROOT", "SKILL_ROOT", "SPD_ROOT", "invoke_spd"]

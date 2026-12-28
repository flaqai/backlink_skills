"""Tests for index.py command registry, exports, and CLI dispatch."""

from __future__ import annotations

import sys
from pathlib import Path

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

import index as spd_index


def test_commands_and_exports_present() -> None:
    expected = {"doctor", "config", "recon", "batch", "session", "closing", "export", "ext", "harness"}
    assert set(spd_index.COMMANDS) == expected
    for name in spd_index.__all__:
        assert hasattr(spd_index, name), f"Missing exported symbol: {name}"


def test_cli_help_and_unknown_command() -> None:
    assert spd_index.main(["--help"]) == 0
    assert spd_index.main(["nonexistent-cmd"]) == 2

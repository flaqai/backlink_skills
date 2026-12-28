"""Automated harness gate sub-command for `$spd-skill`."""

from __future__ import annotations

from collections.abc import Sequence

from .common import invoke_spd


def run_check(argv: Sequence[str]) -> int:
    return invoke_spd(["harness", "check", *argv])


__all__ = ["run_check"]

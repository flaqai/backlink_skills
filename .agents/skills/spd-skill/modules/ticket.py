"""Redacted escalation ticket sub-command for `$spd-skill`."""

from __future__ import annotations

from collections.abc import Sequence

from .common import invoke_spd


def run_ticket(argv: Sequence[str]) -> int:
    return invoke_spd(["harness", "ticket", *argv])


__all__ = ["run_ticket"]

"""Operator Zone extension bridge sub-command for `$spd-skill`."""

from __future__ import annotations

from collections.abc import Sequence

from .common import invoke_spd


def run_ext(argv: Sequence[str]) -> int:
    return invoke_spd(["ext", *argv])


__all__ = ["run_ext"]

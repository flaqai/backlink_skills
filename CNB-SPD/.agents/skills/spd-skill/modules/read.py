"""Safe read-only query sub-command for `$spd-skill`."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from .common import invoke_spd


def run_read(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="spd-skill read", description="Safe read-only SPD inspection commands.")
    sub = parser.add_subparsers(dest="target", required=True)
    p_doc = sub.add_parser("doctor", help="Check environment, permissions, and BitBrowser readiness.")
    p_doc.add_argument("--skip-bitbrowser", action="store_true")
    sub.add_parser("list-brands", help="List configured brands and capabilities (no secrets).")
    p_pub = sub.add_parser("show-public", help="Show public metadata and @secret:* placeholders for one brand.")
    p_pub.add_argument("brand")
    sub.add_parser("recon", help="Show candidate pool screening counts.")
    p_st = sub.add_parser("status", help="Show batch progress and status counts.")
    p_st.add_argument("--batch", required=True)
    p_met = sub.add_parser("metrics", help="Show batch turn-budget and receipt-rate efficiency metrics.")
    p_met.add_argument("--batch", required=True)

    args = parser.parse_args(list(argv))
    if args.target == "doctor":
        return invoke_spd(["doctor", *(["--skip-bitbrowser"] if args.skip_bitbrowser else [])])
    if args.target == "list-brands":
        return invoke_spd(["config", "list-brands"])
    if args.target == "show-public":
        return invoke_spd(["config", "show-public", args.brand])
    if args.target == "recon":
        return invoke_spd(["recon", "status"])
    if args.target == "status":
        return invoke_spd(["batch", "status", "--batch", args.batch])
    return invoke_spd(["harness", "metrics", "--batch", args.batch])


__all__ = ["run_read"]

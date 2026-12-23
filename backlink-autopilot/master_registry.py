"""设备级主控租约，复用会话登记的原子文件。"""
from __future__ import annotations

from session_registry import active, claim, release, update
import argparse
import json

MASTER_KEY = "__master__"


def claim_master(batch_dir, session_id: str, *, mode: str = "chat", retry_id: str = ""):
    return claim(batch_dir, MASTER_KEY, session_id, mode=mode, retry_id=retry_id)


def update_master(batch_dir, session_id: str, state: str, **extra):
    return update(batch_dir, MASTER_KEY, session_id, state, **extra)


def release_master(batch_dir, session_id: str, *, reason: str = ""):
    return release(batch_dir, MASTER_KEY, session_id, reason=reason)


def active_master(batch_dir):
    return active(batch_dir, MASTER_KEY)


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("claim", "release", "active"):
        p = sub.add_parser(action)
        p.add_argument("batch_dir")
        if action != "active":
            p.add_argument("session_id")
        if action == "claim":
            p.add_argument("--mode", default="chat")
            p.add_argument("--retry-id", default="")
        if action == "release":
            p.add_argument("--reason", default="")
    args = parser.parse_args()
    if args.action == "claim":
        result = claim_master(args.batch_dir, args.session_id, mode=args.mode, retry_id=args.retry_id)
    elif args.action == "release":
        result = {"released": release_master(args.batch_dir, args.session_id, reason=args.reason)}
    else:
        result = active_master(args.batch_dir)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

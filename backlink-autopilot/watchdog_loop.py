"""常驻轻量看门器。

正常轮询不调用模型。只有发现新异常事件时才通过 Orca 唤醒主控。
"""
from __future__ import annotations

import argparse
import time

from watchdog import check, notify_master, record_events


def run(batch_dir: str, master_session: str, *, environment: str | None, interval: int, stale_seconds: int) -> None:
    while True:
        events = record_events(batch_dir, check(batch_dir, stale_seconds))
        if events:
            notify_master(master_session, events, environment)
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("batch_dir")
    parser.add_argument("--master-session", required=True)
    parser.add_argument("--environment")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--stale-seconds", type=int, default=180)
    args = parser.parse_args()
    run(args.batch_dir, args.master_session, environment=args.environment,
        interval=args.interval, stale_seconds=args.stale_seconds)


if __name__ == "__main__":
    main()

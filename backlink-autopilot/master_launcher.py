"""启动一个对话主控并同步启动轻量看门器。"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from master_registry import claim_master, release_master, update_master


def launch(args: argparse.Namespace) -> dict:
    batch_dir = Path(args.batch_dir).expanduser().resolve()
    reservation = f"master-pending-{uuid.uuid4().hex}"
    claimed = claim_master(batch_dir, reservation, mode="chat", retry_id=reservation)
    if not claimed.get("claimed"):
        raise RuntimeError(f"已有活动主控: {claimed.get('existing', {})}")
    orca = os.environ.get("SPD_ORCA_BIN") or "orca"
    command = [orca, "agent", "launch", "--environment", args.environment,
               "--worktree", args.worktree, "--agent", "dsh", "--surface", "chat",
               "--model", args.model, "--effort", args.effort, "--prompt",
               Path(args.prompt).read_text(encoding="utf-8"), "--focus", "--json"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        if result.returncode != 0:
            raise RuntimeError(result.stderr[-1000:] or result.stdout[-1000:])
        payload = json.loads(result.stdout)
        session_id = payload["result"]["outcome"]["sessionId"]
        update_master(batch_dir, reservation, "working", orca_session_id=session_id)
        watchdog = [sys.executable, str(Path(__file__).with_name("watchdog_loop.py")),
                    str(batch_dir), "--master-session", session_id,
                    "--interval", str(args.interval), "--stale-seconds", str(args.stale_seconds)]
        if args.environment:
            watchdog.extend(["--environment", args.environment])
        process = subprocess.Popen(watchdog, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        state = {"session_id": session_id, "watchdog_pid": process.pid,
                 "reservation": reservation, "batch_dir": str(batch_dir)}
        (batch_dir / "master-runtime.json").write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        return state
    except Exception:
        release_master(batch_dir, reservation, reason="launch_failed")
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-dir", required=True)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--environment", default="local")
    parser.add_argument("--model", default="deepseek-v4.1-flash-261214")
    parser.add_argument("--effort", default="max")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--stale-seconds", type=int, default=180)
    args = parser.parse_args()
    print(json.dumps(launch(args), ensure_ascii=False))


if __name__ == "__main__":
    main()

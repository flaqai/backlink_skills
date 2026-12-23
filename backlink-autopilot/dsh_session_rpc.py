"""Send one JSON operation to an existing Orca-hosted session_cli terminal and return its JSON reply.

Usage: .venv/bin/python -B dsh_session_rpc.py <terminal-handle> '<json>'
No browser or ledger access here; it only talks to the assigned interactive brand session.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

RESPONSE_KEYS = {"job", "done", "fields", "saved", "state", "error", "ready", "resolved", "http",
                 "deferred", "retained", "checked", "uploaded", "files", "template_fields", "reason",
                 "proof", "skill", "next", "observation", "pending", "status", "queries", "outbound"}


def orca(*args, timeout=20):
    proc = subprocess.run(["orca", *args, "--json"], capture_output=True, text=True, timeout=timeout, check=False)
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError("Orca 未返回 JSON：" + (proc.stderr or proc.stdout)[-300:]) from exc
    if not payload.get("ok"):
        raise RuntimeError(json.dumps(payload.get("error"), ensure_ascii=False))
    return payload.get("result", {})


def read_tail(handle):
    result = orca("terminal", "read", "--terminal", handle, "--limit", "1200")
    return result.get("terminal", {}).get("tail", [])


def parse_reply(lines):
    for line in reversed(lines):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and "op" not in obj and set(obj) & RESPONSE_KEYS:
            return obj
    return None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("handle")
    p.add_argument("operation")
    p.add_argument("--timeout", type=float, default=45)
    p.add_argument("--quiet", action="store_true")
    a = p.parse_args()
    try:
        operation = json.loads(a.operation)
        if not isinstance(operation, dict) or not operation.get("op"):
            raise ValueError
    except ValueError:
        raise SystemExit("operation 必须是带 op 的 JSON 对象")
    before = read_tail(a.handle)
    before_text = "\n".join(before)
    orca("terminal", "send", "--terminal", a.handle, "--text", json.dumps(operation, ensure_ascii=False, separators=(",", ":")), "--enter")
    deadline = time.monotonic() + a.timeout
    last = None
    while time.monotonic() < deadline:
        time.sleep(0.35)
        try:
            tail = read_tail(a.handle)
        except RuntimeError:
            continue
        # Only inspect newly appended content when the terminal still keeps prior output.
        new = tail
        if before and tail[:len(before)] == before:
            new = tail[len(before):]
        reply = parse_reply(new)
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False))
            return
        last = tail
    if a.quiet:
        print(json.dumps({"error": "timeout waiting for session reply"}))
    else:
        print("TIMEOUT waiting for session reply; terminal tail follows:", file=sys.stderr)
        print("\n".join((last or [])[-25:]), file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()

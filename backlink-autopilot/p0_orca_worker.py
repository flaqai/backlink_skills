"""二号机 P0 无副作用协议测试执行器。

只操作本地 P0 SQLite、证据库和 outbox。它不连接浏览器、不访问网站、不发送邮件。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from p0_kernel import P0Kernel
from outbox import Outbox


def emit(kind: str, payload: dict) -> None:
    print(kind + " " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", required=True)
    args = parser.parse_args()
    base = Path.home() / "Documents/Codex/SPD-batches" / args.batch / "p0-protocol-smoke"
    base.mkdir(parents=True, exist_ok=True)
    kernel = P0Kernel(base / "p0.sqlite3", base / "evidence")
    outbox = Outbox(base / "outbox.sqlite3")
    task_id = args.batch + "-R1-001"
    owner = "二号-p0-smoke"
    page = {"url": "https://p0.invalid/readonly", "profile": "p0-test"}
    if kernel.tasks.get(task_id) is None:
        kernel.create_task(task_id, {
            "brand": "P0TEST", "round": 1, "entry_url": page["url"],
            "authorization_policy_id": "p0-no-side-effect",
        })
    emit("P0_READY", {"batch": args.batch, "task_id": task_id, "device": owner})
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            command = json.loads(line)
            op = command.get("op")
            try:
                if op == "quit":
                    emit("P0_REPLY", {"op": op, "status": "stopped"})
                    break
                if op == "claim_task":
                    lease = kernel.claim_task(task_id, owner, ttl_seconds=120, page_identity=page)
                    emit("P0_REPLY", {"op": op, "status": "accepted", "lease_epoch": lease["lease_epoch"], "task_id": task_id})
                    continue
                if op == "renew_lease":
                    lease = kernel.renew_lease(task_id, command["owner"], int(command["lease_epoch"]), ttl_seconds=120, page_identity=page)
                    emit("P0_REPLY", {"op": op, "status": "finished", "lease_epoch": lease["lease_epoch"]})
                    continue
                if op == "read_page_state":
                    lease = kernel.leases.get(task_id)
                    action = kernel.create_action(task_id, "read_page_state", idempotency_key="read:" + task_id + ":1", lease_owner=owner, lease_epoch=lease["lease_epoch"])
                    kernel.start_action(action["action_id"], owner=owner)
                    event_id = "evt-page-read-1"
                    event = kernel.append_event(event_id=event_id, task_id=task_id, event_type="page_readback", action_id=action["action_id"], device_id=owner, brand="P0TEST", payload={"page_identity": page, "readonly": True})
                    outbox.enqueue({"event_id": event_id, "task_id": task_id, "action_id": action["action_id"], "event_type": "page_readback", "page_identity": page})
                    kernel.record_action_result(action["action_id"], owner=owner, success=True, outcome={"readonly": True})
                    emit("P0_REPLY", {"op": op, "status": "finished", "event_id": event["event_id"], "action_id": action["action_id"], "outbox_pending": outbox.uncommitted_count()})
                    continue
                if op == "report_event":
                    event_id = command.get("event_id", "evt-report-1")
                    event = kernel.append_event(event_id=event_id, task_id=task_id, event_type=command.get("event_type", "page_readback"), device_id=owner, brand="P0TEST", payload={"readonly": True})
                    outbox.enqueue({"event_id": event_id, "task_id": task_id, "event_type": event["event_type"], "readonly": True})
                    emit("P0_REPLY", {"op": op, "status": "finished", "event_id": event_id, "outbox_pending": outbox.uncommitted_count()})
                    continue
                if op == "upload_evidence_manifest":
                    lease = kernel.leases.get(task_id)
                    action = kernel.actions.list(task_id)[0]
                    uri = kernel.evidence.put_json({"page": page, "readonly": True, "task_id": task_id})
                    manifest = kernel.evidence.build_manifest(task_id=task_id, action_id=action["action_id"], evidence_revision=1, brand="P0TEST", files=[{"uri": uri, "name": "page.json", "kind": "page_state"}])
                    saved = kernel.register_manifest(manifest, manifest_id="manifest-" + task_id)
                    committed = kernel.commit_manifest(saved["evidence_manifest_id"])
                    event_id = "evt-evidence-ack-1"
                    outbox.enqueue({"event_id": event_id, "task_id": task_id, "event_type": "evidence_committed", "evidence_manifest_id": committed["evidence_manifest_id"]})
                    emit("P0_REPLY", {"op": op, "status": "finished", "evidence_manifest_id": committed["evidence_manifest_id"], "evidence_uri": manifest["manifest_uri"], "outbox_pending": outbox.uncommitted_count()})
                    continue
                if op == "ack_command":
                    event_id = command["event_id"]
                    ack = command.get("acknowledgement", "event_committed")
                    row = outbox.mark_committed(event_id, ack)
                    emit("P0_REPLY", {"op": op, "status": "finished", "event_id": event_id, "outbox_pending": outbox.uncommitted_count(), "ack_state": row["state"]})
                    continue
                if op == "outbox_status":
                    emit("P0_REPLY", {"op": op, "status": "finished", "outbox_pending": outbox.uncommitted_count(), "pending": [x["event_id"] for x in outbox.pending()]})
                    continue
                if op == "release_task":
                    result = kernel.release_task(task_id, owner, int(command["lease_epoch"]))
                    emit("P0_REPLY", {"op": op, "status": "finished", "release": result})
                    continue
                raise ValueError("unsupported_op:" + str(op))
            except Exception as exc:
                emit("P0_REPLY", {"op": op, "status": "rejected", "reason": type(exc).__name__ + ":" + str(exc)})
    finally:
        outbox.close()


if __name__ == "__main__":
    main()

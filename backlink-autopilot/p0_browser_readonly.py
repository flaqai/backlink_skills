"""真实 BitBrowser 页面只读影子执行器。

只读取已打开的目标页面和可见控件元数据，不导航、不填写、不点击、不登录。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from playwright.sync_api import sync_playwright
from p0_kernel import P0Kernel
from outbox import Outbox


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", required=True)
    parser.add_argument("--brand", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--task-id", default="")
    args = parser.parse_args()
    base = Path.home() / "Documents/Codex/SPD-batches" / args.batch / "p0-browser-readonly"
    base.mkdir(parents=True, exist_ok=True)
    kernel = P0Kernel(base / "p0.sqlite3", base / "evidence")
    outbox = Outbox(base / "outbox.sqlite3")
    task_id = args.task_id or f"{args.batch}-{args.brand}-READONLY-001"
    owner = "二号-p0-browser-readonly"
    if kernel.tasks.get(task_id) is None:
        kernel.create_task(task_id, {"brand": args.brand, "round": 1, "entry_url": f"https://{args.host}/", "browser_profile": args.port, "readonly": True})
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        pages = [page for context in browser.contexts for page in context.pages]
        target = None
        for page in pages:
            try:
                if (urlsplit(page.url).hostname or "").removeprefix("www.") == args.host.removeprefix("www."):
                    target = page
                    break
            except Exception:
                continue
        if target is None:
            raise RuntimeError("没有找到指定品牌的已有页面")
        target_id = ""
        try:
            cdp = target.context.new_cdp_session(target)
            info = cdp.send("Target.getTargetInfo")
            target_id = info.get("targetInfo", {}).get("targetId", "")
        except Exception:
            target_id = ""
        identity = {"url": target.url.split("?", 1)[0], "title": target.title(), "target_id": target_id, "profile_port": args.port}
        lease = kernel.claim_task(task_id, owner, ttl_seconds=120, page_identity=identity)
        action = kernel.create_action(task_id, "read_page_state", idempotency_key=f"readonly:{task_id}:1", lease_owner=owner, lease_epoch=lease["lease_epoch"])
        kernel.start_action(action["action_id"], owner=owner)
        controls = target.locator("input,textarea,select,button").evaluate_all("""els => els.filter(e => { const r=e.getBoundingClientRect(); const s=getComputedStyle(e); return r.width>0 && r.height>0 && s.visibility!=='hidden'; }).map(e => ({tag:e.tagName, type:e.type||'', name:e.name||'', label:(e.labels?.[0]?.innerText||e.getAttribute('aria-label')||e.placeholder||e.innerText||'').trim().slice(0,120), required:!!e.required, disabled:!!e.disabled}))""")
        body_text = target.locator("body").inner_text(timeout=3000)
        verification_hint = bool(re.search(r"captcha|turnstile|human verification|verify you are human|人机验证|安全验证", body_text, re.I))
        account_identity_visible = target.locator("a[href*='logout'],a[href*='account'],[aria-label*='account' i]").count() > 0
        observation = {"identity": identity, "brand": args.brand, "device": owner, "readonly": True, "page_count": len(pages), "visible_controls": controls, "verification_hint": verification_hint, "account_identity_visible": account_identity_visible}
        evidence_uri = kernel.evidence.put_json(observation)
        manifest = kernel.evidence.build_manifest(task_id=task_id, action_id=action["action_id"], evidence_revision=1, brand=args.brand, files=[{"uri": evidence_uri, "name": "page-readonly.json", "kind": "page_state"}])
        saved = kernel.register_manifest(manifest, manifest_id=f"manifest-{task_id}")
        committed = kernel.commit_manifest(saved["evidence_manifest_id"])
        event = kernel.append_event(event_id=f"evt-readonly-{task_id}", task_id=task_id, event_type="page_readback", action_id=action["action_id"], device_id=owner, brand=args.brand, payload={"page_identity": identity, "readonly": True, "evidence_manifest_id": committed["evidence_manifest_id"]})
        outbox.enqueue({"event_id": event["event_id"], "task_id": task_id, "action_id": action["action_id"], "event_type": "page_readback", "evidence_manifest_id": committed["evidence_manifest_id"]})
        kernel.record_action_result(action["action_id"], owner=owner, success=True, outcome={"readonly": True}, evidence_manifest_id=committed["evidence_manifest_id"])
        print(json.dumps({"task_id": task_id, "brand": args.brand, "device": owner, "lease_epoch": lease["lease_epoch"], "page_identity": identity, "visible_control_count": len(controls), "verification_hint": verification_hint, "account_identity_visible": account_identity_visible, "evidence_manifest_uri": manifest["manifest_uri"], "evidence_manifest_id": committed["evidence_manifest_id"], "outbox_pending": outbox.uncommitted_count(), "readonly": True}, ensure_ascii=False), flush=True)
        outbox.close()


if __name__ == "__main__":
    main()

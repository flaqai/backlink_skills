"""单机 Autopilot 原型。

默认只读当前品牌 BitBrowser 页面，接入本地 P0 账本、证据清单、事件和 outbox。
不导航、不填写、不点击、不登录、不提交。业务副作用需要后续显式接入 P0 action gate。
"""
from __future__ import annotations
import argparse, json, re, urllib.request
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from p0_kernel import P0Kernel
from outbox import Outbox

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = ROOT / "data" / "local-autopilot"

def visible_controls(page):
    return page.locator("input,textarea,select,button").evaluate_all("""els => els.filter(e => {
      const r=e.getBoundingClientRect(), s=getComputedStyle(e)
      return r.width>0 && r.height>0 && s.visibility!=='hidden' && s.display!=='none'
    }).map(e => ({
      tag:e.tagName,type:e.type||'',name:e.name||'',id:e.id||'',
      label:(e.labels?.[0]?.innerText||e.getAttribute('aria-label')||e.placeholder||e.innerText||'').trim().slice(0,120),
      required:!!e.required,disabled:!!e.disabled
    }))""")

def identity(page, port):
    cdp = page.context.new_cdp_session(page)
    try:
        target = cdp.send("Target.getTargetInfo").get("targetInfo", {}).get("targetId", "")
    finally:
        cdp.detach()
    return {
        "url": page.url.split("?", 1)[0],
        "title": page.title(),
        "target_id": target,
        "profile_port": port,
    }



def resolve_port(seq=None, name_hint=""):
    """只读查询本机 BitBrowser 管理端，自动解析已打开品牌浏览器端口。"""
    def call(route, payload):
        req = urllib.request.Request(
            "http://127.0.0.1:54345/browser/" + route,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read())["data"]
        return data
    items = call("list", {"page": 0, "pageSize": 100}).get("list", [])
    ports = call("ports", {})
    matches = []
    for item in items:
        if seq is not None and int(item.get("seq") or 0) != int(seq):
            continue
        if name_hint and name_hint.lower() not in str(item.get("name") or "").lower():
            continue
        value = ports.get(item.get("id"))
        if value:
            matches.append((int(item.get("seq") or 0), str(item.get("name") or ""), int(value)))
    if len(matches) != 1:
        raise RuntimeError("无法唯一解析已打开的品牌浏览器，请提供唯一 profile 或端口")
    return matches[0][2], matches[0][0], matches[0][1]

def run(args):
    if args.mode not in {"readonly", "shadow", "enforce"}:
        raise ValueError("mode 必须是 readonly、shadow 或 enforce")
    if args.mode == "enforce":
        raise RuntimeError("单机 P0 原型尚未接入业务副作用，禁止 enforce")
    if args.port is None:
        args.port, resolved_seq, resolved_name = resolve_port(args.profile, args.brand)
    else:
        resolved_seq, resolved_name = None, ""
    root = Path(args.data or DEFAULT_DATA) / args.batch
    root.mkdir(parents=True, exist_ok=True)
    kernel = P0Kernel(root / "p0.sqlite3", root / "evidence")
    outbox = Outbox(root / "outbox.sqlite3")
    task_id = args.task_id or f"{args.batch}-{args.brand}-LOCAL-001"
    entry = f"https://{args.host}/"
    if kernel.tasks.get(task_id) is None:
        kernel.create_task(task_id, {
            "brand": args.brand, "round": args.round, "entry_url": entry,
            "target_url": args.target or "", "browser_profile": args.port,
            "browser_seq": resolved_seq, "browser_name": resolved_name,
            "device_id": "local", "mode": args.mode, "side_effects": False,
        })
    owner = "local-" + args.brand
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
        pages = [p for ctx in browser.contexts for p in ctx.pages]
        host = args.host.removeprefix("www.")
        page = next((p for p in pages if (urlsplit(p.url).hostname or "").removeprefix("www.") == host), None)
        if page is None:
            raise RuntimeError("没有找到指定品牌的已有页面。为避免副作用，本程序不会自动导航打开新页。")
        page_id = identity(page, args.port)
        lease = kernel.claim_task(task_id, owner, ttl_seconds=args.lease_seconds, page_identity=page_id)
        action = kernel.create_action(task_id, "read_page_state",
                                      idempotency_key=f"local:read:{task_id}:1",
                                      lease_owner=owner, lease_epoch=lease["lease_epoch"])
        kernel.start_action(action["action_id"], owner=owner)
        body = page.locator("body").inner_text(timeout=3000)
        observation = {
            "task_id": task_id, "brand": args.brand, "device_id": "local",
            "readonly": True, "page_identity": page_id,
            "page_count": len(pages),
            "visible_controls": visible_controls(page),
            "verification_hint": bool(re.search(
                r"captcha|turnstile|human verification|verify you are human|人机验证|安全验证",
                body, re.I)),
            "login_hint": bool(re.search(
                r"sign in|log in|login|register|sign up|登录|注册", body, re.I)),
            "mode": args.mode,
        }
        uri = kernel.evidence.put_json(observation)
        manifest = kernel.evidence.build_manifest(
            task_id=task_id, action_id=action["action_id"], evidence_revision=1,
            brand=args.brand, files=[{
                "uri": uri, "name": "local-page-readonly.json", "kind": "page_state"
            }])
        saved = kernel.register_manifest(manifest, manifest_id=f"manifest-{task_id}")
        committed = kernel.commit_manifest(saved["evidence_manifest_id"])
        event = kernel.append_event(
            event_id=f"evt-local-read-{task_id}", task_id=task_id,
            action_id=action["action_id"], event_type="page_readback",
            device_id="local", brand=args.brand,
            payload={"page_identity": page_id, "readonly": True,
                     "evidence_manifest_id": committed["evidence_manifest_id"]})
        outbox.enqueue({
            "event_id": event["event_id"], "task_id": task_id,
            "action_id": action["action_id"], "event_type": "page_readback",
            "evidence_manifest_id": committed["evidence_manifest_id"]})
        kernel.record_action_result(action["action_id"], owner=owner,
                                    success=True, outcome={"readonly": True},
                                    evidence_manifest_id=committed["evidence_manifest_id"])
        release = kernel.release_task(task_id, owner, lease["lease_epoch"])
        final = kernel.tasks.get(task_id)
    report = {
        "batch": args.batch, "task_id": task_id, "brand": args.brand,
        "device_id": "local", "mode": args.mode, "side_effects": False,
        "page_identity": page_id, "event_id": event["event_id"],
        "manifest_uri": manifest["manifest_uri"],
        "outbox_pending": outbox.uncommitted_count(),
        "release": release, "final_state": final["state"],
        "stable": release == "released_clean" and not outbox.uncommitted_count(),
    }
    (root / "local-readonly-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    outbox.close()
    return report

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--batch", required=True)
    p.add_argument("--brand", required=True)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--profile", type=int, default=None)
    p.add_argument("--host", required=True)
    p.add_argument("--target", default="")
    p.add_argument("--round", type=int, default=1)
    p.add_argument("--task-id", default="")
    p.add_argument("--data", default="")
    p.add_argument("--lease-seconds", type=int, default=120)
    p.add_argument("--mode", choices=("readonly", "shadow", "enforce"), default="readonly")
    print(json.dumps(run(p.parse_args()), ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()

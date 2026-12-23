"""只读查看当前品牌任务页。仅连接已有 CDP 页面，不导航、不点击、不填表。"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

BASE = Path(__file__).resolve().parent


def selector_for(el):
    eid = (el.get("id") or "").strip()
    if eid and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", eid):
        return "#" + eid
    name = el.get("name") or ""
    if name:
        return '[name="' + name.replace('"', '\\"') + '"]'
    return ""


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("brand")
    p.add_argument("domain")
    p.add_argument("--text", type=int, default=3200)
    p.add_argument("--links", type=int, default=30)
    a = p.parse_args()
    profiles = json.loads((BASE / "data" / "profiles.json").read_text())
    if a.brand not in profiles:
        raise SystemExit("品牌未配置")
    port = int(profiles[a.brand]["port"])
    with sync_playwright() as play:
        browser = play.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=9000)
        pages = [pg for ctx in browser.contexts for pg in ctx.pages]
        target = a.domain.lower().removeprefix("www.")
        page = next((pg for pg in reversed(pages) if ((urlsplit(pg.url).hostname or "").lower().removeprefix("www.") == target or (urlsplit(pg.url).hostname or "").lower().removeprefix("www.").endswith("." + target))), None)
        if page is None:
            print(json.dumps({"error": "未找到当前任务页", "pages": [urlsplit(pg.url).hostname for pg in pages]}, ensure_ascii=False))
            return
        data = page.evaluate("""() => {
          const vis=e=>!!e.getClientRects().length && getComputedStyle(e).visibility!=='hidden';
          const txt=e=>(e.innerText||e.value||e.getAttribute('aria-label')||e.getAttribute('title')||'').trim().replace(/\\s+/g,' ');
          const sel=e=>{if(e.id&&/^[A-Za-z][A-Za-z0-9_-]*$/.test(e.id))return '#'+e.id;if(e.name)return '[name="'+e.name.replace(/"/g,'\\\\"')+'"]';return '';};
          const controls=[...document.querySelectorAll('input,textarea,select,button')].filter(vis).map((e,i)=>({
            i,tag:e.tagName,type:(e.type||'').toLowerCase(),id:e.id||'',name:e.name||'',selector:sel(e),
            label:txt(e).slice(0,140),placeholder:e.placeholder||'',required:!!e.required,disabled:!!e.disabled,
            checked:e.type==='checkbox'||e.type==='radio'?e.checked:undefined,value:e.tagName==='SELECT'||e.type==='file'?'':String(e.value||'').slice(0,80),
            options:e.tagName==='SELECT'?[...e.options].slice(0,30).map(o=>o.text.trim()):undefined,
            form:e.form?(e.form.getAttribute('action')||location.href):null
          }));
          const links=[...document.querySelectorAll('a[href]')].filter(vis).map(e=>({text:txt(e).slice(0,80),href:e.href})).filter(x=>x.text);
          return {url:location.href,title:document.title,body:document.body?document.body.innerText:'',controls,links,frames:[...document.querySelectorAll('iframe')].map(f=>f.src).filter(Boolean).slice(0,12)};
        }""")
        data["body"] = re.sub(r"\n{3,}", "\n\n", data["body"] or "")[: a.text]
        data["links"] = data["links"][: a.links]
        print(json.dumps(data, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()

"""Scout-only public reads. No browser unless a dedicated binding passed startup."""
import asyncio
import re
from urllib.parse import urlsplit

import httpx

from runtime import read_json, write_json
from ego import _config
from provision import SCOUT_KEY, _call, check_device, settings
from modules.recon import _stream_fetch_hop_safe, assert_public_host, inspect_html
from preparation import PreparationError


def policy(config, matches=None):
    enabled = not config.get("simulation") and bool(config.get("sources"))
    bound = enabled and bool(config.get("scout_binding"))
    return {
        "mode": "disabled" if not enabled else "public_then_ego" if bound else "public_only",
        "profile_matches": (matches or {}).get(SCOUT_KEY) if bound else None,
        "count": len(config["sources"]) if enabled else 0,
    }


def publish_route(campaign, matches):
    """Expose no credentials, account data or other brand details to scout-read."""
    config = campaign.config
    route = policy(config, matches)
    if route["mode"] == "public_then_ego":
        if route["profile_matches"] is not True:
            raise PreparationError("未核实专用 Scout 档案")
        route.update(scout_binding=config["scout_binding"], ego_device=config["ego_device"], ego={})
    campaign.run.active()
    write_json(campaign.run.local/"scout-route.json",route)


def public_url(url):
    u = urlsplit(url)
    if (not u.hostname or u.scheme != "https" or u.port not in (None,443)
            or u.username is not None or u.query or u.fragment or "\\" in url
            or any(c.isspace() or ord(c)<32 for c in url)):
        raise PreparationError("挖站只读取无凭据、无查询参数的公开 HTTPS 页面")
    assert_public_host(u.hostname,443)


async def fetch(url, run):
    async def guard(request):
        run.active()
        public_url(str(request.url))
        request.headers.pop("Cookie",None)
        run.active()

    async with httpx.AsyncClient(timeout=7, follow_redirects=False,trust_env=False,
                                 event_hooks={"request":[guard]}) as client:
        return await _stream_fetch_hop_safe(client,url,max_bytes=512*1024)


def _render(run, role, route, url):
    check_device(route)
    ident = "@"+role
    conf = _config(run,ident,route["scout_binding"])
    record = run.local/f"space-{ident}.json"
    if record.exists():
        conf["spaceId"] = read_json(record).get("spaceId")
        if not conf["spaceId"]:
            raise PreparationError("原挖站空间创建未确认，不重复创建")
    run.active()
    if not record.exists():
        write_json(record,{"pending":True})
    run.active()
    reply = _call(settings(),"scout_read", **conf, url=url)
    if (not reply.get("spaceId") or reply["profileId"] != conf["profile"]
            or reply["name"] != conf["name"] or reply["spaceId"] != conf.get("spaceId",reply["spaceId"])):
        raise PreparationError("Scout 空间身份未确认")
    write_json(record,{key:reply[key] for key in ("spaceId","name","profileId")})
    run.active()
    return {"via":"scout_ego", "unavailable":bool(reply.get("unavailable")), "url":url, "text":reply["text"],"links":reply["links"]}


def read(run, role, url):
    run.active()
    route = read_json(run.local/"scout-route.json")
    if (not re.fullmatch(r"scout-[1-9][0-9]{0,5}", role)
            or int(role[6:]) > route["count"] or role not in read_json(run.local/"orca.json")["roles"]):
        raise PreparationError("未登记的挖站会话")
    with run.lock(role, blocking=False):
        run.active()
        public_url(url)
        run.active()
        final, html = asyncio.run(asyncio.wait_for(fetch(url,run), timeout=12))
        run.active()
        if final != url:
            public_url(final)
        screen = inspect_html(html,final)
        result = {"via":"public", "url":final,"links":[u[:500] for u in screen["submit_links"] if not urlsplit(u).query],
                  "text":"\n".join(dict.fromkeys(screen["statements"]))[:3000],
                  "has_form":bool(screen["forms"]),"verification":screen["has_captcha_widget"]}
        # Only a successful, empty JS shell qualifies. Never retry access errors in Ego.
        run.active()
        if (route["mode"]=="public_then_ego" and not result["verification"]
                and not result["has_form"] and not result["links"] and len(result["text"])<100
                and "<script" in html.lower() and urlsplit(final).hostname==urlsplit(url).hostname):
            return _render(run,role,route,final)
        return result

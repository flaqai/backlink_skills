"""Stage a missing public product screenshot inside a newly confirmed brand session."""
from contextlib import suppress
import hashlib
from urllib.parse import urlsplit

from runtime import Stopped, write_json
from modules.paths import MAX_UPLOAD_BYTES
from modules.recon import assert_public_host
from preparation import page
from workflow import inspect_assets


def capture_url(campaign, brand):
    cfg = campaign.config
    if (cfg.get("simulation") or not cfg.get("capture_missing")
            or campaign.authorization["state"] != "confirmed"
            or cfg["available_assets"][brand]["screenshot"]):
        return None
    public = campaign.brands[brand].public
    url = (public.target_pages or [public.home_url])[0]
    u = urlsplit(url)
    if u.scheme != "https" or u.query or u.fragment or u.username or u.password:
        return None
    return url


def capture(campaign, brand, context, target):
    run = campaign.run
    report = run.local/f"preview-{brand}.json"
    tab = None
    try:
        run.active()
        u = urlsplit(target)
        assert_public_host(u.hostname, u.port or 443)
        run.active()
        tab = context.new_page()
        run.active()
        response = tab.goto(target, timeout=10000, wait_until="load")
        run.active()
        if not response or not response.ok or page(tab.url) != page(target):
            raise ValueError
        summary = tab.evaluate("""() => {
            if (document.querySelector('input[type=password],iframe[src*="captcha"],iframe[src*="challenges.cloudflare"]')
                || /sign out|log out|退出登录|@|verify you are human/i.test(document.body.innerText)
                || document.body.innerText.trim().length < 32) return null;
            return {title:document.title.slice(0,150),
                    description:(document.querySelector('meta[name=description]')?.content||'').slice(0,350)};
        }""")
        if not summary or "@" in str(summary):
            raise ValueError
        run.active()
        image = tab.screenshot(type="png", timeout=4000)
        run.active()
        if (page(tab.url) != page(target) or not image.startswith(b"\x89PNG\r\n\x1a\n")
                or len(image)>MAX_UPLOAD_BYTES):
            raise ValueError
        path = run.local/f"preview-{brand}.png"
        with path.open("xb") as stream:
            stream.write(image)
        pending = {"state":"review_required", "sha256":hashlib.sha256(image).hexdigest(),
                   "image":str(path), "page_metadata":summary}
        write_json(report, {"state":"review_required"})
        return pending
    except Stopped:
        raise
    except Exception:
        run.active()
        write_json(report, {"state":"missing"})
        return {"state":"missing"}
    finally:
        if tab is not None:
            with suppress(Exception):
                tab.close()


def approve(campaign, brand, pending, request):
    run = campaign.run
    run.active()
    if not pending or pending["state"] != "review_required" or request.get("reviewed") is not True:
        raise ValueError("未核对本品牌目标页截图")
    path = run.local/f"preview-{brand}.png"
    if (request.get("sha256") != pending["sha256"] or path.is_symlink()
            or path.stat().st_size > MAX_UPLOAD_BYTES
            or hashlib.sha256(path.read_bytes()).hexdigest()!=pending["sha256"]):
        raise ValueError("截图不匹配")
    files = inspect_assets({"asset_files":{brand:{"screenshot":str(path)}}},
                           {brand:campaign.brands[brand]},run=run)
    if not files[brand]["screenshot"]:
        raise ValueError("截图无法使用")
    pending.clear()
    pending.update(state="reviewed", screenshot=files[brand]["screenshot"])
    write_json(run.local/f"preview-{brand}.json",pending)
    return pending

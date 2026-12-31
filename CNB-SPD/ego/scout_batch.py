"""Collect public submission links, screen once per run and return short review cards."""

import asyncio
import re
from collections import Counter
from hashlib import sha256
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import scout
from modules.recon import clean_url, evaluate_screen, inspect_html, root_domain
from preparation import PreparationError
from runtime import read_json, write_json

# Only direct public entry paths may be probed unattended. No arbitrary links,
# tracking redirects, credentials or query-bearing destination URLs.
ENTRY = re.compile(
    r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:[a-z0-9-]{1,40}/)?"
    r"(?:submit|suggest|add-tool|add-product|list-your|get-listed|post-tool)"
    r"(?:[-_][a-z0-9_-]+)?(?:/free(?:-submit)?)?(?:\.html?)?/?$",
    re.IGNORECASE,
)


def extract(text):
    urls = {}
    for raw in re.findall(r"""https://[^\s<>"'()\[\]{}\\]+""", unescape(text.replace(r"\/", "/"))):
        raw = raw.rstrip(".,;")
        try:
            u = urlsplit(raw)
            if (
                len(raw) > 400
                or not u.hostname
                or "." not in u.hostname
                or u.port not in (None, 443)
                or "@" in u.netloc
                or not ENTRY.fullmatch(u.path)
                or u.path.lower().startswith(("/blog/", "/articles/", "/docs/"))
            ):
                continue
            url = clean_url(raw)
            if url and not urlsplit(url).query:
                urls.setdefault(root_domain(u.hostname), url)
        except ValueError:
            continue
    return list(urls.values())


def available(run, role):
    return scout.filter_candidates(run, role, [])["state"] != "waiting_demand"


async def search(run, role, query):
    """Public search only, never include profiles, cookies or private config."""
    if not 1 <= len(query.strip()) <= 180 or "@" in query or "://" in query:
        raise PreparationError("仅传公开搜索词，不含链接或账号")
    host = "searxng.world"
    try:
        await asyncio.to_thread(scout.assert_public_host, host, 443)
    except ValueError as exc:
        raise httpx.ConnectError("search host unavailable") from exc
    if not available(run, role):
        return ""
    async with (
        httpx.AsyncClient(transport=scout.PublicTransport(run), trust_env=False, timeout=8) as client,
        client.stream("GET", f"https://{host}/search", params={"q": query}) as resp,
    ):
        resp.raise_for_status()
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            run.active()
            body.extend(chunk)
            if len(body) > 512 * 1024:
                raise PreparationError("搜索返回过长，换来源")
    return body.decode("utf-8", "replace")


def card(url, final, html):
    if root_domain(urlsplit(final).hostname) != root_domain(urlsplit(url).hostname):
        return {"state": "redirect"}
    screen = inspect_html(html, final)
    decision, reason, signal = evaluate_screen(screen)
    if decision in ("exclude", "retry"):
        return {"state": decision, "reason": reason}
    statements = list(dict.fromkeys(screen["statements"]))
    terms = [
        s
        for s in statements
        if re.search(
            r"free|\$|paid|pric|reciprocal|backlink|badge|nofollow|sponsor|sign in|register|closed|免费|付费|互链",
            s,
            re.IGNORECASE,
        )
    ]
    result = {
        "state": decision,
        "url": final,
        "form": bool(screen["product_forms"]),
        "challenge": screen["has_captcha_widget"],
        "reason": reason,
        "summary": " | ".join(s[:100] for s in statements[:2] + terms[:4])[:400],
    }
    if signal:
        result["free_evidence"] = {"url": final, "excerpt": signal}
    return result


async def probe(run, role, url):
    try:
        if not scout.filter_candidates(run, role, [url])["urls"]:
            return {"state": "skipped"}
        final, html = await asyncio.wait_for(scout.fetch(url, run), timeout=12)
        run.active()
        return card(url, final, html)
    except (httpx.HTTPError, ValueError, TimeoutError) as exc:
        return {"state": "unavailable", "reason": scout.read_failure(exc)}


def batch(run, role, *, query=None, file=None):
    """Hold the same stop-visible lock as single-page reads."""
    idle = {"state": "waiting_demand", "items": []}
    if not available(run, role):
        return idle
    if read_json(run.local / "scout-route.json")["mode"] == "disabled":
        raise PreparationError("本批未启用公开挖站")
    with run.lock(role, blocking=False):
        if query is not None:
            # Identical public queries share just the extracted links, never raw HTML.
            key = sha256(" ".join(query.lower().split()).encode()).hexdigest()
            cached = run.local / f"scout-search-{key}.json"
            with run.lock("search-" + key):
                if not available(run, role):
                    return idle
                if cached.exists():
                    links = read_json(cached)
                else:
                    try:
                        text = asyncio.run(asyncio.wait_for(search(run, role, query), timeout=12))
                    except (httpx.HTTPError, TimeoutError) as exc:
                        run.active()
                        return {"state": "search_failed", "reason": scout.read_failure(exc), "items": []}
                    if not available(run, role):
                        return idle
                    links = extract(text)
                    write_json(cached, links)
        elif file is not None:
            if not Path(file).is_file():
                raise PreparationError("需要公开搜索结果文本文件")
            with Path(file).open("rb") as stream:
                data = stream.read(2**21 + 1)
            if len(data) > 2**21:
                raise PreparationError("请将公开搜索结果分为不超过 2 MiB 的文件")
            links = extract(data.decode("utf-8", "replace"))
        else:
            links = []
        check = scout.filter_candidates(run, role, links)
        if check["state"] == "waiting_demand":
            return idle
        # Keep only URLs and compact facts. Separate roles can run concurrently.
        path = run.local / "scout-leads.json"
        with run.lock("scout-leads"):
            run.active()
            leads = read_json(path) if path.exists() else {}
            before = len(leads)
            for url in check["urls"]:
                key = root_domain(urlsplit(url).hostname)
                leads.setdefault(key, {"role": role, "entry": url, "state": "pending"})
            added = len(leads) - before
            queue = [
                (key, row["entry"])
                for key, row in leads.items()
                if row["role"] == role and row["state"] == "pending"
            ]
            write_json(path, leads)
        selected = queue[:8]

        async def screen():
            rows = []
            for offset in range(0, len(selected), 4):
                if not available(run, role):
                    break
                group = selected[offset : offset + 4]
                rows.extend(await asyncio.gather(*(probe(run, role, url) for _, url in group)))
            return rows

        rows = asyncio.run(screen())
        with run.lock("scout-leads"):
            if not available(run, role) or len(rows) != len(selected):
                return idle
            leads = read_json(path)
            for (key, _), row in zip(selected, rows):
                leads[key].update(row)
            write_json(path, leads)
        return {
            "state": "screened",
            "found": len(links),
            "skipped": check["skipped"],
            "read_errors": dict(Counter(r["reason"] for r in rows if r["state"] == "unavailable")),
            "seen": len(check["urls"]) - added,
            "new": added,
            "pending": len(queue) - len(selected),
            "counts": dict(Counter(row["state"] for row in rows)),
            "items": [row for row in rows if row["state"] in ("candidate", "review")],
        }

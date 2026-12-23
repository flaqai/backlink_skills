"""公开网络搜索候选接入。

只访问公开搜索引擎与公开目录清单，不调用 Semrush、不读取旧原表、不向站点提交。
搜索证据保存在 data/<batch>/websearch/；核验后的候选供 control.prepare 使用。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import html as html_lib
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import discover
import screening
from budget import DATA, atomic, guard, now, read

STORE = "web_discovery.jsonl"
CANDIDATES = "web_candidates.json"
SUMMARY = "web_sources.json"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
DEFAULT_QUERIES = [
    "AI tools submit your tool",
    "free AI tool directory submit",
    "submit your product AI directory",
    "list your SaaS product free",
    "startup directory submit product",
]
LIST_PARSERS = {
    "github.com/submitaitools/free-ai-directories": ("freeai", "https://raw.githubusercontent.com/submitaitools/Free-AI-Directories/main/README.md", "freeai"),
    "github.com/best-of-ai/ai-directories": ("bestof", "https://raw.githubusercontent.com/best-of-ai/ai-directories/main/README.md", "bestof"),
}
HTML_LISTS = {
    "trydreamstate.com/tools/ai-directories": "trydreamstate",
    "getleadwave.io/list-of-ai-directories": "getleadwave",
    "aisotools.com/ai-directories": "aisotools",
    "ideaproof.io/launch-directories/type/ai-tools": "ideaproof",
    "swipetolaunch.com/blog/submit-ai-tool-directories": "swipetolaunch",
}
EXCLUDE_HOSTS = {
    "github.com", "twitter.com", "x.com", "youtube.com", "linkedin.com", "facebook.com",
    "instagram.com", "reddit.com", "google.com", "docs.google.com", "forms.gle", "airtable.com",
    "notion.site", "gstatic.com", "googletagmanager.com", "hubspot.com", "kit.com", "supabase.co",
    "tiktok.com", "pinterest.com", "discord.gg", "discord.com", "t.me", "medium.com", "dev.to",
}
DIRECT_RESULT = re.compile(r"/(?:submit|submit-tool|submit-ai|submit-ai-tool|submit-your-ai-tool|submit-your-tool|submit-a-tool|submit-ai-tools|submit-tools|add|add-tool|addTool|add-ai-tool|get-listed|getlisted)(?:/|$|\?)", re.I)


def _proxy():
    configured = os.environ.get("SPD_SEARCH_PROXY")
    if configured is not None:
        return "" if configured.strip().lower() in ("", "direct", "none", "off") else configured.strip()
    try:
        raw = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    values = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        values[key.strip()] = value.strip()
    if values.get("HTTPEnable") == "1" and values.get("HTTPProxy") and values.get("HTTPPort"):
        return f"http://{values['HTTPProxy']}:{values['HTTPPort']}"
    return ""


def _curl(url, *, timeout=30, get=None, headers=()):
    cmd = ["/usr/bin/curl", "-q", "-sS", "-L", "--compressed", "--max-time", str(timeout),
           "-A", UA, "-H", "Accept-Language: en-US,en;q=0.9"]
    proxy = _proxy()
    if proxy:
        cmd.extend(["-x", proxy])
    for header in headers:
        cmd.extend(["-H", header])
    if get:
        cmd.append("--get")
        for key, value in get.items():
            cmd.extend(["--data-urlencode", f"{key}={value}"])
    cmd.extend(["-w", "\n__HTTP_STATUS__%{http_code}", url])
    result = subprocess.run(cmd, capture_output=True, timeout=timeout + 6, check=False)
    body = result.stdout.decode("utf-8", "replace")
    status = 0
    marker = body.rfind("\n__HTTP_STATUS__")
    if marker >= 0:
        try:
            status = int(body[marker + len("\n__HTTP_STATUS__"):].strip())
        except ValueError:
            status = 0
        body = body[:marker]
    return status, body


def _plain(fragment):
    text = re.sub(r"<(script|style|svg)[^>]*>.*?</\1>", " ", fragment, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html_lib.unescape(text)).strip()


def _slug(text, length=42):
    clean = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    digest = hashlib.sha256(text.encode()).hexdigest()[:10]
    return (clean[:length].rstrip("-") or "query") + "-" + digest


def _resolve_brave(path):
    if not path.startswith("/go/v1/"):
        return path if path.startswith(("http://", "https://")) else ""
    status, body = _curl("https://search.brave.com" + path, timeout=20)
    if status != 200:
        return ""
    text = _plain(body)
    for url in re.findall(r"https?://[^\s\"'<>\\]+", text):
        if not re.search(r"(?:^|\.)brave\.com$|bravesoftware\.com|w3\.org|schema\.org", urlsplit(url).hostname or "", re.I):
            return url.rstrip(".,);]")
    return ""


def _brave_payload(body, query, *, batch=None, resolve=True, status=200):
    """Parse one saved Brave result page into structured evidence without refetching it."""
    serp = "https://search.brave.com/search?" + urlencode({"q": query, "source": "web", "spellcheck": "0"})
    evidence = DATA / batch / "websearch" if batch else DATA / "websearch"
    raw_dir = evidence / "serp"
    raw_dir.mkdir(parents=True, exist_ok=True)
    slug = _slug(query)
    with gzip.open(raw_dir / (slug + ".html.gz"), "wt", encoding="utf-8") as stream:
        stream.write(body)
    matches = list(re.finditer(r'<div class="snippet[^"]*" data-pos="(\d+)" data-type="([^"]+)"', body))
    results = []
    for i, match in enumerate(matches):
        if match.group(2) != "web":
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else min(len(body), match.start() + 80000)
        block = body[match.start():end]
        title_m = re.search(r'<div class="title search-snippet-title[^"]*" title="([^"]+)"', block)
        title = html_lib.unescape(title_m.group(1)) if title_m else ""
        if not title:
            title_m = re.search(r'<div class="title[^"]*"[^>]*>(.*?)</div>', block, re.S)
            title = _plain(title_m.group(1)) if title_m else ""
        cite_m = re.search(r'<cite class="snippet-url[^"]*">(.*?)</cite>', block, re.S)
        display_url = _plain(cite_m.group(1)) if cite_m else ""
        redirect = re.search(r'<a href="(/go/v1/[^"]+)"', block)
        direct = [html_lib.unescape(u) for u in re.findall(r'<a href="(https?://[^"]+)"', block)]
        direct = [u for u in direct if not re.search(r"(?:^|\.)brave\.com$|bravesoftware\.com", urlsplit(u).hostname or "", re.I)]
        result_url = ""
        if direct:
            result_url = direct[0]
        elif redirect and resolve:
            try:
                result_url = _resolve_brave(redirect.group(1))
            except (OSError, subprocess.SubprocessError):
                result_url = ""
            time.sleep(0.12)
        snippet = _plain(block)
        if title and snippet.startswith(title):
            snippet = snippet[len(title):].strip()
        results.append({
            "position": len(results) + 1,
            "engine_position": int(match.group(1)),
            "title": title[:240],
            "display_url": display_url[:240],
            "result_url": result_url[:500],
            "snippet": snippet[:500],
            "query": query,
            "engine": "Brave Search",
            "serp_url": serp,
            "searched_at": now(),
        })
    payload = {"query": query, "engine": "Brave Search", "serp_url": serp, "searched_at": now(),
               "http_status": status, "results": results, "raw_evidence": str(raw_dir / (slug + ".html.gz"))}
    atomic(evidence / "serp" / (slug + ".json"), payload)
    return payload


def search_brave(query, *, batch=None, resolve=True, delay=0.0):
    """Return structured Brave Search results and persist raw evidence for the batch."""
    serp = "https://search.brave.com/search?" + urlencode({"q": query, "source": "web", "spellcheck": "0"})
    status, body = _curl(serp, timeout=30)
    if status != 200 or "snippet" not in body:
        raise RuntimeError(f"Brave Search 未返回结果页：HTTP {status}，query={query}")
    payload = _brave_payload(body, query, batch=batch, resolve=resolve, status=status)
    if delay:
        time.sleep(delay)
    return payload


def _clean_name(value):
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    return re.sub(r"[*_`]", "", value).strip()


def _http_url(value):
    value = (value or "").strip()
    if not re.match(r"^https?://[A-Za-z0-9]", value) or "https://https://" in value:
        return ""
    u = urlsplit(value)
    if not u.hostname or not re.fullmatch(r"[a-zA-Z0-9.-]+", u.hostname):
        return ""
    return value


def parse_freeai_table(text):
    rows = []
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        name = _clean_name(cells[0])
        links = re.findall(r"\[([^\]]*)\]\(([^)]+)\)", cells[1])
        subs = re.findall(r"\[([^\]]*)\]\(([^)]+)\)", cells[2])
        if not links or not name:
            continue
        site = _http_url(links[0][1])
        if not site:
            continue
        rows.append({"name": name, "site_url": site, "submit_hint": _http_url(subs[0][1]) if subs else ""})
    return rows


def parse_bestof(text):
    rows = []
    for line in text.splitlines():
        if not line.startswith("- "):
            continue
        match = re.search(r"\[([^\]]+)\]\(([^)]+)\)", line)
        if not match:
            continue
        site = _http_url(match.group(2))
        if not site:
            continue
        host = (urlsplit(site).hostname or "").lower()
        if host in ("github.com", "twitter.com", "x.com", "youtube.com", "linkedin.com", "facebook.com"):
            continue
        rows.append({"name": _clean_name(match.group(1)), "site_url": site, "submit_hint": ""})
    return rows


def parse_html_links(body, list_url):
    """Extract external directory links from a public curated-list page."""
    rows = []
    list_host = _domain(list_url)
    for match in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', body, re.S | re.I):
        url = html_lib.unescape(match.group(1)).strip()
        label = _clean_name(_plain(match.group(2)))
        host = _domain(url)
        if not host or not label or len(label) > 120:
            continue
        if host == list_host or host in EXCLUDE_HOSTS or any(host.endswith("." + x) for x in EXCLUDE_HOSTS):
            continue
        if re.search(r"\.(?:css|js|png|jpe?g|svg|webp|ico)(?:$|\?)", urlsplit(url).path, re.I):
            continue
        rows.append({"name": label, "site_url": url, "submit_hint": ""})
    return rows


def _domain(url):
    try:
        return (urlsplit(url).hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _same_site(a, b):
    ha, hb = _domain(a), _domain(b)
    return bool(ha and hb and (ha == hb or ha.endswith("." + hb) or hb.endswith("." + ha)))


def harvest(search_payloads, batch):
    """Extract directory leads from public search results and public curated lists."""
    evidence = DATA / batch / "websearch"
    lists_dir = evidence / "lists"
    lists_dir.mkdir(parents=True, exist_ok=True)
    candidates = []
    seen = set()
    leads = []

    def add_rows(rows, meta, allow_hint=True):
        for row in rows:
            domain = _domain(row["site_url"])
            if not domain or "." not in domain or domain in seen:
                continue
            if any(domain == x or domain.endswith("." + x) or x.endswith("." + domain) for x in seen):
                continue
            seen.add(domain)
            item = dict(row, domain=domain, batch=batch, **meta)
            hint = row.get("submit_hint", "") if allow_hint else ""
            if hint and not _same_site(hint, row["site_url"]):
                item["external_submit_hint"] = hint
                hint = ""
            item["submit_hint"] = hint
            candidates.append(item)

    for payload in search_payloads:
        for result in payload.get("results", []):
            url = result.get("result_url", "")
            key = re.sub(r"^https?://(www\.)?", "", url, flags=re.I).rstrip("/").lower()
            if key in LIST_PARSERS or key in HTML_LISTS:
                if any(x["lead_url"].rstrip("/").lower() == url.rstrip("/").lower() for x in leads):
                    continue
                if key in LIST_PARSERS:
                    kind, raw_url, parser = LIST_PARSERS[key]
                    status, body = _curl(raw_url, timeout=30)
                    if status != 200 or len(body) < 200:
                        raise RuntimeError(f"公开清单读取失败：HTTP {status} {raw_url}")
                    (lists_dir / (kind + ".md")).write_text(body)
                    rows = parse_freeai_table(body) if parser == "freeai" else parse_bestof(body)
                    lead_kind = "curated_public_list"
                else:
                    kind = HTML_LISTS[key]
                    raw_url = url
                    status, body = _curl(raw_url, timeout=35)
                    if status != 200 or len(body) < 500:
                        raise RuntimeError(f"公开清单读取失败：HTTP {status} {raw_url}")
                    with gzip.open(lists_dir / (kind + ".html.gz"), "wt", encoding="utf-8") as stream:
                        stream.write(body)
                    rows = parse_html_links(body, url)
                    lead_kind = "curated_public_list_html"
                meta = {
                    "lead_url": url, "lead_title": result.get("title", ""), "lead_kind": lead_kind,
                    "lead_raw_url": raw_url, "lead_raw_sha256": hashlib.sha256(body.encode()).hexdigest(),
                    "search_query": payload["query"], "serp_url": payload["serp_url"], "engine": payload["engine"],
                    "search_result_title": result.get("title", ""), "found_at": now(),
                }
                leads.append(meta)
                add_rows(rows, meta)
                continue
            host = _domain(url)
            if not host or host in EXCLUDE_HOSTS or any(host.endswith("." + x) for x in EXCLUDE_HOSTS):
                continue
            title = result.get("title", "")
            if not url or not DIRECT_RESULT.search(urlsplit(url).path):
                continue
            if re.search(r"directory-submission|submission-service|submitbyhand|submitatool\.com|startupsubmit|ailistingo|submitsaas|submify|buildmysaas", url + " " + title, re.I):
                continue
            meta = {
                "lead_url": url, "lead_title": title, "lead_kind": "direct_search_result",
                "lead_raw_url": url, "search_query": payload["query"], "serp_url": payload["serp_url"],
                "engine": payload["engine"], "search_result_title": title, "found_at": now(),
            }
            leads.append(meta)
            add_rows([{"name": title[:100] or host, "site_url": url, "submit_hint": url}], meta)
    if not candidates:
        raise RuntimeError("公开搜索结果中未找到可解析的目录清单")
    # Merge with an earlier collection for the same batch only; never mix another batch's leads.
    old = read(DATA / CANDIDATES, []) or []
    if old and any(x.get("batch") != batch for x in old):
        raise RuntimeError("全局公开搜索候选属于其它批次，请先归档后再开新批")
    known = {x["domain"] for x in candidates}
    for item in old:
        if item.get("domain") not in known:
            candidates.append(item)
            known.add(item["domain"])
    atomic(DATA / CANDIDATES, candidates)
    atomic(evidence / "leads.json", leads)
    return candidates, leads


def collect(batch, queries=None, delay=1.5, retries=3, backoff=25.0):
    guard()
    queries = list(dict.fromkeys(queries or DEFAULT_QUERIES))
    evidence = DATA / batch / "websearch"
    evidence.mkdir(parents=True, exist_ok=True)
    payloads = []
    for i, query in enumerate(queries):
        slug = _slug(query)
        cached = read(evidence / "serp" / (slug + ".json"))
        if isinstance(cached, dict) and cached.get("query") == query and cached.get("results") and cached.get("http_status") == 200:
            payload = cached
            print(f"复用 {i + 1}/{len(queries)} · {len(payload['results'])} 条 · {query}", flush=True)
            payloads.append(payload)
            continue
        raw_path = evidence / "serp" / (slug + ".html.gz")
        if raw_path.exists() and not cached:
            with gzip.open(raw_path, "rt", encoding="utf-8") as stream:
                body = stream.read()
            if len(body) > 20000 and "snippet" in body:
                payload = _brave_payload(body, query, batch=batch, resolve=True, status=200)
                print(f"解析已保存结果页 {i + 1}/{len(queries)} · {len(payload['results'])} 条 · {query}", flush=True)
                payloads.append(payload)
                continue
        last_error = None
        for attempt in range(retries + 1):
            try:
                payload = search_brave(query, batch=batch, resolve=True)
                last_error = None
                break
            except RuntimeError as exc:
                last_error = exc
                if "HTTP 429" not in str(exc) or attempt >= retries:
                    raise
                wait = backoff * (attempt + 1)
                print(f"搜索限流，{wait:.0f}s 后重试同一查询：{query}", flush=True)
                time.sleep(wait)
        if last_error is not None:
            raise last_error
        payloads.append(payload)
        print(f"搜索 {i + 1}/{len(queries)} · {len(payload['results'])} 条 · {query}", flush=True)
        if i + 1 < len(queries) and delay:
            time.sleep(delay)
    atomic(evidence / "search_results.json", payloads)
    candidates, leads = harvest(payloads, batch)
    summary = summarize(batch, payloads=payloads, candidates=candidates, leads=leads)
    return {"queries": len(queries), "results": sum(len(p["results"]) for p in payloads),
            "candidates": len(candidates), "leads": [x["lead_url"] for x in leads], "summary": summary}


def summarize(batch=None, *, payloads=None, candidates=None, leads=None):
    batch = batch or os.environ.get("SPD_BATCH") or ""
    evidence = DATA / batch / "websearch" if batch else DATA / "websearch"
    payloads = payloads if payloads is not None else (read(evidence / "search_results.json", []) or [])
    candidates = candidates if candidates is not None else (read(DATA / CANDIDATES, []) or [])
    leads = leads if leads is not None else (read(evidence / "leads.json", []) or [])
    seen = discover.results(STORE)
    decisions = {}
    for item in candidates:
        rec = seen.get(item["domain"])
        if rec:
            decisions[discover.assess(rec)["decision"]] = decisions.get(discover.assess(rec)["decision"], 0) + 1
    raw_rows = sum(len(p.get("results", [])) for p in payloads)
    summary = {
        "mode": "public_web_search", "batch": batch,
        "queries": [p["query"] for p in payloads], "search_engine": "Brave Search",
        "raw_rows": raw_rows, "roots": len(candidates), "excluded": decisions.get("exclude", 0),
        "remaining": len(candidates) - decisions.get("exclude", 0),
        "files": [p.get("raw_evidence", "") for p in payloads if p.get("raw_evidence")],
        "leads": [x["lead_url"] for x in leads], "probed": len([c for c in candidates if c["domain"] in seen]),
        "decisions": decisions, "updated_at": now(),
    }
    atomic(DATA / SUMMARY, summary)
    return summary


def probe_candidate(candidate):
    domain = candidate["domain"]
    hint = candidate.get("submit_hint", "")
    if hint and _same_site(hint, candidate.get("site_url", "")):
        prior = {"home": candidate.get("site_url", ""), "entry": hint,
                 "label": "公开目录清单所列投稿入口", "found_via": candidate.get("lead_url", "")}
        first = discover.sample(domain, prior)
        if first.get("resolved") and first.get("screen") is not None:
            decision = screening.evaluate(first["screen"])[0]
            if decision == "candidate":
                return first
        second = discover.sample(domain, None)
        if second.get("screen") is not None:
            if first.get("screen") is None or screening.evaluate(second["screen"])[0] == "candidate":
                second["lead_submit_failed"] = first.get("note", "")
                return second
        return first if first.get("resolved") else second
    return discover.sample(domain, None)


def probe_pending(limit=100, workers=4):
    guard()
    with discover.discovery_lock():
        seen = discover.results(STORE)
        candidates = [x for x in (read(DATA / CANDIDATES, []) or []) if x["domain"] not in seen][:max(0, limit)]
        clock = datetime.now().astimezone()
        stats = {"checked": 0, "new": 0, "succeeded": 0, "deferred": 0, "candidate": 0, "review": 0, "exclude": 0}
        if not candidates:
            return stats
        with (DATA / STORE).open("a") as stream, ThreadPoolExecutor(max_workers=max(1, min(6, workers))) as pool:
            futures = {pool.submit(probe_candidate, c): c for c in candidates}
            for future in as_completed(futures):
                c = futures[future]
                try:
                    record = future.result()
                except Exception as exc:  # noqa: BLE001 - record a retryable probe failure
                    record = {"domain": c["domain"], "at": now(), "note": type(exc).__name__ + ": " + str(exc)[:100]}
                record = discover.schedule_result(record, seen.get(c["domain"]), clock)
                record.update({"search_query": c.get("search_query", ""), "serp_url": c.get("serp_url", ""),
                               "lead_url": c.get("lead_url", ""), "lead_title": c.get("lead_title", ""),
                               "searched_at": c.get("found_at", ""), "probed_at": now()})
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                stream.flush()
                stats["checked"] += 1
                stats["new"] += 1
                if discover.transient(record):
                    stats["deferred"] += 1
                else:
                    stats["succeeded"] += 1
                    decision = discover.assess(record)["decision"]
                    stats[decision] = stats.get(decision, 0) + 1
            os.fsync(stream.fileno())
        summarize()
        return stats


def status():
    candidates = read(DATA / CANDIDATES, []) or []
    seen = discover.results(STORE)
    decisions = {}
    for c in candidates:
        if c["domain"] in seen:
            d = discover.assess(seen[c["domain"]])["decision"]
            decisions[d] = decisions.get(d, 0) + 1
    return {"candidates": len(candidates), "probed": sum(1 for c in candidates if c["domain"] in seen), "decisions": decisions}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    collect_cmd = sub.add_parser("collect")
    collect_cmd.add_argument("--batch", required=True)
    collect_cmd.add_argument("--query", action="append", dest="queries")
    collect_cmd.add_argument("--delay", type=float, default=1.5)
    probe_cmd = sub.add_parser("probe")
    probe_cmd.add_argument("--limit", type=int, default=100)
    probe_cmd.add_argument("--workers", type=int, default=4)
    sub.add_parser("status")
    args = parser.parse_args()
    if args.action == "collect":
        result = collect(args.batch, args.queries, args.delay)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.action == "probe":
        print(json.dumps(probe_pending(args.limit, args.workers), ensure_ascii=False))
    else:
        print(json.dumps(status(), ensure_ascii=False))


if __name__ == "__main__":
    main()

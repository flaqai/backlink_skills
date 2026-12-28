"""Async HTTP/2 candidate discovery, streaming SSRF-safe probing, clause-level HTML screening, and CSV import."""

from __future__ import annotations

import argparse
import asyncio
import csv
import gzip
import hashlib
import html as html_lib
import ipaddress
import json
import re
import socket
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Sequence
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from .bitbrowser import detect_proxy
from .config import SecretRedactor, load_env
from .extensions import load_extensions
from .ledger import Ledger
from .paths import SPD_ROOT, append_local_log, resolve_evidence_path, resolve_inside, to_rel_posix

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MAX_HTML_BYTES = 512 * 1024
MAX_REDIRECT_HOPS = 5

TRACKING_EXACT = frozenset(
    {"ref", "fbclid", "gclid", "msclkid", "mc_cid", "mc_eid", "igshid", "yclid", "token", "auth", "code", "sig", "signature", "session", "sessionid"}
)
EXCLUDE_HOSTS = frozenset(
    {
        "github.com", "raw.githubusercontent.com", "reddit.com", "x.com", "twitter.com",
        "linkedin.com", "youtube.com", "youtu.be", "medium.com", "substack.com",
        "facebook.com", "instagram.com", "tiktok.com", "discord.com", "t.me",
        "google.com", "bing.com", "duckduckgo.com", "search.brave.com", "wikipedia.org",
    }
)
CURATED_MARKDOWN_LISTS: dict[str, tuple[str, str]] = {
    "freeai_github": ("freeai", "https://raw.githubusercontent.com/best-of-ai/Free-AI-Directories/main/README.md"),
    "bestof_github": ("bestof", "https://raw.githubusercontent.com/best-of-ai/ai-directories/main/README.md"),
}
CURATED_HTML_LISTS: dict[str, str] = {
    "aisotools": "https://aisotools.com/ai-directories",
    "submitdirs": "https://submitdirs.com/",
}
DEFAULT_SEARCH_QUERIES = [
    '"submit your AI tool" free listing directory',
    '"submit a tool" AI directory free basic listing',
    '"add your AI tool" free submission',
    '"submit AI product" free directory',
]

VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg"})
AUX_TAGS = frozenset({"nav", "footer", "aside"})
AUX_CLASS_RE = re.compile(r"(?:^|[\s_-])(?:nav|footer|sidebar|cookie|banner|advert|related|recent|latest|promo|newsletter)(?:$|[\s_-])", re.I)

PRODUCT_FIELD_RE = re.compile(r"\b(?:tool|product|startup|app|project|software|website|site|url|homepage|link|tagline|category|pricing|logo|screenshot|description)\b|产品|工具|网站|网址|链接|简介|分类", re.I)
CONTACT_ONLY_RE = re.compile(r"\b(?:your name|full name|first name|last name|email|subject|message|comment|inquiry|phone)\b|姓名|邮箱|留言|主题", re.I)
SUBMIT_PATH_RE = re.compile(r"(?:submit|add[-_]?tool|add[-_]?product|list[-_]?tool|suggest|new[-_]?tool|post[-_]?tool)", re.I)
NON_SUBMIT_PATH_RE = re.compile(r"(?:contact|support|feedback|newsletter|subscribe|unsubscribe|privacy|terms|login|signin|sign-in|checkout|cart|billing|pricing|donate|sponsor)", re.I)
PLACEHOLDER_ACTION_RE = re.compile(r"(?i)(?:^|/)(?:placeholder|your[-_]?form[-_]?id|replace[-_]?me|example[-_]?form)(?:/|$)")
CAPTCHA_HTML_RE = re.compile(r"(?:g-recaptcha|h-captcha|cf-turnstile|challenges\.cloudflare\.com|recaptcha/api\.js)", re.I)

CLAUSE_SPLIT_RE = re.compile(r"[,;.!?()\[\]\n]+|\b(?:but|however|although|though|while|whereas|and)\b|，|；|。|但是|但|不过|并且|且", re.I)
FREE_SIGNAL_RE = re.compile(r"(?:\bfree (?:basic |standard |regular |community |tool )?(?:listing|submission|plan|tier)\b|\bsubmit (?:your )?(?:ai )?(?:tool|product|startup|app) for free\b|\b100% free\b|\bno (?:listing |submission )?fee\b|免费(?:提交|收录|上架))", re.I)
HARD_PAID_RE = re.compile(r"(?:\b(?:paid|premium) (?:listing|submission)s? only\b|\bonly paid\b|\bpayment (?:is )?required\b|\bpay to (?:submit|list)\b|\bproceed to (?:checkout|payment)\b|\b(?:listing|submission) fee(?:\s+(?:is|of)|\s*:)\s*\$\d+|仅(?:限)?付费|必须付费|付费提交)", re.I)
HARD_BACKLINK_RE = re.compile(r"(?:\b(?:must|required to|need to) (?:add|place|include|embed) (?:a |our )?(?:backlink|badge|link back)\b|\bbacklink (?:is )?(?:mandatory|required)\b|\breciprocal link required\b|\badd our badge to (?:submit|get listed)\b|必须(?:添加|挂|放)(?:反链|外链|徽章|友链))", re.I)
HARD_NOLINK_OR_AFFILIATE_RE = re.compile(r"(?:\baffiliate (?:program |enrollment |link )?(?:is )?(?:mandatory|required)\b|\bguest post(?:s|ing)? only\b|\bno (?:clickable |outbound |external )?(?:link|url|backlink)s? (?:included|provided|allowed)\b|\btext[- ]only listing\b|仅接受投稿文章|不提供外链|必须加入联盟)", re.I)
NEGATIVE_RE = re.compile(r"(?:\bno (?:payment|fee|cost|charge|backlink|badge|reciprocal link) (?:is )?required\b|\b(?:backlink|badge|link back) (?:is )?(?:optional|not required)\b|\boptional\b|无需(?:付费|反链|徽章)|可选)", re.I)
CLOSED_RE = re.compile(r"(?:\bsubmissions? (?:are )?(?:currently )?closed\b|\bno longer accepting submissions?\b|\bwaitlist only\b|暂停收录|停止提交)", re.I)
TEMP_CLOSED_RE = re.compile(r"(?:\btemporarily (?:closed|paused|unavailable|suspended)\b|\bfree (?:plan|pack|listing|submission|listings|submissions) (?:is |are )?(?:temporarily )?(?:closed|paused|unavailable)\b|\b(?:reopening|coming) soon\b|暂时关闭|暂停收录|暂未开放|即将开放)", re.I)

MULTI_LEVEL_PUBLIC_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "com.cn", "net.cn", "org.cn",
    "co.jp", "ne.jp", "or.jp", "com.br", "co.kr", "com.tw", "com.hk", "com.sg", "co.in", "co.nz",
    "co.za", "com.mx", "com.tr", "com.ar", "com.my", "com.vn", "co.id", "com.ph", "com.ua", "com.pl",
    "readthedocs.io", "wixsite.com",
    "github.io", "gitlab.io", "netlify.app", "vercel.app", "pages.dev", "workers.dev", "web.app",
    "firebaseapp.com", "notion.site", "webflow.io", "framer.website", "blogspot.com", "wordpress.com",
    "substack.com", "carrd.co", "herokuapp.com", "onrender.com", "fly.dev",
    # RFC-reserved test domains treated as multi-tenant suffixes so a.example.org != b.example.org
    "example.org", "example.com", "example.net", "test.local",
})


def root_domain(host: str | None) -> str:
    """Return registrable root domain (e.g. submit.toolify.ai -> toolify.ai, app.foo.co.uk -> foo.co.uk) while preserving multi-tenant hosts."""
    h = (host or "").lower().strip().rstrip(".").removeprefix("www.")
    if not h or "." not in h:
        return h
    parts = h.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_LEVEL_PUBLIC_SUFFIXES:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return h


def same_domain(host_a: str | None, host_b: str | None) -> bool:
    a = (host_a or "").lower().strip().removeprefix("www.")
    b = (host_b or "").lower().strip().removeprefix("www.")
    if not a or not b:
        return False
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def clean_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        u = urlsplit(raw)
        port = u.port
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not u.hostname or (port is not None and port <= 0):
        return ""
    host = u.hostname.lower()
    netloc = f"{host}:{port}" if port is not None and not ((u.scheme == "http" and port == 80) or (u.scheme == "https" and port == 443)) else host
    kept = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=False) if not k.lower().startswith("utm_") and k.lower() not in TRACKING_EXACT]
    return urlunsplit((u.scheme, netloc, u.path or "/", urlencode(kept, doseq=True), ""))


def _is_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_reserved or addr.is_unspecified)


def assert_public_host(host: str, port: int = 443) -> None:
    """Dual-stack DNS resolution SSRF guard blocking private/loopback/link-local/mapped IPs."""
    clean = (host or "").strip().strip("[]")
    if not clean:
        raise ValueError("Empty hostname")
    if clean.lower() in ("localhost", "localhost.localdomain") or clean.lower().endswith(".local"):
        raise ValueError(f"SSRF blocked local hostname: {clean}")
    try:
        ipaddress.ip_address(clean)
        if not _is_public_ip(clean):
            raise ValueError(f"SSRF blocked non-public IP: {clean}")
        return
    except ValueError as exc:
        if "SSRF blocked" in str(exc):
            raise
    try:
        infos = socket.getaddrinfo(clean, port, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError(f"DNS lookup failed for {clean}: {exc}") from exc
    ips = {info[4][0].split("%")[0] for info in infos}
    if not ips:
        raise ValueError(f"No IP addresses resolved for {clean}")
    for ip in ips:
        if not _is_public_ip(ip):
            raise ValueError(f"SSRF blocked resolved non-public IP {ip} for {clean}")


class _Node:
    __slots__ = ("tag", "a", "parent", "children", "skipped")

    def __init__(self, tag: str, attrs: dict[str, str], parent: "_Node | None") -> None:
        self.tag, self.a, self.parent = tag, attrs, parent
        self.children: list[str] = []
        self.skipped = False

    def text(self, limit: int = 240) -> str:
        return re.sub(r"\s+", " ", " ".join(self.children)).strip()[:limit]

    def ancestors(self) -> list["_Node"]:
        out: list[_Node] = []
        cur = self.parent
        while cur is not None:
            out.append(cur)
            cur = cur.parent
        return out


class _DocParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {}, None)
        self.stack: list[_Node] = [self.root]
        self.nodes: list[_Node] = []
        self.links: list[tuple[str, str]] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        amap = {k.lower(): (v or "") for k, v in attrs}
        style = amap.get("style", "").replace(" ", "").lower()
        hidden = tag in SKIP_TAGS or "hidden" in amap or amap.get("aria-hidden") == "true" or "display:none" in style or "visibility:hidden" in style
        node = _Node(tag, amap, self.stack[-1])
        node.skipped = bool(self.skip or hidden)
        if not node.skipped:
            self.nodes.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)
            if self.skip or hidden:
                self.skip += 1
                node.skipped = True

    def handle_endtag(self, tag: str) -> None:
        i = len(self.stack) - 1
        while i > 0 and self.stack[i].tag != tag:
            i -= 1
        if i <= 0:
            return
        node = self.stack[i]
        if node.tag == "a" and node.a.get("href") and not node.skipped:
            self.links.append((node.a["href"], node.text(160)))
        for popped in self.stack[i:]:
            if popped.skipped:
                self.skip = max(0, self.skip - 1)
        del self.stack[i:]

    def handle_data(self, data: str) -> None:
        if not self.skip and data.strip():
            self.stack[-1].children.append(data)


def _is_aux(node: _Node) -> bool:
    return any(n.tag in AUX_TAGS or AUX_CLASS_RE.search(n.a.get("class", "") + " " + n.a.get("id", "")) for n in (node, *node.ancestors()))


def _access_from(text: str) -> list[str]:
    found: list[str] = []
    for key, pat in (
        ("google", r"(?:sign.?in|log.?in|continue|connect).{0,22}google|google.{0,16}(?:sign.?in|login)"),
        ("email_link", r"(?:magic|sign.?in|login|verification) (?:email )?link|通过邮件链接"),
        ("password", r"\b(?:password|sign.?in with (?:email|password))\b|密码"),
        ("register", r"\b(?:sign.?up|register|create (?:an? )?account)\b|注册"),
        ("guest", r"\b(?:continue as guest|guest submission|no (?:account|login) (?:is )?required)\b|访客提交|无需登录"),
    ):
        if re.search(pat, text, re.I):
            found.append(key)
    return found


def inspect_html(raw_html: str, url: str) -> dict[str, Any]:
    doc = _DocParser()
    doc.feed(raw_html)
    labels_by_id = {n.a["for"]: n.text(160) for n in doc.nodes if n.tag == "label" and n.a.get("for")}
    forms: list[dict[str, Any]] = []
    statements: list[str] = []
    access: set[str] = set()

    for n in doc.nodes:
        if _is_aux(n):
            continue
        if n.tag == "form":
            fields: list[dict[str, Any]] = []
            buttons: list[str] = []
            for child in doc.nodes:
                if n not in child.ancestors():
                    continue
                if child.tag in ("input", "textarea", "select"):
                    ftype = child.a.get("type", "text").lower()
                    if ftype in ("hidden", "submit", "button", "reset", "image"):
                        if ftype == "submit" and child.a.get("value"):
                            buttons.append(child.a["value"][:80])
                        continue
                    label = labels_by_id.get(child.a.get("id", ""), "") or child.a.get("placeholder", "") or child.a.get("aria-label", "") or child.a.get("name", "")
                    fields.append({"tag": child.tag, "type": ftype, "name": child.a.get("name", ""), "label": label[:100]})
                elif child.tag == "button" and child.text(80):
                    buttons.append(child.text(80))
            if fields:
                action = urljoin(url, n.a.get("action") or url)
                field_blob = " ".join(f"{f['name']} {f['label']}" for f in fields)
                has_product = bool(PRODUCT_FIELD_RE.search(field_blob))
                only_contact = not has_product and bool(CONTACT_ONLY_RE.search(field_blob))
                forms.append({"action": clean_url(action) or action, "placeholder_action": bool(PLACEHOLDER_ACTION_RE.search(urlsplit(action).path)), "fields_count": len(fields), "has_product": has_product, "only_contact": only_contact, "buttons": buttons[:4]})
        elif n.tag in ("p", "li", "h1", "h2", "h3", "h4", "span", "div", "button", "a"):
            txt = n.text(260)
            if txt:
                if 6 <= len(txt) <= 260:
                    statements.append(txt)
                access.update(_access_from(txt))

    scored_links: list[tuple[int, str]] = []
    seen_links: set[str] = set()
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    for href, caption in doc.links:
        dest = clean_url(urljoin(url, href))
        if not dest or dest in seen_links or not same_domain(urlsplit(dest).hostname, host):
            continue
        p = urlsplit(dest).path
        if NON_SUBMIT_PATH_RE.search(p):
            continue
        if SUBMIT_PATH_RE.search(p) or SUBMIT_PATH_RE.search(caption):
            seen_links.add(dest)
            score = 0
            if re.search(r"/(?:submit|add[-_]?tool|add[-_]?product|list[-_]?tool)(?:/|$)", p, re.I):
                score += 4
            elif SUBMIT_PATH_RE.search(p):
                score += 2
            if re.search(r"\b(?:submit|add|list).{0,20}(?:ai|tool|product|app|startup)\b", caption, re.I):
                score += 3
            if re.search(r"\bfree\b", caption, re.I):
                score += 1
            scored_links.append((score, dest))
    scored_links.sort(key=lambda pair: (-pair[0], len(pair[1])))
    return {
        "url": url, "forms": forms, "product_forms": [f for f in forms if f["has_product"] and not f["only_contact"]],
        "statements": statements[:250], "submit_links": [u for _, u in scored_links[:8]],
        "access": sorted(access) if access else ["unknown"], "has_captcha_widget": bool(CAPTCHA_HTML_RE.search(raw_html)),
    }


def _match_clause_hard_rule(stmt: str, hard_re: re.Pattern[str]) -> bool:
    for clause in CLAUSE_SPLIT_RE.split(stmt):
        c = clause.strip()
        if c and not NEGATIVE_RE.search(c) and hard_re.search(c):
            return True
    return False


def evaluate_screen(screen: dict[str, Any], *, base: Path = SPD_ROOT) -> tuple[str, str, str]:
    stmts = screen.get("statements") or []
    free_signal = ""
    hard_paid = hard_backlink = hard_nolink = closed = temp_closed = ext_excluded = False
    ext_reg = load_extensions(base)
    ext_free_res = [re.compile(p, re.I) for sc in ext_reg.screening for p in sc.free_patterns]
    ext_excl_res = [re.compile(p, re.I) for sc in ext_reg.screening for p in sc.exclude_patterns]
    for s in stmts:
        if not free_signal and (FREE_SIGNAL_RE.search(s) or any(r.search(s) for r in ext_free_res)):
            free_signal = s[:180]
        if CLOSED_RE.search(s):
            closed = True
        if TEMP_CLOSED_RE.search(s):
            temp_closed = True
        if _match_clause_hard_rule(s, HARD_PAID_RE):
            hard_paid = True
        if _match_clause_hard_rule(s, HARD_BACKLINK_RE):
            hard_backlink = True
        if _match_clause_hard_rule(s, HARD_NOLINK_OR_AFFILIATE_RE):
            hard_nolink = True
        if any(_match_clause_hard_rule(s, r) for r in ext_excl_res):
            ext_excluded = True

    pforms = screen.get("product_forms") or []
    if temp_closed and not hard_paid and not hard_backlink and not hard_nolink:
        return "retry", "Temporary closure or free-plan pause; keep for later recheck", free_signal
    if closed:
        return "exclude", "Submissions closed on directory page", free_signal
    if hard_paid and not free_signal:
        return "exclude", "Paid-only listing requirement detected", free_signal
    if hard_backlink:
        return "exclude", "Mandatory backlink/badge requirement detected", free_signal
    if hard_nolink:
        return "exclude", "Mandatory affiliate, guest-post-only, or no-link listing detected", free_signal
    if ext_excluded:
        return "exclude", "Excluded by Operator Zone screening extension", free_signal
    if pforms and all(f.get("placeholder_action") for f in pforms):
        return "exclude", "Form action is a placeholder endpoint", free_signal
    if pforms and hard_paid and free_signal:
        return "review", "Mixed paid and free signals detected; verify free clickable listing before submit", free_signal
    if pforms and not free_signal:
        return "review", "Product form detected without explicit free submission signal; verify free tier before submit", free_signal
    if pforms:
        return "candidate", "Product submission form verified (free signal)", free_signal
    if screen.get("submit_links"):
        return "review", "Submit link found; requires sub-page check", free_signal
    if screen.get("forms") and all(f.get("only_contact") for f in screen["forms"]):
        return "exclude", "Only generic contact/message form found", free_signal
    return "review", "No explicit product form found in static HTML (may be SPA)", free_signal


async def _stream_fetch_hop_safe(
    client: httpx.AsyncClient,
    url: str,
    *,
    ssrf_check: bool = True,
    max_bytes: int = MAX_HTML_BYTES,
    require_html: bool = True,
) -> tuple[str, str]:
    current = clean_url(url)
    if not current:
        raise ValueError(f"Invalid URL: {url}")
    for _ in range(MAX_REDIRECT_HOPS + 1):
        parsed = urlsplit(current)
        if ssrf_check:
            await asyncio.to_thread(assert_public_host, parsed.hostname or "", parsed.port or (443 if parsed.scheme == "https" else 80))
        async with client.stream("GET", current) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    raise httpx.HTTPStatusError("Redirect missing Location", request=resp.request, response=resp)
                nxt = clean_url(urljoin(current, loc))
                if not nxt:
                    raise ValueError(f"Invalid redirect target: {loc}")
                current = nxt
                continue
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").lower()
            if require_html and ctype and "html" not in ctype and "xml" not in ctype:
                raise ValueError(f"Non-HTML content-type: {ctype[:60]}")
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                if len(buf) + len(chunk) >= max_bytes:
                    buf.extend(chunk[: max_bytes - len(buf)])
                    break
                buf.extend(chunk)
            return current, buf.decode(resp.encoding or "utf-8", errors="replace")
    raise ValueError(f"Too many redirects (>{MAX_REDIRECT_HOPS})")


async def probe_one(client: httpx.AsyncClient, domain: str, *, hint_url: str = "", ssrf_check: bool = True) -> dict[str, Any]:
    dom = domain.lower().strip().removeprefix("www.")
    candidates = []
    if hint_url and clean_url(hint_url):
        candidates.append(clean_url(hint_url))
    candidates.extend([f"https://{dom}/submit", f"https://{dom}/"])
    tried: set[str] = set()
    best_screen: dict[str, Any] | None = None
    best_url = candidates[0]
    try:
        for url in candidates:
            if url in tried:
                continue
            tried.add(url)
            try:
                final_url, body = await _stream_fetch_hop_safe(client, url, ssrf_check=ssrf_check, require_html=True)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (404, 410):
                    continue
                raise
            screen = inspect_html(body, final_url)
            decision, reason, free_sig = evaluate_screen(screen)
            best_screen, best_url = screen, final_url
            if decision in ("candidate", "exclude"):
                return {"domain": dom, "entry_url": final_url, "resolved_url": final_url, "decision": decision, "reason": reason, "access": screen["access"], "free_signal": free_sig, "transient": False, "probe_ok": True}
            for sub_link in screen["submit_links"][:2]:
                if sub_link not in tried:
                    tried.add(sub_link)
                    try:
                        s_url, s_body = await _stream_fetch_hop_safe(client, sub_link, ssrf_check=ssrf_check, require_html=True)
                        s_screen = inspect_html(s_body, s_url)
                        s_dec, s_reason, s_free = evaluate_screen(s_screen)
                        if s_dec in ("candidate", "exclude"):
                            return {"domain": dom, "entry_url": s_url, "resolved_url": s_url, "decision": s_dec, "reason": s_reason, "access": s_screen["access"], "free_signal": s_free or free_sig, "transient": False, "probe_ok": True}
                    except Exception:
                        continue
        if best_screen is None:
            return {"domain": dom, "entry_url": hint_url or f"https://{dom}/", "resolved_url": "", "decision": "unavailable", "reason": "No reachable submit or home page", "access": ["unknown"], "free_signal": "", "transient": False, "probe_ok": True}
        dec, reason, free_sig = evaluate_screen(best_screen)
        return {"domain": dom, "entry_url": best_url, "resolved_url": best_url, "decision": dec, "reason": reason, "access": best_screen["access"], "free_signal": free_sig, "transient": False, "probe_ok": True}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (429, 500, 502, 503, 504):
            return {"domain": dom, "entry_url": hint_url or f"https://{dom}/", "resolved_url": "", "decision": "retry", "reason": f"Transient HTTP {exc.response.status_code}", "access": ["unknown"], "free_signal": "", "transient": True, "probe_ok": False}
        return {"domain": dom, "entry_url": hint_url or f"https://{dom}/", "resolved_url": "", "decision": "review", "reason": f"HTTPStatusError: {exc.response.status_code}", "access": ["unknown"], "free_signal": "", "transient": False, "probe_ok": False}
    except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
        return {"domain": dom, "entry_url": hint_url or f"https://{dom}/", "resolved_url": "", "decision": "retry", "reason": f"Transient network error: {type(exc).__name__}", "access": ["unknown"], "free_signal": "", "transient": True, "probe_ok": False}
    except Exception as exc:
        return {"domain": dom, "entry_url": hint_url or f"https://{dom}/", "resolved_url": "", "decision": "review", "reason": f"{type(exc).__name__}: {str(exc)[:100]}", "access": ["unknown"], "free_signal": "", "transient": False, "probe_ok": False}


async def probe_many(
    targets: Sequence[tuple[str, str]],
    *,
    concurrency: int = 32,
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    ssrf_check: bool = True,
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(max(1, min(128, concurrency)))
    limits = httpx.Limits(max_connections=max(16, concurrency), max_keepalive_connections=max(8, concurrency // 2))
    kwargs: dict[str, Any] = {"headers": {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, "timeout": httpx.Timeout(12.0, connect=8.0), "follow_redirects": False, "limits": limits, "trust_env": False}
    if transport is not None:
        kwargs["transport"] = transport
    else:
        kwargs["http2"] = True
        if proxy:
            kwargs["proxy"] = proxy
    async with httpx.AsyncClient(**kwargs) as client:
        async def _bounded(d: str, h: str) -> dict[str, Any]:
            async with sem:
                return await probe_one(client, d, hint_url=h, ssrf_check=ssrf_check)
        return list(await asyncio.gather(*(_bounded(d, h) for d, h in targets)))


_XLSX_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


def _xlsx_col_index(cell_ref: str) -> int:
    col = 0
    for ch in cell_ref:
        if "A" <= ch <= "Z":
            col = col * 26 + (ord(ch) - ord("A") + 1)
        elif "a" <= ch <= "z":
            col = col * 26 + (ord(ch) - ord("a") + 1)
        else:
            break
    return max(0, col - 1)


def _iter_xlsx_rows(path: Path) -> list[tuple[str, int, dict[str, str]]]:
    """Read all worksheets of a standard .xlsx file using Python stdlib only (no openpyxl required; P0-04)."""
    out: list[tuple[str, int, dict[str, str]]] = []
    with zipfile.ZipFile(path, "r") as zf:
        total_uncomp = sum(info.file_size for info in zf.infolist())
        if total_uncomp > _XLSX_MAX_UNCOMPRESSED_BYTES:
            raise ValueError(f"XLSX uncompressed size {total_uncomp} exceeds safety limit")
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sroot.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"))
        sheet_names = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        for sname in sheet_names:
            root = ET.fromstring(zf.read(sname))
            raw_rows: list[tuple[int, list[str]]] = []
            for r_idx, row_el in enumerate(root.iter(), start=1):
                if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                    continue
                row_num = int(row_el.attrib.get("r") or r_idx)
                cells: dict[int, str] = {}
                for c_el in row_el:
                    if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                        continue
                    idx = _xlsx_col_index(c_el.attrib.get("r", "")) if c_el.attrib.get("r") else len(cells)
                    ctype = c_el.attrib.get("t", "")
                    val = ""
                    if ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c_el.iter() if t.tag.endswith("}t") or t.tag == "t")
                    else:
                        v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                        raw_v = (v_el.text or "").strip() if v_el is not None else ""
                        if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared):
                            val = shared[int(raw_v)]
                        else:
                            val = raw_v
                    cells[idx] = val.strip()
                if any(cells.values()):
                    width = max(cells) + 1
                    raw_rows.append((row_num, [cells.get(i, "") for i in range(width)]))
            if not raw_rows:
                continue
            headers = [h.strip() for h in raw_rows[0][1]]
            has_named_header = any(h.lower() in {"domain", "url", "website", "root domain", "source url", "entry", "站点", "域名", "网址"} for h in headers)
            start_at = 1 if has_named_header else 0
            for row_num, vals in raw_rows[start_at:]:
                if has_named_header:
                    rec = {headers[i]: (vals[i] if i < len(vals) else "") for i in range(len(headers)) if headers[i]}
                else:
                    rec = {f"col{i}": v for i, v in enumerate(vals) if v}
                out.append((Path(sname).stem, row_num, rec))
    return out


def _extract_row_url(row: dict[str, str]) -> str:
    for key in ("url", "URL", "entry", "Website", "website", "domain", "Domain", "Root domain", "Source url", "站点", "域名", "网址"):
        val = (row.get(key) or "").strip()
        if val:
            return val
    for v in row.values():
        s = (v or "").strip()
        if re.match(r"^(?:https?://)?[a-z0-9][a-z0-9.-]+\.[a-z]{2,}(?:/.*)?$", s, re.I):
            return s
    return ""


def import_csv_candidates(ledger: Ledger, csv_rel_path: str, *, base: Path = SPD_ROOT) -> dict[str, Any]:
    """Import generic/Semrush CSV, TSV, or multi-sheet XLSX candidate tables preserving provenance in source_meta (P0-04/BP-03)."""
    path = resolve_inside(csv_rel_path, base=base)
    if not path.is_file():
        raise FileNotFoundError(f"Candidate file not found: {csv_rel_path}")
    added = skipped = 0
    rel = to_rel_posix(path, base=base)
    ext_excludes = {root_domain(h) for s in load_extensions(base).sources for h in s.exclude_hosts}
    if path.suffix.lower() == ".xlsx":
        records = _iter_xlsx_rows(path)
    else:
        records = []
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row_no, row in enumerate(csv.DictReader(fh), start=2):
                records.append(("csv", row_no, row))
    for sheet, row_no, row in records:
        raw_url = _extract_row_url(row)
        if not raw_url:
            skipped += 1; continue
        url = clean_url(raw_url if "://" in raw_url else f"https://{raw_url}/")
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        rdom = root_domain(host)
        if not host or "." not in host or host in EXCLUDE_HOSTS or rdom in EXCLUDE_HOSTS or rdom in ext_excludes:
            skipped += 1; continue
        raw_cats = (row.get("categories") or row.get("category") or row.get("Categories") or "").strip()
        cats = [c.strip() for c in re.split(r"[,，;/|]+", raw_cats) if c.strip()] if raw_cats else None
        meta: dict[str, Any] = {"kind": "xlsx_import" if path.suffix.lower() == ".xlsx" else "csv_import", "file": rel, "sheet": sheet, "row_no": row_no, "root_domain": rdom}
        ascore = (row.get("AS") or row.get("AScore") or row.get("Authority Score") or "").strip()
        if ascore:
            meta["authority_score"] = ascore
        ledger.upsert_site(host, entry_url=url, decision="review", reason="imported_unprobed", categories=cats, source_meta=meta)
        added += 1
    return {"imported": added, "skipped": skipped, "source": rel}


def import_history_csv(ledger: Ledger, brand: str, csv_rel_path: str, *, base: Path = SPD_ROOT) -> dict[str, Any]:
    """Import legacy submitted-domain history from CSV or multi-sheet XLSX (with root-domain normalization) into history_domains (P0-04)."""
    path = resolve_inside(csv_rel_path, base=base)
    if not path.is_file():
        raise FileNotFoundError(f"History file not found: {csv_rel_path}")
    added = skipped = skipped_other_brand = skipped_status = 0
    rel = to_rel_posix(path, base=base)
    if path.suffix.lower() == ".xlsx":
        records = _iter_xlsx_rows(path)
    else:
        records = []
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row_no, row in enumerate(csv.DictReader(fh), start=2):
                records.append(("csv", row_no, row))
    for _sheet, _row_no, row in records:
        row_brand = _first_row_value(row, ("brand", "Brand", "brand_name", "Brand Name", "品牌"))
        if row_brand and brand.strip() and row_brand.strip().casefold() != brand.strip().casefold():
            skipped_other_brand += 1; continue
        row_status = _first_row_value(row, ("status", "Status", "状态"))
        if row_status and _HISTORY_SKIP_STATUS_RE.match(row_status.strip()):
            skipped_status += 1; continue
        raw_url = _extract_row_url(row)
        if not raw_url:
            skipped += 1; continue
        url = clean_url(raw_url if "://" in raw_url else f"https://{raw_url}/")
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        if not host or "." not in host:
            skipped += 1; continue
        ledger.add_history(brand, host, route=url, source_relpath=rel)
        rdom = root_domain(host)
        if rdom and rdom != host:
            ledger.add_history(brand, rdom, route=url, source_relpath=rel)
        added += 1
    return {"brand": brand, "imported_history": added, "skipped": skipped, "skipped_other_brand": skipped_other_brand, "skipped_status": skipped_status, "source": rel}


_HISTORY_SKIP_STATUS_RE = re.compile(r"(?i)^(?:not attempted|not started|candidate|queued|尚未开始|未尝试|候选|待处理|待开始)$")


def _first_row_value(row: dict[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return ""


def extension_source_settings(base: Path = SPD_ROOT) -> dict[str, Any]:
    """Collect Operator Zone source extension queries, curated list URLs, and excluded hosts."""
    reg = load_extensions(base)
    queries: list[str] = []
    curated_html: dict[str, str] = {}
    exclude_hosts: set[str] = set()
    for src in reg.sources:
        queries.extend(q.strip() for q in src.queries if str(q).strip())
        curated_html.update({str(k): str(v) for k, v in src.curated_html.items() if str(k).strip() and str(v).strip()})
        exclude_hosts.update(str(h).strip() for h in src.exclude_hosts if str(h).strip())
    return {"queries": list(dict.fromkeys(queries)), "curated_html": curated_html, "exclude_hosts": exclude_hosts}


def import_history_workspace(ledger: Ledger, brand: str, dir_rel_path: str, *, base: Path = SPD_ROOT) -> dict[str, Any]:
    """Scan a relative legacy workspace directory (.csv/.xlsx/.md) to inherit historical submitted domains for a brand (P0-04)."""
    root = resolve_inside(dir_rel_path, base=base)
    if not root.is_dir():
        raise FileNotFoundError(f"History directory not found: {dir_rel_path}")
    total_added = 0
    files_scanned = 0
    for f in sorted(root.rglob("*")):
        if f.is_symlink() or not f.is_file():
            continue
        suf = f.suffix.lower()
        rel = to_rel_posix(f, base=base)
        if suf in (".csv", ".xlsx"):
            res = import_history_csv(ledger, brand, rel, base=base)
            total_added += int(res["imported_history"])
            files_scanned += 1
        elif suf == ".md":
            txt = f.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r"https?://([a-z0-9][a-z0-9.-]+\.[a-z]{2,})", txt, re.I):
                host = m.group(1).lower().removeprefix("www.")
                if host in EXCLUDE_HOSTS:
                    continue
                ledger.add_history(brand, host, route=m.group(0), source_relpath=rel)
                rdom = root_domain(host)
                if rdom and rdom != host:
                    ledger.add_history(brand, rdom, route=m.group(0), source_relpath=rel)
                total_added += 1
            files_scanned += 1
    return {"brand": brand, "files_scanned": files_scanned, "imported_history": total_added, "source": to_rel_posix(root, base=base)}


def parse_freeai_table(markdown_text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in markdown_text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        links = re.findall(r"\[([^\]]*)\]\(([^)]+)\)", cells[1])
        subs = re.findall(r"\[([^\]]*)\]\(([^)]+)\)", cells[2])
        if not links:
            continue
        site = clean_url(links[0][1])
        if not site:
            continue
        hint = clean_url(subs[0][1]) if subs else ""
        host = (urlsplit(site).hostname or "").removeprefix("www.")
        if host and "." in host and host not in EXCLUDE_HOSTS:
            rows.append({"domain": host, "entry_url": hint if (hint and same_domain(urlsplit(hint).hostname, host)) else site})
    return rows


def parse_bestof_markdown(markdown_text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for line in markdown_text.splitlines():
        if not line.startswith("- "):
            continue
        m = re.search(r"\[([^\]]+)\]\(([^)]+)\)", line)
        if not m:
            continue
        site = clean_url(m.group(2))
        host = (urlsplit(site).hostname or "").removeprefix("www.")
        if host and "." in host and host not in EXCLUDE_HOSTS:
            rows.append({"domain": host, "entry_url": site})
    return rows


def parse_curated_html(raw_html: str, list_url: str) -> list[dict[str, str]]:
    list_host = (urlsplit(list_url).hostname or "").removeprefix("www.")
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw_href in re.findall(r"""<a[^>]+href=["'](https?://[^"']+)["']""", raw_html, re.I):
        u = clean_url(html_lib.unescape(raw_href))
        host = (urlsplit(u).hostname or "").removeprefix("www.")
        if not host or "." not in host or host == list_host or host in EXCLUDE_HOSTS or host in seen or re.search(r"\.(?:css|js|png|jpe?g|svg|webp|ico)$", urlsplit(u).path, re.I):
            continue
        seen.add(host)
        rows.append({"domain": host, "entry_url": u})
    return rows


async def harvest_curated_lists(
    *,
    batch_id: str = "recon",
    proxy: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    ssrf_check: bool = True,
    base: Path = SPD_ROOT,
) -> list[dict[str, str]]:
    """Fetch curated lists with per-hop SSRF (never silently bypassed), streaming caps, and error logging (P1-04/P2-R2-06)."""
    lists_probe = resolve_evidence_path(batch_id or "recon", "lists", "probe.tmp", base=base)
    lists_probe.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    kwargs: dict[str, Any] = {"headers": {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, "timeout": httpx.Timeout(20.0), "follow_redirects": False, "trust_env": False}
    if transport is not None:
        kwargs["transport"] = transport
    else:
        kwargs["http2"] = True
        if proxy:
            kwargs["proxy"] = proxy
    collected: list[dict[str, str]] = []
    seen: set[str] = set()
    async with httpx.AsyncClient(**kwargs) as client:
        async def _fetch_md(key: str, kind: str, url: str) -> None:
            try:
                _, body = await _stream_fetch_hop_safe(client, url, ssrf_check=ssrf_check, require_html=False)
                if len(body) < 50:
                    return
                out_file = resolve_evidence_path(batch_id or "recon", "lists", f"{kind}.md", base=base)
                out_file.write_text(body, encoding="utf-8")
                rel = to_rel_posix(out_file, base=base)
                for row in (parse_freeai_table(body) if kind == "freeai" else parse_bestof_markdown(body)):
                    if row["domain"] not in seen:
                        seen.add(row["domain"])
                        collected.append({**row, "query": f"curated:{key}", "evidence_rel": rel})
            except Exception as exc:
                append_local_log("recon_errors", {"op": "harvest_md", "key": key, "error": str(exc)[:160]}, base=base)

        async def _fetch_html(key: str, url: str) -> None:
            try:
                _, body = await _stream_fetch_hop_safe(client, url, ssrf_check=ssrf_check, require_html=True)
                if len(body) < 200:
                    return
                slug = hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
                gz_path = resolve_evidence_path(batch_id or "recon", "lists", f"list-{slug}.html.gz", base=base)
                with gzip.open(gz_path, "wt", encoding="utf-8") as gz:
                    gz.write(body)
                rel = to_rel_posix(gz_path, base=base)
                for row in parse_curated_html(body, url):
                    if row["domain"] not in seen:
                        seen.add(row["domain"])
                        collected.append({**row, "query": f"curated:{key}", "evidence_rel": rel})
            except Exception as exc:
                append_local_log("recon_errors", {"op": "harvest_html", "key": key, "error": str(exc)[:160]}, base=base)

        ext_html = {f"ext:{k}": v for k, v in extension_source_settings(base)["curated_html"].items()}
        html_lists = {**CURATED_HTML_LISTS, **ext_html}
        await asyncio.gather(*(_fetch_md(k, kind, u) for k, (kind, u) in CURATED_MARKDOWN_LISTS.items()), *(_fetch_html(k, u) for k, u in html_lists.items()))
    return collected


async def search_brave_async(queries: Sequence[str], *, batch_id: str, proxy: str | None = None, base: Path = SPD_ROOT) -> list[dict[str, str]]:
    probe_path = resolve_evidence_path(batch_id or "recon", "websearch", "probe.tmp", base=base)
    probe_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    kwargs: dict[str, Any] = {"headers": {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, "timeout": httpx.Timeout(20.0), "follow_redirects": False, "http2": True, "trust_env": False}
    if proxy:
        kwargs["proxy"] = proxy
    collected: list[dict[str, str]] = []
    seen_hosts: set[str] = set()
    async with httpx.AsyncClient(**kwargs) as client:
        for q in queries:
            try:
                _, body = await _stream_fetch_hop_safe(client, f"https://search.brave.com/search?q={quote_plus(q)}&source=web", ssrf_check=True, require_html=True)
            except Exception as exc:
                append_local_log("recon_errors", {"op": "search_brave", "query": q[:80], "error": str(exc)[:160]}, base=base)
                continue
            slug = hashlib.sha256(q.encode("utf-8")).hexdigest()[:10]
            gz_path = resolve_evidence_path(batch_id or "recon", "websearch", f"brave-{slug}.html.gz", base=base)
            with gzip.open(gz_path, "wt", encoding="utf-8") as gz:
                gz.write(body)
            rel = to_rel_posix(gz_path, base=base)
            for raw_href in re.findall(r"""href=["'](https?://[^"']+)["']""", body):
                u = clean_url(html_lib.unescape(raw_href))
                host = (urlsplit(u).hostname or "").removeprefix("www.")
                if not host or "." not in host or host in EXCLUDE_HOSTS or host in seen_hosts:
                    continue
                seen_hosts.add(host)
                collected.append({"domain": host, "entry_url": u, "query": q, "evidence_rel": rel})
    return collected


def run_recon(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd recon", description="Discover, import, and async-probe directory sites.")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_s = sub.add_parser("search", help="Search public web & curated lists and save candidates into SQLite.")
    p_s.add_argument("--batch", default="recon")
    p_s.add_argument("--query", action="append", default=[])
    p_s.add_argument("--curated", action="store_true")
    p_s.add_argument("--curated-only", action="store_true")
    p_s.add_argument("--env", default=None)
    p_i = sub.add_parser("import", help="Import custom or Semrush CSV/XLSX candidates (relative path only).")
    p_i.add_argument("--csv", "--file", dest="csv", required=True)
    p_i.add_argument("--env", default=None)
    p_h = sub.add_parser("import-history", help="Import legacy submitted-domain history CSV/XLSX or workspace dir for one brand.")
    p_h.add_argument("--brand", required=True)
    p_h.add_argument("--csv", "--file", dest="csv", default=None)
    p_h.add_argument("--dir", dest="hist_dir", default=None)
    p_h.add_argument("--env", default=None)
    p_p = sub.add_parser("probe", help="Asynchronously probe unverified/retry sites in SQLite.")
    p_p.add_argument("--limit", type=int, default=60)
    p_p.add_argument("--concurrency", type=int, default=32)
    p_p.add_argument("--env", default=None)
    p_st = sub.add_parser("status", help="Read-only counts of sites by screening decision.")
    p_st.add_argument("--env", default=None)
    args = parser.parse_args(list(argv))
    try:
        env = load_env(args.env, base=base, strict_permissions=True)
        redactor = SecretRedactor.from_env(env)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    if args.subcmd == "status":
        try:
            ro = Ledger(env.global_.paths.db_file, base=base, readonly=True, redactor=redactor)
            counts: dict[str, int] = {}
            for s in ro.list_sites(limit=5000):
                counts[s["decision"]] = counts.get(s["decision"], 0) + 1
            print(json.dumps({"ok": True, "sites_by_decision": counts, "total": sum(counts.values())}, ensure_ascii=False, indent=2))
            return 0
        except FileNotFoundError:
            print(json.dumps({"ok": True, "sites_by_decision": {}, "total": 0}, ensure_ascii=False, indent=2))
            return 0

    ledger = Ledger(env.global_.paths.db_file, base=base, redactor=redactor)
    proxy = detect_proxy(env.global_.proxy)
    if args.subcmd == "import":
        try:
            res = import_csv_candidates(ledger, args.csv, base=base)
            print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
    if args.subcmd == "import-history":
        try:
            if args.hist_dir:
                res = import_history_workspace(ledger, args.brand, args.hist_dir, base=base)
            elif args.csv:
                res = import_history_csv(ledger, args.brand, args.csv, base=base)
            else:
                raise ValueError("Pass --file/--csv or --dir for import-history")
            print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
    if args.subcmd == "search":
        found: list[dict[str, str]] = []
        ext_sources = extension_source_settings(base)
        if args.curated or args.curated_only:
            found.extend(asyncio.run(harvest_curated_lists(batch_id=args.batch, proxy=proxy, base=base)))
        # --curated-only skips Brave completely even if --query was passed; --curated runs BOTH curated + Brave (matching references/recon.md)
        default_queries = list(dict.fromkeys([*DEFAULT_SEARCH_QUERIES, *ext_sources["queries"]]))
        queries = [] if args.curated_only else (args.query or default_queries)
        if queries:
            found.extend(asyncio.run(search_brave_async(queries, batch_id=args.batch, proxy=proxy, base=base)))
        ext_excludes = {root_domain(h) for h in ext_sources["exclude_hosts"]}
        for item in found:
            if root_domain(item["domain"]) in ext_excludes:
                continue
            ledger.upsert_site(item["domain"], entry_url=item["entry_url"], decision="review", reason="discovered_unprobed", source_meta={"query": item["query"], "evidence": item["evidence_rel"]})
        print(json.dumps({"ok": True, "discovered": len(found)}, ensure_ascii=False, indent=2))
        return 0

    now_str = datetime.now().astimezone().isoformat(timespec="seconds")
    all_sites = ledger.list_sites(limit=max(args.limit * 3, 500))
    sites = [
        s for s in all_sites
        if s["decision"] == "review" or (s["decision"] == "retry" and (not s.get("next_retry_at") or str(s["next_retry_at"]) <= now_str))
    ][: args.limit]
    if not sites:
        print(json.dumps({"ok": True, "probed": 0, "message": "No review/retry sites pending probe."}, ensure_ascii=False))
        return 0
    prior_by_dom = {s["domain"]: s for s in sites}
    results = asyncio.run(probe_many([(s["domain"], s["entry_url"]) for s in sites], concurrency=args.concurrency, proxy=proxy))
    summary: dict[str, int] = {}
    for res in results:
        prev = prior_by_dom.get(res["domain"]) or {}
        attempts = int(prev.get("retry_attempts") or 0)
        next_at = ""
        dec = res["decision"]
        if dec == "retry":
            attempts += 1
            if attempts >= 4:
                dec = "unavailable"
            else:
                next_at = (datetime.now().astimezone() + timedelta(minutes=10 * (2 ** (attempts - 1)))).isoformat(timespec="seconds")
        ledger.upsert_site(res["domain"], entry_url=res["entry_url"], resolved_url=res["resolved_url"], decision=dec, reason=res["reason"], access=res["access"], free_signal=res["free_signal"], retry_attempts=attempts, next_retry_at=next_at, source_meta={"probe_ok": res["probe_ok"]})
        summary[dec] = summary.get(dec, 0) + 1
    print(json.dumps({"ok": True, "probed": len(results), "decisions": summary}, ensure_ascii=False, indent=2))
    return 0


__all__ = [
    "CURATED_HTML_LISTS",
    "CURATED_MARKDOWN_LISTS",
    "DEFAULT_SEARCH_QUERIES",
    "assert_public_host",
    "clean_url",
    "evaluate_screen",
    "harvest_curated_lists",
    "import_csv_candidates",
    "import_history_csv",
    "import_history_workspace",
    "inspect_html",
    "parse_bestof_markdown",
    "parse_curated_html",
    "parse_freeai_table",
    "probe_many",
    "probe_one",
    "root_domain",
    "run_recon",
    "same_domain",
    "search_brave_async",
]

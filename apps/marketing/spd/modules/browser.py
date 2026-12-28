"""Per-brand Playwright/CDP browser session over short-path UDS RPC with complete pre-fill safety & parity."""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import socket
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from .bitbrowser import BitBrowserClient
from .config import BrandConfig, EnvConfig, SecretRedactor, load_env, normalize_secret_placeholder, resolve_secret_placeholder
from .extensions import execute_declarative_playbook, load_extensions
from .ledger import (
    AGENT_REPORTABLE_STATUSES,
    ExecutionNotAuthorizedError,
    Ledger,
    POSITIVE_STATUSES,
    StateTransitionError,
    batch_stage,
    form_shape,
    now_iso,
)
from .paths import SPD_ROOT, append_local_log, resolve_evidence_path, session_socket_path, to_rel_posix, validate_upload_path
from .receipt import NEGATION_RE, ReceiptObserver, build_request_matcher, safe_url, url_matches_target
from .recon import CLAUSE_SPLIT_RE, HARD_BACKLINK_RE, HARD_NOLINK_OR_AFFILIATE_RE, NEGATIVE_RE, assert_public_host, clean_url, evaluate_screen, inspect_html, same_domain
from .verification import brand_verification_authorized, encountered_patch, verification_metrics_patch

PLACEHOLDER_ACTION_RE = re.compile(r"(?i)(?:^|/)(?:placeholder|your[-_]?form[-_]?id|replace[-_]?me|example[-_]?form)(?:/|$)")
URL_FIELD_RE = re.compile(r"(?i)(?:\b(?:website|web\s*site|homepage|home\s*page|url)\b|websiteurl|toolurl|producturl|siteurl|homepageurl)")
AUX_URL_FIELD_RE = re.compile(r"(?i)\b(?:logo|icon|image|img|screenshot|thumbnail|avatar|demo|video|social|twitter|github|linkedin|facebook|instagram|youtube|favicon|banner|cover)\b")
TARGET_URL_FIELD_RE = re.compile(r"(?i)(?:\b(?:website|web\s*site|homepage|home\s*page)\b|websiteurl|toolurl|producturl|siteurl|homepageurl|\b(?:tool|product|company|site|official)\s*url\b)")
NON_URL_TEXT_FIELD_RE = re.compile(r"(?i)\b(?:name|title|description|summary|tagline|category|categories|owner|email|contact|phone|industry|type|language|platform|status|role|company)\b")
JAVASCRIPT_HANDLER_ACTION_RE = re.compile(r"(?i)^javascript:\s*(?:throw\s+new\s+Error\(\s*['\"][^'\"]{0,200}['\"]\s*\)|void\s*\(?\s*0\s*\)?|;?)\s*;?$")
FEE_CHECK_RE = re.compile(r"(?i)\b(?:(?:submission|listing|review)\s+fee\s*(?:is|required|of|:|\$)|pay(?:ment)? required|payment is required|proceed to checkout|pay to (?:submit|list)|paid submission only)\b|(?:提交|收录|审核)(?:需要付费|费用为|收费|须付款)")
BACKEND_FRESH_STATUS_RE = re.compile(r"(?i)\b(?:submitted|pending|in review|under review|awaiting approval|review queue|queued)\b|已提交|待审核|审核中")
BACKEND_HISTORICAL_STATUS_RE = re.compile(r"(?i)\b(?:approved|published|live)\b|已收录|已上线")
BACKEND_REJECT_RE = re.compile(r"(?i)\b(?:rejected|declined|cancelled|canceled|denied|removed|deleted)\b|已拒绝|已取消|未通过")
FORM_DEST_JS = "e => { const fa = e.getAttribute && e.getAttribute('formaction'); if (fa) return e.formAction || location.href; const f = e.form || (e.closest && e.closest('form')); if (!f) return location.href; const raw = f.getAttribute('action'); return raw ? new URL(raw, location.href).href : location.href; }"
COMPACT_FORM_JS = r"""(args) => {
  const scopeSel = typeof args === 'string' ? args : (args && args.scope) || 'form';
  const snapId = (args && args.snapshotId) || '';
  for (const old of document.querySelectorAll('[data-spd-ref],[data-spd-snap]')) {
    old.removeAttribute('data-spd-ref');
    old.removeAttribute('data-spd-snap');
  }
  const root = (scopeSel && document.querySelector(scopeSel)) || document.querySelector('main form') || document.querySelector('form') || document.body;
  if (!root) return [];
  const vis = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none';
  const out = [];
  let refIdx = 0;
  for (const el of root.querySelectorAll('input,textarea,select,button,[role="combobox"],[contenteditable="true"]')) {
    if (!vis(el)) continue;
    const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || (tag === 'input' ? 'text' : tag)).toLowerCase();
    if (type === 'hidden') continue;
    refIdx += 1;
    el.setAttribute('data-spd-ref', String(refIdx));
    if (snapId) el.setAttribute('data-spd-snap', snapId);
    const id = el.id || '', name = el.getAttribute('name') || '';
    const lbl = (id && document.querySelector(`label[for="${CSS.escape(id)}"]`)?.innerText) || el.closest('label')?.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.innerText || '';
    const sel = id ? `#${CSS.escape(id)}` : (name ? `${tag}[name="${name.replace(/"/g, '\\"')}"]` : `[data-spd-ref="${refIdx}"]`);
    const item = {ref_id: refIdx, tag, type, selector: sel, label: (lbl || '').trim().replace(/\s+/g, ' ').slice(0, 90), required: !!el.required};
    if (tag === 'select') { const opts = [...el.options].map(o => o.text.trim()).filter(Boolean); item.options_count = opts.length; item.options_preview = opts.slice(0, 5); }
    if (el.maxLength && el.maxLength > 0) item.max_length = el.maxLength;
    out.push(item); if (out.length >= 60) break;
  }
  return out;
}"""
STEP_DENY_RE = re.compile(
    r"(?i)(?:\b(?:pay|payment|checkout|purchase|buy|subscribe|upgrade|billing|credit\s*card|order|donate|logout|delete|remove|unsubscribe|revoke|disconnect|send\s+(?:email|message)|submit|publish|launch|finish|confirm\s+submission)\b|支付|付款|购买|订阅|升级|结账|注销|删除|退订|提交|发布|发送)"
)
UNSAFE_NAV_PATH_RE = re.compile(r"(?i)/(?:logout|login|signin|sign-in|signup|register|api/auth|oauth|unsubscribe|delete|checkout|cart|payment)(?:/|$|\?)")
OAUTH_CONTINUE_RE = re.compile(r"^(?:continue|allow|confirm|yes,?\s*(?:i'?m in|continue)|accept|approve|grant access|i agree|ok|继续|允许|确认|授权|同意)$", re.I)
AUTH_LOGIN_PATH_RE = re.compile(r"(?i)(?:^|/)(?:login|signin|sign-in|log-in|sign_in)(?:/|$)")
AUTH_REGISTER_PATH_RE = re.compile(r"(?i)(?:^|/)(?:register|signup|sign-up|sign_up|join)(?:/|$)")
AUTH_VERIFY_PATH_RE = re.compile(r"(?i)(?:^|/)(?:verify|verification|confirm|confirmation|activate|activation|magic|magic-link|email-verify|email-verification|validate-email)(?:/|$)")
AUTH_BLOCK_PATH_RE = re.compile(r"(?i)(?:^|/)(?:logout|delete|checkout|cart|payment|unsubscribe|api/auth|oauth)(?:/|$)")
AUTH_SECRET_PLACEHOLDERS = frozenset({"@secret:login_email", "@secret:business_email", "@secret:register_password", "@secret:password_options.0", "@secret:password_options.1", "@secret:password_options.2"})
AUTH_SUBMIT_DENY_RE = re.compile(r"(?i)\b(?:logout|log\s*out|sign\s*out|delete|remove|pay|payment|checkout|purchase|buy|unsubscribe|revoke|disconnect)\b|注销|删除|支付|付款|购买|退订")
AUTH_ERROR_RE = re.compile(r"(?i)(?:invalid (?:email|password|credentials?|login)|incorrect (?:email|password)|wrong password|user not found|account not found|password is required|already (?:registered|in use)|email (?:already )?(?:registered|in use)|请输入(?:正确|有效)|密码错误|账号不存在|已注册)")
AUTH_EMAIL_PENDING_RE = re.compile(r"(?i)(?:check your (?:email|inbox)|verify your email|confirmation (?:email|link)|verification email|activate your account|确认邮件|验证邮件|请查收邮件)")
AUTH_SUCCESS_RE = re.compile(r"(?i)\b(?:sign\s*out|log\s*out|logout|my account|dashboard|account settings|profile|welcome,)\b|退出登录|我的账号|个人中心")
AUTH_LINKS_JS = r"""() => [...document.querySelectorAll('a[href]')].map(a => ({
  url: a.href || '',
  label: (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().replace(/\s+/g, ' ').slice(0, 80)
})).filter(x => x.url).slice(0, 120)"""
MAX_RPC_RESULT_BYTES = 24 * 1024
REF_TOKEN_RE = re.compile(r"^@ref:(\d+)$")


def _has_unnegated_clause(text: str, pattern: re.Pattern[str]) -> bool:
    for clause in CLAUSE_SPLIT_RE.split(str(text or "")):
        part = clause.strip()
        if part and not NEGATIVE_RE.search(part) and pattern.search(part):
            return True
    return False


def _auth_path_kind(path: str) -> str:
    raw = str(path or "")
    if AUTH_BLOCK_PATH_RE.search(raw):
        return ""
    if AUTH_REGISTER_PATH_RE.search(raw):
        return "register"
    if AUTH_LOGIN_PATH_RE.search(raw):
        return "login"
    if AUTH_VERIFY_PATH_RE.search(raw):
        return "verify"
    return ""
FIELD_META_JS = r"""e => {
  const id = e.id || '';
  const lblEl = id ? document.querySelector(`label[for="${CSS.escape(id)}"]`) : null;
  const label = (lblEl?.innerText || e.closest?.('label')?.innerText || '').trim();
  return {
    tag: e.tagName,
    type: (e.type || '').toLowerCase(),
    id: id.toLowerCase(),
    name: (e.name || '').toLowerCase(),
    placeholder: (e.getAttribute?.('placeholder') || '').toLowerCase(),
    aria_label: (e.getAttribute?.('aria-label') || '').toLowerCase(),
    label: label.toLowerCase(),
    role: (e.getAttribute?.('role') || '').toLowerCase(),
    editable: !!e.isContentEditable,
    readonly: !!e.readOnly,
    max: e.maxLength
  };
}"""
STEP_META_JS = r"""e => {
  const tag = (e.tagName || '').toUpperCase();
  const attrType = (e.getAttribute?.('type') || '').toLowerCase();
  const propType = (e.type || '').toLowerCase();
  const role = (e.getAttribute?.('role') || '').toUpperCase();
  const inForm = !!(e.form || e.closest?.('form'));
  const formAction = e.getAttribute?.('formaction') || '';
  const href = tag === 'A' ? (e.href || e.getAttribute?.('href') || '') : '';
  const safeVal = (tag === 'BUTTON' || (tag === 'INPUT' && attrType === 'button')) ? (e.value || '') : '';
  const label = (e.innerText || safeVal || e.getAttribute?.('aria-label') || '').trim();
  return {tag, attr_type: attrType, prop_type: propType, role, in_form: inForm, form_action: formAction, href, label};
}"""


def resolve_control_selector(selector: str, *, snapshot_id: str = "") -> str:
    """Resolve `@ref:<n>` handles from `form_inspect` into deterministic `[data-spd-ref="<n>"]` CSS selectors."""
    raw = str(selector or "").strip()
    if not raw:
        raise ValueError("Control selector or @ref:<n> handle must be non-empty")
    m = REF_TOKEN_RE.match(raw)
    if m:
        ref_n = int(m.group(1))
        if snapshot_id:
            return f'[data-spd-ref="{ref_n}"][data-spd-snap="{snapshot_id}"]'
        return f'[data-spd-ref="{ref_n}"]'
    return raw


def _trim_obj_for_budget(obj: Any, *, max_str: int, max_list: int, depth: int = 0) -> Any:
    if depth > 6:
        return "[TRUNCATED_DEPTH]"
    if isinstance(obj, str):
        return (obj[:max_str] + "...[TRUNCATED]") if len(obj) > max_str else obj
    if isinstance(obj, list):
        items = [_trim_obj_for_budget(x, max_str=max_str, max_list=max_list, depth=depth + 1) for x in obj[:max_list]]
        return items
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            # Preserve already-resolved readback items so callers never miss confirmed receipts
            if k == "readbacks" and isinstance(v, list):
                resolved = [x for x in v if isinstance(x, dict) and x.get("state") == "resolved"]
                others = [x for x in v if not (isinstance(x, dict) and x.get("state") == "resolved")]
                kept = resolved + others[: max(0, max_list - len(resolved))]
                out[k] = [_trim_obj_for_budget(x, max_str=max_str, max_list=max_list, depth=depth + 1) for x in kept]
                if len(kept) < len(v):
                    out["readbacks_more"] = len(v) - len(kept)
            else:
                out[k] = _trim_obj_for_budget(v, max_str=max_str, max_list=max_list, depth=depth + 1)
                if isinstance(v, list) and len(v) > max_list:
                    out[f"{k}_truncated"] = True
        return out
    return obj


def _cap_rpc_payload(payload: dict[str, Any], max_bytes: int = MAX_RPC_RESULT_BYTES) -> dict[str, Any]:
    """Enforce a verified UTF-8 byte ceiling across all RPC replies (including nested objects and errors)."""
    clean = dict(payload)
    if clean.get("request_id") is not None:
        clean["request_id"] = str(clean["request_id"])[:64]
    # Reserve 1 byte for trailing newline delimiter so final wire frame is strictly <= max_bytes (P1-03)
    wire_limit = max(256, int(max_bytes) - 1)
    if len(json.dumps(clean, ensure_ascii=False).encode("utf-8")) <= wire_limit:
        return clean
    for max_str, max_list in ((900, 25), (320, 12), (120, 6)):
        candidate = dict(clean)
        if "result" in candidate:
            candidate["result"] = _trim_obj_for_budget(candidate["result"], max_str=max_str, max_list=max_list)
            if isinstance(candidate["result"], dict):
                candidate["result"]["payload_truncated"] = True
        elif "error" in candidate:
            candidate["error"] = str(candidate["error"])[:max_str]
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) <= wire_limit:
            return candidate
    return {
        "ok": False,
        "request_id": clean.get("request_id"),
        "error": f"payload_too_large: RPC response exceeded {max_bytes} byte hard budget; use scoped query or pagination",
    }
VISIBLE_CAPTCHA_JS = r"""() => {
  const solved = () => {
    for (const n of ['cf-turnstile-response', 'g-recaptcha-response', 'h-captcha-response', 'altcha']) {
      for (const el of document.querySelectorAll(`[name="${n}"]`)) {
        const v = String(el.value || el.textContent || '').trim();
        if (v) return true;
      }
    }
    return false;
  };
  for (const s of ['iframe[src*="recaptcha"]','iframe[src*="hcaptcha"]','iframe[src*="turnstile"]','.cf-turnstile','.h-captcha','.g-recaptcha','altcha-widget','.altcha']) {
    for (const el of document.querySelectorAll(s)) {
      const r = el.getBoundingClientRect();
      if (r.width >= 20 && r.height >= 20 && !el.closest('.grecaptcha-badge')) {
        if (!solved()) return true;
      }
    }
  }
  return false;
}"""
AV_OBSERVE_JS = r"""() => {
  const vis = e => !!e && !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none';
  const sel = 'iframe[src*="recaptcha"],iframe[src*="hcaptcha"],iframe[src*="turnstile"],iframe[src*="captcha"],iframe[src*="altcha"],iframe[src*="challenges.cloudflare.com"],.cf-turnstile,.h-captcha,.g-recaptcha,.altcha,altcha-widget,[id*="captcha" i],[class*="captcha" i],[data-sitekey]';
  const boxes = [];
  for (const el of document.querySelectorAll(sel)) {
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 12 || r.height < 12) continue;
    if (el.closest('.grecaptcha-badge')) continue;
    const tag = el.tagName.toLowerCase();
    const src = el.getAttribute('src') || '';
    let host = '';
    try { host = src ? new URL(src, location.href).hostname : ''; } catch (e) {}
    let text = '';
    try { text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').trim().replace(/\s+/g, ' ').slice(0, 120); } catch (e) {}
    boxes.push({tag, id: el.id || '', cls: (typeof el.className === 'string' ? el.className : '').slice(0, 80), src_host: host, x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height), text});
    if (boxes.length >= 12) break;
  }
  const ae = document.activeElement;
  const focused = ae ? {tag: ae.tagName.toLowerCase(), id: ae.id || '', type: (ae.getAttribute && (ae.getAttribute('type') || '')) || '', name: (ae.getAttribute && (ae.getAttribute('name') || '')) || ''} : null;
  let bodyText = '';
  try { bodyText = (document.body.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 500); } catch (e) {}
  return {
    title: (document.title || '').slice(0, 120),
    viewport: {w: window.innerWidth, h: window.innerHeight},
    device_scale_factor: window.devicePixelRatio || 1,
    challenge_boxes: boxes,
    focused,
    visible_text: bodyText,
  };
}"""
AV_TARGET_JS = r"""(args) => {
  const el = args && args.selector ? document.querySelector(args.selector) : (args && Number.isFinite(args.x) && Number.isFinite(args.y) ? document.elementFromPoint(args.x, args.y) : null);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const vis = r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
  const tag = el.tagName.toLowerCase();
  const type = (el.getAttribute && (el.getAttribute('type') || '')) || '';
  const label = ((el.innerText || (el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('value') || '')) || '') + '').replace(/\s+/g, ' ').trim().slice(0, 120);
  const f = el.closest && el.closest('form');
  return {
    tag, type: type.toLowerCase(), label,
    disabled: !!el.disabled, visible: vis,
    in_form: !!f, form_action: (f ? (f.getAttribute('action') || '') : '').slice(0, 200),
    x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height),
  };
}"""
AV_MAX_ACTIONS = 80
AV_TYPE_MAX_CHARS = 200
AV_WAIT_MAX_MS = 5000
AV_KEY_RE = re.compile(r"^(?:[A-Za-z0-9]|Enter|Tab|Escape|Backspace|Delete|Arrow(?:Up|Down|Left|Right)|Space|Home|End|PageUp|PageDown|Meta\+[A-Za-z0-9]|Control\+[A-Za-z0-9]|Shift\+[A-Za-z0-9])$")
AV_VERIFY_LABEL_RE = re.compile(r"(?i)\b(?:verify|verification|check|i'?m not a robot|not a robot|human)\b|验证|校验")
READONLY_RPC_OPS = frozenset({"ping", "quit"})


def validate_submit_destination(dest_url: str, page_url: str, *, expected_domain: str = "") -> str:
    pu, du = urlsplit(page_url or ""), urlsplit(dest_url or page_url or "")
    if pu.scheme != "https":
        raise ValueError(f"Page URL must use https before submitting: {safe_url(page_url)}")
    page_host = (pu.hostname or "").lower().removeprefix("www.")
    if JAVASCRIPT_HANDLER_ACTION_RE.match(str(dest_url or "").strip()):
        if expected_domain and not same_domain(page_host, expected_domain):
            raise ValueError(f"Destination {page_host} escapes approved job domain {expected_domain}")
        return page_host
    if du.scheme != "https" or not du.hostname or du.username or du.password:
        raise ValueError(f"Unsafe form destination blocked: {safe_url(dest_url)}")
    dest_host = du.hostname.lower().removeprefix("www.")
    if not same_domain(dest_host, page_host):
        raise ValueError(f"Cross-origin form destination blocked: {dest_host} != {page_host}")
    if expected_domain and not same_domain(dest_host, expected_domain):
        raise ValueError(f"Destination {dest_host} escapes approved job domain {expected_domain}")
    if PLACEHOLDER_ACTION_RE.search(du.path or ""):
        raise ValueError(f"Placeholder form action rejected: {du.path}")
    return dest_host


def capture_page_identity(page: Any) -> dict[str, Any]:
    """Capture triple CDP identity, full cleaned URL hash (keeping query identity), and window bounds (P0-R2-08/R3-06)."""
    target_id = window_id = time_origin = ""
    bounds: dict[str, Any] = {}
    try:
        cdp = page.context.new_cdp_session(page)
        try:
            target_id = str((cdp.send("Target.getTargetInfo").get("targetInfo") or {}).get("targetId") or "")
        finally:
            cdp.detach()
    except Exception:
        pass
    try:
        bcdp = page.context.browser.new_browser_cdp_session()
        try:
            if target_id:
                wid = bcdp.send("Browser.getWindowForTarget", {"targetId": target_id}).get("windowId")
                if wid is not None:
                    window_id = str(wid)
                    binfo = bcdp.send("Browser.getWindowBounds", {"windowId": int(wid)}) or {}
                    bounds = dict(binfo.get("bounds") or {})
        finally:
            bcdp.detach()
    except Exception:
        pass
    try:
        time_origin = str(page.evaluate("performance.timeOrigin"))
    except Exception:
        pass
    cleaned = clean_url(getattr(page, "url", "")) or safe_url(getattr(page, "url", ""))
    return {
        "target_id": target_id, "window_id": window_id, "time_origin": time_origin,
        "url": safe_url(cleaned), "url_hash": hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16],
        "bounds": bounds,
    }


def _dedup_queries(brand_name: str, target_url: str) -> list[str]:
    host = (urlsplit(target_url).hostname or "").lower().removeprefix("www.")
    compact = re.sub(r"[^a-z0-9]", "", brand_name.lower())
    return list(dict.fromkeys(x for x in (brand_name.strip(), host, compact if compact != brand_name.lower() else "") if x))


class BrandBrowserSession:
    def __init__(self, *, env: EnvConfig, ledger: Ledger, batch_id: str, brand_name: str, owner: str, base: Path = SPD_ROOT) -> None:
        if brand_name not in env.brands:
            raise KeyError(f"Unknown brand: {brand_name}")
        self.env, self.brand, self.brand_name, self.batch_id, self.owner = env, env.brands[brand_name], brand_name, batch_id, owner
        self.base, self.ledger, self.redactor = base.resolve(), ledger, SecretRedactor.from_env(env)
        self._pw: Any = None; self._browser: Any = None; self.context: Any = None; self.page: Any = None
        self.current_job: dict[str, Any] | None = None
        self._last_snapshot: dict[str, Any] | None = None
        self._managed_pages: list[Any] = []; self._retained_pages: set[int] = set(); self._readbacks: dict[str, dict[str, Any]] = {}
        self._inspect_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._dup_cache: dict[tuple[str, str, str], tuple[bytes, dict[str, Any]]] = {}
        self._last_fill: dict[str, Any] = {}
        self._last_screen_summary: dict[str, Any] = {}
        self._load_persisted_readbacks()

    def _load_persisted_readbacks(self) -> None:
        try:
            rb_dir = resolve_evidence_path(self.batch_id, self.brand_name, "readback", "probe.json", base=self.base).parent
            if rb_dir.is_dir():
                for jf in sorted(rb_dir.glob("*.json")):
                    try:
                        entry = json.loads(jf.read_text(encoding="utf-8"))
                        if isinstance(entry, dict) and entry.get("state") == "pending" and entry.get("id"):
                            self._readbacks[entry["id"]] = entry
                    except Exception:
                        continue
        except Exception:
            return

    def connect_cdp(self, *, port: int | None = None) -> dict[str, Any]:
        self.ledger.assert_batch_authorized(self.batch_id, brand=self.brand_name)
        if port is None:
            client = BitBrowserClient(self.env.global_.bitbrowser_api, redactor=self.redactor)
            resolved = client.resolve_brand_profiles(self.env).get(self.brand_name)
            if not resolved or not resolved.get("ready"):
                raise RuntimeError(f"BitBrowser profile for {self.brand_name} not ready: {resolved}")
            port = int(client.open_profile(resolved["id"])["port"])
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=15000)
        self.context = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
        return {"brand": self.brand_name, "port": port, "existing_pages": len(self.context.pages)}

    def close(self) -> None:
        self._close_managed_pages(keep_retained=True)
        for obj, meth in ((self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception as exc:
                    append_local_log("browser_errors", {"op": f"close_{meth}", "error": str(exc)[:140]}, batch_id=self.batch_id, error_code="close_failed", redactor=self.redactor, base=self.base)
        self._browser = self._pw = self.context = self.page = None

    def _close_managed_pages(self, *, keep_retained: bool = True) -> None:
        protected = {id(e.get("_page")) for e in self._readbacks.values() if e.get("state") == "pending" and e.get("_page") is not None}
        if keep_retained:
            protected |= self._retained_pages
        remaining: list[Any] = []
        for pg in self._managed_pages:
            if id(pg) in protected:
                remaining.append(pg); continue
            try:
                if not pg.is_closed():
                    pg.close()
            except Exception as exc:
                append_local_log("browser_errors", {"op": "close_page", "error": str(exc)[:120]}, batch_id=self.batch_id, error_code="close_page_failed", redactor=self.redactor, base=self.base)
        self._managed_pages = remaining

    def _save_evidence(self, job_id: str, kind: str, payload: dict[str, Any]) -> str:
        dest = resolve_evidence_path(self.batch_id, self.brand_name, f"{job_id}-{kind}-{time.strftime('%Y%m%d-%H%M%S')}.json", base=self.base)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        dest.write_text(json.dumps(self.redactor.scrub_obj(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return to_rel_posix(dest, base=self.base)

    def _charge_turn(self, job_id: str) -> int:
        return self.ledger.increment_turn(job_id, actor=self.owner, max_turns=self.env.global_.max_turns_per_site)

    def _invalidate_page_caches(self, job_id: str | None = None) -> None:
        """Clear per-page read/fill caches after any page-mutating operation or page switch."""
        self._last_snapshot = None
        if job_id is None:
            self._inspect_cache.clear(); self._dup_cache.clear(); self._last_fill = {}
            return
        for key in [k for k in self._inspect_cache if k[0] == job_id]:
            self._inspect_cache.pop(key, None)
        for key in [k for k in self._dup_cache if k[0] == job_id]:
            self._dup_cache.pop(key, None)
        if self._last_fill.get("job_id") == job_id:
            self._last_fill = {}

    def _site_summary(self, job: dict[str, Any], *, url: str, http_status: Any, captcha_visible: bool, screen: dict[str, Any] | None = None) -> dict[str, Any]:
        pb = self.ledger.get_playbook(job["domain"])
        target_url = job["target_url"] or self.brand.public.home_url
        current = self.ledger.get_job(job["id"])
        return {
            "job_id": job["id"], "domain": job["domain"], "url": safe_url(url), "http_status": http_status,
            "target_url": target_url, "captcha_visible": captcha_visible,
            "dedup_queries": _dedup_queries(self.brand.public.display_name, target_url),
            "playbook": {"submit_path": pb["submit_path"], "button_text": pb["button_text"]} if pb else None,
            "site_hint": self.ledger.site_hint(job["domain"]),
            "screen": dict(screen or {}), "turn_count": current["turn_count"],
        }

    def _fill_key(self, job_id: str, target: str, fields: Any, checks: Any, uploads: Any) -> dict[str, Any]:
        plan = json.dumps([target, fields or {}, checks or {}, uploads or {}], sort_keys=True, default=str)
        return {"job_id": job_id, "url_hash": self._page_url_hash(), "fingerprint": hashlib.sha256(plan.encode()).hexdigest()}

    def _fill_values_match(self, field_plan: list[tuple[str, str, dict[str, Any]]], validated_checks: list[tuple[str, bool]], validated_uploads: list[tuple[str, Path]]) -> bool:
        """Best-effort readback check: skip identical refill only when the page already holds every requested value."""
        try:
            if validated_uploads:
                return False
            if not field_plan and not validated_checks:
                return False
            for css_sel, raw_val, meta in field_plan:
                loc = self.page.locator(f"css={css_sel}")
                if loc.count() != 1:
                    return False
                if meta.get("role") == "combobox" or meta.get("type") == "password":
                    return False
                val = resolve_secret_placeholder(self.brand, raw_val)
                if (meta.get("max") or 0) > 0 and len(val.encode("utf-16-le")) // 2 > meta["max"]:
                    return False
                if meta.get("tag") == "SELECT":
                    cur = loc.evaluate("e => e.tagName === 'SELECT' ? (e.selectedOptions[0]?.textContent || '').trim() : null")
                    if str(cur or "").strip() != val.strip():
                        return False
                elif meta.get("editable"):
                    cur = loc.evaluate("e => (e.innerText || e.textContent || '').trim()")
                    if " ".join(str(cur or "").split()) != " ".join(val.split()):
                        return False
                else:
                    if loc.input_value(timeout=1000) != val:
                        return False
            for sel, want in validated_checks:
                loc = self.page.locator(f"css={sel}")
                if bool(loc.is_checked()) != bool(want):
                    return False
            return True
        except Exception:
            return False

    def site_open(self, *, job_id: str | None = None, entry_url: str | None = None) -> dict[str, Any]:
        self.ledger.assert_batch_authorized(self.batch_id, brand=self.brand_name)
        self.ledger.assert_no_desktop_conflict()
        if self.context is None:
            raise RuntimeError("CDP session not connected; call connect_cdp() first")
        # Idempotent repeat: same active job/page already open -> return current summary without re-navigation or extra turn.
        if self.current_job is not None and self.page is not None:
            try:
                page_alive = not self.page.is_closed()
                page_url = str(getattr(self.page, "url", "") or "")
                same_target = (job_id == self.current_job["id"]) if job_id else (self.current_job.get("status") == "in_progress")
                domain_ok = same_domain(urlsplit(page_url).hostname, self.current_job["domain"])
                job_now = self.ledger.get_job(self.current_job["id"]) if same_target else None
            except Exception:
                page_alive, page_url, same_target, domain_ok, job_now = False, "", False, False, None
            if page_alive and same_target and domain_ok and job_now is not None and job_now["status"] in ("in_progress", "verification"):
                try:
                    cap = bool(self.page.evaluate(VISIBLE_CAPTCHA_JS))
                except Exception:
                    cap = False
                return {**self._site_summary(job_now, url=page_url, http_status=None, captcha_visible=cap, screen=self._last_screen_summary), "reused_active_page": True}
        job = self.ledger.claim_job(self.batch_id, self.brand_name, job_id, self.owner) if job_id else self.ledger.claim_next_job(self.batch_id, self.brand_name, self.owner)
        if job is None:
            return {"done": True, "message": f"No remaining queued jobs for {self.brand_name}"}
        if self.ledger.has_history(self.brand_name, job["domain"], exclude_job_id=job["id"]):
            self.ledger.transition_job(job["id"], actor=self.owner, new_status="duplicate", detail_patch={"reason": "Blocked by cross-batch history/pending check"})
            return {"job_id": job["id"], "status": "duplicate", "skipped": True}
        self._charge_turn(job["id"])
        # P1-09: When resuming a job with a live handover tab on the same domain (e.g. post-verification), reattach instead of opening a blank page!
        handover_tid = str((job.get("handover") or {}).get("target_id") or "")
        reattached_page = None
        if handover_tid and hasattr(self.context, "pages"):
            for pg in self.context.pages:
                try:
                    if not pg.is_closed() and capture_page_identity(pg).get("target_id") == handover_tid and same_domain(urlsplit(pg.url).hostname, job["domain"]):
                        reattached_page = pg
                        break
                except Exception:
                    continue
        if reattached_page is not None:
            self.page = reattached_page
            self._invalidate_page_caches()
            self._last_screen_summary = {}
            if self.page not in self._managed_pages:
                self._managed_pages.append(self.page)
            self.current_job = job
            final_url = safe_url(self.page.url)
            return {**self._site_summary(job, url=final_url, http_status=None, captcha_visible=bool(self.page.evaluate(VISIBLE_CAPTCHA_JS)), screen={}), "resumed_handover_page": True}

        url = entry_url or job["entry_url"] or f"https://{job['domain']}/submit"
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not same_domain(parsed.hostname, job["domain"]):
            raise ValueError(f"Entry URL {safe_url(url)} does not belong to job domain {job['domain']}")
        assert_public_host(parsed.hostname or "", parsed.port or (443 if parsed.scheme == "https" else 80))

        self._close_managed_pages(keep_retained=True)
        self._invalidate_page_caches()
        self.page = self.context.new_page()
        self._managed_pages.append(self.page)
        self.current_job = job
        resp = self.page.goto(url, wait_until="domcontentloaded", timeout=25000)
        self.page.wait_for_timeout(800)
        final_url, screen_summary = safe_url(self.page.url), {}
        try:
            sc = inspect_html(self.page.content(), final_url)
            dec, reason, free_sig = evaluate_screen(sc)
            screen_summary = {"decision": dec, "reason": reason, "free_signal": free_sig, "access": sc["access"], "submit_links": sc["submit_links"][:3]}
        except Exception as exc:
            append_local_log("browser_errors", {"op": "site_open_screen", "error": str(exc)[:140]}, batch_id=self.batch_id, error_code="screen_failed", redactor=self.redactor, base=self.base)
        self._last_screen_summary = screen_summary
        return self._site_summary(job, url=final_url, http_status=getattr(resp, "status", None), captcha_visible=bool(self.page.evaluate(VISIBLE_CAPTCHA_JS)), screen=screen_summary)

    def check_duplicates(self, job_id: str, container_selector: str = "main", *, refresh: bool = False) -> dict[str, Any]:
        self._require_active(job_id)
        job = self.ledger.get_job(job_id)
        target = job["target_url"] or self.brand.public.home_url
        loc = self.page.locator(f"css={container_selector}")
        if loc.count() < 1:
            loc = self.page.locator("css=body")
            if loc.count() < 1:
                raise ValueError(f"Duplicate check container not found: {container_selector}")
        # Search results can change without navigation. Ignore unrelated text and tracking parameters.
        txt = loc.first.inner_text(timeout=2000)[:4000]
        name_hit = bool(re.search(r"(?i)(?<![a-z0-9])" + re.escape(self.brand.public.display_name) + r"(?![a-z0-9])", txt))
        hrefs = loc.first.locator("a[href]").evaluate_all(
            "els => els.map(e => e.href).filter(h => typeof h === 'string' && h).map(h => h.split(/[?#]/, 1)[0])"
        )
        cache_key = (job_id, container_selector, self._page_url_hash())
        signature = hashlib.sha256(json.dumps([target, name_hit, hrefs]).encode()).digest()
        cached = self._dup_cache.get(cache_key)
        if not refresh and cached and cached[0] == signature:
            return {**copy.deepcopy(cached[1]), "cached": True}
        self._charge_turn(job_id)
        matched_links = [safe_url(h) for h in hrefs if url_matches_target(h, target) or url_matches_target(h, self.brand.public.home_url)]
        dup_found = bool(matched_links)
        # P0-03: Persist in-site duplicate check evidence ONLY after inspecting an actual container
        self.ledger.transition_job(
            job_id,
            actor=self.owner,
            detail_patch={
                "duplicate_checked": True,
                "duplicate_found": dup_found,
                "duplicate_checked_at": now_iso(),
            },
        )
        result = {"job_id": job_id, "duplicate_found": dup_found, "name_mentioned": name_hit, "matched_links": matched_links[:5]}
        self._dup_cache[cache_key] = (signature, copy.deepcopy(result))
        return result

    def oauth_login(self, job_id: str, *, provider: str = "google") -> dict[str, Any]:
        """Reserve with stable logical key & enforce desktop exclusivity BEFORE clicking (P1-R2-14/R3-03)."""
        self._require_active(job_id)
        if not self.brand.policies.allow_login:
            raise ExecutionNotAuthorizedError("Brand policy disallows login")
        self._invalidate_page_caches(job_id)
        self.ledger.assert_no_desktop_conflict()
        if provider != "google":
            return {"state": "unsupported_provider", "note": "Use email_progress for email/register login flows."}
        email = self.brand.secrets.login_email
        if not email:
            raise ValueError("Brand has no configured login_email in env.json")
        job = self.ledger.get_job(job_id)
        cur_host = (urlsplit(self.page.url).hostname or "").lower()
        if not same_domain(cur_host, job["domain"]) and cur_host != "accounts.google.com":
            raise ValueError("Current page is neither job domain nor accounts.google.com")
        pre_existing = set(self.context.pages) if self.context is not None else set()
        oauth_pg: Any = self.page if cur_host == "accounts.google.com" else None
        if oauth_pg is None:
            btn = None
            try:
                cand = self.page.get_by_role("button", name=re.compile(r"sign in with google|continue with google|google", re.I))
                if cand.count() == 1 and cand.is_visible():
                    btn = cand
            except Exception:
                btn = None
            if btn is None:
                try:
                    cand2 = self.page.locator("a, button, [role='button']").filter(has_text=re.compile(r"(?:sign in|log in|continue|register|sign up)\s+with\s+google", re.I))
                    if cand2.count() == 1 and cand2.is_visible():
                        btn = cand2
                except Exception:
                    btn = None
            if btn is None:
                return {"state": "button_not_found", "url": safe_url(self.page.url)}
            self.ledger.reserve_action(job_id, batch_id=self.batch_id, brand=self.brand_name, actor=self.owner, action_kind="oauth", idempotency_key=f"oauth:{job_id}:btn", max_attempts=6)
            btn.click(timeout=3500); self.page.wait_for_timeout(1200)
            new_google = [pg for pg in (self.context.pages if self.context is not None else []) if pg not in pre_existing and not pg.is_closed() and (urlsplit(pg.url).hostname or "").lower() == "accounts.google.com"]
            oauth_pg = new_google[-1] if new_google else (self.page if (urlsplit(self.page.url).hostname or "").lower() == "accounts.google.com" else None)
        if oauth_pg is None:
            return {"state": "waiting", "url": safe_url(self.page.url)}
        opt = oauth_pg.get_by_text(email, exact=True)
        if opt.count() == 1 and opt.is_visible():
            self.ledger.reserve_action(job_id, batch_id=self.batch_id, brand=self.brand_name, actor=self.owner, action_kind="oauth", idempotency_key=f"oauth:{job_id}:acct", max_attempts=6)
            opt.click(timeout=3000); oauth_pg.wait_for_timeout(1200)
            self._invalidate_page_caches(job_id)
            self.current_job = self.ledger.get_job(job_id)
            return {"state": "account_selected", "url": safe_url(self.page.url)}
        return {"state": "account_not_listed", "url": safe_url(oauth_pg.url)}

    def email_progress(self, job_id: str, *, method: str = "email_link", step: str = "sent", note: str = "") -> dict[str, Any]:
        """Track email login/registration progress while keeping job submittable; only outreach sets email_sent (P1-R3-05)."""
        self._require_active(job_id); self.ledger.assert_no_desktop_conflict(); self._charge_turn(job_id)
        if method not in ("email_link", "register", "password", "outreach"):
            raise ValueError("method must be email_link, register, password, or outreach")
        if method == "register" and not self.brand.policies.allow_register:
            raise ExecutionNotAuthorizedError("Brand policy disallows account registration")
        if method == "outreach" and not self.brand.policies.allow_email_outreach:
            raise ExecutionNotAuthorizedError("Brand policy disallows email outreach")
        job = self.ledger.get_job(job_id)
        ev_rel = self._save_evidence(job_id, "email_progress", {"at": now_iso(), "method": method, "step": step, "note": note, "url": safe_url(self.page.url)})
        updated = self.ledger.transition_job(
            job_id, actor=self.owner, new_status="email_sent" if (method == "outreach" and step == "sent") else None,
            email_attempts=(job["email_attempts"] + 1) if (method == "outreach" and step == "sent") else None,
            login_attempts=(job["login_attempts"] + 1) if (method != "outreach" and step in ("sent", "verified")) else None,
            evidence_relpath=ev_rel, detail_patch={"email_method": method, "email_step": step, "reason": note or f"{method}:{step}"},
        )
        self.current_job = updated
        return {"job_id": job_id, "status": updated["status"], "email_attempts": updated["email_attempts"], "login_attempts": updated["login_attempts"], "evidence_relpath": ev_rel}

    def _page_url_hash(self) -> str:
        cleaned = clean_url(getattr(self.page, "url", "")) or safe_url(getattr(self.page, "url", ""))
        return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]

    def _resolve_session_selector(self, job_id: str, selector: str, *, snapshot_id: str | None = None) -> str:
        raw = str(selector or "").strip()
        m = REF_TOKEN_RE.match(raw)
        if not m:
            return resolve_control_selector(raw)
        ref_n = int(m.group(1))
        snap = self._last_snapshot
        if snap is None:
            raise ValueError("stale_ref: no active snapshot in session; call form_inspect first")
        if snap.get("job_id") != job_id or snap.get("url_hash") != self._page_url_hash():
            raise ValueError("stale_ref: page or job changed since last form_inspect; call form_inspect again")
        if snapshot_id and snap.get("snapshot_id") != snapshot_id:
            raise ValueError(f"stale_ref: expected snapshot {snap.get('snapshot_id')}, got {snapshot_id}")
        if snap.get("refs") and ref_n not in snap["refs"]:
            raise ValueError(f"stale_ref: ref {ref_n} not present in latest snapshot")
        return resolve_control_selector(raw, snapshot_id=str(snap.get("snapshot_id") or ""))

    def site_navigate(self, job_id: str, url: str) -> dict[str, Any]:
        """Controlled same-domain HTTPS navigation to a public submission page (BP-04)."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        job = self.ledger.get_job(job_id)
        if job["status"] != "in_progress" or job["submit_attempts"] > 0:
            raise StateTransitionError(f"site_navigate requires in_progress job with 0 submit attempts (got {job['status']})")
        self._charge_turn(job_id)
        target = clean_url(url)
        u = urlsplit(target)
        if u.scheme != "https" or not u.hostname or not same_domain(u.hostname, job["domain"]):
            raise ValueError(f"site_navigate only permits same-domain https URLs under {job['domain']}")
        if UNSAFE_NAV_PATH_RE.search(u.path or ""):
            raise ValueError("site_navigate rejects authentication, account, deletion, or payment paths")
        assert_public_host(u.hostname, u.port or 443)
        resp = self.page.goto(target, wait_until="domcontentloaded", timeout=25000)
        self.page.wait_for_timeout(600)
        final = clean_url(self.page.url)
        fu = urlsplit(final)
        if not final or fu.scheme != "https" or not same_domain(fu.hostname, job["domain"]):
            raise ValueError(f"Navigation escaped approved HTTPS job domain {job['domain']}")
        self._invalidate_page_caches(job_id)
        return {
            "job_id": job_id,
            "http_status": getattr(resp, "status", None),
            "url": safe_url(final),
            "captcha_visible": bool(self.page.evaluate(VISIBLE_CAPTCHA_JS)),
        }

    def _assert_auth_policy(self, kind: str) -> None:
        if kind == "login" and not self.brand.policies.allow_login:
            raise ExecutionNotAuthorizedError("Brand policy disallows login")
        if kind == "register" and not self.brand.policies.allow_register:
            raise ExecutionNotAuthorizedError("Brand policy disallows account registration")
        if kind == "verify" and not self.brand.policies.allow_email_verification:
            raise ExecutionNotAuthorizedError("Brand policy disallows email verification links")

    def auth_links(self, job_id: str) -> dict[str, Any]:
        """Read-only discovery of same-domain login/register/verify links allowed by brand policy."""
        self._require_active(job_id)
        job = self.ledger.get_job(job_id)
        raw = self.page.evaluate(AUTH_LINKS_JS) or []
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            href = str(item.get("url") or "").strip()
            u = urlsplit(href)
            if u.scheme != "https" or not u.hostname or not same_domain(u.hostname, job["domain"]):
                continue
            kind = _auth_path_kind(u.path or "")
            if not kind:
                continue
            try:
                self._assert_auth_policy(kind)
            except ExecutionNotAuthorizedError:
                continue
            if len(href) > 600 or href in seen:
                continue
            seen.add(href)
            label = self.redactor.scrub(" ".join(str(item.get("label") or "").split()), max_len=60)
            out.append({"label": label, "url": href, "kind": kind})
            if len(out) >= 10:
                break
        return {"job_id": job_id, "url": safe_url(self.page.url), "links": out}

    def auth_navigate(self, job_id: str, url: str) -> dict[str, Any]:
        """Explicitly authorized same-domain navigation to login/register/email-verification pages."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        job = self.ledger.get_job(job_id)
        if job["batch_id"] != self.batch_id or job["brand"] != self.brand_name:
            raise ExecutionNotAuthorizedError("Job batch/brand mismatch")
        if job["status"] != "in_progress" or job["submit_attempts"] > 0:
            raise StateTransitionError(f"auth_navigate requires in_progress job with 0 submit attempts (got {job['status']})")
        target = str(url or "").strip()
        u = urlsplit(target)
        if u.scheme != "https" or not u.hostname or not same_domain(u.hostname, job["domain"]):
            raise ValueError(f"auth_navigate only permits same-domain https URLs under {job['domain']}")
        kind = _auth_path_kind(u.path or "")
        if not kind:
            raise ValueError("auth_navigate only permits login/register/email-verification paths")
        self._assert_auth_policy(kind)
        assert_public_host(u.hostname, u.port or 443)
        resp = self.page.goto(target, wait_until="domcontentloaded", timeout=25000)
        self.page.wait_for_timeout(600)
        final = clean_url(self.page.url)
        fu = urlsplit(final)
        is_google = (fu.hostname or "").lower() == "accounts.google.com"
        if not final or fu.scheme != "https" or not (same_domain(fu.hostname, job["domain"]) or is_google):
            raise ValueError("auth_navigate escaped approved domain")
        self._invalidate_page_caches(job_id)
        final_kind = _auth_path_kind(fu.path or "") if same_domain(fu.hostname, job["domain"]) else ""
        ev_rel = self._save_evidence(job_id, "auth_navigate", {"at": now_iso(), "url": safe_url(final), "requested": safe_url(target), "kind": kind, "http_status": getattr(resp, "status", None)})
        self.ledger.transition_job(job_id, actor=self.owner, evidence_relpath=ev_rel, detail_patch={"auth_last_url": safe_url(final), "auth_kind": final_kind or kind, "auth_evidence": ev_rel, "auth_stage": "page_open"})
        self.current_job = self.ledger.get_job(job_id)
        return {
            "job_id": job_id, "state": "oauth_redirect" if is_google else "opened", "url": safe_url(final),
            "kind": final_kind or kind, "http_status": getattr(resp, "status", None),
            "captcha_visible": bool(self.page.evaluate(VISIBLE_CAPTCHA_JS)),
        }

    def auth_fill(self, job_id: str, *, fields_map: dict[str, str] | None = None, checks: dict[str, bool] | None = None, uploads: dict[str, str] | None = None, snapshot_id: str | None = None) -> dict[str, Any]:
        """Fill an explicitly authorized same-domain login/register form without submitting."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        job = self.ledger.get_job(job_id)
        if job["batch_id"] != self.batch_id or job["brand"] != self.brand_name:
            raise ExecutionNotAuthorizedError("Job batch/brand mismatch")
        if job["status"] != "in_progress" or job["submit_attempts"] > 0:
            raise StateTransitionError(f"auth_fill blocked: job {job_id} status={job['status']}, submit_attempts={job['submit_attempts']}")
        u = urlsplit(self.page.url)
        if not same_domain(u.hostname, job["domain"]):
            raise ValueError("auth_fill requires a job-domain login/register page")
        kind = _auth_path_kind(u.path or "")
        if kind not in ("login", "register"):
            raise ValueError("auth_fill only runs on login/register pages; use oauth_login for Google or form_fill for submission forms")
        self._assert_auth_policy(kind)
        for raw_val in (fields_map or {}).values():
            norm = normalize_secret_placeholder(str(raw_val))
            if norm and norm not in AUTH_SECRET_PLACEHOLDERS:
                raise ValueError("Secret placeholder is not allowed in an auth form")
        chosen_target = job["target_url"] or self.brand.public.home_url
        field_plan, validated_checks, validated_uploads = self._validate_fill_inputs(
            job_id, job, chosen_target=chosen_target, fields_map=fields_map, checks=checks, uploads=uploads,
            snapshot_id=snapshot_id, require_form_dest=False, allow_password_injection=True,
        )
        try:
            stats = self._execute_fill_plan(field_plan, validated_checks, validated_uploads)
        except Exception:
            self._last_fill = {}
            raise
        ev_rel = self._save_evidence(job_id, "auth_fill", {"at": now_iso(), "url": safe_url(self.page.url), "kind": kind, "filled": stats["filled"], "checked": stats["checked"]})
        self.ledger.transition_job(job_id, actor=self.owner, evidence_relpath=ev_rel, detail_patch={"auth_last_url": safe_url(self.page.url), "auth_kind": kind, "auth_evidence": ev_rel, "auth_stage": "form_filled"})
        self.current_job = self.ledger.get_job(job_id)
        self._invalidate_page_caches(job_id)
        return {"job_id": job_id, "state": "filled", **stats, "url": safe_url(self.page.url)}

    def auth_submit(self, job_id: str, submit_selector: str, *, snapshot_id: str | None = None, method: str = "") -> dict[str, Any]:
        """Submit one authorized login/register/verification form (separate from the one-shot listing submission)."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        job = self.ledger.get_job(job_id)
        if job["batch_id"] != self.batch_id or job["brand"] != self.brand_name:
            raise ExecutionNotAuthorizedError("Job batch/brand mismatch")
        if job["status"] != "in_progress" or job["submit_attempts"] > 0:
            raise StateTransitionError(f"auth_submit blocked: job {job_id} status={job['status']}, submit_attempts={job['submit_attempts']}")
        u = urlsplit(self.page.url)
        if not same_domain(u.hostname, job["domain"]):
            raise ValueError("auth_submit requires a job-domain auth page")
        kind = _auth_path_kind(u.path or "")
        if kind not in ("login", "register", "verify"):
            raise ValueError("auth_submit only runs on login/register/verification pages")
        self._assert_auth_policy(kind)
        css_sel = self._resolve_session_selector(job_id, submit_selector, snapshot_id=snapshot_id)
        loc = self.page.locator(f"css={css_sel}")
        if loc.count() != 1 or not loc.is_visible() or loc.is_disabled():
            raise ValueError(f"Auth submit control is not a unique visible enabled element: {submit_selector}")
        dest = loc.evaluate(FORM_DEST_JS, timeout=1500)
        du = urlsplit(dest)
        if du.scheme != "https" or not du.hostname or not (same_domain(du.hostname, job["domain"]) or (du.hostname or "").lower() == "accounts.google.com"):
            raise ValueError("auth_submit blocked: cross-domain or non-HTTPS auth form destination")
        if self.page.evaluate(VISIBLE_CAPTCHA_JS):
            ev_rel = self._save_evidence(job_id, "auth_submit", {"at": now_iso(), "url": safe_url(self.page.url), "kind": kind, "state": "verification_required", "clicked": False})
            self.ledger.transition_job(job_id, actor=self.owner, evidence_relpath=ev_rel, detail_patch={"auth_last_url": safe_url(self.page.url), "auth_kind": kind, "auth_evidence": ev_rel, "auth_stage": "captcha_required"})
            self.current_job = self.ledger.get_job(job_id)
            return {"job_id": job_id, "state": "verification_required", "captcha_visible": True, "url": safe_url(self.page.url), "evidence_relpath": ev_rel}
        label = self.redactor.scrub(" ".join((loc.inner_text(timeout=800) or loc.get_attribute("aria-label") or "").split()), max_len=80)
        if AUTH_SUBMIT_DENY_RE.search(label):
            raise ValueError(f"auth_submit blocked high-risk control label: {label[:50]}")
        method_label = method.strip().lower() or kind
        attempt_no = int(job["login_attempts"]) + 1
        reservation = self.ledger.reserve_action(job_id, batch_id=self.batch_id, brand=self.brand_name, actor=self.owner, action_kind="oauth", idempotency_key=f"auth:{job_id}:{method_label}:{attempt_no}", max_attempts=4, detail_patch={"auth_kind": kind, "auth_method": method_label, "auth_last_url": safe_url(self.page.url)})
        clicked = False
        try:
            clicked = True
            loc.click(timeout=5000)
            self.page.wait_for_timeout(1500)
            after_full = clean_url(self.page.url) or str(self.page.url or "")
            captcha = bool(self.page.evaluate(VISIBLE_CAPTCHA_JS))
            try:
                body = self.page.locator("body").inner_text(timeout=2000) or ""
            except Exception:
                body = ""
            error_hint = ""
            pending_hint = ""
            if captcha:
                state = "captcha_visible"
            elif (m := AUTH_EMAIL_PENDING_RE.search(body)):
                state = "pending_email_verification"
                pending_hint = self.redactor.scrub(m.group(0), max_len=80)
            elif (m := AUTH_ERROR_RE.search(body)):
                state = "auth_error"
                error_hint = self.redactor.scrub(m.group(0), max_len=80)
            elif not _auth_path_kind(urlsplit(after_full).path or "") or AUTH_SUCCESS_RE.search(body):
                state = "logged_in_or_redirected"
            else:
                state = "auth_pending"
            ev_rel = self._save_evidence(job_id, "auth_submit", {"at": now_iso(), "url": safe_url(after_full), "kind": kind, "method": method_label, "attempt": reservation["attempts"], "clicked": True, "label": label, "state": state, "error_hint": error_hint, "pending_hint": pending_hint})
            detail_patch: dict[str, Any] = {"auth_kind": kind, "auth_method": method_label, "auth_last_url": safe_url(after_full), "auth_evidence": ev_rel, "auth_stage": state, "auth_result_state": state, "auth_attempt": reservation["attempts"]}
            if error_hint:
                detail_patch["auth_error_hint"] = error_hint
            if pending_hint:
                detail_patch["auth_pending_hint"] = pending_hint
            self.ledger.transition_job(job_id, actor=self.owner, evidence_relpath=ev_rel, detail_patch=detail_patch)
            self.current_job = self.ledger.get_job(job_id)
            self._invalidate_page_caches(job_id)
            out: dict[str, Any] = {"job_id": job_id, "state": state, "url": safe_url(after_full), "captcha_visible": captcha, "attempts": reservation["attempts"], "evidence_relpath": ev_rel}
            if error_hint:
                out["error_hint"] = error_hint
            if pending_hint:
                out["pending_hint"] = pending_hint
            return out
        except Exception as exc:
            ev_rel = self._save_evidence(job_id, "auth_submit", {"at": now_iso(), "url": safe_url(self.page.url), "kind": kind, "method": method_label, "attempt": reservation["attempts"], "clicked": clicked, "state": "unknown", "error": type(exc).__name__})
            self.ledger.transition_job(job_id, actor=self.owner, evidence_relpath=ev_rel, detail_patch={"auth_stage": "unknown", "auth_result_state": "unknown", "auth_evidence": ev_rel, "auth_attempt": reservation["attempts"]})
            self.current_job = self.ledger.get_job(job_id)
            raise

    def oauth_continue(self, job_id: str) -> dict[str, Any]:
        """Complete authorized secondary Continue/Allow consent strictly on accounts.google.com (P0-05)."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        job = self.ledger.get_job(job_id)
        if job["status"] != "in_progress" or job["submit_attempts"] > 0:
            raise StateTransitionError(f"oauth_continue requires in_progress job with 0 submit attempts (got {job['status']})")
        # P0-05: Strictly confine to accounts.google.com only (never arbitrary *.google.com tabs)
        pages = [
            pg for pg in (self.context.pages if self.context is not None else [self.page])
            if not pg.is_closed() and (urlsplit(pg.url).hostname or "").lower() == "accounts.google.com"
        ]
        if not pages:
            return {"state": "not_google", "url": safe_url(self.page.url)}
        oauth_pg = pages[-1]
        sensitive = oauth_pg.locator('input[type="password"], input[name="passwd"], input[autocomplete="one-time-code"], iframe[src*="recaptcha"], iframe[src*="captcha"]')
        if any(x.is_visible() for x in sensitive.all()):
            return {"state": "manual_required", "reason": "Google page requires password, OTP, or CAPTCHA", "url": safe_url(oauth_pg.url)}
        choices = oauth_pg.locator('button, [role="button"], input[type="submit"], a[role="button"]')
        for i in range(min(choices.count(), 40)):
            el = choices.nth(i)
            try:
                if not el.is_visible() or el.is_disabled():
                    continue
                lbl = " ".join((el.inner_text(timeout=800) or el.get_attribute("aria-label") or "").split())
            except Exception:
                continue
            if OAUTH_CONTINUE_RE.fullmatch(lbl):
                self.ledger.reserve_action(job_id, batch_id=self.batch_id, brand=self.brand_name, actor=self.owner, action_kind="oauth", idempotency_key=f"oauth:{job_id}:continue", max_attempts=6)
                el.click(timeout=4000)
                oauth_pg.wait_for_timeout(1200)
                self._invalidate_page_caches(job_id)
                return {"state": "consent_confirmed", "action": self.redactor.scrub(lbl, max_len=40), "url": safe_url(self.page.url)}
        return {"state": "no_action", "url": safe_url(oauth_pg.url)}

    def form_inspect(self, job_id: str, *, scope: str = "form", refresh: bool = False) -> dict[str, Any]:
        self._require_active(job_id)
        url_hash = self._page_url_hash()
        cache_key = (job_id, scope)
        cached = self._inspect_cache.get(cache_key)
        if cached is not None and not refresh and cached.get("url_hash") == url_hash:
            out = copy.deepcopy(cached["result"])
            out["cached"] = True
            out["turn_count"] = self.ledger.get_job(job_id)["turn_count"]
            return out
        self._charge_turn(job_id)
        snap_id = uuid4().hex[:10]
        raw_controls = self.page.evaluate(COMPACT_FORM_JS, {"scope": scope, "snapshotId": snap_id}) or []
        controls = self.redactor.scrub_obj(raw_controls)
        refs = {int(c["ref_id"]): c for c in controls if isinstance(c, dict) and c.get("ref_id") is not None}
        self._last_snapshot = {"snapshot_id": snap_id, "job_id": job_id, "url_hash": url_hash, "refs": refs}
        result = {"job_id": job_id, "snapshot_id": snap_id, "url": safe_url(self.page.url), "captcha_visible": bool(self.page.evaluate(VISIBLE_CAPTCHA_JS)), "controls": controls}
        self._inspect_cache[cache_key] = {"url_hash": url_hash, "result": copy.deepcopy(result)}
        return result

    def select_options(self, job_id: str, selector: str, query: str = "", *, snapshot_id: str | None = None) -> dict[str, Any]:
        self._require_active(job_id); self._charge_turn(job_id)
        css_sel = self._resolve_session_selector(job_id, selector, snapshot_id=snapshot_id)
        loc = self.page.locator(f"css={css_sel}")
        if loc.count() != 1:
            raise ValueError(f"Selector is not unique: {selector}")
        opts: list[str] = loc.evaluate("e => e.tagName === 'SELECT' ? [...e.options].map(o => o.text.trim()).filter(Boolean) : []")
        if query:
            opts = [o for o in opts if query.casefold() in o.casefold()]
        return {"selector": selector, "total": len(opts), "options": opts[:40]}

    def interact_step(self, job_id: str, selector: str, *, snapshot_id: str | None = None) -> dict[str, Any]:
        """Fail-closed non-terminal step click: blocks outcome_unknown, CAPTCHA, implicit submit, formaction, and cross-domain links."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        self._charge_turn(job_id)
        job = self.ledger.get_job(job_id)
        if job["status"] != "in_progress" or job["submit_attempts"] > 0:
            raise StateTransitionError(f"interact_step blocked: job {job_id} status={job['status']}, submit_attempts={job['submit_attempts']}")
        if not same_domain(urlsplit(self.page.url).hostname, job["domain"]):
            raise ValueError(f"interact_step blocked outside job domain {job['domain']}")
        if self.page.evaluate(VISIBLE_CAPTCHA_JS):
            raise ValueError("interact_step blocked: visible CAPTCHA detected on page")
        css_sel = self._resolve_session_selector(job_id, selector, snapshot_id=snapshot_id)
        loc = self.page.locator(f"css={css_sel}")
        if loc.count() != 1 or not loc.is_visible() or loc.is_disabled():
            raise ValueError(f"Step control is not a unique visible enabled element: {selector}")
        meta = loc.evaluate(STEP_META_JS) or {}
        tag = str(meta.get("tag") or "").upper()
        role = str(meta.get("role") or "").upper()
        attr_type = str(meta.get("attr_type") or "").lower()
        prop_type = str(meta.get("prop_type") or "").lower()
        in_form = bool(meta.get("in_form"))
        form_action = str(meta.get("form_action") or "").strip()
        href = str(meta.get("href") or "").strip()

        # P0-01: Strict tag whitelist — never let ARIA role bypass tag restriction (e.g. <label role="button">)
        if tag not in ("BUTTON", "A", "INPUT"):
            raise ValueError(f"interact_step only supports explicit BUTTON, A, or INPUT[type=button] elements (got {tag or 'unknown'}): {selector}")
        if form_action or attr_type in ("submit", "image") or prop_type in ("submit", "image"):
            raise ValueError("interact_step blocked submit-capable control; use form_submit instead")
        # HTML default: <button> inside <form> without explicit type="button" submits the form! (SEC-P0-02)
        if tag == "BUTTON" and in_form and attr_type != "button":
            raise ValueError("interact_step blocked implicit-submit <button> inside <form>; require explicit type='button' or use form_submit")
        if tag == "INPUT" and attr_type != "button":
            raise ValueError("interact_step only allows input[type='button']")
        if tag == "A" and href:
            hu = urlsplit(href)
            if hu.scheme not in ("", "https") or (hu.hostname and not same_domain(hu.hostname, job["domain"])) or UNSAFE_NAV_PATH_RE.search(hu.path or ""):
                raise ValueError("interact_step blocked cross-domain, non-HTTPS, or sensitive link")

        clean_label = self.redactor.scrub(" ".join(str(meta.get("label") or "").split()), max_len=80)
        if not clean_label or STEP_DENY_RE.search(clean_label):
            raise ValueError(f"interact_step blocked high-risk or final-submit control: {clean_label[:50] or selector}")
        before_full = clean_url(self.page.url) or str(self.page.url or "")
        loc.click(timeout=4500)
        self.page.wait_for_timeout(800)
        self._invalidate_page_caches(job_id)
        after_full = clean_url(self.page.url) or str(self.page.url or "")
        return {
            "job_id": job_id,
            "state": "step_clicked",
            "label": clean_label[:60],
            "url": safe_url(after_full),
            "url_changed": after_full != before_full,
            "captcha_visible": bool(self.page.evaluate(VISIBLE_CAPTCHA_JS)),
        }

    def _validate_fill_inputs(
        self,
        job_id: str,
        job: dict[str, Any],
        *,
        chosen_target: str,
        fields_map: dict[str, str] | None,
        checks: dict[str, bool] | None,
        uploads: dict[str, str] | None,
        snapshot_id: str | None = None,
        require_form_dest: bool = True,
        allow_password_injection: bool = False,
    ) -> tuple[list[tuple[str, str, dict[str, Any]]], list[tuple[str, bool]], list[tuple[str, Path]]]:
        assets_dir = self.brand.public.assets_dir or f"{self.env.global_.paths.assets_root}/{self.brand_name.lower()}"
        validated_uploads: list[tuple[str, Path]] = []
        for sel, rel_asset in (uploads or {}).items():
            css_sel = self._resolve_session_selector(job_id, sel, snapshot_id=snapshot_id)
            asset_file = validate_upload_path(rel_asset, assets_dir, brand_name=self.brand_name, assets_root=self.env.global_.paths.assets_root, base=self.base)
            uloc = self.page.locator(f"css={css_sel}")
            if uloc.count() != 1 or (uloc.get_attribute("type") or "").lower() != "file" or uloc.is_disabled():
                raise ValueError(f"Upload selector is not a unique enabled file input: {sel}")
            validated_uploads.append((css_sel, asset_file))

        validated_checks: list[tuple[str, bool]] = []
        for sel, want in (checks or {}).items():
            css_sel = self._resolve_session_selector(job_id, sel, snapshot_id=snapshot_id)
            cloc = self.page.locator(f"css={css_sel}")
            if cloc.count() != 1 or not cloc.is_visible() or cloc.is_disabled():
                raise ValueError(f"Checkbox/radio selector unavailable: {sel}")
            if (cloc.get_attribute("type") or "").lower() not in ("checkbox", "radio"):
                raise ValueError(f"Control is not checkbox/radio: {sel}")
            validated_checks.append((css_sel, bool(want)))

        field_plan: list[tuple[str, str, dict[str, Any]]] = []
        for selector, raw_val in (fields_map or {}).items():
            css_sel = self._resolve_session_selector(job_id, selector, snapshot_id=snapshot_id)
            raw_s = str(raw_val)
            norm_sec = normalize_secret_placeholder(raw_s)
            if norm_sec and not allow_password_injection and not self.brand.policies.allow_register and (norm_sec == "@secret:register_password" or norm_sec.startswith("@secret:password_options.")):
                raise ValueError("Brand policy disallows registration password injection")
            loc = self.page.locator(f"css={css_sel}")
            if loc.count() != 1 or not loc.is_visible() or loc.is_disabled():
                raise ValueError(f"Field selector is not a unique visible enabled control: {selector}")
            if require_form_dest:
                validate_submit_destination(loc.evaluate(FORM_DEST_JS, timeout=1500), self.page.url, expected_domain=job["domain"])
            meta = loc.evaluate(FIELD_META_JS) or {}
            if meta.get("readonly") or meta.get("type") in ("checkbox", "radio", "file", "submit", "button", "hidden"):
                raise ValueError(f"Incompatible or readonly control for text fill: {selector}")
            # SEC-P0-03: Detect URL fields from DOM's own semantic attributes, independent of selector/@ref syntax.
            tag = str(meta.get("tag") or "").upper()
            strong_identity = " ".join([selector, str(meta.get("id") or ""), str(meta.get("name") or ""), str(meta.get("aria_label") or ""), str(meta.get("label") or "")])
            placeholder = str(meta.get("placeholder") or "").strip()
            if len(placeholder) <= 80:
                strong_identity = f"{strong_identity} {placeholder}"
            short_url_placeholder = bool(re.match(r"^https?://\S{0,140}$", placeholder, re.I))
            url_kind = ""
            if tag not in ("SELECT", "TEXTAREA"):
                url_hint = meta.get("type") == "url" or bool(URL_FIELD_RE.search(strong_identity)) or short_url_placeholder
                if url_hint:
                    explicit_url_word = bool(re.search(r"(?i)(?:\burl\b|\blink\b|websiteurl|toolurl|producturl|siteurl|homepageurl)", strong_identity))
                    if AUX_URL_FIELD_RE.search(strong_identity) and not TARGET_URL_FIELD_RE.search(strong_identity):
                        url_kind = "aux"
                    elif meta.get("type") == "url" or short_url_placeholder or explicit_url_word or (TARGET_URL_FIELD_RE.search(strong_identity) and not NON_URL_TEXT_FIELD_RE.search(strong_identity)):
                        url_kind = "target"
            if url_kind:
                if norm_sec is not None:
                    raise ValueError(f"Secret placeholders are not allowed in URL field: {selector}")
                if raw_s.strip():
                    if url_kind == "target":
                        if not url_matches_target(raw_s, chosen_target):
                            raise ValueError("Submitted URL field does not match job's frozen target_url")
                    else:
                        aux = urlsplit(raw_s.strip())
                        if aux.scheme != "https" or not aux.hostname:
                            raise ValueError("Auxiliary URL field must be a valid https URL")
                        allowed_hosts = {(urlsplit(chosen_target).hostname or "").lower().removeprefix("www.")}
                        for brand_url in [self.brand.public.home_url, *self.brand.public.target_pages, *self.brand.public.social.values()]:
                            try:
                                host = (urlsplit(str(brand_url)).hostname or "").lower().removeprefix("www.")
                            except ValueError:
                                host = ""
                            if host:
                                allowed_hosts.add(host)
                        if (aux.hostname or "").lower().removeprefix("www.") not in allowed_hosts:
                            raise ValueError("Auxiliary URL field host must match brand target/home/social host")
            if norm_sec is None:
                max_len = meta.get("max")
                if max_len is not None and max_len >= 0 and len(raw_s.encode("utf-16-le")) // 2 > max_len:
                    raise ValueError(f"Value exceeds maxLength ({max_len}) for {selector}")
            field_plan.append((css_sel, raw_s, meta))
        return field_plan, validated_checks, validated_uploads

    def _execute_fill_plan(
        self,
        field_plan: list[tuple[str, str, dict[str, Any]]],
        validated_checks: list[tuple[str, bool]],
        validated_uploads: list[tuple[str, Path]],
    ) -> dict[str, Any]:
        resolved_plan: list[tuple[str, str, dict[str, Any]]] = []
        for selector, raw_s, meta in field_plan:
            val = resolve_secret_placeholder(self.brand, raw_s)
            max_len = meta.get("max")
            if max_len is not None and max_len >= 0 and len(val.encode("utf-16-le")) // 2 > max_len:
                raise ValueError(f"Value exceeds maxLength ({max_len}) for {selector}")
            resolved_plan.append((selector, val, meta))

        for selector, resolved_val, meta in resolved_plan:
            loc = self.page.locator(f"css={selector}")
            if meta.get("tag") == "SELECT":
                loc.select_option(label=resolved_val, timeout=3000)
                if loc.locator("option:checked").inner_text().strip() != resolved_val:
                    raise ValueError(f"Select readback mismatch on {selector}")
            elif meta.get("role") == "combobox" and not meta.get("editable"):
                self._select_combobox(loc, resolved_val)
            elif meta.get("editable"):
                loc.fill(resolved_val, timeout=3000)
                actual_rt = " ".join(str(loc.evaluate("e => e.innerText || e.textContent || ''") or "").split())
                expected_rt = " ".join(resolved_val.split())
                if actual_rt != expected_rt:
                    raise ValueError(f"Rich-text readback mismatch on {selector}")
            else:
                loc.fill(resolved_val, timeout=3000)
                if loc.input_value(timeout=2000) != resolved_val:
                    raise ValueError(f"Input readback mismatch on {selector}")
        for sel, want in validated_checks:
            cloc = self.page.locator(f"css={sel}")
            cloc.check(timeout=3000) if want else cloc.uncheck(timeout=3000)
            if cloc.is_checked() != want:
                raise ValueError(f"Checkbox readback mismatch on {sel}")
        upload_counts: dict[str, int] = {}
        for sel, asset_file in validated_uploads:
            uloc = self.page.locator(f"css={sel}")
            uloc.set_input_files(str(asset_file), timeout=8000)
            try:
                cnt = int(uloc.evaluate("e => e.files ? e.files.length : 0") or 0)
            except Exception as exc:
                raise ValueError(f"Upload readback failed on {sel}: {type(exc).__name__}") from exc
            if cnt < 1:
                raise ValueError(f"Upload readback confirmed 0 attached files on {sel}")
            upload_counts[sel] = cnt
        return {"filled": len(resolved_plan), "checked": len(validated_checks), "uploads": upload_counts}

    def form_fill(
        self,
        job_id: str,
        *,
        fields_map: dict[str, str] | None = None,
        checks: dict[str, bool] | None = None,
        uploads: dict[str, str] | None = None,
        target_url: str = "",
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        """Fill & readback controls WITHOUT final submission (unlocks dynamic Next/Submit buttons in wizards; BP-06/07)."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        job = self.ledger.get_job(job_id)
        if job["batch_id"] != self.batch_id or job["brand"] != self.brand_name:
            raise ExecutionNotAuthorizedError("Job batch/brand mismatch")
        if job["status"] != "in_progress" or job["submit_attempts"] > 0:
            raise StateTransitionError(f"form_fill blocked: job {job_id} status={job['status']}, submit_attempts={job['submit_attempts']}")
        chosen_target = target_url or job["target_url"] or self.brand.public.home_url
        if chosen_target not in self.brand.allowed_targets():
            raise ValueError("Target URL is not listed in brand public.home_url / target_pages")
        if job["target_url"] and not url_matches_target(chosen_target, job["target_url"]):
            raise ValueError("Target URL does not match job's frozen target_url")
        if not same_domain(urlsplit(self.page.url).hostname, job["domain"]):
            raise ValueError(f"Active page does not belong to approved job domain {job['domain']}")

        field_plan, validated_checks, validated_uploads = self._validate_fill_inputs(
            job_id, job, chosen_target=chosen_target, fields_map=fields_map, checks=checks, uploads=uploads, snapshot_id=snapshot_id, require_form_dest=True
        )
        plan_key = self._fill_key(job_id, chosen_target, fields_map, checks, uploads)
        if self._last_fill == plan_key and self._fill_values_match(field_plan, validated_checks, validated_uploads):
            current = self.ledger.get_job(job_id)
            return {"job_id": job_id, "state": "filled", "filled": len(field_plan), "checked": len(validated_checks), "uploads": len(validated_uploads), "unchanged": True, "url": safe_url(self.page.url), "turn_count": current["turn_count"]}
        self._charge_turn(job_id)
        try:
            stats = self._execute_fill_plan(field_plan, validated_checks, validated_uploads)
        except Exception:
            if self._last_fill.get("job_id") == job_id:
                self._last_fill = {}
            raise
        self._last_fill = plan_key
        for key in [k for k in self._inspect_cache if k[0] == job_id]:
            self._inspect_cache.pop(key, None)
        return {"job_id": job_id, "state": "filled", **stats, "url": safe_url(self.page.url)}

    def execute_playbook(self, job_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Run a validated declarative Operator Zone playbook deterministically (0 LLM calls per step; BP-12)."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        job = self.ledger.get_job(job_id)
        reg = load_extensions(self.base)
        pb = reg.playbooks.get(job["domain"].lower().removeprefix("www."))
        if pb is None:
            raise ValueError(f"No declarative playbook found under extensions/playbooks/ for {job['domain']}")
        prior_failures = int((job.get("detail") or {}).get("playbook_failed_attempts") or 0)
        if not dry_run and prior_failures >= 1:
            raise StateTransitionError(f"Playbook already failed once for {job_id}; continue with manual form primitives")
        try:
            return execute_declarative_playbook(self, job_id, pb, dry_run=dry_run)
        except Exception as exc:
            if not dry_run:
                try:
                    self.ledger.transition_job(job_id, actor=self.owner, detail_patch={"playbook_failed_attempts": prior_failures + 1, "playbook_error": type(exc).__name__})
                except Exception as log_exc:
                    append_local_log("browser_errors", {"op": "record_playbook_failure", "error": type(log_exc).__name__}, batch_id=self.batch_id, error_code="playbook_failure_record_failed", redactor=self.redactor, base=self.base)
            raise

    def playbook_apply(self, job_id: str, *, values: dict[str, str], dry_run: bool = False) -> dict[str, Any]:
        self._require_active(job_id)
        job = self.ledger.get_job(job_id)
        pb = self.ledger.get_playbook(job["domain"])
        if pb is None:
            raise ValueError(f"No verified playbook for domain {job['domain']}")
        cur_path = urlsplit(self.page.url).path.rstrip("/")
        if cur_path != pb["submit_path"].rstrip("/"):
            raise ValueError(f"Playbook path mismatch: expected {pb['submit_path']}, got {cur_path}")
        body_text = re.sub(r"(?i)\b(?:no|without|zero)\s+(?:a\s+)?(?:submission|listing|review)\s+fees?\b", "", self.page.locator("body").inner_text(timeout=2000))
        if FEE_CHECK_RE.search(body_text):
            raise ValueError("Paid submission fee detected on playbook page")
        fields_map = {sel: values[k] for k, sel in pb["fields_map"].items() if k in values}
        if not fields_map:
            raise ValueError("No playbook fields matched supplied values")
        return self.form_submit(job_id, fields_map=fields_map, submit_selector=f'button:has-text("{pb["button_text"]}")', dry_run=dry_run, require_duplicate_check=True, require_free_listing=True)

    def form_submit(
        self, job_id: str, *, fields_map: dict[str, str] | None = None, checks: dict[str, bool] | None = None,
        uploads: dict[str, str] | None = None, submit_selector: str = 'button[type="submit"]',
        target_url: str = "", match_urls: list[str] | None = None, idempotency_key: str | None = None,
        dry_run: bool = False, snapshot_id: str | None = None,
        extra_positive_patterns: Sequence[tuple[str, str]] = (),
        require_duplicate_check: bool = False,
        require_free_listing: bool = False,
    ) -> dict[str, Any]:
        """Build & validate COMPLETE normalized execution plan BEFORE any secret resolution, turn charge, or DOM write (P0-R4-02)."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()

        job = self.ledger.get_job(job_id)
        if job["batch_id"] != self.batch_id or job["brand"] != self.brand_name:
            raise ExecutionNotAuthorizedError("Job batch/brand mismatch")
        if job["status"] == "outcome_unknown":
            raise ValueError("Job is outcome_unknown; re-submission is strictly forbidden")
        if job["status"] == "verification" and not (job["detail"].get("verification_cleared") or job["detail"].get("av_stage") == "cleared"):
            return {"job_id": job_id, "status": "verification", "submitted": False, "waiting_verification": True, "message": "Job is in verification queue; wait for authorized Agent Verify or Stage-2 desktop closing; no repeated submit attempted."}
        if job["detail"].get("duplicate_found") is True:
            raise StateTransitionError(f"In-site duplicate already detected for {job_id}; submit blocked")
        if require_duplicate_check and not dry_run and not job["detail"].get("duplicate_checked"):
            raise StateTransitionError(f"In-site check_duplicates must run before form_submit on {job_id}")
        if job["submit_attempts"] >= self.brand.form_limit:
            raise ValueError(f"Brand form_limit reached ({self.brand.form_limit})")

        chosen_target = target_url or job["target_url"] or self.brand.public.home_url
        if chosen_target not in self.brand.allowed_targets():
            raise ValueError("Target URL is not listed in brand public.home_url / target_pages")
        if job["target_url"] and not url_matches_target(chosen_target, job["target_url"]):
            raise ValueError("Target URL does not match job's frozen target_url")
        if not same_domain(urlsplit(self.page.url).hostname, job["domain"]):
            raise ValueError(f"Active page does not belong to approved job domain {job['domain']}")

        # Final free-plan safety gate before submitting (P0-03 / BIZ-P0-05)
        try:
            raw_body = self.page.locator("body").inner_text(timeout=1500)
        except Exception as exc:
            if require_free_listing:
                raise ValueError(f"Free-plan verification could not read page text: {type(exc).__name__}") from exc
            raw_body = ""
        if isinstance(raw_body, str) and raw_body:
            cleaned_body = re.sub(r"(?i)\b(?:no|without|zero)\s+(?:a\s+)?(?:submission|listing|review)\s+fees?\b", "", raw_body)
            if FEE_CHECK_RE.search(cleaned_body):
                raise ValueError("Paid submission fee detected on page; free-plan gate blocked submit")
            if require_free_listing:
                if _has_unnegated_clause(cleaned_body, HARD_BACKLINK_RE):
                    raise ValueError("Mandatory reciprocal backlink detected on page; free-plan gate blocked submit")
                if _has_unnegated_clause(cleaned_body, HARD_NOLINK_OR_AFFILIATE_RE):
                    raise ValueError("Mandatory affiliate or no-link listing detected on page; free-plan gate blocked submit")

        submit_css = self._resolve_session_selector(job_id, submit_selector, snapshot_id=snapshot_id)
        button = self.page.locator(f"css={submit_css}")
        if button.count() != 1 or not button.is_visible() or not button.is_enabled():
            raise ValueError(f"Submit button unavailable or disabled: {submit_selector}")
        dest_url = button.evaluate(FORM_DEST_JS, timeout=2000)
        validate_submit_destination(dest_url, self.page.url, expected_domain=job["domain"])

        field_plan, validated_checks, validated_uploads = self._validate_fill_inputs(
            job_id, job, chosen_target=chosen_target, fields_map=fields_map, checks=checks, uploads=uploads, snapshot_id=snapshot_id, require_form_dest=True
        )

        captcha_visible = bool(self.page.evaluate(VISIBLE_CAPTCHA_JS))
        # P0-R3-02: dry_run NEVER mutates DB status, NEVER resolves @secret, NEVER fills DOM!
        if dry_run:
            return {
                "status": "dry_run_captcha_detected" if captcha_visible else "dry_run_ok",
                "destination": safe_url(dest_url), "captcha_visible": captcha_visible,
                "validated_fields": [s for s, _, _ in field_plan], "validated_checks": [s for s, _ in validated_checks],
                "validated_uploads": [to_rel_posix(p, base=self.base) for _, p in validated_uploads], "submitted": False,
            }
        if captcha_visible and job["status"] == "verification":
            return {"job_id": job_id, "status": "verification", "submitted": False, "repeat_blocked": True, "message": "Visible verification gate already detected; job remains in verification queue; no repeated submit attempted."}
        prior_fill = self._last_fill
        self._invalidate_page_caches(job_id)
        self._charge_turn(job_id)
        if captcha_visible:
            self._persist_handover_and_retain(job_id)
            self.ledger.transition_job(job_id, actor=self.owner, new_status="verification", detail_patch={"reason": "Visible verification gate detected before submit", **encountered_patch(job)})
            return {"status": "verification", "submitted": False}

        # Keep every submit guard. Only skip the redundant DOM writes on a verified prefill.
        if not (prior_fill and prior_fill == self._fill_key(job_id, chosen_target, fields_map, checks, uploads)
                and self._fill_values_match(field_plan, validated_checks, validated_uploads)):
            self._execute_fill_plan(field_plan, validated_checks, validated_uploads)

        self.ledger.assert_batch_authorized(self.batch_id, brand=self.brand_name)
        self.ledger.assert_no_desktop_conflict()
        button.click(trial=True, timeout=4000)

        idem = idempotency_key or f"submit:{job_id}:{job['submit_attempts'] + 1}"
        # Keep structural hints with the attempt so delayed receipts work without another write.
        shape = form_shape({str(meta.get("name") or meta.get("id") or ""): meta.get("max")
                            for _, _, meta in field_plan if meta.get("type") != "password"}, bool(validated_uploads))
        reservation = self.ledger.reserve_action(
            job_id, batch_id=self.batch_id, brand=self.brand_name, actor=self.owner,
            action_kind="submit", idempotency_key=idem, max_attempts=self.brand.form_limit,
            detail_patch={"reason": "Submit reserved; executing single click", "form_shape": shape},
        )
        action_token = reservation["action_token"]

        ext_pats = list(extra_positive_patterns)
        try:
            ext_pats.extend(load_extensions(self.base).receipt_patterns_for(job["domain"]))
        except Exception:
            pass
        matcher = build_request_matcher(job["domain"], target_url=chosen_target, tool_name=self.brand.public.display_name, submit_action_url=dest_url, allowed_endpoints=match_urls)
        observer = ReceiptObserver(self.page, redactor=self.redactor, matches_request=matcher, extra_positive_patterns=ext_pats)
        try:
            try:
                button.click(timeout=5000)
            except Exception as click_exc:
                # P0-R4-03: Compare FULL URL (including query!) + ZERO mutating requests of any kind!
                cur_full = clean_url(self.page.url) or str(self.page.url or "")
                if observer.total_mutating_requests == 0 and cur_full == observer.before_full_url:
                    proof = self.ledger.mint_zero_requests_proof(job_id, action_token=action_token, actor=self.owner)
                    self.ledger.transition_job(job_id, actor=self.owner, new_status="not_dispatched", zero_requests_proof_token=proof, detail_patch={"reason": f"Pre-dispatch click error: {self.redactor.scrub(click_exc, max_len=140)}"})
                raise
            verdict, events = observer.wait_verdict()
        finally:
            observer.close()

        ev_rel = self._save_evidence(job_id, "receipt", {"at": now_iso(), "job_id": job_id, "action_token": action_token, "before": observer.before_url, "after": safe_url(self.page.url), "matched_requests": observer.matched_requests, "total_mutating_requests": observer.total_mutating_requests, "verdict": verdict.status, "observation": verdict.observation, "signals": events})
        self.ledger.transition_job(job_id, actor=self.owner, new_status=verdict.status if verdict.matched else None, native_receipt=verdict.matched, evidence_relpath=ev_rel, trusted_evidence=True, detail_patch={"observation": verdict.observation, "reason": verdict.quote or verdict.observation, "matched_requests": observer.matched_requests})
        # P0-R4-01: Do NOT enqueue readback after an explicit submission failure (e.g. HTTP 400 / json_failure)!
        if not verdict.matched and verdict.status not in ("error", "challenge"):
            self._enqueue_readback(job_id=job_id, run_id=action_token[:10], page=self.page, before_url=observer.before_url, baseline=observer.baseline, matched_requests=observer.matched_requests, matcher=matcher, domain=job["domain"], target_url=chosen_target, submit_action_url=dest_url)
        self.current_job = self.ledger.get_job(job_id)
        return {"job_id": job_id, "status": self.current_job["status"], "matched": verdict.matched, "matched_requests": observer.matched_requests, "observation": verdict.observation, "quote": verdict.quote, "evidence_relpath": ev_rel}

    def _enqueue_readback(self, *, job_id: str, run_id: str, page: Any, before_url: str, baseline: set[tuple[str, str]], matched_requests: int, matcher: Any, domain: str = "", target_url: str = "", submit_action_url: str = "") -> str:
        rid = f"{job_id}--{run_id}"
        ident = capture_page_identity(page)
        entry = {"id": rid, "job_id": job_id, "domain": domain, "target_url": target_url, "submit_action_url": submit_action_url, "target_id": ident.get("target_id", ""), "before_url": before_url, "matched_requests": int(matched_requests), "baseline": [list(x) for x in sorted(baseline)], "attempts": 0, "state": "pending", "updated_at": now_iso(), "_page": page, "_matcher": matcher}
        self._readbacks[rid] = entry
        self._persist_readback_entry(entry)
        return rid

    def _persist_readback_entry(self, entry: dict[str, Any]) -> str:
        dest = resolve_evidence_path(self.batch_id, self.brand_name, "readback", f"{entry['id']}.json", base=self.base)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        dest.write_text(json.dumps(self.redactor.scrub_obj({k: v for k, v in entry.items() if not k.startswith("_")}), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return to_rel_posix(dest, base=self.base)

    def _reattach_readback_page(self, entry: dict[str, Any]) -> Any:
        """Reattach to retained original tab after process restart using persisted target_id (P1-R3-06)."""
        tid = str(entry.get("target_id") or "")
        if not tid or self.context is None:
            return None
        for pg in self.context.pages:
            try:
                if not pg.is_closed() and capture_page_identity(pg).get("target_id") == tid:
                    entry["_page"] = pg
                    if entry.get("_matcher") is None and entry.get("domain"):
                        entry["_matcher"] = build_request_matcher(entry["domain"], target_url=entry.get("target_url", ""), tool_name=self.brand.public.display_name, submit_action_url=entry.get("submit_action_url", ""))
                    return pg
            except Exception:
                continue
        return None

    def poll_readbacks(self, *, settle_ms: int = 300, max_wait_ms: int = 2000) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for rid, entry in list(self._readbacks.items()):
            if entry.get("state") != "pending":
                continue
            page = entry.get("_page") or self._reattach_readback_page(entry)
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
            entry["updated_at"] = now_iso()
            if page is None or page.is_closed():
                entry["state"] = "page_lost"
                self._persist_readback_entry(entry); self._readbacks.pop(rid, None)
                results.append({"id": rid, "job_id": entry["job_id"], "state": "page_lost"})
                continue
            ext_pats: list[tuple[str, str]] = []
            try:
                if entry.get("domain"):
                    ext_pats = load_extensions(self.base).receipt_patterns_for(entry["domain"])
            except Exception:
                ext_pats = []
            obs = ReceiptObserver(page, redactor=self.redactor, matches_request=entry.get("_matcher"), before_url=entry["before_url"], baseline={tuple(x) for x in entry.get("baseline", [])}, extra_positive_patterns=ext_pats)
            obs.matched_requests = int(entry.get("matched_requests", 0))
            try:
                verdict, events = obs.wait_verdict(settle_ms=settle_ms, max_wait_ms=max_wait_ms)
            finally:
                obs.close()
            if verdict.matched:
                ev_rel = self._save_evidence(entry["job_id"], "readback_confirmed", {"at": now_iso(), "readback_id": rid, "verdict": verdict.status, "observation": verdict.observation, "signals": events})
                self.ledger.transition_job(entry["job_id"], actor=self.owner, new_status=verdict.status, native_receipt=True, evidence_relpath=ev_rel, trusted_evidence=True, detail_patch={"observation": verdict.observation, "reason": verdict.quote or verdict.observation})
                entry["state"] = "resolved"; self._persist_readback_entry(entry); self._readbacks.pop(rid, None)
                try:
                    if not page.is_closed():
                        page.close()
                except Exception:
                    pass
                results.append({"id": rid, "job_id": entry["job_id"], "state": "resolved", "status": verdict.status, "evidence_relpath": ev_rel})
            else:
                self._persist_readback_entry(entry)
                results.append({"id": rid, "job_id": entry["job_id"], "state": "pending", "attempts": entry["attempts"]})
        return results

    def backend_evidence(self, job_id: str, row_selector: str = "table tr, [role='row'], .submission-item") -> dict[str, Any]:
        """Strictly require prior submit attempt + parsed target URL correlation + submission-status marker (P0-R3-01)."""
        self._require_active(job_id); self._charge_turn(job_id)
        job = self.ledger.get_job(job_id)
        if job["submit_attempts"] <= 0 and job["status"] != "outcome_unknown":
            raise StateTransitionError("backend_evidence requires an existing submit attempt or outcome_unknown job")
        if not same_domain(urlsplit(self.page.url).hostname, job["domain"]):
            raise ValueError("Backend evidence check must run on the target directory domain")
        target = job["target_url"] or self.brand.public.home_url
        want_name = self.brand.public.display_name.strip()
        name_re = re.compile(r"(?i)(?<![a-z0-9])" + re.escape(want_name) + r"(?![a-z0-9])") if want_name else None
        brand_re = re.compile(r"(?i)(?<![a-z0-9])" + re.escape(self.brand_name) + r"(?![a-z0-9])")
        matches: list[tuple[str, str]] = []
        historical_hits = 0
        read_errors = 0
        # P0-07 / P0-05: Scan ALL visible rows; require word-boundary brand match, exclude rejected/cancelled, and do NOT forge native_receipt on historical already-live rows
        for row_loc in self.page.locator(f"css={row_selector}").all():
            try:
                vis = row_loc.is_visible()
            except Exception:
                read_errors += 1
                continue
            if not vis:
                continue
            try:
                txt = row_loc.inner_text(timeout=1500).strip()
                hrefs = row_loc.locator("a[href]").evaluate_all("els => els.map(e => e.href)")
            except Exception:
                read_errors += 1
                continue
            target_hit = any(url_matches_target(h, target) for h in hrefs)
            name_hit = (name_re is None or bool(name_re.search(txt))) or bool(brand_re.search(txt))
            if not (target_hit and name_hit) or NEGATION_RE.search(txt) or BACKEND_REJECT_RE.search(txt):
                continue
            if BACKEND_HISTORICAL_STATUS_RE.search(txt):
                # P0-05: Historical live/approved/published rows MUST be rejected first even if row text also mentions 'Submitted'
                historical_hits += 1
            elif BACKEND_FRESH_STATUS_RE.search(txt):
                status = "awaiting_approval" if re.search(r"(?i)pending|review|awaiting|queue|待审核|审核中", txt) else "submitted"
                matches.append((status, txt))
                if len(matches) > 1:
                    break
        if len(matches) == 1 and historical_hits == 0 and read_errors == 0:
            status, txt = matches[0]
            ev_rel = self._save_evidence(job_id, "backend", {"at": now_iso(), "url": safe_url(self.page.url), "row_text": self.redactor.scrub(txt, max_len=300), "status": status})
            self.ledger.transition_job(job_id, actor=self.owner, new_status=status, native_receipt=True, evidence_relpath=ev_rel, trusted_evidence=True, detail_patch={"observation": "Confirmed unique entry in logged-in directory backend row", "reason": self.redactor.scrub(txt, max_len=160)})
            return {"job_id": job_id, "matched": True, "status": status, "evidence_relpath": ev_rel}
        return {"job_id": job_id, "matched": False, "matches": len(matches), "historical_hits": historical_hits, "read_errors": read_errors, "status": job["status"]}

    def _persist_handover_and_retain(self, job_id: str) -> dict[str, Any]:
        ident = capture_page_identity(self.page)
        self.ledger.save_handover(job_id, ident)
        self._retained_pages.add(id(self.page))
        return ident

    def _av_authorized_checks(self, job_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        batch = self.ledger.get_batch(self.batch_id)
        mode = batch["verification_mode"]
        if mode not in ("av_first", "av_then_skydive", "deferred_av_then_skydive") or not batch["verification_ui_frozen"]:
            raise ExecutionNotAuthorizedError("Batch verification mode does not authorize Agent Verify")
        if not brand_verification_authorized(batch, self.brand):
            raise ExecutionNotAuthorizedError("Brand policy verification_ui is disabled; Agent Verify not authorized")
        if mode == "deferred_av_then_skydive":
            stage = batch_stage(batch, self.ledger.list_jobs(self.batch_id))
            if stage != "verification":
                raise ExecutionNotAuthorizedError(f"Batch {self.batch_id} stage={stage}; Agent Verify is only allowed in verification stage")
        job = self.ledger.get_job(job_id)
        if job["batch_id"] != self.batch_id or job["brand"] != self.brand_name:
            raise ExecutionNotAuthorizedError("Job batch/brand mismatch")
        return batch, job

    def _av_active_job(self, job_id: str) -> dict[str, Any]:
        _batch, job = self._av_authorized_checks(job_id)
        detail = job.get("detail") or {}
        if str(detail.get("av_stage") or "") != "av_running":
            raise StateTransitionError(f"Agent Verify not active for {job_id}; call av_start first (av_stage={detail.get('av_stage') or 'none'})")
        if job["submit_attempts"] > 0 or job["native_receipt"]:
            raise StateTransitionError(f"Agent Verify actions blocked after submit/receipt for {job_id}")
        page_url = str(getattr(self.page, "url", "") or "")
        if not same_domain(urlsplit(page_url).hostname, job["domain"]):
            raise ValueError(f"AV page escaped approved job domain {job['domain']}: {safe_url(page_url)}")
        return job

    def _av_state(self, job_id: str, *, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        job = self.ledger.get_job(job_id)
        detail = job.get("detail") or {}
        page_url = str(getattr(self.page, "url", "") or "")
        try:
            captcha_visible = bool(self.page.evaluate(VISIBLE_CAPTCHA_JS))
        except Exception:
            captcha_visible = False
        state: dict[str, Any] = {
            "job_id": job_id,
            "state": "ok",
            "url": safe_url(page_url),
            "captcha_visible": captcha_visible,
            "av_stage": str(detail.get("av_stage") or ""),
            "actions": int(detail.get("av_action_count") or 0),
        }
        if not same_domain(urlsplit(page_url).hostname, job["domain"]):
            state["state"] = "escaped_domain"
            state["escaped_domain"] = True
        if extra:
            state.update(extra)
        return state

    def _av_action_cap_ok(self, job: dict[str, Any]) -> None:
        detail = job.get("detail") or {}
        if int(detail.get("av_action_count") or 0) >= AV_MAX_ACTIONS:
            raise StateTransitionError(f"Agent Verify action cap reached ({AV_MAX_ACTIONS}); stop interacting and call av_result")

    def _av_record_action(self, job_id: str, action: str, *, counts_interaction: bool = True, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        job = self.ledger.get_job(job_id)
        detail = job.get("detail") or {}
        count = int(detail.get("av_action_count") or 0) + 1
        patch: dict[str, Any] = {"av_action_count": count, "av_last_action": action[:80], "av_last_action_at": now_iso()}
        if counts_interaction:
            patch.update(verification_metrics_patch(job, av_interaction_attempts=1, av_interactions=1))
        if extra:
            patch.update(extra)
        updated = self.ledger.transition_job(job_id, actor=self.owner, detail_patch=patch)
        self.current_job = updated
        return updated

    def _av_guard_target(self, meta: Any, *, action: str) -> None:
        if not isinstance(meta, dict):
            raise ValueError(f"AV {action} target not found on current page")
        if meta.get("disabled"):
            raise ValueError(f"AV {action} target is disabled")
        if meta.get("visible") is False:
            raise ValueError(f"AV {action} target is not visible")
        label = str(meta.get("label") or "").strip()
        tag = str(meta.get("tag") or "").lower()
        typ = str(meta.get("type") or "").lower()
        if label and STEP_DENY_RE.search(label):
            raise ValueError(f"AV {action} blocked high-risk or final-submit control: {label[:50]}")
        submit_capable = (tag == "input" and typ in ("submit", "image")) or (tag == "button" and typ != "button" and meta.get("in_form"))
        if submit_capable and not AV_VERIFY_LABEL_RE.search(label):
            raise ValueError(f"AV {action} blocked final submit-capable control; leave submission to form_submit")

    def av_start(self, job_id: str, *, note: str = "") -> dict[str, Any]:
        batch, job = self._av_authorized_checks(job_id)
        detail = job.get("detail") or {}
        stage = str(detail.get("av_stage") or "")
        if stage == "av_running":
            return {"job_id": job_id, "state": "av_running", "handover": job.get("handover") or {}, "evidence_relpath": job.get("evidence_relpath", ""), "repeat_blocked": True}
        if stage in ("cleared", "desktop", "stopped") or detail.get("av_outcome"):
            raise StateTransitionError(f"Agent Verify already completed for {job_id}; do not restart while outcome={detail.get('av_outcome') or stage}")
        self._invalidate_page_caches(job_id)
        self._charge_turn(job_id)
        ident = self._persist_handover_and_retain(job_id)
        ev_rel = self._save_evidence(job_id, "av_start", {"at": now_iso(), "url": safe_url(self.page.url), "note": note, "handover": ident})
        patch = {
            "av_stage": "av_running", "av_note": note, "av_started_at": now_iso(), "av_started_epoch": time.time(),
            **encountered_patch(job), **verification_metrics_patch(job, av_calls=1),
        }
        updated = self.ledger.transition_job(job_id, actor=self.owner, evidence_relpath=ev_rel, detail_patch=patch)
        self.current_job = updated
        return {"job_id": job_id, "state": "av_running", "handover": ident, "evidence_relpath": ev_rel, "actions": 0}

    def av_observe(self, job_id: str) -> dict[str, Any]:
        """Read-only page/challenge observation for native-vision Agent Verify (no turn charge, no interaction)."""
        self._av_active_job(job_id)
        raw = self.page.evaluate(AV_OBSERVE_JS) or {}
        obs = self.redactor.scrub_obj(raw if isinstance(raw, dict) else {})
        return self._av_state(job_id, extra={"observation": obs})

    def av_screenshot(self, job_id: str, *, full_page: bool = False, selector: str = "", clip: dict[str, Any] | None = None, label: str = "") -> dict[str, Any]:
        """Save a CSS-pixel screenshot (full page, selector, or clip) for the host model's native read_image."""
        job = self._av_active_job(job_id)
        detail = job.get("detail") or {}
        seq = int(detail.get("av_screenshots") or 0) + 1
        clean_label = self.redactor.scrub(str(label or ""), max_len=40)
        filename = f"{job_id}-av-shot-{seq:02d}-{time.strftime('%Y%m%d-%H%M%S')}.png"
        dest = resolve_evidence_path(self.batch_id, self.brand_name, filename, base=self.base)
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        kwargs: dict[str, Any] = {"path": str(dest), "scale": "css"}
        used_selector = str(selector or "").strip()
        if used_selector:
            css_sel = self._resolve_session_selector(job_id, used_selector)
            loc = self.page.locator(f"css={css_sel}")
            if loc.count() < 1 or not loc.first.is_visible():
                raise ValueError(f"AV screenshot selector not visible: {used_selector}")
            try:
                loc.first.screenshot(**kwargs)
            except TypeError:
                kwargs.pop("scale", None)
                loc.first.screenshot(**kwargs)
        elif isinstance(clip, dict):
            try:
                nums = {k: float(clip[k]) for k in ("x", "y", "width", "height")}
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("AV screenshot clip requires numeric x, y, width, height") from exc
            if not all(math.isfinite(v) for v in nums.values()) or nums["x"] < 0 or nums["y"] < 0 or nums["width"] <= 0 or nums["height"] <= 0:
                raise ValueError("AV screenshot clip must have non-negative x/y and positive width/height")
            self.page.screenshot(**kwargs, clip=nums)
        else:
            self.page.screenshot(**kwargs, full_page=bool(full_page))
        rel = to_rel_posix(dest, base=self.base)
        updated = self.ledger.transition_job(job_id, actor=self.owner, detail_patch={"av_screenshots": seq, "av_last_screenshot": rel, "av_last_screenshot_at": now_iso()})
        self.current_job = updated
        return self._av_state(job_id, extra={
            "screenshot_path": rel,
            "screenshot_abs": str(dest.resolve()),
            "label": clean_label,
            "full_page": bool(full_page),
            "selector": used_selector,
            "clip": clip if isinstance(clip, dict) else None,
        })

    def av_click(self, job_id: str, x: Any = None, y: Any = None, *, selector: str = "", button: str = "left", click_count: int = 1) -> dict[str, Any]:
        """Coordinate or semantic click restricted to the active Agent Verify page."""
        job = self._av_active_job(job_id)
        self._av_action_cap_ok(job)
        if button not in ("left", "right", "middle"):
            raise ValueError("button must be left, right, or middle")
        if int(click_count) not in (1, 2, 3):
            raise ValueError("click_count must be 1, 2, or 3")
        css_sel = ""
        if selector:
            css_sel = self._resolve_session_selector(job_id, selector)
            meta = self.page.evaluate(AV_TARGET_JS, {"selector": css_sel})
            self._av_guard_target(meta, action="click")
            loc = self.page.locator(f"css={css_sel}")
            if loc.count() != 1 or not loc.is_visible() or not loc.is_enabled():
                raise ValueError(f"AV click selector is not a unique visible enabled control: {selector}")
            loc.click(button=button, click_count=int(click_count), timeout=4000)
            target_desc = {"selector": selector}
        else:
            try:
                fx, fy = float(x), float(y)
            except (TypeError, ValueError) as exc:
                raise ValueError("AV click requires numeric x/y or a selector") from exc
            if not (math.isfinite(fx) and math.isfinite(fy)) or fx < 0 or fy < 0:
                raise ValueError("AV click coordinates must be finite non-negative numbers")
            meta = self.page.evaluate(AV_TARGET_JS, {"x": fx, "y": fy})
            self._av_guard_target(meta, action="click")
            self.page.mouse.click(fx, fy, button=button, click_count=int(click_count))
            target_desc = {"x": fx, "y": fy}
        self.page.wait_for_timeout(350)
        self._invalidate_page_caches(job_id)
        self._av_record_action(job_id, f"click:{json.dumps(target_desc, sort_keys=True)}")
        return self._av_state(job_id, extra={"clicked": target_desc, "target": self.redactor.scrub_obj(meta)})

    def av_drag(self, job_id: str, *, from_x: Any, from_y: Any, to_x: Any, to_y: Any, steps: int = 12) -> dict[str, Any]:
        job = self._av_active_job(job_id)
        self._av_action_cap_ok(job)
        try:
            fx, fy, tx, ty = float(from_x), float(from_y), float(to_x), float(to_y)
        except (TypeError, ValueError) as exc:
            raise ValueError("AV drag requires numeric from_x/from_y/to_x/to_y") from exc
        if not all(math.isfinite(v) for v in (fx, fy, tx, ty)) or min(fx, fy, tx, ty) < 0:
            raise ValueError("AV drag coordinates must be finite non-negative numbers")
        step_n = max(1, min(50, int(steps)))
        meta = self.page.evaluate(AV_TARGET_JS, {"x": fx, "y": fy})
        self._av_guard_target(meta, action="drag")
        self.page.mouse.move(fx, fy)
        self.page.mouse.down()
        try:
            self.page.mouse.move(tx, ty, steps=step_n)
        finally:
            self.page.mouse.up()
        self.page.wait_for_timeout(450)
        self._invalidate_page_caches(job_id)
        self._av_record_action(job_id, f"drag:{fx},{fy}->{tx},{ty}")
        return self._av_state(job_id, extra={"dragged": {"from_x": fx, "from_y": fy, "to_x": tx, "to_y": ty, "steps": step_n}})

    def av_type(self, job_id: str, text: str, *, selector: str = "", clear: bool = True) -> dict[str, Any]:
        job = self._av_active_job(job_id)
        self._av_action_cap_ok(job)
        value = str(text or "")
        if not value:
            raise ValueError("AV type text must be non-empty")
        if len(value) > AV_TYPE_MAX_CHARS:
            raise ValueError(f"AV type text exceeds {AV_TYPE_MAX_CHARS} characters")
        if selector:
            css_sel = self._resolve_session_selector(job_id, selector)
            loc = self.page.locator(f"css={css_sel}")
            if loc.count() != 1 or not loc.is_visible() or not loc.is_enabled():
                raise ValueError(f"AV type selector is not a unique visible enabled input: {selector}")
            meta = loc.evaluate("e => ({tag: e.tagName.toLowerCase(), type: (e.getAttribute('type') || '').toLowerCase()})") or {}
            if str(meta.get("tag") or "") not in ("input", "textarea") or str(meta.get("type") or "") in ("password", "hidden", "checkbox", "radio", "file", "submit", "button"):
                raise ValueError(f"AV type selector is not a text input: {selector}")
            if clear:
                loc.fill(value, timeout=3000)
            else:
                loc.focus()
                self.page.keyboard.type(value, delay=25)
            try:
                readback = str(loc.input_value(timeout=1500) or "")
            except Exception:
                readback = ""
            if readback != value:
                raise ValueError("AV type readback mismatch on target input")
            target_desc = {"selector": selector, "chars": len(value)}
        else:
            if clear:
                self.page.keyboard.press("Meta+A" if sys.platform == "darwin" else "Control+A")
                self.page.keyboard.press("Backspace")
            self.page.keyboard.type(value, delay=25)
            target_desc = {"keyboard": True, "chars": len(value)}
        self.page.wait_for_timeout(250)
        self._invalidate_page_caches(job_id)
        self._av_record_action(job_id, f"type:{json.dumps(target_desc, sort_keys=True)}")
        return self._av_state(job_id, extra={"typed": target_desc})

    def av_key(self, job_id: str, key: str) -> dict[str, Any]:
        job = self._av_active_job(job_id)
        self._av_action_cap_ok(job)
        clean_key = str(key or "").strip()
        if not AV_KEY_RE.match(clean_key):
            raise ValueError("AV key is not an allowed key name or single character")
        self.page.keyboard.press(clean_key)
        self.page.wait_for_timeout(250)
        self._invalidate_page_caches(job_id)
        self._av_record_action(job_id, f"key:{clean_key}")
        return self._av_state(job_id, extra={"key": clean_key})

    def av_wait(self, job_id: str, *, ms: int = 800) -> dict[str, Any]:
        self._av_active_job(job_id)
        wait_ms = max(0, min(AV_WAIT_MAX_MS, int(ms)))
        self.page.wait_for_timeout(wait_ms)
        return self._av_state(job_id, extra={"waited_ms": wait_ms})

    def av_scroll(self, job_id: str, *, dy: Any = 400) -> dict[str, Any]:
        job = self._av_active_job(job_id)
        self._av_action_cap_ok(job)
        try:
            delta = max(-2000.0, min(2000.0, float(dy)))
        except (TypeError, ValueError) as exc:
            raise ValueError("AV scroll dy must be numeric") from exc
        self.page.mouse.wheel(0, delta)
        self.page.wait_for_timeout(250)
        self._invalidate_page_caches(job_id)
        self._av_record_action(job_id, f"scroll:{delta}", counts_interaction=False)
        return self._av_state(job_id, extra={"scrolled_dy": delta})

    def av_result(self, job_id: str, *, reason: str = "recheck") -> dict[str, Any]:
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        batch = self.ledger.get_batch(self.batch_id)
        job = self.ledger.get_job(job_id)
        detail = job.get("detail") or {}
        stage = str(detail.get("av_stage") or "")
        cached_state = str(detail.get("av_result_state") or "")
        if cached_state and detail.get("av_result_status") == job["status"]:
            if cached_state == "cleared":
                return {"job_id": job_id, "state": "cleared", "can_submit": True, "evidence_relpath": detail.get("av_result_evidence", job.get("evidence_relpath", "")), "cached": True}
            if cached_state == "escalated_desktop":
                return {"job_id": job_id, "state": "escalated_desktop", "handover": job.get("handover") or {}, "evidence_relpath": detail.get("av_result_evidence", job.get("evidence_relpath", "")), "cached": True}
            if cached_state == "stopped_verification":
                return {"job_id": job_id, "state": "stopped_verification", "evidence_relpath": detail.get("av_result_evidence", job.get("evidence_relpath", "")), "cached": True}
        if not cached_state:
            if stage == "cleared" and job["status"] in ("verification", "in_progress"):
                return {"job_id": job_id, "state": "cleared", "can_submit": True, "evidence_relpath": job.get("evidence_relpath", ""), "cached": True}
            if stage == "desktop" and job["status"] == "verification":
                return {"job_id": job_id, "state": "escalated_desktop", "handover": job.get("handover") or {}, "evidence_relpath": job.get("evidence_relpath", ""), "cached": True}
            if stage == "stopped" and job["status"] == "verification":
                return {"job_id": job_id, "state": "stopped_verification", "evidence_relpath": job.get("evidence_relpath", ""), "cached": True}
        page_url = str(getattr(self.page, "url", "") or "")
        if not same_domain(urlsplit(page_url).hostname, job["domain"]):
            raise ValueError(f"AV page escaped approved job domain {job['domain']}: {safe_url(page_url)}")
        self._invalidate_page_caches(job_id)
        self._charge_turn(job_id)
        still_gated = bool(self.page.evaluate(VISIBLE_CAPTCHA_JS))
        prior_actions = int(detail.get("av_action_count") or 0)
        ev_rel = self._save_evidence(job_id, "av_result", {
            "at": now_iso(), "url": safe_url(self.page.url), "still_gated": still_gated, "reason": reason,
            "actions": prior_actions, "screenshots": int(detail.get("av_screenshots") or 0),
            "last_screenshot": detail.get("av_last_screenshot", ""),
        })
        started = float(detail.get("av_started_epoch") or 0)
        elapsed = round(max(0.0, time.time() - started), 2) if started else 0.0
        interaction_patch = {} if prior_actions > 0 else {"av_interaction_attempts": 1, "av_interactions": 1}
        metric_patch = verification_metrics_patch(
            job, av_seconds=elapsed, av_passed=(1 if not still_gated else 0), **interaction_patch,
        )
        if not still_gated:
            if batch["verification_mode"] == "deferred_av_then_skydive" and job["status"] == "verification":
                updated = self.ledger.transition_job(job_id, actor=self.owner, new_status="in_progress", evidence_relpath=ev_rel, detail_patch={"av_stage": "cleared", "av_outcome": "cleared", "verification_cleared": True, "av_result_state": "cleared", "av_result_status": "in_progress", "av_result_evidence": ev_rel, **metric_patch})
                self.current_job = updated
                return {"job_id": job_id, "state": "cleared", "can_submit": True, "status": "in_progress", "actions": prior_actions, "evidence_relpath": ev_rel}
            updated = self.ledger.transition_job(job_id, actor=self.owner, evidence_relpath=ev_rel, detail_patch={"av_stage": "cleared", "av_outcome": "cleared", "av_result_state": "cleared", "av_result_status": job["status"], "av_result_evidence": ev_rel, **metric_patch})
            self.current_job = updated
            return {"job_id": job_id, "state": "cleared", "can_submit": True, "actions": prior_actions, "evidence_relpath": ev_rel}
        if batch["verification_mode"] in ("av_then_skydive", "deferred_av_then_skydive"):
            ident = self._persist_handover_and_retain(job_id)
            updated = self.ledger.transition_job(job_id, actor=self.owner, new_status="verification", evidence_relpath=ev_rel, detail_patch={"av_stage": "desktop", "av_outcome": "escalated", "reason": "AV still gated; retained page for Stage-2 desktop", "av_result_state": "escalated_desktop", "av_result_status": "verification", "av_result_evidence": ev_rel, **metric_patch})
            self.current_job = updated
            return {"job_id": job_id, "state": "escalated_desktop", "handover": ident, "actions": prior_actions, "evidence_relpath": ev_rel}
        updated = self.ledger.transition_job(job_id, actor=self.owner, new_status="verification", evidence_relpath=ev_rel, detail_patch={"av_stage": "stopped", "av_outcome": "blocked", "reason": "AV gated and batch mode is av_first", "av_result_state": "stopped_verification", "av_result_status": "verification", "av_result_evidence": ev_rel, **metric_patch})
        self.current_job = updated
        return {"job_id": job_id, "state": "stopped_verification", "actions": prior_actions, "evidence_relpath": ev_rel}

    def _select_combobox(self, loc: Any, label: str) -> None:
        """Click-option selection with keyboard ArrowDown/typeahead fallback (1:1 legacy parity)."""
        loc.click(timeout=2000)
        self.page.wait_for_timeout(200)
        opt = self.page.get_by_role("option", name=re.compile(f"^{re.escape(label)}$", re.I))
        if opt.count() == 1 and opt.is_visible():
            opt.click(timeout=2500)
            try:
                selected = (loc.inner_text(timeout=1500) or "").strip()
                if selected and label.casefold() not in selected.casefold():
                    raise ValueError(f"Combobox click readback mismatch: expected {label}, got {selected[:40]}")
            except ValueError:
                raise
            except Exception:
                pass
            return
        # Keyboard fallback for custom combobox widgets
        self.page.keyboard.type(label, delay=20)
        self.page.wait_for_timeout(150)
        self.page.keyboard.press("ArrowDown")
        self.page.keyboard.press("Enter")
        selected = (loc.inner_text(timeout=1500) or "").strip()
        if label.casefold() not in selected.casefold():
            raise ValueError(f"Combobox option not selected via click or keyboard fallback: {label}")

    def site_finish(self, job_id: str, *, status: str | None = None, reason: str = "", reusable: str | None = None) -> dict[str, Any]:
        """Finalize site status (non-positive only) OR preserve trusted positive status while recording reusable metadata (P1-R3-10)."""
        self._require_active(job_id)
        self.ledger.assert_no_desktop_conflict()
        cur = self.ledger.get_job(job_id)
        if status is not None:
            if status in POSITIVE_STATUSES:
                if cur["status"] != status or not cur["native_receipt"]:
                    raise StateTransitionError(f"Status '{status}' cannot be set directly via site_finish; use form_submit, backend_evidence, or public verify.")
                new_st = None
            elif status in AGENT_REPORTABLE_STATUSES:
                new_st = status
            else:
                raise StateTransitionError(f"Status '{status}' is not allowed via site_finish")
        else:
            new_st = None
        if new_st == "verification":
            self._persist_handover_and_retain(job_id)
        patch: dict[str, Any] = {"reason": reason} if reason else {}
        if new_st == "verification":
            patch.update(encountered_patch(cur))
        updated = self.ledger.transition_job(job_id, actor=self.owner, new_status=new_st, reusable=reusable, detail_patch=patch or None, trusted_evidence=False)
        self._close_managed_pages(keep_retained=True)
        self.current_job = None
        self._invalidate_page_caches()
        self._last_screen_summary = {}
        remaining = [j for j in self.ledger.list_jobs(self.batch_id, brand=self.brand_name) if j["status"] in ("queued", "in_progress") and j["id"] != job_id]
        nxt = {"id": remaining[0]["id"], "domain": remaining[0]["domain"], "entry_url": remaining[0]["entry_url"]} if remaining else None
        return {"job_id": job_id, "status": updated["status"], "reusable": updated["reusable"], "next_job": nxt, "done": nxt is None}

    def _require_active(self, job_id: str) -> None:
        if not self.current_job or self.current_job["id"] != job_id or self.page is None:
            raise ValueError(f"No active browser page bound to job {job_id}; call site_open first")

    def dispatch_rpc(self, req: dict[str, Any]) -> dict[str, Any]:
        op = str(req.get("op") or "").strip()
        if op not in READONLY_RPC_OPS:
            self.ledger.assert_batch_authorized(self.batch_id, brand=self.brand_name)
        if op == "ping":
            return {"brand": self.brand_name, "batch_id": self.batch_id, "active_job": self.current_job["id"] if self.current_job else None, "pending_readbacks": len(self._readbacks)}
        if op == "site_open":
            return self.site_open(job_id=req.get("job_id"), entry_url=req.get("entry_url"))
        if op == "site_navigate":
            return self.site_navigate(str(req["job_id"]), str(req["url"]))
        if op == "check_duplicates":
            return self.check_duplicates(
                str(req["job_id"]), container_selector=str(req.get("container_selector", "main")),
                refresh=req.get("refresh") is True,
            )
        if op == "oauth_login":
            return self.oauth_login(str(req["job_id"]), provider=str(req.get("provider", "google")))
        if op == "oauth_continue":
            return self.oauth_continue(str(req["job_id"]))
        if op == "auth_links":
            return self.auth_links(str(req["job_id"]))
        if op == "auth_navigate":
            return self.auth_navigate(str(req["job_id"]), str(req["url"]))
        if op == "auth_fill":
            return self.auth_fill(str(req["job_id"]), fields_map=req.get("fields_map"), checks=req.get("checks"), uploads=req.get("uploads"), snapshot_id=req.get("snapshot_id"))
        if op == "auth_submit":
            return self.auth_submit(str(req["job_id"]), str(req["submit_selector"]), snapshot_id=req.get("snapshot_id"), method=str(req.get("method", "")))
        if op == "email_progress":
            return self.email_progress(str(req["job_id"]), method=str(req.get("method", "email_link")), step=str(req.get("step", "sent")), note=str(req.get("note", "")))
        if op == "form_inspect":
            return self.form_inspect(str(req["job_id"]), scope=str(req.get("scope", "form")), refresh=bool(req.get("refresh", False)))
        if op == "select_options":
            return self.select_options(str(req["job_id"]), str(req["selector"]), query=str(req.get("query", "")), snapshot_id=req.get("snapshot_id"))
        if op == "interact_step":
            return self.interact_step(str(req["job_id"]), str(req["selector"]), snapshot_id=req.get("snapshot_id"))
        if op == "form_fill":
            return self.form_fill(str(req["job_id"]), fields_map=req.get("fields_map"), checks=req.get("checks"), uploads=req.get("uploads"), target_url=str(req.get("target_url", "")), snapshot_id=req.get("snapshot_id"))
        if op == "playbook_apply":
            return self.playbook_apply(str(req["job_id"]), values=req.get("values") or {}, dry_run=bool(req.get("dry_run", False)))
        if op == "execute_playbook":
            return self.execute_playbook(str(req["job_id"]), dry_run=bool(req.get("dry_run", False)))
        if op == "form_submit":
            # P0-03: Agent RPC form_submit ALWAYS enforces in-site duplicate check & free-plan gate (cannot be bypassed by caller flags)
            return self.form_submit(str(req["job_id"]), fields_map=req.get("fields_map"), checks=req.get("checks"), uploads=req.get("uploads"), submit_selector=str(req.get("submit_selector", 'button[type="submit"]')), target_url=str(req.get("target_url", "")), match_urls=req.get("match_urls"), idempotency_key=req.get("idempotency_key"), dry_run=bool(req.get("dry_run", False)), snapshot_id=req.get("snapshot_id"), require_duplicate_check=True, require_free_listing=True)
        if op == "schedule_cooldown":
            return self.ledger.schedule_cooldown(str(req["job_id"]), minutes=int(req.get("minutes", 10)), reason=str(req.get("reason", "network failure")), batch_id=self.batch_id, brand=self.brand_name, owner=self.owner)
        if op == "poll_readbacks":
            return {"readbacks": self.poll_readbacks(settle_ms=int(req.get("settle_ms", 300)), max_wait_ms=int(req.get("max_wait_ms", 2000)))}
        if op == "backend_evidence":
            return self.backend_evidence(str(req["job_id"]), row_selector=str(req.get("row_selector", "table tr, [role='row'], .submission-item")))
        if op == "av_start":
            return self.av_start(str(req["job_id"]), note=str(req.get("note", "")))
        if op == "av_observe":
            return self.av_observe(str(req["job_id"]))
        if op == "av_screenshot":
            return self.av_screenshot(str(req["job_id"]), full_page=bool(req.get("full_page", False)), selector=str(req.get("selector", "")), clip=req.get("clip"), label=str(req.get("label", "")))
        if op == "av_click":
            return self.av_click(str(req["job_id"]), x=req.get("x"), y=req.get("y"), selector=str(req.get("selector", "")), button=str(req.get("button", "left")), click_count=int(req.get("click_count", 1)))
        if op == "av_drag":
            return self.av_drag(str(req["job_id"]), from_x=req.get("from_x"), from_y=req.get("from_y"), to_x=req.get("to_x"), to_y=req.get("to_y"), steps=int(req.get("steps", 12)))
        if op == "av_type":
            return self.av_type(str(req["job_id"]), str(req.get("text", "")), selector=str(req.get("selector", "")), clear=bool(req.get("clear", True)))
        if op == "av_key":
            return self.av_key(str(req["job_id"]), str(req.get("key", "")))
        if op == "av_wait":
            return self.av_wait(str(req["job_id"]), ms=int(req.get("ms", 800)))
        if op == "av_scroll":
            return self.av_scroll(str(req["job_id"]), dy=req.get("dy", 400))
        if op == "av_result":
            return self.av_result(str(req["job_id"]), reason=str(req.get("reason", "recheck")))
        if op == "site_finish":
            return self.site_finish(str(req["job_id"]), status=req.get("status"), reason=str(req.get("reason", "")), reusable=req.get("reusable"))
        raise ValueError(f"Unknown RPC op: {op}")


def serve_uds_rpc(session: BrandBrowserSession, sock_path: Path, *, client_timeout: float = 30.0) -> None:
    lock_fh = sock_path.with_suffix(".lock").open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        lock_fh.close()
        raise RuntimeError(f"Another session daemon already owns socket {sock_path.name}") from exc
    if sock_path.exists():
        sock_path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(sock_path)); os.chmod(sock_path, 0o600); srv.listen(8)
        while True:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(client_timeout)
                req: dict[str, Any] = {}
                try:
                    buf = bytearray()
                    while len(buf) < 512 * 1024:
                        chunk = conn.recv(65536)
                        if not chunk: break
                        buf.extend(chunk)
                        if b"\n" in chunk: break
                    if not buf: continue
                    req = json.loads(buf.decode("utf-8").splitlines()[0])
                    if req.get("op") == "quit":
                        qreply = _cap_rpc_payload(session.redactor.scrub_obj({"ok": True, "request_id": req.get("request_id"), "result": {"quitting": True}}))
                        conn.sendall((json.dumps(qreply, ensure_ascii=False) + "\n").encode("utf-8"))
                        return
                    reply = _cap_rpc_payload(session.redactor.scrub_obj({"ok": True, "request_id": req.get("request_id"), "result": session.dispatch_rpc(req)}))
                except TimeoutError:
                    reply = _cap_rpc_payload({"ok": False, "error": "Client read timed out"})
                except Exception as exc:
                    reply = _cap_rpc_payload(session.redactor.scrub_obj({"ok": False, "request_id": req.get("request_id"), "error": str(exc)}))
                try:
                    conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                except OSError:
                    pass
    finally:
        srv.close()
        if sock_path.exists(): sock_path.unlink()
        try: fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally: lock_fh.close()


def call_uds_rpc(sock_path: Path, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
        cli.settimeout(timeout); cli.connect(str(sock_path))
        cli.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = bytearray()
        while len(buf) < 1024 * 1024:
            chunk = cli.recv(65536)
            if not chunk: break
            buf.extend(chunk)
            if b"\n" in chunk: break
        return json.loads(buf.decode("utf-8").splitlines()[0])


def run_session(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd session", description="Serve or call per-brand browser RPC sessions.")
    sub = parser.add_subparsers(dest="subcmd", required=True)
    p_srv = sub.add_parser("serve"); p_srv.add_argument("--batch", required=True); p_srv.add_argument("--brand", required=True); p_srv.add_argument("--owner", default="worker"); p_srv.add_argument("--env", default=None)
    p_call = sub.add_parser("call"); p_call.add_argument("--brand", required=True); p_call.add_argument("--json", dest="json_payload", required=True); p_call.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(list(argv))
    if args.subcmd == "call":
        sock = session_socket_path(args.brand, base=base)
        if not sock.exists():
            print(json.dumps({"ok": False, "error": f"No active session socket for {args.brand}: {sock}"}, ensure_ascii=False), file=sys.stderr); return 2
        try:
            reply = call_uds_rpc(sock, json.loads(args.json_payload), timeout=args.timeout)
            print(json.dumps(reply, ensure_ascii=False, indent=2))
            return 0 if reply.get("ok") else 1
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 2
    try:
        env = load_env(args.env, base=base, strict_permissions=True)
        sess = BrandBrowserSession(env=env, ledger=Ledger(env.global_.paths.db_file, base=base, redactor=SecretRedactor.from_env(env)), batch_id=args.batch, brand_name=args.brand, owner=args.owner, base=base)
        info = sess.connect_cdp()
        sock = session_socket_path(args.brand, base=base)
        print(json.dumps({"ok": True, "listening": str(sock), **info}, ensure_ascii=False), flush=True)
        try: serve_uds_rpc(sess, sock)
        finally: sess.close()
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr); return 2


__all__ = ["BrandBrowserSession", "MAX_RPC_RESULT_BYTES", "call_uds_rpc", "capture_page_identity", "resolve_control_selector", "run_session", "serve_uds_rpc", "validate_submit_destination"]

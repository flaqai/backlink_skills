"""Strict parsed-URL target matching, failure-precedent receipt verdicts, and leak-free incremental observer."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote_plus, urlsplit, urlunsplit
from uuid import uuid4

from .config import SecretRedactor
from .paths import append_local_log
from .recon import clean_url, same_domain

POSITIVE_KINDS = frozenset({"submitted", "received", "review", "backend"})
NATIVE_POSITIVE_KINDS = frozenset({"submitted", "received", "review"})
NEGATION_RE = re.compile(
    r"(?i)(?:not|never) (?:been )?(?:successfully )?(?:submitted|received)|"
    r"\b(?:if|when|once) your (?:tool|submission|request) (?:was|has been|is) (?:successfully )?received|"
    r"submission unsuccessful|failed to submit|未提交|没[有]?保存|提交失败"
)
NON_SUBMIT_PATH_RE = re.compile(
    r"(?i)/(?:analytics|telemetry|metrics|track(?:ing)?|collect|beacon|events?|log|ping|heartbeat|autosave|draft|upload[-_]?image|preview|validate[-_]?field)(?:/|$)"
)
DOM_SCAN_JS = r"""(rootEl) => {
  const rules = [
    ['review', /your (?:tool|submission|request|suggestion|listing|product|startup|app) (?:was|has been|is) (?:successfully )?submitted for (?:admin )?review|your (?:tool|submission|request) (?:is|has been) (?:now )?(?:pending|queued|awaiting) (?:admin )?review|your tool is in the review queue|we(?:'|’)ll review your tool|we review every submission|已提交审核|等待审核|进入审核队列/i],
    ['submitted', /(?:your )?(?:tool|submission|request|suggestion|listing|product|startup|app) (?:was|has been|is) (?:successfully )?submitted|successfully submitted|submitted successfully|submission successful|submission was successful|thank\s*you for your response|you(?:'|’)re in the (?:free |waiting )?queue|提交成功|已成功提交|投稿成功/i],
    ['received', /your (?:tool|submission|request|suggestion|listing|product|startup|app) (?:was|has been|is) (?:successfully )?received\b|submission received|we (?:have )?received your (?:submission|request|tool)|(?:thank\s*you|thanks) for (?:your )?(?:submission|submitting)|已收到您的(?:提交|投稿|申请)/i],
    ['pending', /\b(?:pending(?: review| approval)?|awaiting approval|review queue|under review)\b|待审核|审核中/i],
    ['challenge', /(?:re[ -]?captcha|hcaptcha|turnstile|captcha).{0,45}(?:failed|invalid|expired|required|please try again)|(?:please|must).{0,20}(?:verify you are human|complete (?:the )?(?:verification|captcha))|verification needed|人机验证(?:失败|已过期)|请完成(?:人机|安全)验证/i],
    ['error', /submission failed|request failed|there was an error trying to send|failed to send|please try again later|invalid (?:email|url)|required field|something went wrong|提交失败|发送失败/i],
    ['placeholder', /placeholder|form not configured|demo form|not saved|changes not saved/i]
  ];
  const skip = 'script,style,textarea,input,select,option,template,noscript,iframe,[hidden],nav,footer,aside,.sidebar,.related,.recent-submissions,.latest-tools,.advertisement,.ads,[data-ad]';
  const visible = e => !!e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden' && getComputedStyle(e).display !== 'none';
  const base = rootEl || document.body;
  if (!base) return [];
  const found = [];
  const visit = (raw, role) => {
    const s = (raw || '').trim().replace(/\s+/g, ' ');
    if (!s || s.length > 420) return;
    let m = false;
    for (const [kind, rule] of rules) { if (rule.test(s)) { found.push({kind, text: s}); m = true; break; } }
    if (role && !m) found.push({kind: 'notice', text: s});
  };
  const w = document.createTreeWalker(base, NodeFilter.SHOW_TEXT);
  for (let n; (n = w.nextNode());) { const e = n.parentElement; if (e && !e.closest(skip) && visible(e)) visit(n.textContent, false); }
  for (const e of base.querySelectorAll('[role=alert],[role=status],.toast,.notice,.wpcf7-response-output,.elementor-message,.gform_confirmation_message')) {
    if (!e.closest(skip) && visible(e)) visit(e.innerText, true);
  }
  return found;
}"""

_ACTIVE_DISPATCHERS: dict[int, Callable[[Any], None]] = {}


@dataclass(frozen=True)
class ReceiptVerdict:
    matched: bool
    status: str
    observation: str
    quote: str = ""


def safe_url(url: str) -> str:
    u = urlsplit(str(url or ""))
    return urlunsplit((u.scheme, u.hostname or "", u.path, "", ""))[:350]


def normalize_url_token(url: str) -> tuple[str, str]:
    u = urlsplit(str(url or "").strip())
    return (u.hostname or "").lower().removeprefix("www."), u.path.rstrip("/")


def url_matches_target(candidate_url: str, target_url: str) -> bool:
    """Compare parsed URL scheme, authority, effective port & path strictly (P0-R4-02/04)."""
    try:
        cu, tu = urlsplit(str(candidate_url or "").strip()), urlsplit(str(target_url or "").strip())
        cport, tport = cu.port, tu.port
    except ValueError:
        return False
    cs, ts = cu.scheme.lower(), tu.scheme.lower()
    if cs not in ("http", "https") or ts not in ("http", "https") or cs != ts:
        return False
    ch = (cu.hostname or "").lower().removeprefix("www.")
    th = (tu.hostname or "").lower().removeprefix("www.")
    if not ch or ch != th:
        return False
    if (cport is not None and cport <= 0) or (tport is not None and tport <= 0):
        return False
    c_eff = (443 if cs == "https" else 80) if cport is None else cport
    t_eff = (443 if ts == "https" else 80) if tport is None else tport
    if c_eff != t_eff:
        return False
    return cu.path.rstrip("/") == tu.path.rstrip("/")


def _iter_json_strings(obj: Any, depth: int = 0) -> list[str]:
    if depth > 4:
        return []
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _iter_json_strings(v, depth + 1)]
    if isinstance(obj, list):
        return [s for v in obj for s in _iter_json_strings(v, depth + 1)]
    return []


def body_contains_target(body: str, target_url: str) -> bool:
    """Parse JSON or form field boundaries BEFORE percent-decoding so nested encoded URLs cannot spoof matches (P0-R4-04)."""
    host, path = normalize_url_token(target_url)
    if not host or not body:
        return False
    bare_expected = f"{host}{path}".lower()

    def _val_matches(val: str) -> bool:
        s = val.strip().replace("\\/", "/")
        if not s:
            return False
        if "://" in s:
            return url_matches_target(s, target_url)
        return s.lower().removeprefix("www.").rstrip("/") == bare_expected

    stripped = body.strip()
    if stripped.startswith(("{", "[")):
        try:
            return any(_val_matches(s) for s in _iter_json_strings(json.loads(stripped)))
        except Exception:
            pass
    for part in re.split(r"[&\r\n]+", body):
        if "=" not in part:
            continue
        raw_k, raw_v = part.split("=", 1)
        key = unquote_plus(raw_k).strip()
        if not re.match(r"^[A-Za-z0-9_.\[\]-]{1,80}$", key):
            continue
        if _val_matches(unquote_plus(raw_v).strip().strip("\"'")):
            return True
    return False


def inspect_json_outcome(data: Any, depth: int = 0) -> tuple[str, str] | None:
    if depth > 2 or not isinstance(data, dict):
        return None
    status = str(data.get("status") or "").strip().lower()
    if data.get("success") is False or data.get("ok") is False or bool(data.get("error")) or status in {"error", "failed", "failure", "rejected", "invalid"}:
        return ("failure", "explicit failure")
    if data.get("success") is True:
        return ("success", "success=true")
    if data.get("ok") is True:
        return ("success", "ok=true")
    if status in {"success", "submitted", "received", "pending", "queued", "awaiting approval", "in review"}:
        return ("success", f"status={status}")
    for key in ("data", "result"):
        nested = inspect_json_outcome(data.get(key), depth + 1)
        if nested:
            return nested
    return None


def build_request_matcher(
    domain: str,
    *,
    target_url: str = "",
    tool_name: str = "",
    submit_action_url: str = "",
    allowed_endpoints: list[str] | None = None,
) -> Callable[[Any], bool]:
    name_pat = re.compile(r"(?i)(?<![a-z0-9])" + re.escape(tool_name.strip()) + r"(?![a-z0-9])") if tool_name.strip() else None
    action_norm = safe_url(submit_action_url).rstrip("/") if submit_action_url else ""
    endpoints = [u.split("?")[0].rstrip("/") for u in (allowed_endpoints or []) if u.startswith("https://")]

    def _matches(request: Any) -> bool:
        if str(getattr(request, "method", "") or "").upper() not in ("POST", "PUT", "PATCH"):
            return False
        req_url = str(getattr(request, "url", "") or "")
        u = urlsplit(req_url)
        if NON_SUBMIT_PATH_RE.search(u.path or ""):
            return False
        host_ok = same_domain(u.hostname, domain)
        req_base = safe_url(req_url).rstrip("/")
        ep_ok = any(req_base == ep or req_base.startswith(ep + "/") for ep in endpoints)
        action_ok = bool(action_norm and req_base == action_norm)
        if not (host_ok or ep_ok):
            return False
        ctype = str((getattr(request, "headers", None) or {}).get("content-type", "")).lower()
        raw_body = getattr(request, "post_data", None) or ""
        if "multipart/form-data" in ctype:
            if raw_body:
                return bool((target_url and body_contains_target(raw_body, target_url)) or (name_pat and name_pat.search(raw_body) and (action_ok or ep_ok)))
            return bool(action_ok or ep_ok)
        if not raw_body:
            return False
        if target_url and body_contains_target(raw_body, target_url):
            return True
        return bool(name_pat and name_pat.search(unquote_plus(raw_body)) and (action_ok or ep_ok))

    return _matches


def evaluate_receipt(
    events: list[dict[str, Any]],
    *,
    before_url: str,
    matched_requests: int,
    extra_positive_patterns: Sequence[tuple[str, str]] = (),
) -> ReceiptVerdict:
    """Explicit API/HTTP failure & challenge ALWAYS take precedence over generic DOM copy (P0-R3-01)."""
    kinds = {e.get("kind") for e in events}
    if "challenge" in kinds:
        ev = next(e for e in events if e.get("kind") == "challenge")
        return ReceiptVerdict(False, "challenge", "Visible verification challenge detected", ev.get("text", ""))
    if "placeholder" in kinds:
        ev = next(e for e in events if e.get("kind") == "placeholder")
        return ReceiptVerdict(False, "error", "Placeholder/demo form response detected", ev.get("text", ""))
    if "json_failure" in kinds:
        ev = next(e for e in events if e.get("kind") == "json_failure")
        return ReceiptVerdict(False, "error", "Submission API returned explicit failure/HTTP error", str(ev.get("text", ""))[:180])
    if "error" in kinds and not (kinds & POSITIVE_KINDS):
        ev = next(e for e in events if e.get("kind") == "error")
        return ReceiptVerdict(False, "error", "Explicit form submission error", ev.get("text", ""))

    pos = [e for e in events if e.get("kind") in POSITIVE_KINDS and not NEGATION_RE.search(str(e.get("text") or ""))]
    if not pos and extra_positive_patterns:
        for ev in events:
            # P0-07: Never match extension DOM receipt patterns against URL navigation events
            if ev.get("kind") in ("navigation", "request", "response", "error", "json_failure", "challenge", "placeholder"):
                continue
            txt = str(ev.get("text") or "")
            if not txt or NEGATION_RE.search(txt):
                continue
            for kind_name, pat in extra_positive_patterns:
                if re.search(pat, txt, re.I):
                    pos.append({"kind": kind_name, "text": txt, "url": ev.get("url", "")})
                    break
    if pos:
        native = [e for e in pos if e.get("kind") in NATIVE_POSITIVE_KINDS]
        chosen = native[0] if native else pos[0]
        if matched_requests >= 1 or (chosen.get("kind") == "backend" and chosen.get("trusted_host", True) is True):
            status = "awaiting_approval" if chosen.get("kind") in ("review", "awaiting_approval") else "submitted"
            return ReceiptVerdict(True, status, f"Confirmed {chosen['kind']} receipt", str(chosen.get("text", ""))[:180])
        return ReceiptVerdict(False, "outcome_unknown", "Positive DOM copy seen without correlated submit request", str(chosen.get("text", ""))[:180])

    json_ok = [e for e in events if e.get("kind") == "json_success"]
    if json_ok and matched_requests >= 1:
        return ReceiptVerdict(True, "submitted", f"Confirmed JSON response receipt ({json_ok[0].get('text', '')})", str(json_ok[0].get("text", ""))[:180])
    if matched_requests >= 1:
        nav = [e for e in events if e.get("kind") == "navigation" and e.get("url") and e.get("url") != before_url]
        # P0-07: Word-bounded final path check; explicitly reject negated or preview paths (/unsuccessful, /not-submitted, /not-received, /not-successful, /review/..., /preview)
        if nav:
            nav_path = urlsplit(str(nav[-1]["url"])).path or ""
            if (
                not re.search(
                    r"(?i)(?:unsuccessful|not[-_]?(?:submitted|successful|received|confirmed|approved)|failed|error|preview|review|confirm|rejected|declined|cancel(?:led|ed)?)",
                    nav_path,
                )
                and re.search(r"(?i)(?:^|[/\-_])(?:thank(?:s|[-_]?you)?|success(?:ful)?|submitted|received)(?:$|[/\-_.])", nav_path)
            ):
                return ReceiptVerdict(True, "submitted", "Confirmed post-submit confirmation URL redirect", nav[-1]["url"])
        return ReceiptVerdict(False, "outcome_unknown", "Matched submit request sent, no clear confirmation receipt observed")
    return ReceiptVerdict(False, "outcome_unknown", "No matched submit request or receipt signal observed")


class ReceiptObserver:
    """Leak-free incremental observer tracking BOTH matched AND total mutating requests (P0-R3-04, P2-R3-02)."""

    def __init__(
        self,
        page: Any,
        *,
        redactor: SecretRedactor | None = None,
        matches_request: Callable[[Any], bool] | None = None,
        before_url: str | None = None,
        baseline: set[tuple[str, str]] | None = None,
        extra_positive_patterns: Sequence[tuple[str, str]] = (),
    ) -> None:
        self.page = page
        self.redactor = redactor or SecretRedactor()
        self.matches_request = matches_request
        self.extra_positive_patterns = tuple(extra_positive_patterns)
        self.before_url = safe_url(before_url if before_url is not None else page.url)
        raw_before = before_url if before_url is not None else getattr(page, "url", "")
        self.before_full_url = clean_url(raw_before) or str(raw_before or "")
        self.events: list[dict[str, Any]] = []
        self.seen: set[tuple[str, str]] = set()
        self.baseline: set[tuple[str, str]] = set(baseline) if baseline is not None else set()
        self.matched_requests = 0
        self.total_mutating_requests = 0
        self._matched_ids: set[int] = set()
        self._pending_matched_ids: set[int] = set()
        self._obs_key = f"__spd_obs_{uuid4().hex[:8]}"
        self._nav_seq = 0
        self._last_full_url = self.before_full_url
        self._closed = False
        if baseline is None:
            for item in self._scan_dom():
                self.baseline.add((item["kind"], item["text"]))
        self._install_listeners()

    _PAGE_DOM_KINDS = frozenset({"submitted", "received", "review", "pending", "awaiting_approval", "error", "challenge", "placeholder", "notice", "dom"})

    def _record(self, kind: str, text: str, *, url: str = "", trusted_host: bool = True) -> None:
        if self._closed:
            return
        clean_text = self.redactor.scrub(text, max_len=240)
        key = (kind, clean_text)
        if key in self.baseline or key in self.seen:
            return
        self.seen.add(key)
        self.events.append({"kind": kind, "text": clean_text, "url": safe_url(url or self.page.url), "trusted_host": trusted_host})

    def _scan_dom(self) -> list[dict[str, str]]:
        try:
            raw = self.page.evaluate(DOM_SCAN_JS) or []
            out: list[dict[str, str]] = []
            for x in raw:
                if not isinstance(x, dict):
                    continue
                k = str(x.get("kind") or "")
                # Never allow page-evaluated DOM scanner to forge privileged host-only kinds (e.g. 'backend', 'json_success')
                if k not in self._PAGE_DOM_KINDS:
                    continue
                out.append({"kind": k, "text": self.redactor.scrub(str(x.get("text") or ""), max_len=240)})
            return out
        except Exception as exc:
            append_local_log("receipt_errors", {"op": "scan_dom", "error": str(exc)[:160]}, error_code="scan_dom_failed", redactor=self.redactor)
            return []

    def _install_listeners(self) -> None:
        pid = id(self.page)
        _ACTIVE_DISPATCHERS[pid] = self._on_dom_batch
        try:
            if not getattr(self.page, "_spd_binding_installed", False):
                def _router(_src: Any, items: Any) -> None:
                    cb = _ACTIVE_DISPATCHERS.get(pid)
                    if cb is not None:
                        cb(items)
                self.page.expose_binding("__spd_ev_dispatch", _router)
                try:
                    setattr(self.page, "_spd_binding_installed", True)
                except Exception:
                    pass
            self.page.evaluate(
                f"""() => {{
                  const scan = {DOM_SCAN_JS}; const flag = {json.dumps(self._obs_key)};
                  let timer = null; const pending = new Set();
                  const flush = () => {{
                    timer = null;
                    if (!window[flag] || !pending.size) {{ pending.clear(); return; }}
                    const roots = [...pending]; pending.clear(); const items = [];
                    for (const r of roots) {{ if (r && r.isConnected) items.push(...scan(r)); }}
                    if (items.length && window.__spd_ev_dispatch) window.__spd_ev_dispatch(items);
                  }};
                  const obs = new MutationObserver((muts) => {{
                    if (!window[flag]) {{ obs.disconnect(); return; }}
                    for (const m of muts) {{ for (const n of m.addedNodes || []) {{ if (n && n.nodeType === 1) pending.add(n); else if (n && n.parentElement) pending.add(n.parentElement); }} }}
                    if (pending.size && !timer) timer = setTimeout(flush, 150);
                  }});
                  window[flag] = obs;
                  if (document.body) obs.observe(document.body, {{childList: true, subtree: true}});
                }}"""
            )
        except Exception as exc:
            append_local_log("receipt_errors", {"op": "install_observer", "error": str(exc)[:160]}, error_code="install_failed", redactor=self.redactor)
        self.page.on("request", self._on_request)
        self.page.on("response", self._on_response)
        self.page.on("framenavigated", self._on_nav)

    def _on_dom_batch(self, items: Any) -> None:
        if self._closed or not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict) or not item.get("kind") or not item.get("text"):
                continue
            k = str(item["kind"])
            # Reject untrusted page-supplied privileged kinds (e.g. 'backend', 'json_success', 'navigation')
            if k not in self._PAGE_DOM_KINDS:
                continue
            self._record(k, str(item["text"]), trusted_host=False)

    def _on_request(self, request: Any) -> None:
        if self._closed:
            return
        if str(getattr(request, "method", "") or "").upper() in ("POST", "PUT", "PATCH"):
            self.total_mutating_requests += 1
        if self.matches_request is None:
            return
        try:
            if self.matches_request(request):
                self.matched_requests += 1
                self._matched_ids.add(id(request))
                self._pending_matched_ids.add(id(request))
        except Exception as exc:
            append_local_log("receipt_errors", {"op": "on_request", "error": str(exc)[:160]}, error_code="matcher_failed", redactor=self.redactor)

    def _on_response(self, response: Any) -> None:
        if self._closed:
            return
        try:
            req = getattr(response, "request", None)
            if req is None or id(req) not in self._matched_ids:
                return
            self._pending_matched_ids.discard(id(req))
            status = int(getattr(response, "status", 0) or 0)
            headers = getattr(response, "headers", None) or {}
            if status >= 400:
                self._record("json_failure", f"HTTP {status}", url=getattr(response, "url", ""))
                return
            if "json" in str(headers.get("content-type", "")).lower():
                raw_text = response.text()
                if len(raw_text) <= 200_000:
                    outcome = inspect_json_outcome(json.loads(raw_text))
                    if outcome:
                        self._record("json_success" if outcome[0] == "success" else "json_failure", outcome[1], url=getattr(response, "url", ""))
        except Exception as exc:
            append_local_log("receipt_errors", {"op": "on_response", "error": str(exc)[:160]}, error_code="response_parse_failed", redactor=self.redactor)

    def _on_nav(self, frame: Any) -> None:
        if self._closed:
            return
        try:
            if frame == self.page.main_frame:
                cur_full = clean_url(self.page.url) or str(self.page.url or "")
                if cur_full and cur_full != self._last_full_url:
                    self._last_full_url = cur_full
                    self._nav_seq += 1
                    cur_safe = safe_url(cur_full)
                    self._record("navigation", cur_safe, url=cur_safe)
        except Exception:
            return

    def wait_verdict(self, *, settle_ms: int = 800, max_wait_ms: int = 12000) -> tuple[ReceiptVerdict, list[dict[str, Any]]]:
        """Keep generic DOM success provisional while correlated HTTP requests remain pending (P0-R4-01)."""
        deadline = time.monotonic() + (max_wait_ms / 1000.0)
        while time.monotonic() < deadline:
            verdict = evaluate_receipt(self.events, before_url=self.before_url, matched_requests=self.matched_requests, extra_positive_patterns=self.extra_positive_patterns)
            if verdict.status in ("error", "challenge"):
                return verdict, list(self.events)
            if verdict.matched and not self._pending_matched_ids:
                return verdict, list(self.events)
            try:
                self.page.wait_for_timeout(min(settle_ms, 500))
            except Exception:
                break
            if self._nav_seq > 0 or self.matched_requests >= 1:
                for item in self._scan_dom():
                    self._record(item["kind"], item["text"])
        if not self.events:
            for item in self._scan_dom():
                self._record(item["kind"], item["text"])
        final = evaluate_receipt(self.events, before_url=self.before_url, matched_requests=self.matched_requests, extra_positive_patterns=self.extra_positive_patterns)
        if final.matched and self._pending_matched_ids:
            return ReceiptVerdict(False, "outcome_unknown", "Correlated submit request still pending without HTTP response"), list(self.events)
        return final, list(self.events)

    def close(self) -> None:
        self._closed = True
        if _ACTIVE_DISPATCHERS.get(id(self.page)) == self._on_dom_batch:
            _ACTIVE_DISPATCHERS.pop(id(self.page), None)
        try:
            self.page.evaluate(f"() => {{ const o = window[{json.dumps(self._obs_key)}]; if (o && o.disconnect) o.disconnect(); window[{json.dumps(self._obs_key)}] = null; }}")
        except Exception:
            pass
        for ev, fn in (("request", self._on_request), ("response", self._on_response), ("framenavigated", self._on_nav)):
            try:
                self.page.remove_listener(ev, fn)
            except Exception:
                pass


__all__ = [
    "DOM_SCAN_JS", "NEGATION_RE", "NON_SUBMIT_PATH_RE", "ReceiptObserver", "ReceiptVerdict",
    "body_contains_target", "build_request_matcher", "evaluate_receipt",
    "inspect_json_outcome", "safe_url", "url_matches_target",
]

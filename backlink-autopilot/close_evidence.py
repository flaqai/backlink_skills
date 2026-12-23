"""Read-only evidence for one closing action on an already-open page.

No browser actions are performed here. Only matching requests are counted.
Signals contain fixed summaries, never page text, URLs, headers or request bodies.
"""

from __future__ import annotations

from copy import deepcopy
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from html.parser import HTMLParser
import ipaddress
import json
import re
from urllib.parse import parse_qsl, urlsplit


_MAX_BODY = 128 * 1024
_MAX_HTML = 4 * 1024 * 1024
_TEXT = {
    'challenge': '站点提示须先完成验证或登录',
    'error': '站点提示操作出错',
    'review': '站点提示已提交审核或等待批准',
    'submitted': '站点提示提交成功或已收件',
}
_ORDER = ('challenge', 'error', 'review', 'submitted')

# This expression only reads visible DOM text. It neither writes to the page
# nor reads input values, attributes containing secrets, or iframe documents.
_SCAN = r"""() => {
  if (!document.body) return [];
  const words = /submi|receiv|record|review|approv|captcha|verif|human|log.?in|sign.?in|error|fail|invalid|required|wrong|please|submitted|thank|提交|收件|审核|批准|验证|登录|失败|错误|必填|成功/i;
  const skip = 'script,style,textarea,input,select,option,template,noscript,iframe,[hidden],[aria-hidden="true"],[contenteditable]';
  const visible = el => {
    if (!el || el.closest(skip) || !el.getClientRects().length) return false;
    for (let n=el; n; n=n.parentElement) {
      const s=getComputedStyle(n);
      if (s.display==='none' || s.visibility==='hidden' || s.opacity==='0') return false;
    }
    return true;
  };
  const result=new Set();
  const add = (text, el) => {
    text=(text || '').trim().replace(/\s+/g,' ');
    if (text && text.length<=450 && words.test(text) && visible(el)) result.add(text);
  };
  const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
  for (let n; (n=walker.nextNode()) && result.size<250;) add(n.nodeValue,n.parentElement);
  for (const el of document.querySelectorAll('p,h1,h2,h3,[role=status],[role=alert],[aria-live],.toast,.notice,.error,.success')) {
    if (result.size>=250) break;
    if (!el.querySelector('input,textarea,select,[contenteditable],iframe')) add(el.innerText,el);
  }
  return [...result];
}"""

_PATTERNS = {
    'challenge': re.compile(
        r"\bverify (?:that )?you(?: are|'re) (?:a )?human\b|"
        r'\b(?:captcha|human verification|security verification|email verification|verification)\s+(?:is\s+)?(?:required|failed|expired|invalid)\b|'
        r'\b(?:complete|solve|finish) (?:the |a )?(?:captcha|human verification|security check|verification)\b|'
        r'\bverify your (?:email|identity)\b|\b(?:sign|log) in (?:is required|to (?:continue|submit))\b|'
        r'请(?:先|先完成|完成)(?:人机|安全|邮箱|身份)?验证|(?:人机|安全|邮箱|身份)验证(?:失败|已过期|为必填|是必需|后才能)|请先登录', re.I),
    'error': re.compile(
        r'\b(?:submission|request) (?:was |has )?(?:failed|rejected|unsuccessful|denied)\b|'
        r'\b(?:failed|unable|could not|cannot) to (?:submit|save|process)\b|'
        r'\bnot (?:successfully )?(?:submitted|saved|accepted)\b|'
        r'\binvalid (?:email|url|website|field|input)\b|\b(?:email|url|field) (?:is )?(?:invalid|required)\b|'
        r'\b(?:required field|something went wrong|please (?:fill|enter|select)\b|error\s*[:：])|^error[.!]?$|'
        r'提交失败|未能提交|没有提交|未提交成功|提交未成功|请求失败|字段必填|请填写必填|邮箱格式错误|网址格式错误', re.I),
    'review': re.compile(
        r'\b(?:submitted|received|queued) (?:for|to|in) (?:admin(?:istrator)? )?(?:review|approval)\b|'
        r'\b(?:awaiting|pending|under) (?:admin(?:istrator)? )?(?:review|approval)\b|'
        r'已提交(?:至|进行)?审核|已送审|等待审核|等待批准|审核中', re.I),
    'submitted': re.compile(
        r'\b(?:your|this|the) (?:tool|product|listing|submission|request|entry) '
        r'(?:(?:was|has been|is) )?(?:successfully )?(?:submitted|received)\b|'
        r'\b(?:submission|listing) (?:was |has been )?(?:successful|received)\b|'
        r'\b(?:successfully submitted|submitted successfully|thank you for (?:your submission|submitting)|thanks for (?:your submission|submitting))\b|'
        r'\byour response has been recorded\b|'
        r'提交成功|提交已成功|已成功提交|站点已收件|已收到(?:您的|你的)?(?:提交|申请)', re.I),
}
_READ_ENDPOINT = re.compile(
    r'(?:^|/)(?:search|suggest|autocomplete|validate|validation|check|preview|draft|'
    r'analytics|track|tracking|telemetry|events?|collect|captcha|verify|verification)(?:/|$)', re.I)
_GOOGLE_FORM = re.compile(
    r'^/forms/(?:u/\d+/)?d/(?P<public>e/)?(?P<id>[A-Za-z0-9_-]+)/(?P<action>viewform|formResponse)/?$', re.I)


def _host(value):
    """Normalize an exact host, with no wildcard or suffix matching."""
    if not isinstance(value, str) or not value or re.search(r'[\s/@*?#]', value):
        raise ValueError('主机名无效')
    value = value.rstrip('.').lower()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    try:
        value = value.encode('idna').decode('ascii')
    except UnicodeError as exc:
        raise ValueError('主机名无效') from exc
    labels = value.split('.')
    if len(value)>253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', x) for x in labels):
        raise ValueError('主机名无效')
    return value


def _url_parts(value):
    if not isinstance(value, str) or re.search(r'[\x00-\x20\x7f]', value):
        raise ValueError('网址无效')
    try:
        u = urlsplit(value)
        if u.scheme.lower() not in ('http', 'https') or not u.hostname or u.username is not None or u.password is not None:
            raise ValueError('网址无效')
        host = _host(u.hostname)
        port = u.port
    except (ValueError, UnicodeError) as exc:
        raise ValueError('网址无效') from exc
    scheme = u.scheme.lower()
    if port == (443 if scheme == 'https' else 80):
        port = None
    return scheme, host, port, u.path or '/', u.query, u.fragment


def _site_host(value):
    if isinstance(value, str) and '://' in value:
        return _url_parts(value)[1]
    return _host(value)


def _classify(text):
    """Use hashes of matched phrases for baselines. Never retain page text."""
    if not isinstance(text, str):
        return set()
    result = set()
    text = text[:_MAX_BODY]
    for offset in range(0, len(text), 2000):
        chunk = text[max(0, offset-150):offset+2000]
        for kind, pattern in _PATTERNS.items():
            for match in pattern.finditer(chunk):
                phrase = ' '.join(match.group().lower().split())
                result.add((kind, sha256(phrase.encode('utf-8')).digest()))
    return result


def _strings(value, depth=0, budget=None):
    if budget is None:
        budget = [1000]
    if depth>8 or budget[0]<=0:
        return
    budget[0] -= 1
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth+1, budget)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _strings(item, depth+1, budget)


def _query_values(value):
    try:
        return [v for _, v in parse_qsl(value, keep_blank_values=True, max_num_fields=256)]
    except (ValueError, TypeError):
        return []


def _body_values(body, content_type):
    if not isinstance(body, str) or len(body)>_MAX_BODY:
        return []
    media_type = content_type.split(';', 1)[0].strip().lower()
    if media_type == 'multipart/form-data':
        try:
            message = BytesParser(policy=policy.default).parsebytes(
                ('Content-Type: '+content_type+'\r\nMIME-Version: 1.0\r\n\r\n'+body).encode('utf-8'))
            return [part.get_content() for part in message.iter_parts()
                    if not part.get_filename() and part.get_content_type() == 'text/plain']
        except (ValueError, TypeError, UnicodeError):
            return []
    if media_type.endswith('json') or body.lstrip().startswith(('{', '[')):
        try:
            return list(_strings(json.loads(body)))
        except (ValueError, RecursionError):
            return []
    if media_type == 'application/x-www-form-urlencoded' or '=' in body:
        return _query_values(body)
    return [body]


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'template', 'noscript'):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'template', 'noscript') and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _json_signals(value, depth=0):
    """Recognize explicit response messages and statuses, excluding echoed input."""
    if depth>6:
        return set()
    result = set()
    if isinstance(value, str):
        return _classify(value)
    if isinstance(value, list):
        for item in value[:100]:
            result.update(_json_signals(item, depth+1))
        return result
    if not isinstance(value, dict):
        return result
    for key, item in list(value.items())[:150]:
        key = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(key)).lower().replace('-', '_')
        if key in ('success', 'ok') and item is False:
            result.add(('error', b'json-flag'))
        elif key in ('error', 'errors') and item not in (None, False, '', [], {}):
            result.add(('error', b'json-error'))
            result.update(_json_signals(item, depth+1))
        elif key in ('captcha_required', 'verification_required', 'requires_verification', 'requires_captcha') and item is True:
            result.add(('challenge', b'json-challenge'))
        elif key in ('status', 'state', 'result') and isinstance(item, str):
            state = re.sub(r'[\s-]+', '_', item.strip().lower())
            if state in ('submitted', 'received'):
                result.add(('submitted', b'json-status'))
            elif state in ('awaiting_approval', 'pending_approval', 'pending_review', 'under_review'):
                result.add(('review', b'json-status'))
            elif state in ('error', 'failed', 'rejected', 'invalid', 'denied'):
                result.add(('error', b'json-status'))
            elif state in ('captcha_required', 'verification_required', 'verification_failed', 'login_required'):
                result.add(('challenge', b'json-status'))
            else:
                result.update(_classify(item))
        elif key in ('message', 'detail', 'reason', 'status', 'state', 'result', 'data', 'response'):
            result.update(_json_signals(item, depth+1))
    return result


class Evidence:
    """Passive Playwright observer. start/poll/finish never act on the page.

    ``domain`` is the directory host or URL. Its bare/www variants are accepted.
    ``allowed_hosts`` contains separately verified exact hostnames, with no
    implicit subdomains. ``target`` is the product URL, matched as a whole URL.
    An explicitly allowed docs.google.com direct child may submit its own
    Google Form. No other iframe is inspected or counted.
    Both poll and finish return JSON-serializable snapshots. Finish is idempotent.
    """

    def __init__(self, page, domain, target, *, allowed_hosts=()):
        self.page = page
        site = _site_host(domain)
        bare = site[4:] if site.startswith('www.') else site
        self._hosts = {bare, 'www.'+bare}
        self._verified_hosts = {_host(host) for host in allowed_hosts}
        self._hosts.update(self._verified_hosts)
        self._target = _url_parts(target)
        self._requests = {}
        self._listeners = []
        self._scopes = {}
        self._started = False
        self._finished = None
        self._nav_trusted = False

    def _allowed(self, url):
        try:
            return _url_parts(url)[1] in self._hosts
        except (ValueError, TypeError):
            return False

    def _matches_target(self, value):
        try:
            return _url_parts(value.strip()) == self._target
        except (ValueError, TypeError, AttributeError):
            return False

    def _google_form(self, url):
        if 'docs.google.com' not in self._verified_hosts:
            return None
        try:
            scheme, host, port, path, _, _ = _url_parts(url)
            match = _GOOGLE_FORM.fullmatch(path)
            if scheme != 'https' or host != 'docs.google.com' or port is not None or not match:
                return None
            return (bool(match['public']), match['id'], match['action'].lower())
        except (ValueError, TypeError):
            return None

    def _frame_scope(self, frame):
        if frame == self.page.main_frame:
            return ('main',)
        try:
            form = self._google_form(frame.url)
            if frame.parent_frame == self.page.main_frame and form:
                return ('google', form[0], form[1])
        except Exception:
            pass
        return None

    def _match_request(self, request):
        try:
            if request.method.upper() not in ('POST', 'PUT', 'PATCH'):
                return None
            if request.resource_type not in ('document', 'xhr', 'fetch'):
                return None
            frame = request.frame
            scope = self._frame_scope(frame)
            if not scope:
                return None
            if not self._allowed(request.url):
                return None
            url = urlsplit(request.url)
            if scope[0] == 'google':
                form = self._google_form(request.url)
                if request.method.upper() != 'POST' or not form or form[:2] != scope[1:] or form[2] != 'formresponse':
                    return None
            elif _READ_ENDPOINT.search(url.path):
                return None
            if any(self._matches_target(v) for v in _query_values(url.query)):
                return frame, scope
            body = request.post_data
            headers = request.headers or {}
            content_type = next((str(v) for k, v in headers.items() if k.lower()=='content-type'), '')
            if any(self._matches_target(v) for v in _body_values(body, content_type)):
                return frame, scope
            return None
        except Exception:
            # Unreadable requests cannot support a receipt.
            return None

    def _register_scope(self, frame, binding, baseline):
        self._scopes[id(frame)] = dict(frame=frame, binding=binding, baseline=baseline,
                                      before=set(), after=set())

    def _on_request(self, request):
        match = self._match_request(request) if self._started and id(request) not in self._requests else None
        if match:
            frame, binding = match
            if id(frame) not in self._scopes:
                # A newly created frame has no trustworthy pre-action baseline.
                self._register_scope(frame, binding, None)
            self._requests[id(request)] = {
                'request': request, 'response': None, 'status': None,
                'complete': False, 'failed': False, 'processed': False,
                'unreadable': False, 'signals': set(), 'scope': id(frame),
            }

    def _on_response(self, response):
        try:
            request = response.request
            row = self._requests.get(id(request))
            if not row or row['request'] is not request or not self._allowed(response.url):
                return
            if _url_parts(response.url)[1] != _url_parts(request.url)[1]:
                return
            row['response'] = response
            row['status'] = int(response.status)
        except Exception:
            return

    def _on_finished(self, request):
        row = self._requests.get(id(request))
        if row and row['request'] is request:
            row['complete'] = True

    def _on_failed(self, request):
        row = self._requests.get(id(request))
        if row and row['request'] is request:
            row['failed'] = True

    def _on_navigation(self, frame):
        if frame == self.page.main_frame:
            self._nav_trusted = self._allowed(frame.url)

    def _scan_page(self):
        if not self._nav_trusted or not self._allowed(self.page.url):
            return None
        return self._scan(self.page)

    @staticmethod
    def _scan(surface):
        texts = surface.evaluate(_SCAN)
        if not isinstance(texts, list):
            raise ValueError('页面状态无法读取')
        result = set()
        for text in texts[:250]:
            result.update(_classify(text))
        return result

    def _scan_scope(self, scope):
        frame, binding = scope['frame'], scope['binding']
        if binding == ('main',):
            result = self._scan_page()
            return result if self._nav_trusted and self._allowed(self.page.url) else None
        if self._frame_scope(frame) != binding:
            return None
        result = self._scan(frame)
        return result if self._frame_scope(frame) == binding else None

    def start(self):
        if self._started or self._finished is not None:
            raise RuntimeError('取证已启动或结束')
        self._nav_trusted = self._allowed(self.page.url)
        baseline = self._scan_page()
        if baseline is None:
            raise ValueError('原页面不在已确认的站点范围内')
        self._register_scope(self.page.main_frame, ('main',), baseline)
        for frame in getattr(self.page, 'frames', ()):
            binding = self._frame_scope(frame)
            if not binding or binding[0] != 'google':
                continue
            try:
                baseline = self._scan(frame)
            except Exception:
                baseline = None
            self._register_scope(frame, binding, baseline)
        listeners = (
            ('request', self._on_request), ('response', self._on_response),
            ('framenavigated', self._on_navigation), ('requestfinished', self._on_finished),
            ('requestfailed', self._on_failed),
        )
        try:
            for event, callback in listeners:
                self.page.on(event, callback)
                self._listeners.append((event, callback))
        except Exception:
            self._detach()
            raise
        self._started = True
        return self

    def _inspect_response(self, row):
        if row['processed'] or not row['complete'] or row['failed'] or row['response'] is None:
            return
        row['processed'] = True
        response = row['response']
        try:
            headers = {str(k).lower(): str(v) for k, v in (response.headers or {}).items()}
            media_type = headers.get('content-type', '').split(';', 1)[0].strip().lower()
            if row['status'] in (204, 205, 301, 302, 303, 304, 307, 308) or not media_type:
                return
            is_json = media_type == 'application/json' or media_type.endswith('+json')
            is_text = media_type in ('text/plain', 'text/html')
            if not is_json and not is_text:
                return
            limit = _MAX_HTML if media_type == 'text/html' else _MAX_BODY
            length = headers.get('content-length', '')
            if length.isdecimal() and int(length)>limit:
                row['unreadable'] = True
                return
            body = response.text()
            if not isinstance(body, str) or len(body)>limit:
                row['unreadable'] = True
                return
            if not body.strip():
                return
            if is_json:
                row['signals'].update(_json_signals(json.loads(body)))
            elif media_type == 'text/html':
                parser = _HTMLText()
                parser.feed(body)
                # HTML can include page templates. Only use it to veto a receipt.
                row['signals'].update(x for x in _classify(' '.join(parser.parts)) if x[0] in ('challenge', 'error'))
            else:
                row['signals'].update(_classify(body))
        except (ValueError, TypeError, RecursionError):
            row['unreadable'] = True
        except Exception:
            # Response bodies may be unavailable after navigation. Do not infer success.
            row['unreadable'] = True

    def poll(self):
        if self._finished is not None:
            return deepcopy(self._finished)
        if not self._started:
            raise RuntimeError('请先启动取证')
        # Playwright's synchronous calls can dispatch network callbacks while
        # evaluating the page. Scan first, then use the latest event state.
        requested_before_scan = {row['scope'] for row in self._requests.values()}
        scanned = {}
        for key, scope in list(self._scopes.items()):
            if scope['binding'] != ('main',) and key not in requested_before_scan:
                continue
            try:
                scanned[key] = self._scan_scope(scope)
            except Exception:
                scanned[key] = None
        # A matching iframe may first be observed during the main-page scan.
        for key in {row['scope'] for row in self._requests.values()} - scanned.keys():
            try:
                scanned[key] = self._scan_scope(self._scopes[key])
            except Exception:
                scanned[key] = None
        for row in list(self._requests.values()):
            self._inspect_response(row)
        rows = list(self._requests.values())
        responses = [row['status'] for row in rows if row['status'] is not None]
        paired_scopes = {row['scope'] for row in rows if row['complete'] and not row['failed']
                         and row['status'] is not None and 200 <= row['status'] < 400
                         and row['status'] != 304}
        requested_scopes = {row['scope'] for row in rows}
        try:
            page_trusted = self._nav_trusted and self._allowed(self.page.url)
        except Exception:
            page_trusted = False
        scope_unreadable = not page_trusted
        visible = set()
        after = set()
        # Unrelated embedded forms never contribute evidence. Each observed
        # request is bound to its own frame and form ID.
        for key, scope in self._scopes.items():
            is_main = scope['binding'] == ('main',)
            if not is_main and key not in requested_scopes:
                continue
            live = scanned.get(key) if page_trusted else None
            if not is_main and self._frame_scope(scope['frame']) != scope['binding']:
                live = None
            if live is None:
                if is_main or key in requested_scopes:
                    scope_unreadable = True
                continue
            visible.update(x for x in live if x[0] in ('challenge', 'error'))
            if key in paired_scopes:
                if scope['baseline'] is not None:
                    scope['after'].update(live - scope['baseline'] - scope['before'])
                # Even an old visible blocker must prevent a success claim.
                scope['after'].update(x for x in live if x[0] in ('challenge', 'error'))
            else:
                scope['before'].update(live)
            after.update(scope['after'])
        response_signals = set().union(*(row['signals'] for row in rows)) if rows else set()
        kinds = {kind for kind, _ in (after | response_signals | visible)}
        failed = any(row['failed'] or (row['status'] is not None and row['status'] >= 400) for row in rows)
        unreadable = any(row['unreadable'] for row in rows)
        incomplete = any(not row['complete'] or row['status'] is None or not row['processed']
                         for row in rows)
        receipt = ''
        if 'challenge' in kinds:
            outcome = '站点要求先完成验证或登录，收件结果待核实'
        elif 'error' in kinds or failed:
            outcome = '站点或请求出现错误，收件结果待核实'
        elif scope_unreadable:
            outcome = '页面不在已确认范围内或无法读取，收件结果待核实'
        elif unreadable or incomplete:
            outcome = '请求响应尚未完整核实，收件结果待核实'
        elif paired_scopes and 'review' in kinds:
            receipt, outcome = 'awaiting approval', '站点已确认收件，等待审核'
        elif paired_scopes and 'submitted' in kinds:
            receipt, outcome = 'submitted', '站点已确认本次收件'
        elif rows:
            outcome = '已观察到请求，尚无明确收件提示'
        else:
            outcome = '未观察到目标产品的提交请求'
        signals = [{'kind': kind, 'text': _TEXT[kind]} for kind in _ORDER if kind in kinds]
        return dict(requests=len(rows), responses=responses, signals=signals, receipt=receipt, outcome=outcome)

    def _detach(self):
        for event, callback in self._listeners:
            try:
                self.page.remove_listener(event, callback)
            except Exception:
                pass
        self._listeners.clear()

    def finish(self):
        if self._finished is not None:
            return deepcopy(self._finished)
        if not self._started:
            raise RuntimeError('请先启动取证')
        try:
            result = self.poll()
        finally:
            self._started = False
            self._detach()
            self._requests.clear()
        self._finished = deepcopy(result)
        return deepcopy(result)

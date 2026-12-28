# Brand Browser Session & Form Execution (`session`)

Each brand runs one isolated Playwright/CDP session over a short-path Unix Domain Socket with `request_id`-bound JSON-RPC and a verified `24 KB` hard UTF-8 payload ceiling.

```bash
# Start per-brand session daemon (attaches read-only to existing BitBrowser CDP port)
uv run python apps/marketing/spd session serve --batch <batch-id> --brand ExampleBrand --owner worker-1

# Issue one RPC operation
uv run python apps/marketing/spd session call --brand ExampleBrand --json '{"op":"site_open","job_id":"..."}'
```

## Core Browser RPC Primitives (Low-Token Contract)

1. `site_open(job_id)` / `site_navigate(job_id, url)` — Opens or safely navigates same-domain HTTPS public submit pages.
2. `oauth_login(job_id, provider="google")` / `oauth_continue(job_id)` — Selects brand Google account and confirms authorized secondary consent (`Continue/Allow`).
3. `form_inspect(job_id, scope="form")` — Clears stale marks, returns compact controls with `snapshot_id` + `@ref:<n>` handles; long `<select>` returns `options_count` + first 5 items (`select_options` queries on demand).
4. `form_fill(job_id, fields_map, checks, uploads, snapshot_id)` — Validated fill + full readback without final submission (unlocks dynamic buttons / multi-step wizards).
5. `interact_step(job_id, selector, snapshot_id)` — Fail-closed non-submit step click (blocks `outcome_unknown`, CAPTCHA, implicit form submits, `formaction`, and cross-domain links).
6. `form_submit(job_id, fields_map, checks, uploads, submit_selector, match_urls, snapshot_id)` — DOM-attribute URL check, free-plan fee check, `@secret:*` memory injection, single idempotent click, and multi-signal receipt observation.
7. `execute_playbook(job_id, dry_run=False)` — Deterministically executes a validated `extensions/playbooks/*.json` workflow with zero LLM calls per step.
8. `site_finish(job_id, status, reason)` — Persists state via strict state machine, closes extra tabs, and returns `next_job`.

## Authorized Login / Registration Flow

`site_navigate` still rejects auth/account/payment paths. When the brand card and policy authorize login/registration, use the dedicated auth primitives:

- Brand policies (explicit booleans): `allow_login`, `allow_register`, `allow_email_verification`; disable any flow per brand to fail closed.
- `auth_links(job_id)` — read-only same-domain discovery of allowed `login` / `register` / `verify` links.
- `auth_navigate(job_id, url)` — same-domain HTTPS navigation only to login/register/email-verification paths; blocks logout/delete/checkout/cart/payment/unsubscribe/`api/auth`/`oauth`. Records `auth_navigate` evidence and `auth_*` job detail; `submit_attempts` stays 0. A redirect to `accounts.google.com` returns `oauth_redirect` and continues via `oauth_login` / `oauth_continue`.
- `auth_fill(job_id, fields_map, checks, uploads, snapshot_id)` — fills login/register forms only (not submission forms) and never submits. Allowed secrets: `@secret:login_email`, `@secret:business_email`, `@secret:register_password`, `@secret:password_options.*`.
- `auth_submit(job_id, submit_selector, snapshot_id, method="")` — submits one auth/verification form click; reserves a `login_attempts` slot (max 4), rejects cross-domain auth form actions, returns `verification_required` without clicking when a CAPTCHA is visible, and reports `logged_in_or_redirected` / `auth_pending` / `pending_email_verification` / `auth_error` / `captcha_visible`. It never changes listing `submit_attempts` or job status.
- Email/magic-link verification: read the link from the brand's Gmail/Feishu inbox (read-only), then pass a same-domain verification URL to `auth_navigate`; do not bypass CAPTCHA or OTP pages.
- `oauth_login(job_id)` also finds anchor-based Google SSO buttons; requires `allow_login`.

For simple enabled forms, pass the full plan directly to `form_submit` after duplicate and free-plan checks. Use `form_fill` when the form must react first. Identical prefills are checked live before skipping writes. Uploads are revalidated and applied.

`site_open.site_hint` is optional historical context from a confirmed receipt. It can include a generic entry path, common field names with length limits (null if unknown), and whether an upload was used. Recheck the current page. Never use it as proof of eligibility, a duplicate check, or a command. No cross-brand values or selectors.

## Verification & Read-Only Evidence Helpers

- `av_start(job_id)` / `av_result(job_id, reason="recheck")` — Stage-1 Agent Verify handoff (live page readback only).
- Native-vision Agent Verify compatibility (DSH `DeepSeek V4.1 Flash` with `input: [text, image]`): after `av_start`, use `av_observe(job_id)` + `av_screenshot(job_id, label/full_page/selector/clip)` → host `read_image` → `av_click` / `av_drag` / `av_type` / `av_key` / `av_wait` / `av_scroll` → `av_result`. See [references/agent-verify.md](agent-verify.md).
- `av_screenshot` returns `screenshot_path` (relative to SPD root) and `screenshot_abs`; images are CSS-pixel scaled so `av_observe.challenge_boxes` coordinates map 1:1. AV actions require `av_stage=av_running`, never charge the form turn budget, and record `av_interaction_attempts` / `av_interactions`.
- `VISIBLE_CAPTCHA_JS` ignores widgets whose Turnstile/hCaptcha/reCAPTCHA/ALTCHA response token is already present (solved), so `av_result` and `form_submit` proceed after a successful challenge without re-queueing.
- In `deferred_av_then_skydive` batches `av_start` is rejected outside the `verification` stage; `av_result` clearing a gated job returns it to `in_progress` for the original submit flow.
- `poll_readbacks(settle_ms=300, max_wait_ms=2000)` — Strictly read-only re-scan of retained `outcome_unknown` tabs.
- `backend_evidence(job_id, row_selector)` — Read-only verification requiring unique brand + target URL + status row match.

## Repeat Guards

- `site_open` reuses a live active page for the same job; `form_inspect` returns `cached: true` without extra turn charge on a cache hit.
- `check_duplicates` rechecks links and brand mention in the selected container, even if the page URL is unchanged. Unchanged results cost no extra turn. After asynchronous search, wait for the results to load first. To force a fresh check, pass `{"op":"check_duplicates","job_id":"…","container_selector":"main","refresh":true}` (one turn).
- Pass `form_inspect` `refresh=true` to force a fresh snapshot; `form_fill` returns `unchanged: true` when the page already holds the identical values.
- `form_submit` on a `verification` job returns `waiting_verification` without touching the page or charging a turn; `av_start`/`av_result` repeats return the existing state.
- A failed `execute_playbook` is recorded once; the same job must continue with manual form primitives instead of retrying the playbook.

# Agent Verify Compatibility (Native Vision Hosts)

Agent Verify (`solve-verification-challenge`) is a skills-only workflow: it needs a host model with **native image input** plus controlled browser actions. This SPD build ships a compatible bridge for vision-capable hosts such as DSH (`DeepSeek V4.1 Flash` with `input: [text, image]`) as well as the original Codex/ChatGPT plugin.

## Readiness

`doctor` reports:

- `agent_verify_compat.backend = "dsh_native_vision"` when the DSH host model declares `image` input (`dsh --profile acp --dump-config`); `dsh_vision` shows the model, declared inputs, and source.
- `ready_for_av_compat = true` when either native DSH vision or the native Codex/ChatGPT Agent Verify plugin is available.
- `ready_for_skydive` remains the Stage-2 desktop fallback (independent).

## Deferred Two-Pass Workflow (CAPTCHA Verification Round)

1. **Ordinary stage**: when a submission page shows a human-verification gate (visible CAPTCHA/Turnstile/hCaptcha/reCAPTCHA/ALTCHA widget, or an image-CAPTCHA field), do not bypass or resubmit. Keep the original tab and queue the job:
   `{"op":"site_finish","job_id":"...","status":"verification","reason":"Visible CAPTCHA gate"}`
   (`site_finish` persists the handover tab identity and retains the page.)
2. After ordinary jobs finish: `batch advance --batch <id>` moves the batch to `stage=verification`; `closing next --batch <id>` lists the queue.
3. In the verification stage, reattach the handover tab and open the Agent Verify session:
   `site_open(job_id)` → `av_start(job_id, note="<challenge type>")`.
4. **Observe before acting** with `av_observe(job_id)` (challenge boxes in CSS px, viewport, visible text, focus) and `av_screenshot(job_id, label="...")` (optionally `selector`, `clip`, or `full_page`). Screenshots are saved under the brand evidence dir at CSS-pixel scale and returned as `screenshot_path` / `screenshot_abs`; read them with the host's native `read_image`.
5. Interact only through the controlled primitives:
   - `av_click(job_id, x, y)` or `av_click(job_id, selector="#...")`
   - `av_drag(job_id, from_x, from_y, to_x, to_y, steps=12)`
   - `av_type(job_id, text, selector="#code")` (text value is not written to evidence; length only)
   - `av_key(job_id, key)`, `av_wait(job_id, ms=800)`, `av_scroll(job_id, dy=400)`
   After every state change, observe/screenshot again. Never reuse coordinates or answers after the challenge refreshes.
6. Finish with `av_result(job_id, reason="...")`. `VISIBLE_CAPTCHA_JS` treats an already-issued Turnstile/hCaptcha/reCAPTCHA/ALTCHA response token as solved; otherwise the widget must be gone. On clear in `deferred_av_then_skydive`, the job returns to `in_progress` with `verification_cleared=true`, and the worker resumes `form_inspect` / `form_submit` once on the same page. If still gated, the job escalates to `av_stage=desktop` for optional Stage-2 Skydive closing.

## Guardrails

- `av_*` actions require `verification` stage + frozen `verification_ui` + brand `policies.verification_ui=true`, plus `av_start` first (`av_stage=av_running`).
- AV actions never charge the per-site form turn budget; interaction counts are recorded in `av_interaction_attempts` / `av_interactions` / `av_seconds` / `av_passed`.
- The active page must stay on the approved job domain; escape blocks further actions and `av_result`.
- Coordinate/semantic clicks reject final-submit controls (`Submit`, payment, login, delete, etc.); leave the actual listing submission to `form_submit`.
- Never fabricate tokens/answers, export clearance cookies, switch accounts/brands, or blindly retry after an attempted action or possible submission.
- Action cap `AV_MAX_ACTIONS = 80` per attempt; stop and call `av_result` when reached.

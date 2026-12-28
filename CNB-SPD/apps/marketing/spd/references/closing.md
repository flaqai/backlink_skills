# Desktop Visual Closing (`closing`)

Visual closing runs only **after** all brands finish Stage 1 (ordinary Playwright/CDP + authorized Agent Verify).

```bash
# Inspect next eligible visual closing case
uv run python apps/marketing/spd closing next --batch <batch-id>

# Execute Stage-2 visual closing for one verified job (requires START + av_then_skydive + Stage-1 done)
uv run python apps/marketing/spd closing run --batch <batch-id> --job <job-id> --tool skydive --prompt "..."

# Explicitly retry a job that was already attempted (skipped by `closing next` by default)
uv run python apps/marketing/spd closing run --batch <batch-id> --job <job-id> --retry --prompt "..."

# Compile/verify cached macOS Swift window helpers (compiled once per source SHA256 into data/local/bin/)
uv run python apps/marketing/spd closing prepare-native

# Recover any interrupted closing lease after process crash
uv run python apps/marketing/spd closing recover --batch <batch-id>
```

## Hardware Lock & Identity Invariants
- Acquires OS-level hardware-wide exclusive lock `/tmp/spd-hw-desktop.lock` (`fcntl.flock`) plus SQLite `leases` row with PID + TTL.
- Verifies persisted Stage-1 handover triple identity (`target_id`, `window_id`, `time_origin`, `url_hash`) before reserving and activating fullscreen chrome via cached `closing_window` binary.
- Never retries an `outcome_unknown` submission; read-only receipt confirmation only.
- `closing next` skips jobs with `closing_attempts >= 1` or `closing_state=still_gated`; repeated runs require `--retry` / `allow_retry=True`.
- `deferred_av_then_skydive` batches allow desktop closing only after `batch advance` moves the batch to the `verification` stage.
- Skydive binary auto-discovery covers `env tools.skydive_bin`, `PATH`, `~/.local/bin`, `~/.local/share/spd`, and `.skydive-cli-path`; run requires `skydive status` to report `idle` + `screen_access=true` (hidden composer is auto-opened by `send`).
- Native Skydive dispatch uses the CLI `send` + `wait` protocol with a single-line prompt (<=800 UTF-16 units); dispatch and total seconds are recorded separately. An `unconfirmed` send is never auto-resent.
- When the hardware lock is busy, CLI returns `{ok:true, state:"queued", device_busy:true}` instead of consuming a closing attempt.
- `verify_only` clearing a gate records `closing_attempts`, metrics, evidence, and notifies the existing brand session once (`worker_resume`); `--no-resume` skips it. Jobs without a registered session are marked `verification_resume_pending`.
- Stage-1 Agent Verify on vision-capable hosts (DSH `read_image` + `av_observe`/`av_screenshot`/`av_click`/`av_drag`/`av_type`/`av_key`) runs before Stage-2; only jobs whose `av_result` remains gated escalate to `av_stage=desktop` for Skydive closing. See `references/agent-verify.md`.

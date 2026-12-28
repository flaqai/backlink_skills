# Preflight & Batch Control (`doctor` / `config` / `batch`)

## 1. Read-Only Device Preflight (`doctor`)

```bash
uv run python apps/marketing/spd doctor
```

Checks performed (strictly read-only, never launches or closes browsers):
- Python `>= 3.12`, `playwright`, `httpx`, `pydantic` availability (CDP-only; never download Chromium).
- `env.json` schema validity and `0600` POSIX permissions.
- Full-paginated BitBrowser API (`bitbrowser_api/browser/list` + `/browser/ports`) and CDP `/json/version` health for enabled brands.
- Proxy mode (`auto` / `direct` / explicit URL) and external CLI discovery (`orca`, `skydive`).
- Verification capabilities (read-only, separate from `ready_for_normal_tasks`): Agent Verify plugin/Codex CLI, DSH native vision (`dsh_vision`: active model + declared `input` from `dsh --profile acp --dump-config`, `ready_for_av_compat`), Skydive path + `skydive status` (`state`/`screen_access`/`composer`), `swiftc`, DSH `spd-idp` link. `agent_verify_compat.backend=dsh_native_vision` means the native `read_image` + `av_*` RPC workflow is ready; see `references/agent-verify.md`. Skydive readiness requires `available` + `state=idle` + `screen_access=true`; `composer=false` is informational because the CLI `send` auto-opens the composer.

## 2. Public Config Inspection (`config`)

```bash
uv run python apps/marketing/spd config validate
uv run python apps/marketing/spd config list-brands
uv run python apps/marketing/spd config show-public ExampleBrand
```

`show-public` returns only non-sensitive metadata and `@secret:*` placeholder keys.

## 3. Batch Lifecycle (`batch`)

```bash
uv run python apps/marketing/spd batch create --batch SPD-20261223-01 --brands ExampleBrand --target 5 --verification-mode deferred_av_then_skydive
uv run python apps/marketing/spd batch start --batch SPD-20261223-01   # Enter = dry-run, type START to launch Orca master
uv run python apps/marketing/spd batch dispatch --role brand --brand ExampleBrand --batch SPD-20261223-01 # Launch/resume one brand worker
uv run python apps/marketing/spd batch status --batch SPD-20261223-01
uv run python apps/marketing/spd batch advance --batch SPD-20261223-01 # Close current two-pass stage and report next action
uv run python apps/marketing/spd batch recover --batch SPD-20261223-01 # Probe due network-cooldown jobs back to queued
uv run python apps/marketing/spd batch expand --batch SPD-20261223-01  # Round-2 cross-brand reuse
uv run python apps/marketing/spd batch schedule --batch SPD-20261223-01 # +1/+7/+30/+90d public rechecks
uv run python apps/marketing/spd batch stop --batch SPD-20261223-01    # Touch STOP & notify working Orca sessions
uv run python apps/marketing/spd batch finish --batch SPD-20261223-01
```

## Two-Pass Stage Model

- `deferred_av_then_skydive` batches use stages `discovering -> ordinary -> verification -> wrapup`, stored in batch config (no schema change); `jobs.round` remains cross-brand reuse only.
- `ordinary`: ordinary submissions only. `av_start` and `closing run` are rejected by core; visible verification gates defer jobs to `verification`.
- `verification`: AV and desktop closing are allowed. `batch advance` lists the next closing candidate; unresolved attempted jobs are terminalized as `blocked` with `verification_unresolved=true` before moving to `wrapup`.
- `wrapup`: `batch advance` checks readiness and points to `batch finish`; final export/archive remains an explicit `batch finish` gate.

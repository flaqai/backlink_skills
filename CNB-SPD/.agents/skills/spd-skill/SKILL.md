---
name: spd-skill
description: >-
  Mandatory gateway skill for all CRUD, runtime execution, business extension,
  and harness checks under apps/marketing/spd (SPD v2 backlink autopilot,
  BitBrowser sessions, brands, batches, exports, extensions). Auto-load before
  any read, search, create, edit, delete, or run in apps/marketing/spd/.
---

# SPD Gateway (`$spd-skill`)

Load **only** the matching reference (default: `read`):

- `read` — [references/read.md](references/read.md) (health, status, copy, metrics, ext)
- `run` — [references/run.md](references/run.md) (recon, dispatch, sessions, closing, export)
- `biz-crud` — [references/biz-crud.md](references/biz-crud.md) (`brands/`, `assets/`, `extensions/`)
- `core-change` — [references/core-change.md](references/core-change.md) (Frozen Core)
- `harness` — [references/harness.md](references/harness.md) (offline gate, metrics, tickets)

CLI: `uv run python .agents/skills/spd-skill/index.py <check|read|ext|ticket>`

## Global Red Lines
1. NEVER read/echo `env.json`, `spd.sqlite3*`, `evidence/*`, `logs/*`, passwords, emails, phones, or tokens.
2. Never read engine source for runtime errors or dump full HTML/CSV/JSON/`<option>` lists.
3. NEVER pay, bind cards, add backlinks, edit official sites, grant admin, bypass CAPTCHAs, or re-submit `outcome_unknown`.
4. Run `uv run python apps/marketing/spd harness check` after every edit.

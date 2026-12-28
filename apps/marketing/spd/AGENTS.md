# SPD Gateway (`apps/marketing/spd`)

All reads, searches, runs, edits, and deletes under `apps/marketing/spd/` **MUST** auto-load [`$spd-skill`](../../../.agents/skills/spd-skill/SKILL.md) (load only the matching `references/<op>.md`).

## Permanent Red Lines
- **NEVER** read/dump `env.json`, `data/local/spd.sqlite3*`, `data/local/evidence/*`, or `data/local/logs/*`.
- Put business rules in `extensions/`, `brands/`, `assets/`; do not touch Frozen Core (`index.py`, `modules/*`, `native/*`) without `$spd-skill` (`core-change`).
- Every edit must pass `uv run python apps/marketing/spd harness check` before reporting done.

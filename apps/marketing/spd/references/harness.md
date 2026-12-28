# Automated Harness Gate (`harness`)

```bash
# Default fail-closed offline gate (blocks Frozen Core edits, zero env.json reads)
uv run python apps/marketing/spd harness check

# Maintainer mode (for explicitly authorized Frozen Core changes)
uv run python apps/marketing/spd harness check --maintainer

# Executed-job efficiency & turn-budget metrics
uv run python apps/marketing/spd harness metrics --batch <batch-id>

# Create a redacted engineering ticket (returns only ticket_id + relpath)
uv run python apps/marketing/spd harness ticket --kind core_request --summary "..." --domain example.org
```

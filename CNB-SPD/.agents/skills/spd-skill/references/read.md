# SPD Read-Only Queries (`read`)

Strictly read-only (zero writes, zero file exports):

```bash
uv run python apps/marketing/spd doctor
uv run python apps/marketing/spd config list-brands
uv run python apps/marketing/spd config show-public <Brand>
uv run python apps/marketing/spd recon status
uv run python apps/marketing/spd batch status --batch <batch-id>
uv run python apps/marketing/spd harness metrics --batch <batch-id>
uv run python apps/marketing/spd ext list
uv run python apps/marketing/spd ext explain <domain>
```

Translate errors into plain operator language and report executed-job metrics (`executed_jobs`, `avg_turns_executed`, `submitted_receipt_rate`).

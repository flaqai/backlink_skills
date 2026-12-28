# SPD Business CRUD (`biz-crud`)

Operator Zone only:
- `apps/marketing/spd/brands/*.md` (public copy only; no secrets or Chinese notes in English fields)
- `apps/marketing/spd/assets/<brand>/` (`<= 20 MB`, relative paths)
- `apps/marketing/spd/extensions/{sources,screening,receipts,playbooks}/*.json`

Rules:
- Never edit Frozen Core (`index.py`, `modules/*`, `native/*`, `AGENTS.md`, `.agents/skills/spd-skill/*`) or add root `.py` files.
- Run `uv run python apps/marketing/spd ext validate` and mandatory gate:
  ```bash
  uv run python apps/marketing/spd harness check
  ```
- If Frozen Core changes are required, stop and run:
  `uv run python apps/marketing/spd harness ticket --kind core_request --summary "<need>"`

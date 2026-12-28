# SPD Frozen Core Changes (`core-change`)

Frozen Core: `index.py`, `__main__.py`, `modules/*`, `native/*`, `AGENTS.md`, `tests/fixtures/html/manifest.json`, `.agents/skills/spd-skill/*`.

1. Confirm the need cannot be solved declaratively in `extensions/`.
2. Without explicit TL/maintainer authorization, **STOP** and run:
   `uv run python apps/marketing/spd harness ticket --kind core_request --summary "<need>"`
3. With maintainer authorization: preserve all security invariants (zero secret leaks, `0600` perms, WAL state machine, `outcome_unknown` lock, DOM-attribute URL checks, 24KB wire cap, relative paths, SSRF guard).
4. Both must pass:
   ```bash
   uv run pytest apps/marketing/spd/tests -v
   uv run python apps/marketing/spd harness check --maintainer
   ```

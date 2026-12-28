# Operator Zone Extensions (`ext`)

Declarative JSON extensions under `apps/marketing/spd/extensions/` are loaded automatically by Frozen Core (`sources/`, `screening/`, `receipts/`, `playbooks/`):

```bash
# List loaded declarative extensions & playbooks
uv run python apps/marketing/spd ext list

# Validate all extension JSON schemas & regexes (offline, zero secrets)
uv run python apps/marketing/spd ext validate

# Explain which playbooks, screening rules, and receipt rules apply to a domain
uv run python apps/marketing/spd ext explain directory.example
```

Verified domains with a playbook under `extensions/playbooks/<id>.json` can run deterministically via `session call` op `execute_playbook` with zero LLM calls per step.

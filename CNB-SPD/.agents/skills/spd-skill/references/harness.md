# SPD Harness & Escalation (`harness`)

```bash
uv run python apps/marketing/spd harness check               # Fail-closed offline operator gate
uv run python apps/marketing/spd harness check --maintainer  # Authorized Core edits
uv run python apps/marketing/spd harness metrics --batch <id>
uv run python apps/marketing/spd harness ticket --kind site_bug --domain example.org --summary "..."
```

Enforces: root/AST reachability, duplicate dispatch branches (incl. `args.subcmd`), fail-closed Frozen Core guard (rename/delete + `spd-skill`), Doc-CLI parity, strict combined token budget (`<= 3000` chars), offline `git check-ignore` + symlink rejection, declarative extension schemas, and 6+ real-HTML golden fixtures (incl. 200-option select).

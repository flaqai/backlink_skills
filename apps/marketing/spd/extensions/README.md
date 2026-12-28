# Operator Zone (`apps/marketing/spd/extensions/`)

This directory is the **Operator Zone** where business-specific rules, custom site filters,
directory playbooks, and custom report helpers can evolve freely without touching the
**Frozen Core** (`index.py`, `modules/*.py`, `native/*`).

## Allowed Here
- Custom site-screening heuristics or domain allow/deny helpers that consume public APIs from `index.py` / `modules/`.
- Reusable site playbooks or brand-specific copy formatters.
- Post-export reporting or summary formatters reading `data/exports/<batch>/summary.json`.

## Hard Guardrails (Enforced by `spd harness check --operator-mode`)
1. **Never touch secrets or raw DB**: Do not open `env.json`, import `sqlite3`, or bypass `Ledger` / `SecretRedactor`.
2. **No absolute paths**: All file paths must stay relative to `apps/marketing/spd/`.
3. **No duplicate/dead handlers**: Keep modules focused, small, and imported cleanly.
4. **Always pass the automated gate before reporting done**:
   ```bash
   uv run python apps/marketing/spd harness check --operator-mode
   ```

## Loaded Business Extensions

| Kind | File | Business rule |
| --- | --- | --- |
| `screening` | `screening/free-directory.json` | 强制付费、强制互链、强制徽章等早期排除（英/中/西/法）。 |
| `screening` | `screening/autopilot-policy.json` | 补齐首页互链、Featured 徽章、付费合作、付款凭证/交易号等排除语义，并识别多语言免费提交信号。 |
| `receipts` | `receipts/multilingual-submission.json` | 多语言站方收件（submitted）与待审核（awaiting_approval）回执文本；仍需提交请求佐证，只有新出现文本才参与判断。 |
| `playbooks` | `playbooks/allaipedia.json`、`aitoolsclub.json`、`aitoolsdive.json` | 从 Autopilot 已验证站点经验迁移的固定表单流程；字段使用品牌公开令牌或 `@secret:*` 占位符，执行前自动查重与免费校验。 |
| `sources` | `sources/autopilot-platform-excludes.json` | 排除表单、社交、统计平台域名；作用于 `recon search` 结果过滤和 CSV/XLSX 候选导入。sources 扩展还支持 `queries` 与 `curated_html`，由 `recon search` 加载。 |

扩展只补充业务规则，不改变 Frozen Core 的状态机、回执请求佐证、防重投和 `outcome_unknown` 锁定规则。临时关闭或等待名单站点、跨域表单和需要核心新状态的情况仍需核心变更或人工处理。

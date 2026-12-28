# SPD Campaign Execution (`run`)

1. Run `uv run python apps/marketing/spd doctor`.
2. 用五行确认品牌、档号、来源与各品牌目标、授权和禁区，等待 `START`。
3. Engine & `AGENTS.md` are read-only during campaigns.
4. 站点操作（见  `apps/marketing/spd/references/session.md`）
   - `site_open` 的 `site_hint` 只提示历史入口和字段。以当前页为准，重新查重、确认免费，用本品牌资料。匹配模板优先 `execute_playbook`。
   - `form_inspect` 后，简单表单按钮可用时，一次 `form_submit` 传字段、提交并取回执。动态或多步表单按需 `form_fill`、`interact_step`。用 `@secret:*`、`snapshot_id`、`@ref:<n>`。Google 授权用 `oauth_continue`。
   - 遵守 `max_turns_per_site`。`closing run --mode verify_only` 只处理验证。
5. Export via `uv run python apps/marketing/spd export --batch <batch-id>`.
6. Stop: `batch stop --batch <batch-id>` (`--global-stop` halts all).
7. `batch advance` 按普通投递、验证、收尾推进。普通阶段禁用 AV/Skydive。

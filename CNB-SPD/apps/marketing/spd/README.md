# CNB SPD 优化版 · 外链目录投递

[技能入口](../../../.agents/skills/spd-skill/SKILL.md)负责指引模型，[执行程序](index.py)负责目录筛选、浏览器操作、回执记录和批次导出。请保留仓库中的两个目录和相对位置。只复制技能入口会缺少执行程序。

## 本地安装和离线检查

需要 Git、uv 和 Python 3.12。克隆仓库后，在仓库根目录运行以下命令。打开新终端时重新设置 `UV_PROJECT`，让 uv 使用本目录的独立依赖。检查无需品牌账号，也不会投递。

```bash
export UV_PROJECT="$PWD/apps/marketing/spd"
uv sync --locked --python 3.12
uv run python .agents/skills/spd-skill/index.py check
uv run python apps/marketing/spd ext validate
uv run pytest apps/marketing/spd/tests -q
```

## 配置真实环境

以下命令仅创建本地配置，保留已存在的文件。

```bash
umask 077
cp -n apps/marketing/spd/env.example.json apps/marketing/spd/env.json
chmod 600 apps/marketing/spd/env.json
```

- 示例品牌和邮箱均为虚构值。请替换为自己的品牌、浏览器档号、账号、素材路径和授权范围。每个品牌新建独立的本地资料卡，保留仓库里的示例文件。
- 真实浏览器任务需在本机配置比特浏览器及其本地接口。使用 Orca 派单时，先配置对应的执行工具和模型。例如使用 Codex 时，将 `global.dispatch_agent` 设为 `codex`，并核对 `global.dispatch_model` 是否与本机可用模型一致。
- 桌面辅助工具和对应的系统权限需另行配置。离线检查无法验证这些权限。请勿提交私密配置、浏览器数据、运行记录或截图。
- 完成配置后，运行 `uv run python apps/marketing/spd config validate` 和 `uv run python apps/marketing/spd doctor`。按[预检与批次说明](references/preflight.md)核对授权后再启动任务。站方收件与公开收录分开记录，结果不明时只做核验。

## Command Routing Map

| Command | Reference (Load On Demand) | Responsibility |
| :--- | :--- | :--- |
| `doctor` | [references/preflight.md](references/preflight.md) | Read-only check of Python, Playwright CDP, full-paginated BitBrowser ports, proxy, and `env.json` permissions |
| `config` | [references/preflight.md](references/preflight.md) | Validate `env.json` (`validate`) or print active brand public fields (`show-public <Brand>`) |
| `recon` | [references/recon.md](references/recon.md) | Public web search, CSV import (`import`), async HTTP probing (`probe`), and screening into SQLite |
| `batch` | [references/preflight.md](references/preflight.md) | Batch lifecycle (`create`, `status`, `start`, `stop`, `resume`, `expand`, `schedule`, `finish`) |
| `session` | [references/session.md](references/session.md) | Per-brand Playwright/CDP session RPC server (`serve`) & client (`call`) with `@secret:*` injection |
| `closing` | [references/closing.md](references/closing.md) | Hardware-locked desktop visual closing (`next`, `run`, `recover`) with cached Swift helpers |
| `export` | [references/export.md](references/export.md) | One-way redacted export from local SQLite to `data/exports/<batch>/` (`复盘.md`, `逐站明细.csv`) |
| `ext` | [references/ext.md](references/ext.md) | List, validate, and explain declarative Operator Zone extensions (`sources`, `screening`, `receipts`, `playbooks`) |
| `harness` | [references/harness.md](references/harness.md) | Automated hygiene, Frozen Core boundary, token budget, golden HTML replay, metrics, and redacted tickets |

## Shared Boundaries

1. **Secrets stay local**: Only `env.example.json` is tracked. Real `env.json` (`chmod 600`) and `data/local/` (SQLite WAL, locks, evidence, logs) are local-only and gitignored.
2. **100% relative paths**: Every persisted path in SQLite, JSON, logs, and prompts is POSIX-relative to `apps/marketing/spd/`.
3. **Single source of truth**: `data/local/spd.sqlite3` owns all state transitions; Markdown/CSV files under `data/exports/` are read-only projections.
4. **No Chromium download**: Playwright connects over CDP to existing BitBrowser profiles; never run `playwright install chromium`.
5. **Mandatory skill & guardrails**: All CRUD and runtime work inside `apps/marketing/spd/` must route through `$spd-skill` (see slim gatekeeper [AGENTS.md](AGENTS.md)). Place business extensions under [extensions/](extensions/) and verify with `uv run python apps/marketing/spd harness check`.

# CNB SPD 单文件夹版

本目录包含一套 [CNB 程序](apps/marketing/spd/README.md)、[技能说明](.agents/skills/spd-skill/SKILL.md) 和 [Ego 工作流](ego/README.md)。请在本目录中运行命令，复制时保留隐藏的 `.agents` 目录。

## 开发入口

- **Ego 工作流**　先看[多品牌流程图](ego/README.md#多品牌投递流程)，再读[开发交接](ego/开发交接.md)。执行 `sh ego/verify.sh` 可以离线检查调度、回执、跨品牌隔离和停止逻辑。首次安装依赖需要联网，无需真实账号或浏览器。
- **CNB 基础程序**　使用下方的 `setup.command` 与 `./spd`。Ego 与基础程序共用 `apps/marketing/spd/`，无需再复制一份核心代码。

## 从 GitHub 获取

已克隆仓库时，直接打开本目录。新设备上可以用以下命令只取出这个目录。请在目标文件夹的上一级运行，确保当前目录下没有同名文件夹。

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/flaqai/backlink_skills.git
git -C backlink_skills sparse-checkout set CNB-SPD
cp -R backlink_skills/CNB-SPD ./CNB-SPD
cd CNB-SPD
```

## 第一次使用

1. 准备 Git 和 [uv](https://docs.astral.sh/uv/)。首次安装需要联网。已有工具时无需重装。
2. 双击 `setup.command`，也可以在此目录的终端运行 `bash setup.command`。它会核对发行文件、为本目录建立独立的本地 Git 记录（在整仓内运行也一样）、安装 Python 3.12 环境和依赖，再执行技能自检。不会关联远程仓库或上传文件。看到“自检通过”即表示本地程序已准备好。
3. 用 Codex 或其他支持本地技能的工具打开整个 CNB-SPD 文件夹。若未自动发现技能，告诉它“请先读取 .agents/skills/spd-skill/SKILL.md 和 apps/marketing/spd/AGENTS.md，再用 ./spd harness check 检查环境”。
4. 确需真实投递时，按[配置说明](apps/marketing/spd/README.md)建立自己的本地配置，核对浏览器档案、品牌资料和授权。运行 `./spd config validate` 和 `./spd doctor`。示例配置仅供参考，安装本身不会发起投递。

## 日常使用

- 查看可用命令用 `./spd --help`，检查扩展用 `./spd ext validate`。
- 向其他设备分发时，请从 GitHub 重新获取干净副本。使用过的目录可能含本地账号和投递证据，不可直接转发。
- 升级请复制到新目录，避免覆盖配置。若安装时提示校验失败，请重新获取原始文件，不要跳过校验。

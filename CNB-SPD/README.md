# CNB＋Ego 多品牌目录投递

本目录包含一套 [CNB 程序](apps/marketing/spd/README.md)、[技能说明](.agents/skills/spd-skill/SKILL.md) 和 [Ego 工作流](ego/README.md)。请在本目录中运行命令，复制时保留隐藏的 `.agents` 目录。

## 从这里开始

在本目录使用 `./spd`。默认执行 Ego 工作流。首次安装运行 `bash setup.command`，然后按[开批指令](ego/开批指令.md)准备本批配置。[查看流程图](ego/README.md#多品牌投递流程)。

常规开批使用 `./spd launch`，按品牌缺口滚动补站。一个品牌确认收件后，其他适用品牌可立即领取该目录并独立查重。达标品牌停止领取，全部达标后结束。分步开批的双轮模式见 [Ego 工作流](ego/README.md)。

## 开发入口

- **Ego 工作流**　先看[多品牌流程图](ego/README.md#多品牌投递流程)，再读[开发交接](ego/开发交接.md)。执行 `sh ego/verify.sh` 可以离线检查调度、回执、跨品牌隔离和停止逻辑。首次安装依赖需要联网，无需真实账号或浏览器。
- **CNB 基础程序**　保留在 `./spd base`，仅供明确指定基础程序的任务使用。Ego 与基础程序共用 `apps/marketing/spd/`，无需再复制一份核心代码。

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
3. 打开整个 `CNB-SPD` 目录，让执行者读取根目录的 `AGENTS.md` 及 `ego/开批指令.md`。配置、历史和运行目录只留本机。
4. 首次配置新设备或新增品牌时，按[建档说明](ego/开批指令.md#本机专用实例)执行 `./spd setup-ego --config <本批配置>`。已装 Ego Lite 的 Mac 可自动创建专用实例、品牌档案和空白空间。已有档案按本机绑定复用。此操作不会登录或启动投递。
5. 用 `./spd preflight --config <本批配置>` 查看实际网址、Ego 档案匹配、回执目标和挖站来源数。基础程序的 BitBrowser 就绪结果不能验收 Ego。
6. 首次配置[本机专用实例](ego/开批指令.md#本机专用实例)后，正式调度会自动复用或重新打开它。只恢复浏览器并核对档案，可用 `./spd preflight --config <本批配置> --ensure-ego`。

## 在已有 Orca 工作区首次安装

如果 Orca 工作区已经有自己的 Git 记录，直接复制进来的文件可能没有被 Git 跟踪，即使校验值完全一致，核心检查也会拦截。首次安装遇到这种情况时，可用以下命令安装到一个尚不存在的路径。

```sh
bash setup.command --install-to "$HOME/CNB-SPD-local"
cd "$HOME/CNB-SPD-local"
./spd harness check
```

安装程序仅复制发行清单内的文件，保留原工作区。私密配置、历史 CSV、品牌素材和挖站结果不会随安装迁移。使用绝对路径指定原配置，并核对配置引用的本机文件路径。不要在旧工作区强制提交全部文件或跳过检查。

## 更新现有安装

在原安装目录更新，只替换新版 `SHA256SUMS` 列出的发行文件和清单本身。保留本机配置、素材、历史记录、批次账本和 Ego 浏览器数据。若本地源码有改动，先核对差异。

更新后在原目录运行 `shasum -a 256 -c SHA256SUMS`，校验通过后运行 `bash setup.command` 自检。校验失败时请重新获取对应的发行文件。

## 日常使用

- 查看可用命令用 `./spd --help`，检查扩展用 `./spd ext validate`。
- 向其他设备分发时，请从 GitHub 重新获取干净副本。使用过的目录可能含本地账号和投递证据，不可直接转发。

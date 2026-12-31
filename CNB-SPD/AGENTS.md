# CNB＋Ego 任务入口

首次使用先看 [README](README.md)。安装和自检不会启动投递。在此目录处理外链投递，先读 `ego/开批指令.md`。除非用户指明基础程序，统一从本目录的 `./spd` 启动。预检看 Ego 的档案编号和名称。不要直接运行 `apps/marketing/spd` 建批，不去其他仓库找配置或借用 BitBrowser。缺少配置就说明缺哪项，不能切换浏览器。

升级沿用原安装目录，按 [更新现有安装](README.md#更新现有安装) 操作。`--install-to` 仅用于首次独立安装。

用户要求首次配置新设备或新增品牌时，先按开批指令运行 `./spd setup-ego --config <本机配置>`。它只准备 Ego 实例、品牌档案和空白空间。已有档案先核对原实例及编号，不能从其他设备复制编号。普通开批不补建档案。不得修改 HOME 或重置钥匙串来准备测试环境。

新批先运行 `./spd prepare --config <本机配置>`，检查占用、资料缺项和历史补充量。不得把离线检查通过当作浏览器或邮箱已就绪。

用户要求开批或恢复浏览器时，先按开批指令执行 `./spd preflight --config <本批配置> --ensure-ego`。只查状态时不加恢复选项。新会话不得根据默认实例只显示 Default 就重建品牌档案。浏览器启动不会恢复已停止任务。

每个品牌独立使用自己的档案、目标网址、历史和回执。主控只调度和验收，新站交给挖站会话。程序分派和结站，代理按当前页面处理。用户要求停止时，调用本次运行的 stop 并检查 status。不要恢复以往已停的运行。

涉及 CNB 基础程序时，先读取 [spd-skill](.agents/skills/spd-skill/SKILL.md) 和 [执行说明](apps/marketing/spd/AGENTS.md)，按对应操作读取参考文件。从本目录执行 `./spd harness check`，使用 uv 前设置 `export UV_PROJECT="$PWD/apps/marketing/spd"`。不得泄露品牌凭据或将运行数据放进版本库。

挖站按本批需求使用获派的 scout-batch 批量搜索和排重。其他公开搜索结果可用 --file 导入初筛。单页核实用 scout-read。专用挖站档案只通过带 --with-scout 的显式初始化登记。核对 scout.mode 和 profile_matches。不能回退到默认档案或借用品牌档案。停止时一并检查 space_pending。

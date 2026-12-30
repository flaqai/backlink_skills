# CNB＋Ego 工作流

本目录是 CNB 现有程序在本机的接入层。CNB 提供品牌策略、SQLite 历史、任务账本、表单操作和回执验收。Ego 使用品牌自己的档案和本次代理页。Python 调度程序处理派单、候补、跨品牌复用与停止，Orca 托管独立的挖站和品牌会话。

从上一级目录按[开批指令](开批指令.md)运行 `./spd`，它调用本目录的 `index.py`。预检、建批和调度使用同一份品牌配置。

## 多品牌投递流程

按本批启用的品牌分配任务，每个品牌使用独立会话和 Ego 档案。首轮分开探索，第二轮把已确认收件且可复用的目录分给其他符合条件的品牌。每个品牌都要单独查重，独立取得回执。

![多品牌外链投递流程。首轮每个目录只分给一个品牌，第二轮交叉复用，缺额补新站，达标或用户叫停后结束。](assets/CNB-Ego-multibrand.png)

[查看高清图](assets/CNB-Ego-multibrand.png) · [可编辑 SVG](assets/CNB-Ego-multibrand.svg) · [开发交接与测试说明](开发交接.md)

遇到人机验证，确认未投后记录原因，继续其他可执行任务。投稿结果不明时只查回执，不重投。本版 Ego 流程不调用外部人机验证工具。

## 挖站入口

先搜索，再用内置公开读取。需渲染的空白页才使用预检通过的独立 Scout 档案，每支挖站会话各用自己的空间。未建档时保持公开读取。见[挖站设置和停止核验](开批指令.md#挖站会话的浏览器范围)。

## 离线复测

在 `CNB-SPD/` 下运行 `sh ego/verify.sh`。需要 Python 3.12、uv 和 macOS 或支持进程组的 Unix 环境。首次安装依赖可能需要联网。默认跳过 5 项依赖 Ego 实机的测试，不启动投递。测试通过后可运行 `ego/.venv/bin/python ego/index.py authorization` 查看授权模板。

## 首次建档

在已安装 Ego Lite 的 Mac 上，用 `./spd setup-ego --config <本机配置>` 准备实例、品牌档案和空白空间。参见[首次配置、重试和已有档案绑定](开批指令.md#本机专用实例)。普通预检不会自动建档。

## 浏览器联调

仅在已准备独立测试档案的设备上进行。默认使用自带的 `ego/instance.sh`，不要向 instance.env 追加 CNB_EGO_CLI，按[本机配置](开批指令.md#本机专用实例)设置应用、原数据目录和实例名。测试里的 ExampleA、ExampleB 是虚构档案，在本地测试副本中替换两份映射后才能联调。

```sh
CNB_EGO_INTEGRATION=1 PYTHONPATH="$PWD/ego" \
  ego/.venv/bin/python -B -m pytest -q ego/tests
```

测试覆盖人机验证未投结站、档案不符、停止后的导航拒绝、CNB 自动领站与结站、即时回执、只读补记延迟回执、禁止未决重投、跨品牌复用、零收件转候补和下一批。回环 HTTP 特例只存在于测试代码，正式浏览器请求继续使用 CNB 的 HTTPS 和目的地检查。

## 程序入口

本版使用 CNB 的 `verification_mode=none`。运行 `index.py verification` 只显示处理说明。开批预检、执行和停止均不调用外部人机验证工具。

- 普通注册、登录、邮箱验证按本批授权执行。不要把普通条款复选框当做人机验证。
- 确认遇到人机验证且尚未投稿时，记录原因并结束本站。执行者可以用 `site_finish` 和 `status=verification` 报告，程序记为 `blocked`，不进入二次验证队列。其他可执行任务继续。
- 已发出、结果不明的请求只查回执。只有明确收件的站点才能跨品牌复用。
- `index.py guide` 原样输出 Ego 手册。宿主需要本人操作时遵循其交接要求。

新批按[开批指令](开批指令.md)确认品牌和目标范围。用 `index.py authorization` 查看程序规定的操作范围，无需指定运行目录或连接浏览器。真实启动由用户确认一次，`init --confirm-start` 保存本次授权。主控和品牌执行者使用同一份程序规则。

核对品牌档案时也使用本接入层的命名实例入口 `ego/instance.sh`。通用的 `ego-browser nodejs` 会尝试连接或启动默认实例。普通预检、品牌执行者和回查进程只连接已有实例。显式的 `preflight --ensure-ego` 和已确认的正式调度可在应用关闭后重新打开原实例。

开批前用 `ego/.venv/bin/python` 执行 `ego/index.py preflight --config <固定配置.json>`。它复用初始化的配置和历史表检查，只读核对已运行的 Ego 档案，分别返回授权范围、品牌资料和用时。邮箱状态只说明配置里是否有对应地址，邮箱访问状态标为待检查。确认后用同一份配置初始化新批次。历史表需保持更新。

用 `ego/.venv/bin/python`执行 `ego/index.py --run <本次独立目录>`，其后选择以下命令。

| 命令 | 用途 |
| --- | --- |
| `init --config <文件>` | 创建本次账本和品牌映射。模拟配置使用 `simulation: true`。真实运行在确认后加 `--confirm-start`，并为每个品牌导入经核实的历史，包括未决提交。 |
| `intake --source <来源> --file <候选.json>` | 分批交候选。单条含 `entry_url`，可附 `eligible_brands`、`assigned_brand`、`requires_registration_email`、`free_evidence` 和 `categories`。 |
| `coordinate --orca` | 从 Orca 托管环境启动调度。支持在配置 `orca.from` 中指定本次调用者。每个 `sources` 条目启动一个独立挖站子代理。 |
| `call --brand <品牌> --request <JSON>` | 执行者使用现有 CNB 品牌操作。用 `site_open` 自动领站，等候时可加 `--wait 45`。明确回执和未决提交自动结站，其他结论用 `site_finish` 写明原因。 |
| `status` | 读取本次授权、候选数、批次、已确认回执与未决项。旧运行显示 `legacy` 并沿用原权限。 |
| `stop` | 阻断本次全流程并验收停止。收到用户的自然语言停止指令时，由接收指令的控制端调用此命令。以 `stopped_confirmed` 为准。 |

本轮首批新站按实际目录独占分派。第二轮只对明确回执做跨品牌复用，缺口用候补新站。有回执目标时按品牌累计，全部达标后自动收尾。没有目标时每两轮继续下一批，空队列等待候选。各品牌的档案与受管页面绑定独立。提交结果不明会保留原记录。停止标记会挡住迟到的候选和后续调用，已发往站方的请求保留回执或未决状态。

`eligible_brands` 是适用范围，旧字段 `brands` 仍按原含义读取。`assigned_brand` 只指定新站首领品牌。已知必须用邮箱注册时标记 `requires_registration_email: true`。程序用本批注册授权及配置中的品牌邮箱筛选，初始化和状态查询只返回是否具备的布尔值。

`free_evidence` 使用站方同目录的 `url` 和短摘录 `excerpt`。领站时原样提供给执行者核对当前表单，正式提交仍经过 CNB 的现有校验。每次开批可继续使用经核对的品牌配置和历史文件，另建本次账本。

当前验收范围是本机模拟。真实站点的普通登录、多窗口和大批量长时间运行需要另行验证。目录内的 README、测试和运行参数可直接打开核对。

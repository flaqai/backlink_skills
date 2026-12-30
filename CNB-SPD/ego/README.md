# CNB＋Ego 工作流

本目录是 CNB 现有程序在本机的接入层。CNB 提供品牌策略、SQLite 历史、任务账本、表单操作和回执验收。Ego 使用品牌自己的档案和本次代理页。Python 调度程序处理派单、候补、跨品牌复用与停止，Orca 托管独立的挖站和品牌会话。

先读[开发交接](开发交接.md)。无浏览器的离线复现与需要本机档案的模拟测试分开进行。

## 离线复测

在 `CNB-SPD/` 下运行 `sh ego/verify.sh`。需要 Python 3.12、uv 和 macOS 或支持进程组的 Unix 环境。首次安装依赖可能需要联网。默认跳过 5 项依赖 Ego 实机的测试，不启动投递。测试通过后可运行 `ego/.venv/bin/python ego/index.py authorization` 查看授权模板。

## 浏览器联调

仅在已准备独立测试档案的设备上进行。通过 `CNB_EGO_CLI` 指向能从标准输入接收脚本的命名实例入口。也可以使用自带的 `ego/instance.sh`，按脚本说明设置应用、数据目录和实例名。入口只连接已经运行的指定实例。测试里的 ExampleA、ExampleB 是虚构档案，在本地测试副本中替换两份映射后才能联调。

```sh
CNB_EGO_INTEGRATION=1 PYTHONPATH="$PWD/ego" \
  ego/.venv/bin/python -B -m pytest -q ego/tests
```

测试覆盖档案不符、停止后的导航拒绝、CNB 自动领站与结站、即时回执、只读补记延迟回执、禁止未决重投、跨品牌复用、零收件转候补和下一批。回环 HTTP 特例只存在于测试代码，正式浏览器请求继续使用 CNB 的 HTTPS 和目的地检查。

## 程序入口

`index.py verification` 分别显示本机项目目标、操作流程、当前能力和工具状态。主控和品牌执行者使用同一份目标与流程。验收时看验证是否实际完成、原任务是否恢复、站方是否收件，三项分开记录。

`index.py guide` 原样输出本机 Ego 官方手册。`authorization` 中的 `manual_only` 沿用旧字段名，表示宿主的交接要求。不要将宿主要求、旧批限制或当前功能缺口归因于用户。

### 当前接入层的实现范围

新批次使用 `free-directory-v2`。已明确关闭 `verification_ui` 的品牌继续关闭。旧批不升级权限。每轮普通站完成后，继续调用 `site_open`，程序按以下顺序处理。

- `form_submit` 在提交前识别到验证组件时，自动保留原页。执行者也可用 `site_finish` 和 `status=verification` 将未投任务加入队列。
- 先走 CNB 的 `av_start → av_observe → av_result`。此处只读，页面自行放行单独记录，不能算作插件解题成功。所有品牌完成这一步后，才逐站复核剩余页面。
- 只有当前台窗口、标签页、加载时间、网址都匹配，且桌面空闲时，才用 Skydive CLI 只读查看当前表单。模拟批不向桌面发任务。没有确认的派发不重发，工具回复不作为验证通过或收件的依据。
- `verification_cleared` 只允许回到原表单继续检查。需要本人处理的步骤遵循 Ego 交接要求。`review_unresolved` 表示本站复核未解决，保留原因继续领站。已经发出或结果不明的投稿不进入验证重试。

新批按[开批指令](开批指令.md)确认品牌和目标范围。用 `index.py authorization` 查看程序规定的操作范围，无需指定运行目录或连接浏览器。真实启动由用户确认一次，`init --confirm-start` 保存本次授权。主控和品牌执行者使用同一份程序规则。

核对品牌档案时也使用本接入层的命名实例入口 `ego/instance.sh`。通用的 `ego-browser nodejs` 会尝试连接或启动默认实例。命名入口先确认品牌档案实例已经运行，再连接；实例缺失会直接报错。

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

本轮首批新站按实际目录独占分派。第二轮只对明确回执做跨品牌复用，缺口用候补新站。每两轮结账后继续领下一批，空队列会等待候选。各品牌的档案与受管页面绑定独立。提交结果不明会保留原记录。停止标记会挡住迟到的候选和后续调用，已发往站方的请求保留回执或未决状态。

`eligible_brands` 是适用范围，旧字段 `brands` 仍按原含义读取。`assigned_brand` 只指定新站首领品牌。已知必须用邮箱注册时标记 `requires_registration_email: true`。程序用本批注册授权及配置中的品牌邮箱筛选，初始化和状态查询只返回是否具备的布尔值。

`free_evidence` 使用站方同目录的 `url` 和短摘录 `excerpt`。领站时原样提供给执行者核对当前表单，正式提交仍经过 CNB 的现有校验。每次开批可继续使用经核对的品牌配置和历史文件，另建本次账本。

当前验收范围是本机模拟。真实站点的普通登录、多窗口和大批量长时间运行需要另行验证。目录内的 README、测试和运行参数可直接打开核对。

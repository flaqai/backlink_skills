# SPD 外链自动化工作流

这是单台 Mac 上的完整运行版。投递规则在 [SPD 技能](skill/spd-idp/SKILL.md)，工作流在 [SKILL.md](SKILL.md)。仓库中的三个旧版目录仍可单独查看。

## 从哪里读代码

- [start_task.py](start_task.py) 管理批次，给每个品牌分配独立对话，处理停止、恢复和收尾。
- [agent_api.py](agent_api.py) 定义统一调用方式。[agent_orca.py](agent_orca.py) 通过 Orca 查询平台和模型、启动对话、读取状态和传递指令。主控与品牌执行器可分别选择平台、模型及推理强度。当前一键入口依赖 Orca。
- [brand_card.py](brand_card.py) 和 [make_config.py](make_config.py) 读取本地 Markdown 启动卡，核对产品网址及浏览器编号。
- [worker.py](worker.py) 和 [receipts.py](receipts.py) 处理网页操作和站方回执。点击或网络请求本身不能证明站方收件。
- [mac_access.py](mac_access.py) 检查当前运行环境权限。[visual_review.py](visual_review.py) 在全部品牌常规对话结束后，逐站只读查看异常控件。

## 开始使用

只查看代码无需安装。实际使用请按[首次配置](先读我.md)准备本地资料，再看[一键版说明](一键版说明.md)。一键入口的 START 和 BASIC 都会发起真实任务。只检查环境时请用「检查Mac权限.command」或在最后确认时直接回车。

公开版只带虚构示例。请勿将真实启动卡、登录信息、模型密钥、浏览器配置、证据或运行目录提交到仓库。目录 data 下随代码分发的 sources_psl.dat 是公共域名后缀表，用于站点去重。

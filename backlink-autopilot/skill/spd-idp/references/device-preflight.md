# 新设备预检

新设备第一次运行前，在工作流目录执行 device_preflight.py --ensure-dsh-link --json。

预检只检查本机环境，不打开品牌浏览器，不访问外站，不读取密码、Cookie 或表单内容。

它会确认：

- SPD 主技能和 AV、视觉指引可读
- DSH 的 spd-idp 技能链接指向同一份源文件
- Python 可以导入 Playwright
- 本机品牌浏览器配置文件格式正确
- Agent Verify 插件和 Codex CLI 是否可用
- Skydive 路径、运行状态和辅助功能权限

普通填表只要求 ready_for_normal_tasks=true。Agent Verify 或 Skydive 不可用时，预检会报告原因，普通站点仍可继续。设置 verification_mode=av_first 或 av_then_skydive 的批次，必须在开始前查看 verification_capabilities。

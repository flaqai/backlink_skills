---
name: backlink-workbook-delivery
description: Use when delivering free submission candidates or self-publishing platform candidates as deduplicated workbooks after screening.
---

# 免费外链表格交付

接收各线已经筛出的记录，按 [工作簿交付合同](references/workbook-contract.md) 分别去重和制表。候选证据随记录保留，研究缺口交回对应筛选流程。

## 免费提交表

- 沿用域名、入口 URL、投递条件、费用、品牌、来源和证据的输入字段。
- 默认交付「免费」工作表，可见列为「域名」「URL」「投递条件」「适合品牌网站」。免费基础路线已有依据的记录才计入工作簿。已导出的批次按 [去重与批次冻结](references/dedup-and-batches.md) 保留。
- 从内部候选库选择费用状态为「明确免费」的记录，再用 `scripts/validate_delivery_csv.py` 校验四列导出数据。真实投递结果由执行人员或授权流程回写。

## 免费发文表

- 接收站内作者入口、普通作者公开文章或目录、语种和发布条件。按实际发布服务和历史正式清单去重。
- 交付一份「平台清单」工作簿，保留发布证据和候选状态，默认标「待试发」。用户明确要求已核实免费发布与正文外链时，按证据标注已核实项。按免费发文技能指定的列顺序制表。登录后才可确认的条件保留原待核标记。
- 回读检查发布入口和公开文章证据链接。免费发文的数量以独立平台为单位。

## 校验和状态

核对各线目标行数、空值、入口、重复、历史冲突和表头。重新导入 XLSX 检查数据、工作表和公式错误，检查顶部、底部及新增区域。结果按「待执行候选」或「待试发」标记，并按回执和公开页面记录实际执行结果。

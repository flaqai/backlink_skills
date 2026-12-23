# 轻量记录说明

记录只保存能改变下一步的事实。旧记录字段继续兼容，新的记录不要为了格式完整而填一堆 `not applicable`。

## 最小字段

批次层面保留：

- `Record format`
- `Campaign ID`
- `Canonical URL`
- `Batch authorization reference`
- `Automation authorization`
- `Form authorization`
- `Verification UI`

站点层面保留：

- `Queue ID`
- `Website`
- `Target URL`
- `Status`
- `Duplicate check`
- `Exact result`
- `Evidence reference`
- `Last checked`

按实际发生情况添加：

- `Form submit attempts`
- `Submit observation`
- `Handover page`
- `Outcome checks`
- `Fields entered`
- `Follow-up`
- `Public listing URL`
- `Verified outbound`

## 默认状态

| 状态 | 用途 |
| --- | --- |
| `not attempted` | 尚未操作 |
| `form in progress` | 已进入并填写表单 |
| `submitted` | 有匹配的站方收件或成功回执 |
| `awaiting approval` | 站方已收件并进入审核 |
| `awaiting email verification` | 等待邮箱验证 |
| `submission outcome unknown` | 核验完成后仍无法确认 |
| `published` | 已核验公开条目 |
| `duplicate — no action` | 已有同品牌条目或同次动作 |
| `ineligible` | 不适合当前产品或渠道 |
| `paid-only` | 没有可用免费路线 |
| `blocked — manual verification` | 需要人工或宿主原生验证 |

旧记录中的 `draft saved`、`unavailable`、`blocked — missing verified data`、`blocked — account or email policy`、`submitted — user reported`、`email sent — awaiting reply` 和 `email send outcome unknown` 继续按原意审计。

## 结果判定

- `confirmed_click=false` 且匹配请求为零，状态保留为 `form in progress`，`Submit observation` 写 `not dispatched`。
- 点击后出现字段校验且匹配请求为零，状态保留为 `form in progress`，`Submit observation` 写 `client validation blocked`。
- 点击后出现登录层且匹配请求为零，状态保留为 `form in progress`，`Problem type` 写 `login`。
- 匹配到业务请求但没有原生回执，使用 `submission outcome unknown`，`Submit observation` 写 `request observed`，完成只读核验后仍无结论才保留该状态。
- 原生成功页、收到提示或审核队列提示分别记为 `submitted` 或 `awaiting approval`。

## 证据

`Evidence reference` 只引用真实存在的本地证据。证据应尽量包括：

- 页面回读
- 业务请求和响应
- 原生回执
- 后台状态
- 公开页面

点击、HTTP 200、页面跳转、表单清空和本地日志不能单独证明站方收件。

## 动作次数

只记录实际发生的动作，格式为 `已做次数/总尝试上限`。提交、注册、登录链接请求和官方邮件分别计数。

结果不明时不能减少次数，也不能重新提交。只有证据证明动作没有发出，或客户端阻止且已修正，才可以在本批范围内重试。

## 验证测试

### 验证统计字段

可选的本机统计字段按阶段记录，不改变提交状态：

- AV detected
- AV calls
- AV interaction attempts
- AV interactions
- AV passed
- AV dispatch seconds
- AV seconds
- Skydive dispatches
- Skydive passes
- Skydive dispatch seconds
- Skydive seconds

这些字段分别表示发现、调用、交互、通过和耗时。不能把工具接单或派发当作验证通过。

验证测试使用 `Verification test: yes` 和 `Form authorization: prefill only`。测试禁止投稿、注册、发信和发布。普通真实批次使用 `Verification test: no`。

## 审计

```bash
python3 scripts/audit_submission_record.py /path/to/record.md --json
```

受保护本机记录可以使用 `--record-scope local-controlled`。审计只检查记录结构和动作次数，不能替代站方证据或公开收录核验。

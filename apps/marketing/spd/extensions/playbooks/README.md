# Verified Site Playbooks

以下三个流程来自 Autopilot（提交 `21c39de`）的 `playbooks.py` 与 `experience.py`，字段选择器和按钮文案已由历史批次验证。执行入口：

```bash
uv run python apps/marketing/spd session call --brand <Brand> --json '{"op":"execute_playbook","job_id":"<JobID>","dry_run":true}'
```

| Domain | Entry | Submit button | 字段与取值 |
| --- | --- | --- | --- |
| `allaipedia.com` | `/submit` | `Submit for review` | 联系人、邮箱、工具名、网址、类别、推荐理由；视频工具类别填 `Video Tools`。 |
| `aitoolsclub.com` | `/submit` | `Send request` | `#tool_name`、`#website`、`#email`、`#note`；表单内不可见的 `company_website` 留空。 |
| `aitoolsdive.com` | `/submit-a-tool` | `Submit Message` | 名称、邮箱、网址、短描述、定价模式、标签、详细描述；产品定价与收录费用分别判断。 |

## 取值约定

- 产品名用 `brand.display_name`，联系人用 `brand.contact_name`，网址用 `campaign.target_url`，邮箱用 `@secret:business_email`（运行时内存注入，不落日志或回复）。
- 三个流程按视频类品牌（`AI Video Generator` / `Image to Video` / `Video`）配置；类别 `Video Tools`、定价模式 `Freemium`、标签与简介为视频工具通用描述。若某品牌实际文案不同，先在品牌配置或本目录调整后再执行。
- 执行前会先导航、查重、校验免费入口和提交地址；任一条件不满足即失败关闭，不点击提交。

## 回执核对

- `allaipedia.com`：提交后在原页读取新增提示。
- `aitoolsclub.com`：提交后在原页读取确认。
- `aitoolsdive.com`：先等跳转结束，再查看表单上方新增的收件提示。
- 只有后台首页、按钮点击或页面跳转不算站方收件；结果不明只做只读核验，不重投。

## 仅保留经验、暂未固化为流程

`artaitools.com`：登录后进入产品表单，提交后到 Dashboard 的 Submissions 核对产品名称与 pending 状态；只返回后台首页不足以证明收件。该流程涉及登录和后台核对，未写成声明式 playbook。

# 记录说明

新批次用 `Record format: SPD lean 1`。每站保留必要事实，诊断和邮件字段仅在实际适用时添加。旧 V1 记录仍走审计器原有规则；不把格式通过当作公开收录证明。

## 基础字段

批次：`Record format`、`Campaign ID`、`Canonical URL`、`Batch authorization reference`、`Automation authorization`（`authorized` / `not authorized`）。新批记录 `Form authorization: submit allowed` 或 `prefill only`；旧记录可省略，省略不授予执行权限。本公开版只接受 `Record scope: shareable`。

每站：`Queue ID`、`Website`、`Status`、`Duplicate check`、`Exact result`、`Evidence reference`、`Last checked`。规范网址与历史记录用于识别同一产品；换账号或工具不构成重新投递理由。
可增加 `Route`、`Account alias`、`Follow-up`；无需填一堆 `not applicable`。

`Website` 是目录的提交入口；`Target URL` 是实际填写或邮件里提供的产品网址，省略则沿用本批已确认的官网（`Canonical URL`）。子页范围或「只投官网」保存在批次资料或授权证据中，无需另设记录字段；允许的子页均不合适时回退官网。官网也不适格就跳过；不能单凭路径不同判为新产品。

## 状态

| 状态 | 含义 |
| --- | --- |
| `not attempted` | 尚未操作 |
| `form in progress` / `draft saved` | 已填写或存草稿，尚无提交结论 |
| `submitted` / `awaiting approval` | 有明确收件/待审回执 |
| `submitted — user reported` | 用户明确报告已提交，未取得站点回执；单独统计，不重投、不算已发布 |
| `awaiting email verification` | 等待邮箱验证，不算公开收录 |
| `published` | 已核验公开条目，附 `Public listing URL` |
| `submission outcome unknown` | 有最终提交动作但无明确回执 |
| `blocked — manual verification` | 当前需人工完成验证、图片字符无法低成本识别，或按默认规则跳过复杂视觉题，保留原页；已发出投稿但结果未知时，优先保留 `submission outcome unknown` 并附验证待办 |
| `blocked — missing verified data` / `blocked — account or email policy` | 缺必填真实资料或身份/邮箱阻断 |
| `unavailable` / `paid-only` / `ineligible` | 无可用入口、仅付费或不适格；强制互链用不适格并说明 |
| `duplicate — no action` | 发现已有条目或既有联络，不继续重复动作 |
| `terminated by user` | 用户终止；已有不明结果仍写在结果说明中 |
| `email sent — awaiting reply` / `email send outcome unknown` | 联络邮件已发送或发送结果不明 |

用户报告状态的 `Evidence reference` 引用用户消息，`Exact result` 注明未获站点回执；没有观察到的提交次数不补填。仅要求不核验并不是用户报告；确有点击但无结果时用 `submission outcome unknown`，说明未查原因并保留可用页面。核验公开页前不填 `Public listing URL`。

`Status`、`Duplicate check` 和 `Mailbox pre-send check` 均使用规定值，解释写在结果或证据字段。常见情况：

| 现场结果 | 记录方式 |
| --- | --- |
| 免费发布已排期或已入队 | `submitted`；明确待审核则 `awaiting approval`，日期写结果，不记已发布 |
| 账号注册接受、等待邮箱验证，产品尚未投递 | `awaiting email verification`，结果写清是账号验证，产品提交次数为 0 |
| 投稿已收件，但还需邮箱确认 | `awaiting email verification`，结果写清是投稿确认，保留真实提交次数 |
| 官方邮件已发送，送达或审核待定 | `email sent — awaiting reply`，具体送达状态写结果 |
| 前端校验拦截、业务请求未发出 | `form in progress`，不记提交成功，不计入业务提交次数 |

已完成邮箱发送前去重时，`Mailbox pre-send check` 填 `cleared`，查过什么写在证据中。未能确认则按邮件去重规则处理，不把说明段落当枚举值。

`Maximum active tabs` 记录本批上限，默认 10。任务标签页检查记录 `Peak active task tabs`，弹窗短暂超限也如实记录，审计会标出超限。

## 去重与动作次数

`Duplicate check` 可用 `not checked`、`cleared`、`duplicate confirmed`、`user-confirmed duplicate`、`inconclusive`、`not available`。沿用旧的 `— user-authorized direct attempt` 值也可。
已填/提交表单应记录搜索证据，可合并在 `Evidence reference`。未能确认时写缺口和已授权直接尝试的引用 `Direct-attempt authorization`。重复状态保留命中证据。

只记录发生的动作，数值格式为“已做次数/总尝试上限”：

- `Form submit attempts: 1/4`：记录模型已发出或可能已发出的目录/资料页提交，默认最多 4 次；注册次数在结果中另记，不占目录投递次数。有证据确认被前端校验拦截且请求未发出的点击不计入；在 `Exact result` 简记原因并引用证据，脚本可另写 `Form interaction attempts` 以限制实际操作轮次。仅看到页面没变、没回执或服务端报错，不足以扣除次数。确认前次未生效且修正后才重试。用户自行提交且模型核验到回执时，加 `Form submitted by: user`，不把用户操作计入模型次数；已有模型尝试仍保留。仅用户报告则用独立状态。
- `Form interaction attempts: 1/4` 和 `Submit observation`：带取证的提交入口维护。可能已发的请求保留在业务次数，确认前端拦截时只保留操作次数。重试记录引用记录中最新的操作次数，旧记录无该字段时用业务提交次数。
- `Login-link stage`、`Login-link evidence`：记录等待邮件、邮件已到、已登录或确认未生效。回查和过期时间按需记录，使用本地引用。
- `Login-link requests: 1/4`：原生登录邮件链接请求，独立计数。确认前次未生效且修正后才重试。
- `Email send attempts: 1/4`：官方联络邮件发送次数。确认前次未发出且修正后才重试。
- 多次业务提交、发信或有登录链接请求时，附 `### Attempt log`，逐行写时间、动作类型、结果和证据。重试写明前次未生效的依据和修正。

例如两次明确的前端校验拦截后，第三次才发出投稿请求并收到 Pending，应记 `awaiting approval`、`Form submit attempts: 1/4`，把前两次拦截简记在结果中。旧记录原来按点击计数的，不自动扣减或重写；必须核对原始证据，不能拿新口径制造重投许可。

已获本批去重不确定后直接尝试许可时，`Direct-attempt authorization` 引用现有批次授权，不为补字段再问一遍；真实许可缺失时不补造。

人工验证附 `Handover page`（恢复入口）、`Fields entered`（验证墙挡住时用 `Prefill limitation`）和 `Follow-up`。表单或邮件结果不明附 `Handover page` 和 `Outcome checks`。保存后按任务标签页检查处理待办页。按用户要求未查时据实注明。

验证码由模型完成时，在 `Exact result` 和 `Evidence reference` 简记验证类型、结果和必要重试，不新增成功状态。解题、登录、最终提交分开判断；验证通过不等于收件或收录，验证交互不计入 `Form submit attempts`。已点最终提交且结果未知时，仍保留 `submission outcome unknown`，验证待办写入交接信息，不覆盖未知提交结果。

## 邮件条件字段

仅官方联络邮件加 `Action channel: official contact email`、`Email authorization`、`Account alias`（已核验发件身份）、`Recipient contact alias`、`Contact-source evidence`、`Mailbox pre-send check` 与 `Email send attempts`。
`Email authorization` 自动填默认授权引用 `skill-default-official-contact-email`，有本批更具体授权时可引用它；该字段是记录来源，不要求再次请示。用户明确禁发或仅草拟时不得发送；素材上传同样沿用技能默认授权，不新增授权字段。
发送前去重未完成时，也需直接尝试授权。结果说明写明实际渠道；邮件证据可用该渠道的发送回执或匹配的已发送副本。已发送、站方接收和公开外链分别记录。
一个站的登录链接请求不属于这个邮件渠道，不需要这些邮件投递字段。

## 审计

`python3 scripts/audit_submission_record.py /path/to/record.md --json`
本公开版仅审计可分享记录，不接受本机受控记录或敏感资料。审计检验状态、次数、重复记录、交接及敏感数据，不增加浏览器执行步骤，也无法代替网站证据核验。

# [批次名称] — SPD 投递记录

## Campaign controls

- Record format: SPD lean 1
- Campaign ID: [批次标识]
- Canonical URL: [已核实的规范网址]
- Batch authorization reference: [本批授权引用]
- Automation authorization: [authorized / not authorized]
- Form authorization: [submit allowed / prefill only]
- Maximum active tabs: 10
- Peak active task tabs: 0
- Record scope: shareable

## [站点编号] — [站点名称]

- Queue ID: [站点编号]
- Website: [当前公开入口网址]
- Status: not attempted
- Duplicate check: not checked
- Exact result: 尚未操作
- Evidence reference: not applicable
- Last checked: [含时区的日期时间]

<!-- 实际需要时添加以下字段，具体状态见 references/status-model.md。
选择子页：Target URL: [用户提前限定范围内的合适子页]；不适合时用批次 Canonical URL，在现有说明中简记原因
模型业务提交：Form submit attempts: [实际次数]/4；明确未发出请求的前端校验拦截不计入，原因及证据写在现有字段；仅预填不记提交次数
用户自行提交且已核验回执：Form submitted by: user；Evidence reference 引用站点回执
仅用户报告已提交：Status: submitted — user reported；Evidence reference 引用用户消息，Exact result 注明未获站点回执；不补填未观察到的提交次数或公开页
去重未能确认后直接尝试：Direct-attempt authorization: [授权引用]
多次业务提交或发信：写 Attempt log，记前次未生效的依据和修正
登录链接请求：Login-link requests: [实际次数]/4，并写 Attempt log；续跑可填 Login-link stage 和 Login-link evidence
带取证的提交入口自动维护：Form interaction attempts、Submit observation、Submission run
人工验证：Handover page、Fields entered、Follow-up
模型完成验证码：在 Exact result 和 Evidence reference 简记结果；验证交互不计入 Form submit attempts，不当作站点提交回执
产品点赞和评论：默认授权；在 Exact result 和 Evidence reference 简记对象、实际评论及结果，不计入目录表单提交次数
提交结果不明：Handover page、Outcome checks
公开收录：Public listing URL
官方 Logo 和真实产品页截图默认可上传，不另索授权。
官方联络邮件默认可撰写发送，Email authorization 自动填 skill-default-official-contact-email；本批禁发或仅草拟时不发送。
邮件字段：Action channel、Email authorization、Account alias、Recipient contact alias、
Contact-source evidence、Mailbox pre-send check、Email send attempts: [实际次数]/4（各为独立字段）。
渠道写在 Exact result；普通站不填写邮件字段。 -->

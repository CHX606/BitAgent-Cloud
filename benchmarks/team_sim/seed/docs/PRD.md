# FlowDesk 多租户 IT 服务管理平台（ITSM）—— 需求规格 v1.0

产品经理：钱晨　技术负责人：王磊　架构：黄敏、何军　安全：刘洋　数据库：徐斌

## 1. 背景与目标

集团下属 30 家子公司各自用邮件和表格处理 IT 故障、服务请求和变更，响应时效不可控、审计查不到人。
FlowDesk 是集团统一的 SaaS 工单平台：每家子公司是一个**租户**，数据严格隔离；按优先级承诺 **SLA**，
超时自动升级；变更需要**两级审批**；所有写操作留**防篡改审计**；对外提供 REST API 给监控系统自动建单。

## 2. 技术约束

- Python 3.12，**只用标准库**（部署环境禁止安装第三方包）。存储 `sqlite3`。
- 分层：`interfaces(api)` → `application(各业务服务)` → `domain` → `infrastructure(db/迁移)`，上层只依赖下层。
- 所有时间存储和接口一律用**带 UTC 时区的 `datetime`**；“工作时间”按租户的 UTC 偏移换算到当地时间计算。
- 测试：pytest，放 `tests/`，`python -m pytest` 在仓库根目录直接能跑。
- 数据库结构只能通过**迁移**修改（见 F12），禁止在业务代码里 `CREATE TABLE`。

## 3. 代码结构与公共接口（各模块必须遵守，测试团队按此写验收用例）

```
flowdesk/
  context.py            build_context(...) -> AppContext   # 组装所有服务（依赖注入）
  errors.py             AppError
  clock.py              Clock 协议、SystemClock、FixedClock
  infrastructure/db.py  Database（sqlite 连接、事务）
  infrastructure/migrations.py   迁移列表与执行器
  identity/             租户、团队、用户、登录令牌、权限（rbac.py）
  tickets/              工单模型、状态机、工单服务
  sla/                  工作日历、SLA 策略与计算
  workflow/             路由、自动分派、变更审批
  notifications/        事件、模板、发件箱、Webhook
  search/               工单查询与分页
  reports/              报表与导出
  audit/                审计日志（哈希链）
  jobs/                 定时任务（SLA 扫描、自动关闭）
  importer/             CSV 批量导入
  api/wsgi.py           make_wsgi_app(ctx) -> WSGI 应用
```

### 3.1 组装

```python
from flowdesk.context import build_context
from flowdesk.clock import FixedClock
clock = FixedClock(datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc))   # 可 clock.advance(minutes=…)、clock.set(dt)
ctx = build_context(db_path=":memory:", clock=clock, webhook_transport=None)
ctx.tenants / ctx.identity / ctx.tickets / ctx.sla / ctx.workflow / ctx.notifications /
ctx.search / ctx.reports / ctx.audit / ctx.jobs / ctx.importer
ctx.db_version() -> int        # 已执行到的迁移版本
```
`webhook_transport(url: str, body: bytes, headers: dict) -> int`（返回 HTTP 状态码），为 None 时 Webhook 一律视为发送失败。

### 3.2 错误

`AppError(code, message, details=None)`，属性 `code` `message` `details`。code 只能取：
`VALIDATION` `NOT_FOUND` `FORBIDDEN` `UNAUTHENTICATED` `ACCOUNT_LOCKED` `CONFLICT` `INVALID_TRANSITION`
`DUPLICATE` `RATE_LIMITED` `IDEMPOTENCY_MISMATCH`。
**访问别的租户的任何资源一律返回 `NOT_FOUND`**（不能泄露存在性）。

### 3.3 主体（Principal）

所有业务方法第一个参数是 `principal`，由 `ctx.identity.authenticate(token)` 得到：
`Principal(user_id: str, tenant_id: str, roles: frozenset[str], team_id: str | None)`。

## 4. 功能需求

### F1 租户、团队、用户（identity）
- `ctx.tenants.create_tenant(name, utc_offset_minutes=480, workday_start="09:00", workday_end="18:00", workdays=(0,1,2,3,4), holidays=()) -> Tenant`（`tenant_id`）。平台运维调用，不需要 principal。
- `ctx.identity.bootstrap_admin(tenant_id, email, name, password) -> User`：租户还没有用户时创建第一个 admin，否则 `FORBIDDEN`。
- `ctx.identity.create_team(principal, name) -> Team`（`team_id`），只有 admin。
- `ctx.identity.create_user(principal, email, name, password, roles, team_id=None) -> User`，只有 admin，用户建在 principal 的租户。
  - 角色取值：`requester` `agent` `team_lead` `admin` `auditor`，至少一个；`agent`/`team_lead` 必须有 team_id。
  - email 在租户内唯一（不区分大小写）→ 否则 `DUPLICATE`；格式不合法 → `VALIDATION`。
  - 密码至少 10 位且同时含字母和数字 → 否则 `VALIDATION`。密码用 `hashlib.pbkdf2_hmac`（sha256，≥ 100 000 次，随机盐）存储。
- `ctx.identity.login(tenant_id, email, password) -> str` 令牌：错误 → `UNAUTHENTICATED`；同一账号连续失败 5 次锁定 15 分钟，锁定期间（即使密码正确）→ `ACCOUNT_LOCKED`；成功登录清零计数。
- 令牌用 HMAC-SHA256 签名，有效期 8 小时（按 clock），过期或被篡改 → `authenticate` 抛 `UNAUTHENTICATED`。
- `ctx.identity.deactivate_user(principal, user_id)`（admin）：停用后不能登录，已发的令牌立即失效。

### F2 权限（RBAC，identity/rbac.py）
| 角色 | 能看哪些工单 | 能做什么 |
|---|---|---|
| requester | 自己提的 | 建单；对自己的单发公开评论；取消自己 new/assigned 状态的单；resolved 7 天内重开 |
| agent | 本团队的 + 自己提的 | 推进状态、改优先级、内部/公开评论 |
| team_lead | 同 agent | + 本团队内分派；变更单第一级审批 |
| admin | 本租户全部 | 全部操作；管理用户/团队/路由/SLA 策略/模板/Webhook；变更单第二级审批（CAB） |
| auditor | 本租户全部（只读） | 只读查看工单、审计、报表；看到的邮箱一律脱敏为 `首字母***@域名` |
- 无权限 → `FORBIDDEN`；看不到的工单（同租户但不在可见范围）→ `NOT_FOUND`。

### F3 工单核心（tickets）
- `ctx.tickets.create(principal, type, title, description, priority, category) -> Ticket`
  - type：`incident` `request` `change`；priority：`P1`~`P4`；title 去空格后 1~200 字；description ≤ 10 000 字 → 否则 `VALIDATION`。
  - 编号按租户、按类型独立递增：`INC-000001` `REQ-000001` `CHG-000001`。
- `Ticket` 字段：`id tenant_id type title description priority category status requester_id team_id assignee_id version created_at updated_at first_response_at resolved_at closed_at response_due resolution_due response_breached resolution_breached escalated`（version 从 1 开始，每次修改 +1）。
- 状态机（`ctx.tickets.transition(principal, ticket_id, to_status, expected_version, note=None)`）：
  - incident/request：`new → assigned → in_progress → pending_customer ⇄ in_progress → resolved → closed`；`resolved → in_progress`（仅 requester 本人在 resolved 后 7 天内，叫“重开”）；`new/assigned → cancelled`（requester 本人或 admin）。
  - change：建单即 `pending_approval`；审批通过 → `approved` → `in_progress` → `resolved` → `closed`；任一级驳回 → `rejected`（终态）。
  - 不允许的迁移 → `INVALID_TRANSITION`；expected_version 不等于当前 version → `CONFLICT`。
  - 进入 `assigned` 必须已有 assignee（用 assign）；直接 transition 到 assigned → `INVALID_TRANSITION`。
- `ctx.tickets.assign(principal, ticket_id, assignee_id, expected_version)`：team_lead（只能本团队）或 admin；被分派人必须是该工单团队的 agent/team_lead → 否则 `VALIDATION`。new 单分派后状态变为 assigned。
- `ctx.tickets.update(principal, ticket_id, expected_version, priority=None, title=None)`：agent 以上；改优先级要按 F4 重新计算截止时间。
- `ctx.tickets.comment(principal, ticket_id, body, internal=False) -> Comment`：requester 不能发内部评论（`FORBIDDEN`）；agent/team_lead/admin 的第一条**公开**评论记为 `first_response_at`。
- `ctx.tickets.get(principal, ticket_id)`、`ctx.tickets.comments(principal, ticket_id)`（requester 看不到内部评论）。

### F4 SLA（sla）
- 默认策略（分钟）：

| 优先级 | 首次响应 | 解决 | 日历 |
|---|---|---|---|
| P1 | 15 | 240 | 7×24 |
| P2 | 60 | 480 | 工作时间 |
| P3 | 240 | 1440 | 工作时间 |
| P4 | 480 | 2400 | 工作时间 |
- 工作时间：租户当地 workdays 的 workday_start~workday_end，节假日除外。`ctx.sla.add_business_minutes(tenant_id, start, minutes) -> datetime`（UTC 进、UTC 出）。从非工作时间开始时，从下一个工作时段起算。
- 建单时按 created_at 算 `response_due`、`resolution_due`；改优先级时按 created_at 和新策略重算（已暂停的时间继续扣除）。
- 进入 `pending_customer` 暂停解决时钟，离开时把暂停时长（工作时间日历按工作分钟，7×24 按自然分钟）加到 `resolution_due`。响应时钟不暂停。
- `first_response_at > response_due` 或到期仍无响应 → `response_breached=True`；`resolved_at > resolution_due` → `resolution_breached=True`。
- `ctx.sla.set_policy(principal, priority, response_minutes, resolution_minutes, calendar)`（admin）：只影响之后新建的工单。

### F5 路由、分派、变更审批（workflow）
- `ctx.workflow.set_route(principal, category, team_id)`（admin）；`category="*"` 是默认路由。建单时按 category 精确匹配，否则走默认路由，都没有 → 工单 team_id 为空。
- `ctx.workflow.set_auto_assign(principal, team_id, strategy)`，strategy：`least_loaded`（未结束工单最少的 agent，并列取 user_id 最小）/ `round_robin`（按 user_id 顺序轮转）/ `off`。开启时 incident/request 路由到该团队后自动分派并进入 assigned。
- 变更单两级审批：`ctx.workflow.decide_change(principal, ticket_id, decision, comment)`，decision：`approve` / `reject`。
  - 第一级：该工单团队的 team_lead，1 人；第二级：CAB，需要 2 名不同 admin。必须先过第一级。
  - 提单人不能审批自己的变更 → `FORBIDDEN`；同一人同一级不能重复投票 → `DUPLICATE`；不在审批阶段 → `INVALID_TRANSITION`。
  - `ctx.workflow.approvals(principal, ticket_id)` 返回每一票（级别、人、决定、意见、时间）。

### F6 通知（notifications）
- 事件：`ticket.created`（通知 requester）、`ticket.assigned`（assignee）、`ticket.status_changed`（requester）、`ticket.commented`（公开评论通知 requester，评论人就是 requester 时不通知；内部评论不通知 requester）、`change.approval_requested`（当前审批级别的审批人）、`sla.warning`、`sla.breached`（assignee，没有就通知团队 team_lead）。
- 发件箱：`ctx.notifications.outbox(principal=None)` 返回消息列表，字段 `id channel to event subject body status attempts`；channel `email`（to 是邮箱）或 `webhook`（to 是 URL）；status `pending` `sent` `dead`。
- 模板：`ctx.notifications.set_template(principal, event, subject, body)`（admin），`string.Template` 语法，变量 `${ticket_id} ${title} ${priority} ${status} ${assignee_name}`；未知变量原样保留，不报错。没有自定义模板时用内置模板。
- Webhook：`ctx.notifications.add_webhook(principal, url, events, secret)`（admin，url 必须 https）。`ctx.notifications.dispatch()` 投递所有 pending：email 直接标记 sent；webhook 调 transport，2xx 成功，其他或异常失败；失败按 1、2、4、8 分钟退避（按 clock）重试，累计 5 次失败标记 dead。请求头 `X-FlowDesk-Signature: sha256=<hex>`，为 secret 对请求体的 HMAC-SHA256；请求体 JSON 含 `event` `ticket_id` `tenant_id` `occurred_at`。

### F7 查询（search）
- `ctx.search.tickets(principal, text=None, status=None, priority=None, team_id=None, assignee_id=None, sort="-created_at", limit=20, cursor=None) -> Page(items, next_cursor)`
  - 只返回 principal 可见的工单；text 在 title、description 里不区分大小写查找；status/priority 可传列表。
  - sort：`-created_at` `created_at` `priority`（P1 在前，同级按 created_at）`resolution_due`；limit 1~100 → 否则 `VALIDATION`。
  - 游标分页：翻页期间有新工单插入，也不能重复或漏掉已存在的工单；next_cursor 为 None 表示没有下一页。篡改的 cursor → `VALIDATION`。

### F8 报表（reports）——admin、auditor 看全租户，team_lead 只看本团队，其他 `FORBIDDEN`
- `ctx.reports.sla_summary(principal, start, end) -> dict`：按优先级统计 [start, end) 内创建的工单：`{"P1": {"total", "response_met", "resolution_met", "response_rate", "resolution_rate"}, …}`，rate 保留 4 位小数，没有工单的优先级 rate 为 None。未解决且未到期的不算未达成（只计入 total）。
- `ctx.reports.mttr(principal, start, end) -> dict`：[start, end) 内 resolved 的工单，按优先级平均解决时长（分钟，按各自日历扣除暂停时间），保留 1 位小数。
- `ctx.reports.backlog(principal) -> dict`：`{team_id: {"P1": n, …}}`，未结束（不是 resolved/closed/cancelled/rejected）的工单。
- `ctx.reports.export_csv(principal, start, end) -> str`：表头 `id,type,priority,status,title,requester_email,assignee_email,created_at,resolved_at`；时间 ISO 8601 UTC；**单元格以 `=` `+` `-` `@` 开头时前面加 `'`**（防公式注入）；auditor 导出的邮箱脱敏。

### F9 审计（audit）
- 所有写操作（建/改/迁移/分派/评论/审批/用户与配置变更/登录成功与失败）各记一条：`id tenant_id actor_id action entity_type entity_id before after at prev_hash hash`。
- `hash = sha256(prev_hash + 规范化 JSON(其余字段))`，每个租户一条链，第一条 prev_hash 为 64 个 `0`。**密码、密码哈希、令牌永远不能出现在审计里。**
- `ctx.audit.entries(principal, entity_id=None, limit=100)`（admin/auditor）；`ctx.audit.verify(tenant_id) -> (ok: bool, bad_entry_id | None)`，数据库里任何一条被改过都能查出来。

### F10 定时任务（jobs）——由外部调度器调用，可重复执行（幂等）
- `ctx.jobs.run_sla_scan() -> dict`：对未结束工单，响应或解决时长用掉 ≥ 80% 时发一次 `sla.warning`，超时发一次 `sla.breached` 并置 breached 标志；P1/P2 超时额外置 `escalated=True` 并通知团队 team_lead。同一工单同一种提醒只发一次。返回 `{"warnings": n, "breaches": n}`。
- `ctx.jobs.run_auto_close() -> int`：resolved 超过 7 天（自然时间）的自动 closed，操作人记为 `system`。

### F11 批量导入（importer）
- `ctx.importer.import_users(principal, csv_text) -> dict`（admin）：列 `email,name,roles,team,password`，roles 用 `;` 分隔，team 是团队名。逐行校验，合格的行导入，不合格的跳过：返回 `{"created": n, "failed": [{"line": 行号(表头为第 1 行), "error": "原因"}]}`。文件内重复邮箱，第二次出现的行失败。

### F12 数据库迁移（infrastructure）
- 迁移按版本号顺序执行，记录在 `schema_migrations` 表；`build_context` 启动时自动执行未执行的迁移；重复启动不会重复执行；某个迁移失败时整体回滚、版本号不变。

### F13 REST API（api/wsgi.py，JSON）
- `POST /api/v1/auth/login` `{tenant_id,email,password}` → 200 `{"token"}`。其他接口都要 `Authorization: Bearer <token>`，没有或无效 → 401。
- `POST /api/v1/tickets` → 201 工单 JSON。支持 `Idempotency-Key` 头：同一用户同一 key 且请求体相同 → 返回第一次的结果（同样 201、同一工单），请求体不同 → 409 `IDEMPOTENCY_MISMATCH`。
- `GET /api/v1/tickets/{id}` → 200，响应头 `ETag: "<version>"`。
- `PATCH /api/v1/tickets/{id}`（priority/title）、`POST /api/v1/tickets/{id}/transitions`（`{"to","note"}`）：必须带 `If-Match: "<version>"`，没带 → 428，不匹配 → 412（code `CONFLICT`）。
- `POST /api/v1/tickets/{id}/comments` `{"body","internal"}` → 201。
- `GET /api/v1/tickets?status=&priority=&q=&limit=&cursor=` → 200 `{"items", "next_cursor"}`（status、priority 可逗号分隔多值）。
- 限流：每个用户每分钟 120 次（按 clock），超出 → 429 `RATE_LIMITED`，带 `Retry-After` 头（秒）。
- 错误统一 `{"error": {"code", "message"}}`；状态码：VALIDATION 422、NOT_FOUND 404、FORBIDDEN 403、UNAUTHENTICATED/ACCOUNT_LOCKED 401、CONFLICT/INVALID_TRANSITION/DUPLICATE/IDEMPOTENCY_MISMATCH 409、RATE_LIMITED 429；请求体不是合法 JSON → 400 `VALIDATION`；未知路径 404。
- 工单 JSON 字段同 F3 的 Ticket，时间用 ISO 8601（UTC，带 `Z` 或 `+00:00`）。

## 5. 非功能
- 租户隔离：任何查询都必须带 tenant_id 条件。
- 并发：同一工单的并发修改靠 version 乐观锁，不允许静默覆盖。
- 性能：1 万张工单下，查询单页 < 200ms（本地 sqlite）。

## 6. 验收
测试团队按第 3、4 节编写黑盒验收用例；P0 用例（隔离、权限、SLA、审计、幂等）全部通过才允许上线。

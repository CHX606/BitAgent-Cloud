"""模拟团队：FlowDesk 多租户 ITSM 平台，19 人，按依赖分 5 个阶段派给 BitAgent。"""

PROJECT_ID = "flowdesk"
PROJECT_NAME = "FlowDesk 多租户 ITSM 平台"

# (用户名, 姓名, 职位, 项目角色)；第一个人是平台管理员 + 项目所有者
TEAM = [
    ("lead_wang", "王磊", "技术负责人", "owner"),
    ("arch_huang", "黄敏", "架构师", "maintainer"),
    ("arch_he", "何军", "架构师", "maintainer"),
    ("sec_liu", "刘洋", "安全工程师", "maintainer"),
    ("dba_xu", "徐斌", "数据库管理员", "maintainer"),
    ("dev_li", "李娜", "后端开发（工单）", "developer"),
    ("dev_zhao", "赵强", "后端开发（身份权限）", "developer"),
    ("dev_chen", "陈静", "后端开发（查询）", "developer"),
    ("dev_sun", "孙浩", "后端开发（SLA）", "developer"),
    ("dev_zhou", "周婷", "后端开发（流程）", "developer"),
    ("dev_wu", "吴凡", "后端开发（API）", "developer"),
    ("dev_zheng", "郑凯", "后端开发（通知）", "developer"),
    ("dev_feng", "冯涛", "后端开发（报表导入）", "developer"),
    ("qa_zhang", "张悦", "测试负责人", "developer"),
    ("qa_ma", "马丽", "测试工程师", "developer"),
    ("qa_lin", "林涛", "测试工程师", "developer"),
    ("pm_qian", "钱晨", "产品经理", "viewer"),
    ("sre_tang", "唐亮", "运维", "viewer"),
    ("pmo_xue", "冯雪", "项目经理", "viewer"),
]

# 审批规则：按目录指定审批人
APPROVAL_RULES = [
    {"pattern": "flowdesk/infrastructure", "approver_ids": ["dba_xu", "arch_huang"], "required_approvals": 2},
    {"pattern": "flowdesk/identity", "approver_ids": ["sec_liu"], "required_approvals": 1},
    {"pattern": "flowdesk/audit", "approver_ids": ["sec_liu"], "required_approvals": 1},
    {"pattern": "flowdesk/api", "approver_ids": ["lead_wang", "arch_he"], "required_approvals": 1},
    {"pattern": "flowdesk/sla", "approver_ids": ["arch_huang", "arch_he"], "required_approvals": 1},
    {"pattern": "flowdesk/workflow", "approver_ids": ["arch_huang", "arch_he"], "required_approvals": 1},
]

# 技术负责人看过默认值后调整的项目设置
PROJECT_SETTINGS = {"daily_token_budget": 10_000_000, "max_steps_per_task": 60, "task_token_budget": 800_000}

COMMON = (
    "规格在 docs/PRD.md，先通读第 2、3 节和与你相关的功能需求再动手；类名、方法名、参数、字段、错误码必须和 PRD 完全一致。"
    "只用标准库。表结构只能通过迁移来加：放在你模块包里的 migrations.py，版本号用 docs/ARCHITECTURE.md 分给你模块的区段，不要改已有迁移。"
    "所有写操作按 F9 调用审计服务记录。测试写在 tests/ 下，跑 python -m pytest 全部通过再提交。"
)

# 阶段 -> [(任务键, 发起人, 标题, 目标)]
WAVES = {
    0: [
        ("platform", "lead_wang", "平台骨架：组装、错误、时钟、数据库与迁移、审计哈希链",
         COMMON + "\n本任务只搭平台底座，给后面 8 个模块用：flowdesk/context.py（build_context 和 AppContext，"
         "后续模块的服务先挂占位属性或留好注册方式）、errors.py（AppError 与全部错误码）、clock.py（SystemClock、FixedClock 含 advance/set）、"
         "infrastructure/db.py（sqlite 连接与事务上下文）、infrastructure/migrations.py（F12 迁移框架，含 schema_migrations 和失败回滚）、"
         "audit/（F9 完整实现：哈希链、entries、verify；供其他服务调用的 record 方法）。identity 还没做，audit.entries 的权限判断"
         "先按 principal.roles 判断即可。把分层和“新模块如何注册服务、如何加迁移”写进 docs/ARCHITECTURE.md。"),
    ],
    1: [
        ("identity", "dev_zhao", "租户、团队、用户、登录令牌与 RBAC（F1、F2）",
         COMMON + "\n实现 identity/（tenants、teams、users、登录锁定、HMAC 令牌、停用用户令牌失效）和 identity/rbac.py（F2 的权限矩阵与可见范围判断，"
         "给工单等模块调用），挂到 ctx.tenants / ctx.identity。安全要求：pbkdf2 随机盐、常量时间比较、审计里不能出现密码和令牌。"),
        ("sla", "dev_sun", "工作日历与 SLA 策略（F4 计算部分）",
         COMMON + "\n实现 sla/：租户工作日历（UTC 偏移、工作日、节假日）、add_business_minutes、默认策略表、set_policy、"
         "以及给工单模块用的函数：按优先级和创建时间算 response_due / resolution_due、按暂停区间顺延、判断是否超时。"
         "跨周末、跨节假日、从非工作时间起算、7×24 日历都要测。挂到 ctx.sla。租户数据从 identity 读，如果 identity 还没合并，"
         "先通过一个最小的接口读取租户的偏移与日历配置。"),
        ("notify", "dev_zheng", "通知：事件、模板、发件箱、Webhook（F6）",
         COMMON + "\n实现 notifications/：事件发布接口（供工单、流程、定时任务调用）、内置模板与 set_template（string.Template safe_substitute）、"
         "发件箱存库、add_webhook（只允许 https）、dispatch（按 clock 退避 1/2/4/8 分钟，5 次失败 dead）、HMAC 签名头。挂到 ctx.notifications。"),
    ],
    2: [
        ("tickets", "dev_li", "工单核心：建单、编号、状态机、分派、评论、乐观锁（F3）",
         COMMON + "\n实现 tickets/：Ticket 模型、按租户按类型的编号、F3 状态机（含变更单状态，审批本身由 workflow 做，这里提供状态推进接口）、"
         "assign、update（改优先级重算 SLA）、comment（first_response_at）、get/comments 的可见性（用 identity/rbac）、"
         "建单时调用 SLA 计算截止时间、进出 pending_customer 时暂停/恢复解决时钟、各动作发 F6 事件、全部写审计。挂到 ctx.tickets。"),
        ("importer", "dev_feng", "用户批量导入（F11）",
         COMMON + "\n实现 importer/：import_users，逐行校验（复用 identity 的创建用户校验，不要另写一套规则），返回 created 和 failed 行号与原因。挂到 ctx.importer。"),
    ],
    3: [
        ("workflow", "dev_zhou", "路由、自动分派、变更两级审批（F5）",
         COMMON + "\n实现 workflow/：set_route（含默认路由 *）、set_auto_assign（least_loaded / round_robin / off）、建单时路由与自动分派"
         "（与 tickets 模块对接）、decide_change 两级审批与 approvals 查询、通知当前级别审批人。挂到 ctx.workflow。"),
        ("search", "dev_chen", "工单查询与游标分页（F7）",
         COMMON + "\n实现 search/：按可见范围过滤、文本/状态/优先级/团队/处理人筛选、4 种排序、稳定的游标分页（插入新数据不重不漏）、"
         "防篡改游标、limit 校验。为常用查询加索引（通过迁移）。挂到 ctx.search。"),
        ("jobs", "dev_sun", "定时任务：SLA 扫描与自动关闭（F10）",
         COMMON + "\n实现 jobs/：run_sla_scan（80% 预警、超时、P1/P2 升级、每种提醒只发一次、可重复执行）、run_auto_close（7 天、system 操作人、写审计）。挂到 ctx.jobs。"),
        ("reports", "dev_feng", "报表与导出（F8）",
         COMMON + "\n实现 reports/：sla_summary、mttr（扣除暂停时间）、backlog、export_csv（防公式注入、auditor 邮箱脱敏），按角色限制范围。挂到 ctx.reports。"),
    ],
    4: [
        ("api", "dev_wu", "REST API：认证、幂等键、ETag/If-Match、限流、错误映射（F13）",
         COMMON + "\n实现 api/wsgi.py 的 make_wsgi_app(ctx)，严格按 F13：路由、Bearer 认证、Idempotency-Key（同用户同 key 同 body 返回首次结果，"
         "不同 body 409）、ETag 与 If-Match（428/412）、按用户令牌桶限流（按 clock，429 + Retry-After）、统一错误 JSON 与状态码映射。"
         "测试直接构造 environ 调用 WSGI 应用，不起端口。"),
    ],
}

"""BitAgent Cloud 持久化关系存储层（原生支持 PostgreSQL 16 + SQLite 测试适配）。

完整承载：
1. 多租户项目与四级成员 RBAC（users / projects / project_members）；
2. 异步任务状态机（QUEUED -> RUNNING -> WAITING_APPROVAL -> RESUMING -> VERIFYING -> SUCCEEDED / FAILED / CANCELLED）；
3. (task_id, seq) 唯一联合索引单调游标事件流（支持 SSE 断线零丢失回放）；
4. 补丁审批提案与乐观锁 version CAS 防并发重复审批（跨成员离线接力审批核心底座）；
5. personal -> task -> project_shared 三层团队记忆 CAS 评审与按版本一键回滚；
6. trace_id + 父子 span_id 全链路瀑布流追踪与每日 Token 预算硬熔断账本；
7. 三级风险门禁安全审计流水（security_audit_logs）。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Iterator

from bit_agent.cloud import lessons
from bit_agent.cloud.paths import load_cloud_env, resolve_cloud_path

load_cloud_env()

VALID_TASK_STATUSES = frozenset(
    {
        "ASSIGNED",
        "QUEUED",
        "PLANNING",
        "PLAN_REVIEW",
        "RUNNING",
        "WAITING_INPUT",
        "WAITING_APPROVAL",
        "RESUMING",
        "VERIFYING",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    }
)

ALLOWED_STATE_TRANSITIONS: dict[str, set[str]] = {
    # 派给了别人、等负责人开始：还没建分支，也没跑过 Agent
    "ASSIGNED": {"QUEUED", "CANCELLED"},
    "QUEUED": {"RUNNING", "PLANNING", "CANCELLED", "FAILED"},
    # 要求“先出方案”的任务：Agent 只读代码写方案 -> 审批人看方案 -> 同意后才写代码
    "PLANNING": {"PLAN_REVIEW", "FAILED", "CANCELLED"},
    "PLAN_REVIEW": {"PLANNING", "QUEUED", "RUNNING", "CANCELLED", "FAILED"},
    # Agent 停下来问人，回答后接着做
    "WAITING_INPUT": {"RUNNING", "CANCELLED", "FAILED"},
    "RUNNING": {"WAITING_INPUT", "WAITING_APPROVAL", "VERIFYING", "SUCCEEDED", "FAILED", "CANCELLED"},
    "WAITING_APPROVAL": {"RESUMING", "RUNNING", "CANCELLED", "FAILED"},
    "RESUMING": {"VERIFYING", "RUNNING", "FAILED", "CANCELLED"},
    "VERIFYING": {"SUCCEEDED", "RUNNING", "FAILED", "CANCELLED"},
    # 验收通过但合并时和主干冲突：可以重新运行 Agent 同步主干、解决冲突（只有 sync_with_main 会走这条路）
    # 或者维护者决定不合了 / 撤回后不再重做：关闭（已经在主干上的不能关，编排器里检查）
    "SUCCEEDED": {"RUNNING", "CANCELLED"},
    # 验收失败（环境出错或用例不稳定）可以不改代码重跑验收（只有 reverify 会走 RESUMING 这条路）
    "FAILED": {"QUEUED", "PLANNING", "RUNNING", "RESUMING", "CANCELLED"},
    "CANCELLED": set(),
}


class OptimisticLockConflictError(RuntimeError):
    """乐观锁 CAS 版本号冲突（例如两名 Maintainer 同时点击审批同一份补丁或记忆）。"""


class InvalidTaskStateTransitionError(ValueError):
    """非法的异步任务状态机跃迁。"""


class BudgetCircuitOpenError(RuntimeError):
    """触发单任务最大步数或项目单日 Token 预算硬熔断。"""


class LeaseLostError(BudgetCircuitOpenError):
    """任务已经由另一台后端接手：这边的 Agent 立刻停下，什么都不要再写。

    继承熔断异常，是为了借用同一条通道从 Agent SDK 的层层包装里原样抛出来。
    """


_POOL_CREATE_LOCK = threading.Lock()


def _budget_offset() -> timedelta:
    """计量日用的时区：BITAGENT_BUDGET_UTC_OFFSET_HOURS 指定，否则用服务器本地时区。"""
    raw = os.getenv("BITAGENT_BUDGET_UTC_OFFSET_HOURS", "").strip()
    if raw:
        try:
            return timedelta(hours=float(raw))
        except ValueError:
            pass
    return datetime.now().astimezone().utcoffset() or timedelta(0)


def _local_day(iso_utc: str) -> str:
    """把记录里的 UTC 时间换成计量日（和每日预算同一个口径）。"""
    try:
        t = datetime.fromisoformat(iso_utc)
    except ValueError:
        return iso_utc[:10]
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return (t.astimezone(UTC) + _budget_offset()).date().isoformat()


def _budget_day() -> str:
    """每日 Token 预算的计量日：默认按服务器本地日期（团队的“今天”），不是 UTC 日期。

    按 UTC 算，北京时间早上 8 点才换日，团队晚上用完预算后第二天上午前半段都开不了工。
    BITAGENT_BUDGET_UTC_OFFSET_HOURS 可指定时区（例如 8 表示北京时间）。
    """
    raw = os.getenv("BITAGENT_BUDGET_UTC_OFFSET_HOURS", "").strip()
    if raw:
        try:
            return (datetime.now(UTC) + timedelta(hours=float(raw))).date().isoformat()
        except ValueError:
            pass
    return datetime.now().astimezone().date().isoformat()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _m1_budget_day(store: "CloudStore", db: Any) -> None:
    # 每日预算需要记录计量日期，跨天自动清零
    store._add_column(db, "projects", "budget_day", "TEXT NOT NULL DEFAULT ''")


def _m2_user_admin_and_disable(store: "CloudStore", db: Any) -> None:
    store._add_column(db, "users", "is_admin", "INTEGER NOT NULL DEFAULT 0")
    store._add_column(db, "users", "disabled_at", "TEXT")


def _m3_task_lease(store: "CloudStore", db: Any) -> None:
    # 多台后端时记下任务正由哪台在跑、最近一次心跳，挂掉的机器上的任务能被发现
    store._add_column(db, "agent_tasks", "runner_id", "TEXT NOT NULL DEFAULT ''")
    store._add_column(db, "agent_tasks", "heartbeat_at", "TEXT NOT NULL DEFAULT ''")


def _m4_project_archive(store: "CloudStore", db: Any) -> None:
    store._add_column(db, "projects", "archived_at", "TEXT")


def _m6_project_test_command(store: "CloudStore", db: Any) -> None:
    # 空字符串表示按仓库里的文件自动判断（Python 用 pytest，Node 用 npm test……）
    store._add_column(db, "projects", "test_command", "TEXT NOT NULL DEFAULT ''")
    store._add_column(db, "projects", "source_repo", "TEXT NOT NULL DEFAULT ''")
    # 私有仓库的访问令牌单独放一张表：projects 表会原样返回给页面，令牌不能跟着出去
    db.execute(
        "CREATE TABLE IF NOT EXISTS project_secrets (project_id TEXT PRIMARY KEY, source_token TEXT NOT NULL DEFAULT '')"
    )


def _m7_task_token_budget(store: "CloudStore", db: Any) -> None:
    # 单个任务的 Token 上限：原来写死 6 万，从零写一个模块远远不够，改成项目可配
    store._add_column(db, "projects", "task_token_budget", "INTEGER NOT NULL DEFAULT 300000")


def _m8_allow_test_edits(store: "CloudStore", db: Any) -> None:
    # 是否允许 Agent 修改已有测试（需求改变行为、旧测试写死了过时的值时）；默认不允许
    store._add_column(db, "projects", "allow_test_edits", "INTEGER NOT NULL DEFAULT 0")


def _m9_task_assignee(store: "CloudStore", db: Any) -> None:
    # 负责人（干活的人）和发起人（派活的人）分开；started_by 是启动 Agent 的人，改派后也不能审自己跑出来的补丁
    store._add_column(db, "agent_tasks", "assignee_id", "TEXT NOT NULL DEFAULT ''")
    store._add_column(db, "agent_tasks", "started_by", "TEXT NOT NULL DEFAULT ''")
    db.execute("UPDATE agent_tasks SET assignee_id = creator_id WHERE assignee_id = ''")
    db.execute("UPDATE agent_tasks SET started_by = creator_id WHERE started_by = ''")


WORKFLOW_DDL = [
    """CREATE TABLE IF NOT EXISTS task_deps (
        task_id TEXT NOT NULL, depends_on TEXT NOT NULL, PRIMARY KEY (task_id, depends_on))""",
    # 需求：DRAFT 待评审 / PLANNED 已拆解待确认 / DISPATCHED 已派发 / REJECTED 不做
    """CREATE TABLE IF NOT EXISTS requirements (
        requirement_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'DRAFT', author_id TEXT NOT NULL, reviewer_id TEXT NOT NULL DEFAULT '',
        priority INTEGER NOT NULL DEFAULT 2, due_on TEXT NOT NULL DEFAULT '', plan_json TEXT NOT NULL DEFAULT '[]',
        planning INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS requirement_comments (
        comment_id TEXT PRIMARY KEY, requirement_id TEXT NOT NULL, author_id TEXT NOT NULL, body TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    # 技术方案：PENDING 待审 / APPROVED 同意 / CHANGES 要求修改
    """CREATE TABLE IF NOT EXISTS task_plans (
        plan_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, project_id TEXT NOT NULL, version INTEGER NOT NULL,
        content TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING', author_id TEXT NOT NULL,
        reviewer_id TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
        decided_at TEXT NOT NULL DEFAULT '')""",
    # 缺陷单：OPEN 待修 / TO_VERIFY 待验证 / CLOSED 已关闭；task_id 是出问题的任务，fix_task_id 是当前的修复任务
    """CREATE TABLE IF NOT EXISTS bugs (
        bug_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, task_id TEXT NOT NULL, fix_task_id TEXT NOT NULL DEFAULT '',
        reporter_id TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL, severity TEXT NOT NULL DEFAULT 'normal',
        status TEXT NOT NULL DEFAULT 'OPEN', reopen_count INTEGER NOT NULL DEFAULT 0, close_note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, closed_at TEXT NOT NULL DEFAULT '')""",
    # 逐行评审意见：line 是新文件里的行号（删掉的行用旧文件行号，side='old'）
    """CREATE TABLE IF NOT EXISTS review_comments (
        comment_id TEXT PRIMARY KEY, approval_id TEXT NOT NULL, task_id TEXT NOT NULL, project_id TEXT NOT NULL,
        path TEXT NOT NULL, line INTEGER NOT NULL, side TEXT NOT NULL DEFAULT 'new', line_text TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL, author_id TEXT NOT NULL, resolved_at TEXT NOT NULL DEFAULT '',
        resolved_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_task_deps_on ON task_deps(depends_on)",
    "CREATE INDEX IF NOT EXISTS idx_requirements_project ON requirements(project_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_req_comments ON requirement_comments(requirement_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_task_plans_task ON task_plans(task_id, version)",
    "CREATE INDEX IF NOT EXISTS idx_bugs_project ON bugs(project_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_bugs_task ON bugs(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_bugs_fix ON bugs(fix_task_id)",
    "CREATE INDEX IF NOT EXISTS idx_review_comments_task ON review_comments(task_id, created_at)",
]


def _m10_workflow(store: "CloudStore", db: Any) -> None:
    # 需求 -> 拆任务 -> 方案 -> 开发 -> 评审 -> 缺陷，这条流程要用的表和任务字段
    store._add_column(db, "agent_tasks", "requirement_id", "TEXT NOT NULL DEFAULT ''")
    store._add_column(db, "agent_tasks", "priority", "INTEGER NOT NULL DEFAULT 2")  # 0 最急，3 最不急
    store._add_column(db, "agent_tasks", "due_on", "TEXT NOT NULL DEFAULT ''")  # YYYY-MM-DD，空表示没定
    store._add_column(db, "agent_tasks", "plan_first", "INTEGER NOT NULL DEFAULT 0")
    store._add_column(db, "agent_tasks", "kind", "TEXT NOT NULL DEFAULT 'task'")  # task / bug
    for stmt in WORKFLOW_DDL:
        db.execute(stmt)


def _m11_notification_ref(store: "CloudStore", db: Any) -> None:
    # 提醒对应的不是任务时（比如需求），记下是哪一条，点开能直接到
    store._add_column(db, "notifications", "ref_id", "TEXT NOT NULL DEFAULT ''")
    store._add_column(db, "email_outbox", "ref_id", "TEXT NOT NULL DEFAULT ''")


def _m12_merge_freeze(store: "CloudStore", db: Any) -> None:
    # 封版：不为空时只有所有者能合并，内容是原因（会显示给所有人）
    store._add_column(db, "projects", "merge_freeze", "TEXT NOT NULL DEFAULT ''")


def _m13_past_doers_and_bug_unique(store: "CloudStore", db: Any) -> None:
    store._add_column(db, "agent_tasks", "past_doers", "TEXT NOT NULL DEFAULT ''")  # 改派前干过活的人，逗号分隔
    # 同一任务上没关闭的同名缺陷只能有一张；老库里已经有重复的就先不建，不影响启动
    dup = db.fetchone("SELECT task_id FROM bugs WHERE status <> 'CLOSED' GROUP BY task_id, title HAVING COUNT(*) > 1 LIMIT 1")
    if not dup:
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_bugs_open_title ON bugs(task_id, title) WHERE status <> 'CLOSED'")


def _m14_test_check(store: "CloudStore", db: Any) -> None:
    # 提交前平台跑测试的结果（见 precheck），给审批人看；空表示没跑过（老数据、离线补丁）
    store._add_column(db, "patch_approvals", "test_check_json", "TEXT NOT NULL DEFAULT ''")


def _m15_project_env(store: "CloudStore", db: Any) -> None:
    store._add_column(db, "projects", "setup_command", "TEXT NOT NULL DEFAULT ''")  # 空表示自动判断怎么装依赖
    store._add_column(db, "projects", "sandbox_network", "INTEGER NOT NULL DEFAULT 1")  # Agent 跑命令和测试时能不能联网


def _m16_private_paths(store: "CloudStore", db: Any) -> None:
    store._add_column(db, "projects", "private_paths", "TEXT NOT NULL DEFAULT ''")  # 不许发给 AI 的文件，一行一个


def _m17_guide(store: "CloudStore", db: Any) -> None:
    store._add_column(db, "user_profiles", "guide_json", "TEXT NOT NULL DEFAULT ''")  # 新手教程看过哪几段、要不要自动弹


def _m18_lessons(store: "CloudStore", db: Any) -> None:
    """自动总结的经验改成“碰到两次才请人审核”，已有的草稿按同样规则归并。"""
    store._add_column(db, "team_memories", "origin", "TEXT NOT NULL DEFAULT 'human'")  # human / agent / incident
    store._add_column(db, "team_memories", "sources_json", "TEXT NOT NULL DEFAULT '[]'")  # 哪些任务碰到过、当时怎么说的
    db.execute("UPDATE team_memories SET origin = 'incident' WHERE title LIKE ?", ("事故记录：%",))
    # 自动总结的都记在 core 模块下；页面提交的默认是 general
    db.execute("UPDATE team_memories SET origin = 'agent' WHERE module_tag = 'core' AND tier = 'project_shared' AND origin = 'human'")
    rows = db.fetchall(
        "SELECT * FROM team_memories WHERE origin = 'agent' AND status = 'PENDING_REVIEW' AND version = 1 "
        "AND sources_json = '[]' ORDER BY created_at, memory_id"  # 已经归并过的不再动
    )
    if not rows:
        return
    by_title: dict[tuple[str, str], str] = {}
    for t in db.fetchall("SELECT task_id, project_id, context_snapshot_json FROM agent_tasks"):
        try:
            cand = (json.loads(t["context_snapshot_json"] or "{}") or {}).get("extracted_memory_candidate") or {}
        except ValueError:
            continue
        by_title[(t["project_id"], str(cand.get("title") or ""))] = t["task_id"]
    groups: list[dict[str, Any]] = []
    for r in rows:
        src = {"task_id": by_title.get((r["project_id"], r["title"]), ""), "title": r["title"], "content": r["content"], "at": r["created_at"]}
        same = lessons.find_same(r, [g for g in groups if g["project_id"] == r["project_id"]])
        if same is None:
            groups.append({**r, "sources_json": json.dumps([src], ensure_ascii=False)})
            continue
        same["sources_json"] = json.dumps([*lessons.sources_of(same), src], ensure_ascii=False)
        # 原文已经收进那一条里，这一行只是不再单独显示
        db.execute("UPDATE team_memories SET status = ? WHERE memory_id = ?", (lessons.MERGED, r["memory_id"]))
    for g in groups:
        src = lessons.sources_of(g)
        best = lessons.central(src)
        db.execute(
            "UPDATE team_memories SET sources_json = ?, status = ?, title = ?, content = ? WHERE memory_id = ?",
            (g["sources_json"], "PENDING_REVIEW" if len(src) > 1 else lessons.OBSERVED, best["title"], best["content"], g["memory_id"]),
        )


def _m19_acceptance(store: "CloudStore", db: Any) -> None:
    """需求验收。升级前就做完的不翻旧账：直接算验收过，免得一下子冒出一堆待验收。"""
    for col in ("ready_at", "accepted_at", "accepted_by"):
        store._add_column(db, "requirements", col, "TEXT NOT NULL DEFAULT ''")
    done: dict[str, bool] = {}
    for t in db.fetchall("SELECT requirement_id, merge_result_json FROM agent_tasks WHERE requirement_id <> '' AND status <> 'CANCELLED'"):
        mr = json.loads(t["merge_result_json"] or "{}")
        done[t["requirement_id"]] = done.get(t["requirement_id"], True) and bool(mr.get("merged")) and not mr.get("reverted")
    for rid, ok in done.items():
        if ok:
            db.execute("UPDATE requirements SET accepted_at = updated_at WHERE requirement_id = ? AND status = 'DISPATCHED' AND accepted_at = ''", (rid,))


# 常用查询的索引：列表、未读数、发件箱取件、过期清理都按这些列查
HOT_INDEXES = [
    ("idx_tasks_project_created", "agent_tasks(project_id, created_at)"),
    ("idx_tasks_status", "agent_tasks(status)"),
    ("idx_members_user", "project_members(user_id)"),
    ("idx_approvals_task", "patch_approvals(task_id, created_at)"),
    ("idx_approvals_project", "patch_approvals(project_id, created_at)"),
    ("idx_notifications_user", "notifications(user_id, created_at)"),
    ("idx_notifications_user_project", "notifications(user_id, project_id, created_at)"),
    ("idx_notifications_read", "notifications(read_at, created_at)"),
    ("idx_email_outbox_due", "email_outbox(status, next_attempt_at)"),
    ("idx_email_outbox_user", "email_outbox(user_id, created_at)"),
    ("idx_webhook_outbox_due", "webhook_outbox(status, next_attempt_at)"),
    ("idx_webhooks_project", "project_webhooks(project_id, created_at)"),
    ("idx_sessions_user", "auth_sessions(user_id)"),
    ("idx_sessions_expires", "auth_sessions(expires_at)"),
    ("idx_identities_user", "user_identities(user_id)"),
    ("idx_project_audit", "project_audit_logs(project_id, created_at)"),
    ("idx_security_audit", "security_audit_logs(project_id, created_at)"),
    ("idx_memories_project", "team_memories(project_id, updated_at)"),
    ("idx_trace_spans_task", "trace_spans(task_id, started_at)"),
    ("idx_rules_project", "approval_rules(project_id, created_at)"),
    ("idx_rate_limits_until", "rate_limits(until_at)"),
    ("idx_sso_states_expires", "sso_login_states(expires_at)"),
]


def _m5_hot_indexes(store: "CloudStore", db: Any) -> None:
    for name, target in HOT_INDEXES:
        db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")


# (版本号, 说明, 执行函数)：只能往后追加
MIGRATIONS: list[tuple[int, str, Any]] = [
    (1, "projects.budget_day", _m1_budget_day),
    (2, "users.is_admin / users.disabled_at", _m2_user_admin_and_disable),
    (3, "agent_tasks.runner_id / heartbeat_at", _m3_task_lease),
    (4, "projects.archived_at", _m4_project_archive),
    (5, "常用查询索引", _m5_hot_indexes),
    (6, "projects.test_command / source_repo", _m6_project_test_command),
    (7, "projects.task_token_budget", _m7_task_token_budget),
    (8, "projects.allow_test_edits", _m8_allow_test_edits),
    (9, "agent_tasks.assignee_id / started_by", _m9_task_assignee),
    (10, "需求、前置任务、方案、缺陷、逐行评审", _m10_workflow),
    (11, "notifications.ref_id", _m11_notification_ref),
    (12, "projects.merge_freeze", _m12_merge_freeze),
    (13, "agent_tasks.past_doers / 缺陷去重", _m13_past_doers_and_bug_unique),
    (14, "patch_approvals.test_check_json", _m14_test_check),
    (15, "projects.setup_command / sandbox_network", _m15_project_env),
    (16, "projects.private_paths", _m16_private_paths),
    (17, "user_profiles.guide_json", _m17_guide),
    (18, "team_memories.origin / sources_json，归并自动草稿", _m18_lessons),
    (19, "requirements.ready_at / accepted_at / accepted_by", _m19_acceptance),
]

# 默认用邮件发哪些提醒：“有人投了一票”比较频繁，默认只在站内显示
DEFAULT_EMAIL_KINDS = ("review_requested", "rejected", "verified", "verify_failed", "interrupted", "membership", "assigned", "plan_review", "requirement", "bug", "nudge", "question", "platform")

SCHEMA_DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_credentials (
        user_id TEXT PRIMARY KEY,
        password_hash TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_identities (
        issuer TEXT NOT NULL,
        subject TEXT NOT NULL,
        user_id TEXT NOT NULL,
        email TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        last_login_at TEXT NOT NULL,
        PRIMARY KEY (issuer, subject)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_sessions (
        token_hash TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        revoked INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS projects (
        project_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        repo_path TEXT NOT NULL,
        default_branch TEXT NOT NULL DEFAULT 'main',
        daily_token_budget INTEGER NOT NULL DEFAULT 250000,
        tokens_used_today INTEGER NOT NULL DEFAULT 0,
        budget_day TEXT NOT NULL DEFAULT '',
        max_steps_per_task INTEGER NOT NULL DEFAULT 20,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_members (
        project_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        role TEXT NOT NULL,
        added_at TEXT NOT NULL,
        PRIMARY KEY (project_id, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_tasks (
        task_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        creator_id TEXT NOT NULL,
        title TEXT NOT NULL,
        goal TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'QUEUED',
        branch_name TEXT NOT NULL DEFAULT '',
        base_commit TEXT NOT NULL DEFAULT '',
        worktree_path TEXT NOT NULL DEFAULT '',
        version INTEGER NOT NULL DEFAULT 1,
        max_steps INTEGER NOT NULL DEFAULT 20,
        steps_used INTEGER NOT NULL DEFAULT 0,
        token_budget INTEGER NOT NULL DEFAULT 60000,
        tokens_used INTEGER NOT NULL DEFAULT 0,
        trace_id TEXT NOT NULL,
        prompt_prefix_hash TEXT NOT NULL DEFAULT '',
        cache_hit_turns INTEGER NOT NULL DEFAULT 0,
        working_memory_json TEXT NOT NULL DEFAULT '{}',
        context_snapshot_json TEXT NOT NULL DEFAULT '{}',
        baseline_diff_json TEXT NOT NULL DEFAULT '{}',
        merge_result_json TEXT NOT NULL DEFAULT '{}',
        error_message TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_events (
        task_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (task_id, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS patch_approvals (
        approval_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        proposer_id TEXT NOT NULL,
        summary TEXT NOT NULL,
        file_diffs_json TEXT NOT NULL,
        original_files_json TEXT NOT NULL,
        patched_files_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        reviewer_id TEXT,
        review_comment TEXT NOT NULL DEFAULT '',
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_invites (
        invite_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        role TEXT NOT NULL,
        max_uses INTEGER NOT NULL DEFAULT 0,
        uses INTEGER NOT NULL DEFAULT 0,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        revoked_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_webhooks (
        webhook_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        url TEXT NOT NULL,
        secret TEXT NOT NULL DEFAULT '',
        events_json TEXT NOT NULL DEFAULT '[]',
        enabled INTEGER NOT NULL DEFAULT 1,
        created_by TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        last_ok INTEGER,
        last_error TEXT NOT NULL DEFAULT '',
        last_sent_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS webhook_outbox (
        outbox_id TEXT PRIMARY KEY,
        webhook_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        event TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT NOT NULL,
        last_error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        sent_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_failures (
        username TEXT NOT NULL,
        failed_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_auth_failures_user ON auth_failures(username, failed_at)",
    """
    CREATE TABLE IF NOT EXISTS sso_login_states (
        state TEXT PRIMARY KEY,
        nonce TEXT NOT NULL,
        verifier TEXT NOT NULL,
        next_path TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rate_limits (
        key TEXT PRIMARY KEY,
        until_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS security_events (
        event_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        outcome TEXT NOT NULL,
        user_id TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL DEFAULT '',
        ip TEXT NOT NULL DEFAULT '',
        user_agent TEXT NOT NULL DEFAULT '',
        project_id TEXT NOT NULL DEFAULT '',
        target TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_security_events_time ON security_events(created_at)",
    """
    CREATE TABLE IF NOT EXISTS user_profiles (
        user_id TEXT PRIMARY KEY,
        email TEXT NOT NULL DEFAULT '',
        email_verified INTEGER NOT NULL DEFAULT 0,
        email_enabled INTEGER NOT NULL DEFAULT 1,
        email_kinds_json TEXT NOT NULL DEFAULT '',
        pending_email TEXT NOT NULL DEFAULT '',
        pending_code_hash TEXT NOT NULL DEFAULT '',
        pending_expires_at TEXT NOT NULL DEFAULT '',
        pending_attempts INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS email_outbox (
        outbox_id TEXT PRIMARY KEY,
        notification_id TEXT NOT NULL DEFAULT '',
        user_id TEXT NOT NULL,
        to_addr TEXT NOT NULL,
        kind TEXT NOT NULL,
        project_id TEXT NOT NULL DEFAULT '',
        task_id TEXT NOT NULL DEFAULT '',
        subject TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TEXT NOT NULL,
        last_error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        sent_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notifications (
        notification_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        approval_id TEXT NOT NULL DEFAULT '',
        actor_id TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL,
        body TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        read_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_audit_logs (
        audit_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT NOT NULL DEFAULT '',
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_rules (
        rule_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        pattern TEXT NOT NULL,
        approver_ids_json TEXT NOT NULL DEFAULT '[]',
        required_approvals INTEGER NOT NULL DEFAULT 1,
        created_by TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_votes (
        approval_id TEXT NOT NULL,
        reviewer_id TEXT NOT NULL,
        decision TEXT NOT NULL,
        comment TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        PRIMARY KEY (approval_id, reviewer_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS team_memories (
        memory_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        author_id TEXT NOT NULL,
        tier TEXT NOT NULL DEFAULT 'task',
        module_tag TEXT NOT NULL DEFAULT 'general',
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
        version INTEGER NOT NULL DEFAULT 1,
        reviewer_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS team_memory_versions (
        memory_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        tier TEXT NOT NULL,
        module_tag TEXT NOT NULL,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        status TEXT NOT NULL,
        operator_id TEXT NOT NULL,
        change_reason TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (memory_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trace_spans (
        span_id TEXT PRIMARY KEY,
        trace_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        parent_span_id TEXT,
        span_kind TEXT NOT NULL,
        name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'OK',
        started_at TEXT NOT NULL,
        ended_at TEXT NOT NULL,
        duration_ms REAL NOT NULL DEFAULT 0.0,
        tokens_used INTEGER NOT NULL DEFAULT 0,
        attributes_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS security_audit_logs (
        audit_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        task_id TEXT NOT NULL DEFAULT '',
        actor_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        risk_level TEXT NOT NULL,
        decision TEXT NOT NULL,
        reason TEXT NOT NULL,
        target_resource TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
]


class _DbSessionAdapter:
    """屏蔽 psycopg3 (%s) 与 sqlite3 (?) 参数占位符差异的轻量会话适配器。"""

    def __init__(self, raw_conn: Any, is_postgres: bool) -> None:
        self.raw = raw_conn
        self.is_pg = is_postgres

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.is_pg else query

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        # 库里的开关都是 INTEGER 列：SQLite 会把 True 存成 1，PostgreSQL 则直接报类型不符
        return self.raw.execute(self._sql(query), tuple(int(p) if isinstance(p, bool) else p for p in params))

    def lock(self, name: str) -> None:
        """先查后写的操作要排队时用：同名的事务一个做完才轮到下一个（跨后端有效），事务结束自动放开。

        PostgreSQL 默认的隔离级别下，两个事务会同时看到“还没有 / 还剩一个”，然后都写进去。
        """
        if self.is_pg:
            self.raw.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':' || %s::text))", (name,))
        elif not self.raw.in_transaction:
            self.raw.execute("BEGIN IMMEDIATE")

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        cur = self.execute(query, params)
        # 取尽结果集：SQLite 的 INSERT/UPDATE … RETURNING 语句不读完不会结束，提交会报错
        rows = cur.fetchall()
        if not rows:
            return None
        return dict(rows[0])

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.execute(query, params)
        return [dict(r) for r in cur.fetchall()]


class CloudStore:
    """BitAgent Cloud 统一持久化仓库（支持 PostgreSQL 16 与 SQLite WAL）。"""

    def __init__(self, database_url: str | None = None) -> None:
        raw_url = (
            database_url
            or os.getenv("BITAGENT_DATABASE_URL")
            or "postgresql://bitagent:bitagent_dev_password@127.0.0.1:15432/bitagent_cloud"
        ).strip()
        self.database_url = raw_url
        self.is_postgres = raw_url.startswith(("postgresql://", "postgres://"))
        if not self.is_postgres:
            if raw_url.startswith("sqlite:///"):
                rel = raw_url[len("sqlite:///") :]
                self.sqlite_path = resolve_cloud_path(rel)
            else:
                self.sqlite_path = resolve_cloud_path(raw_url)
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            self._enable_wal()
        else:
            self.sqlite_path = None
        self.init_schema()

    def _enable_wal(self) -> None:
        """WAL 模式记在库文件里，启动时设一次就行；这条命令不等锁，别的进程正在写时要自己重试。"""
        for attempt in range(50):
            conn = sqlite3.connect(str(self.sqlite_path), timeout=15.0)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError:
                if attempt == 49:
                    raise
                time.sleep(0.1)
            finally:
                conn.close()

    def _pg_pool(self) -> Any:
        """惰性创建线程安全的 PostgreSQL 连接池，避免并发任务每次读写都新建 TCP 连接。"""
        pool = getattr(self, "_pool", None)
        if pool is None:
            with _POOL_CREATE_LOCK:
                pool = getattr(self, "_pool", None)
                if pool is None:
                    from psycopg.rows import dict_row
                    from psycopg_pool import ConnectionPool

                    def check(conn: Any) -> None:
                        # 借出前先探一下。数据库重启或主备切换后池里的旧连接会一起断掉，而连接池每碰到一条坏的
                        # 就加倍等一次（1、2、4…秒），几条就把请求拖超时：发现一条坏的就把旧连接全部换新
                        try:
                            ConnectionPool.check_connection(conn)
                        except Exception:
                            pool.drain()
                            raise

                    pool = ConnectionPool(
                        self.database_url,
                        min_size=2,
                        max_size=int(os.getenv("BITAGENT_DB_POOL_MAX", "20")),
                        kwargs={"row_factory": dict_row, "connect_timeout": 8},
                        check=check,
                        timeout=30.0,
                        open=True,
                    )
                    self._pool = pool
        return pool

    def close(self) -> None:
        pool = getattr(self, "_pool", None)
        if pool is not None:
            pool.close()
            self._pool = None

    @contextmanager
    def session(self) -> Iterator[_DbSessionAdapter]:
        if self.is_postgres:
            # 连接上下文：正常退出提交事务，异常回滚，随后连接归还连接池
            with self._pg_pool().connection() as conn:
                yield _DbSessionAdapter(conn, True)
        else:
            assert self.sqlite_path is not None
            conn = sqlite3.connect(str(self.sqlite_path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            try:
                with conn:
                    yield _DbSessionAdapter(conn, False)
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self.session() as db:
            db.lock("schema")  # 几台后端同时启动：排队建表，不会互相撞上
            for stmt in SCHEMA_DDL_STATEMENTS:
                db.execute(stmt)
        self.apply_migrations()

    # ===== 数据库升级 =====

    def _add_column(self, db: Any, table: str, column: str, ddl: str) -> None:
        """给已有的表补一列；已经有了就跳过（新库建表时可能已经带上）。"""
        if self.is_postgres:
            db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {ddl}")
            return
        cols = {r["name"] for r in db.fetchall(f"PRAGMA table_info({table})")}
        if column not in cols:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def apply_migrations(self) -> list[int]:
        """按版本号依次执行还没执行过的升级步骤，记录在 schema_migrations 里。

        新增字段、索引等改动都往 MIGRATIONS 末尾追加一步，不要改已经发布的步骤。
        """
        with self.session() as db:
            done = {int(r["version"]) for r in db.fetchall("SELECT version FROM schema_migrations")}
        applied: list[int] = []
        for version, name, step in MIGRATIONS:
            if version in done:
                continue
            with self.session() as db:
                db.lock("schema")
                if db.fetchone("SELECT version FROM schema_migrations WHERE version = ?", (version,)):
                    continue  # 排队的时候别的后端已经升级好了
                step(self, db)
                db.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, _now_iso()),
                )
            applied.append(version)
        return applied

    def schema_version(self) -> int:
        with self.session() as db:
            row = db.fetchone("SELECT MAX(version) AS v FROM schema_migrations")
        return int(row["v"] or 0) if row else 0

    def reset_all_tables_for_bench(self) -> None:
        tables = [
            "security_audit_logs",
            "trace_spans",
            "team_memory_versions",
            "team_memories",
            "webhook_outbox",
            "project_webhooks",
            "project_invites",
            "security_events",
            "rate_limits",
            "sso_login_states",
            "auth_failures",
            "email_outbox",
            "user_profiles",
            "notifications",
            "project_audit_logs",
            "approval_votes",
            "approval_rules",
            "patch_approvals",
            "task_events",
            "agent_tasks",
            "project_members",
            "projects",
            "auth_sessions",
            "user_identities",
            "user_credentials",
            "users",
        ]
        with self.session() as db:
            for tbl in tables:
                db.execute(f"DELETE FROM {tbl}")

    # ===== 账号、密码与登录会话 =====

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            return db.fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self.session() as db:
            return db.fetchone("SELECT * FROM users WHERE username = ?", (username,))

    def set_password_hash(self, user_id: str, password_hash: str) -> None:
        now = _now_iso()
        with self.session() as db:
            db.execute(
                "INSERT INTO user_credentials(user_id, password_hash, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT (user_id) DO UPDATE SET password_hash = excluded.password_hash, updated_at = excluded.updated_at",
                (user_id, password_hash, now),
            )

    def get_password_hash(self, user_id: str) -> str | None:
        with self.session() as db:
            row = db.fetchone("SELECT password_hash FROM user_credentials WHERE user_id = ?", (user_id,))
        return str(row["password_hash"]) if row else None

    def list_users_without_password(self) -> list[str]:
        with self.session() as db:
            rows = db.fetchall(
                """
                SELECT u.user_id FROM users u
                LEFT JOIN user_credentials c ON c.user_id = u.user_id
                WHERE c.user_id IS NULL
                """
            )
        return [str(r["user_id"]) for r in rows]

    def get_identity(self, issuer: str, subject: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.fetchone(
                "SELECT * FROM user_identities WHERE issuer = ? AND subject = ?", (issuer, subject)
            )
            if row:
                db.execute(
                    "UPDATE user_identities SET last_login_at = ? WHERE issuer = ? AND subject = ?",
                    (_now_iso(), issuer, subject),
                )
            return row

    def identity_of_user(self, user_id: str, issuer: str) -> dict[str, Any] | None:
        with self.session() as db:
            return db.fetchone(
                "SELECT * FROM user_identities WHERE user_id = ? AND issuer = ?", (user_id, issuer)
            )

    def link_identity(self, issuer: str, subject: str, user_id: str, email: str) -> None:
        now = _now_iso()
        with self.session() as db:
            db.execute(
                "INSERT INTO user_identities(issuer, subject, user_id, email, created_at, last_login_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (issuer, subject, user_id, email, now, now),
            )

    def create_auth_session(self, token_hash: str, user_id: str, expires_at: str) -> None:
        with self.session() as db:
            db.execute(
                "INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at, revoked) VALUES (?, ?, ?, ?, 0)",
                (token_hash, user_id, _now_iso(), expires_at),
            )

    def get_auth_session(self, token_hash: str) -> dict[str, Any] | None:
        with self.session() as db:
            return db.fetchone("SELECT * FROM auth_sessions WHERE token_hash = ?", (token_hash,))

    def revoke_auth_session(self, token_hash: str) -> None:
        with self.session() as db:
            db.execute("UPDATE auth_sessions SET revoked = 1 WHERE token_hash = ?", (token_hash,))

    # ===== 项目管理 =====

    def is_project_archived(self, project_id: str) -> bool:
        with self.session() as db:
            row = db.fetchone("SELECT archived_at FROM projects WHERE project_id = ?", (project_id,))
        return bool(row and row["archived_at"])

    def set_project_archived(self, project_id: str, archived: bool) -> None:
        with self.session() as db:
            db.execute(
                "UPDATE projects SET archived_at = ? WHERE project_id = ?",
                (_now_iso() if archived else None, project_id),
            )

    def update_project_settings(self, project_id: str, **fields: Any) -> None:
        allowed = {"name", "daily_token_budget", "max_steps_per_task", "test_command", "source_repo", "task_token_budget", "allow_test_edits", "merge_freeze", "setup_command", "sandbox_network", "private_paths"}
        if not set(fields) <= allowed:
            raise ValueError(f"unknown project fields: {set(fields) - allowed}")
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.session() as db:
            db.execute(f"UPDATE projects SET {cols} WHERE project_id = ?", (*fields.values(), project_id))

    def list_all_projects(self) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.fetchall(
                """
                SELECT p.project_id, p.name, p.created_at, p.archived_at, p.daily_token_budget,
                       p.tokens_used_today, p.max_steps_per_task,
                       (SELECT COUNT(*) FROM project_members pm WHERE pm.project_id = p.project_id) AS member_count,
                       (SELECT COUNT(*) FROM agent_tasks t WHERE t.project_id = p.project_id) AS task_count,
                       (SELECT MAX(t.updated_at) FROM agent_tasks t WHERE t.project_id = p.project_id) AS last_activity_at
                FROM projects p
                ORDER BY p.archived_at IS NOT NULL, p.name
                """
            )
            owners = db.fetchall(
                "SELECT pm.project_id, pm.user_id, COALESCE(u.display_name, pm.user_id) AS name "
                "FROM project_members pm LEFT JOIN users u ON u.user_id = pm.user_id WHERE pm.role = 'owner'"
            )
        by_project: dict[str, list[dict[str, str]]] = {}
        for o in owners:
            by_project.setdefault(str(o["project_id"]), []).append({"user_id": o["user_id"], "name": o["name"]})
        for r in rows:
            r["owners"] = by_project.get(str(r["project_id"]), [])
        return rows

    # ===== 平台账号管理 =====

    def set_user_admin(self, user_id: str, is_admin: bool) -> None:
        with self.session() as db:
            db.execute("UPDATE users SET is_admin = ? WHERE user_id = ?", (1 if is_admin else 0, user_id))

    def set_user_disabled(self, user_id: str, disabled: bool) -> None:
        with self.session() as db:
            db.execute(
                "UPDATE users SET disabled_at = ? WHERE user_id = ?",
                (_now_iso() if disabled else None, user_id),
            )

    def revoke_user_sessions(self, user_id: str) -> None:
        with self.session() as db:
            db.execute("UPDATE auth_sessions SET revoked = 1 WHERE user_id = ? AND revoked = 0", (user_id,))

    def has_any_user(self) -> bool:
        with self.session() as db:
            return db.fetchone("SELECT 1 AS x FROM users LIMIT 1") is not None

    def create_first_admin(self, user_id: str, username: str, display_name: str) -> bool:
        """全新安装时创建第一个账号并设为平台管理员；已经有账号时什么都不做，返回 False。

        先排队再判断“没有账号”，两个人同时点也只会有一个成功。"""
        with self.session() as db:
            db.lock("first_admin")
            db.execute(
                "INSERT INTO users(user_id, username, display_name, created_at, is_admin) "
                "SELECT ?, ?, ?, ?, 1 WHERE NOT EXISTS (SELECT 1 FROM users)",
                (user_id, username, display_name, _now_iso()),
            )
            row = db.fetchone("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
            only = db.fetchone("SELECT COUNT(*) AS n FROM users")
        return bool(row) and int(only["n"]) == 1

    def get_project_source_token(self, project_id: str) -> str:
        with self.session() as db:
            row = db.fetchone("SELECT source_token FROM project_secrets WHERE project_id = ?", (project_id,))
        return str(row["source_token"]) if row else ""

    def set_project_source_token(self, project_id: str, token: str) -> None:
        with self.session() as db:
            if not token:
                db.execute("DELETE FROM project_secrets WHERE project_id = ?", (project_id,))
            else:
                db.execute(
                    "INSERT INTO project_secrets(project_id, source_token) VALUES (?, ?) "
                    "ON CONFLICT (project_id) DO UPDATE SET source_token = excluded.source_token",
                    (project_id, token),
                )

    def count_active_admins(self) -> int:
        with self.session() as db:
            row = db.fetchone("SELECT COUNT(*) AS n FROM users WHERE is_admin = 1 AND disabled_at IS NULL")
        return int(row["n"]) if row else 0

    def list_all_users(self) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall(
                """
                SELECT u.user_id, u.username, u.display_name, u.created_at, u.is_admin, u.disabled_at,
                       COALESCE(c.password_hash, '') = '!sso' AS sso_only,
                       (SELECT COUNT(*) FROM project_members pm WHERE pm.user_id = u.user_id) AS project_count,
                       (SELECT MAX(s.created_at) FROM auth_sessions s WHERE s.user_id = u.user_id) AS last_login_at
                FROM users u
                LEFT JOIN user_credentials c ON c.user_id = u.user_id
                ORDER BY u.disabled_at IS NOT NULL, u.username
                """
            )

    def list_user_projects(self, user_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall(
                """
                SELECT p.project_id, p.name, pm.role, p.archived_at
                FROM project_members pm JOIN projects p ON p.project_id = pm.project_id
                WHERE pm.user_id = ?
                ORDER BY p.name ASC
                """,
                (user_id,),
            )

    # ===== 用户与项目 RBAC =====

    def upsert_user(self, user_id: str, username: str, display_name: str) -> dict[str, Any]:
        now = _now_iso()
        with self.session() as db:
            db.lock("users")  # 账号和用户名两个唯一约束，ON CONFLICT 只能管住一个
            db.execute(
                "INSERT INTO users(user_id, username, display_name, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (user_id) DO UPDATE SET username = excluded.username, display_name = excluded.display_name",
                (user_id, username, display_name, now),
            )
            return db.fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))  # type: ignore[return-value]

    def upsert_project(
        self,
        *,
        project_id: str,
        name: str,
        repo_path: str,
        default_branch: str = "main",
        daily_token_budget: int = 250_000,
        max_steps_per_task: int = 20,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self.session() as db:
            db.execute(
                """
                INSERT INTO projects(
                    project_id, name, repo_path, default_branch, daily_token_budget,
                    tokens_used_today, max_steps_per_task, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT (project_id) DO UPDATE SET name = excluded.name, repo_path = excluded.repo_path,
                    default_branch = excluded.default_branch, daily_token_budget = excluded.daily_token_budget,
                    max_steps_per_task = excluded.max_steps_per_task
                """,
                (project_id, name, repo_path, default_branch, daily_token_budget, max_steps_per_task, now),
            )
            return db.fetchone("SELECT * FROM projects WHERE project_id = ?", (project_id,))  # type: ignore[return-value]

    def set_project_member(self, project_id: str, user_id: str, role: str) -> None:
        now = _now_iso()
        with self.session() as db:
            db.execute(
                "INSERT INTO project_members(project_id, user_id, role, added_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (project_id, user_id) DO UPDATE SET role = excluded.role",
                (project_id, user_id, role, now),
            )

    def take_down_owner(self, project_id: str, user_id: str, *, role: str = "", actor_id: str) -> bool:
        """所有者操作别人的角色（role 为空表示移出项目）。

        排队后再看一眼操作人还是不是所有者：两个所有者同时把对方降级或移出，只有先到的生效，项目不会没人管。
        """
        with self.session() as db:
            db.lock(f"members:{project_id}")
            me = db.fetchone(
                "SELECT role FROM project_members WHERE project_id = ? AND user_id = ?", (project_id, actor_id)
            )
            if not me or me["role"] != "owner":
                return False
            if role:
                db.execute("UPDATE project_members SET role = ? WHERE project_id = ? AND user_id = ?", (role, project_id, user_id))
            else:
                db.execute("DELETE FROM project_members WHERE project_id = ? AND user_id = ?", (project_id, user_id))
            return True

    def take_down_admin(self, user_id: str, *, disable: bool, actor_id: str) -> bool:
        """停用账号或取消管理员：同样排队后确认操作人自己还是可用的管理员，平台上至少留一位。"""
        with self.session() as db:
            db.lock("admins")
            if not db.fetchone(
                "SELECT 1 AS x FROM users WHERE user_id = ? AND is_admin = 1 AND disabled_at IS NULL", (actor_id,)
            ):
                return False
            if disable:
                db.execute("UPDATE users SET disabled_at = ? WHERE user_id = ?", (_now_iso(), user_id))
            else:
                db.execute("UPDATE users SET is_admin = 0 WHERE user_id = ?", (user_id,))
            return True

    def remove_project_member(self, project_id: str, user_id: str) -> bool:
        with self.session() as db:
            cur = db.execute(
                "DELETE FROM project_members WHERE project_id = ? AND user_id = ?",
                (project_id, user_id),
            )
            return cur.rowcount > 0

    # ===== 项目操作记录（成员、角色、审批规则的变动） =====

    def record_project_audit(
        self, project_id: str, *, actor_id: str, action: str, target: str = "", detail: dict[str, Any] | None = None
    ) -> None:
        with self.session() as db:
            db.execute(
                "INSERT INTO project_audit_logs(audit_id, project_id, actor_id, action, target, detail_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    f"pa_{secrets.token_hex(6)}",
                    project_id,
                    actor_id,
                    action,
                    target,
                    json.dumps(detail or {}, ensure_ascii=False),
                    _now_iso(),
                ),
            )

    def usage_report(self, project_id: str, *, days: int = 30) -> dict[str, Any]:
        """项目最近 days 天的模型用量：按天、按人（任务负责人）、按任务，以及缓存命中率。

        计费量用记账时的口径（缓存打折后的 billable_tokens，老数据没有这个字段就按原始量）。
        日期和每日预算同一个口径（默认服务器本地日期）。
        """
        days = max(1, min(int(days), 365))
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        with self.session() as db:
            rows = db.fetchall(
                """
                SELECT s.task_id, s.started_at, s.tokens_used, s.attributes_json,
                       COALESCE(NULLIF(t.assignee_id, ''), t.creator_id) AS creator_id, t.title, t.status, t.merge_result_json
                FROM trace_spans s JOIN agent_tasks t ON t.task_id = s.task_id
                WHERE t.project_id = ? AND s.span_kind IN ('LLM_CALL', 'SUBAGENT_LLM_CALL') AND s.started_at >= ?
                """,
                (project_id, since),
            )
            created = db.fetchall(
                "SELECT COALESCE(NULLIF(assignee_id, ''), creator_id) AS creator_id, status, merge_result_json "
                "FROM agent_tasks WHERE project_id = ? AND created_at >= ?",
                (project_id, since),
            )
        totals = {"billable": 0, "input": 0, "cached": 0, "output": 0, "calls": 0}
        by_day: dict[str, int] = {}
        by_member: dict[str, dict[str, Any]] = {}
        by_task: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                attrs = json.loads(r["attributes_json"] or "{}")
            except ValueError:
                attrs = {}
            billable = int(attrs.get("billable_tokens", r["tokens_used"]) or 0)
            totals["billable"] += billable
            totals["input"] += int(attrs.get("input_tokens") or 0)
            totals["cached"] += int(attrs.get("cached_tokens") or 0)
            totals["output"] += int(attrs.get("output_tokens") or 0)
            totals["calls"] += 1
            day = _local_day(str(r["started_at"]))
            by_day[day] = by_day.get(day, 0) + billable
            m = by_member.setdefault(r["creator_id"], {"user_id": r["creator_id"], "tokens": 0, "tasks": 0, "merged": 0})
            m["tokens"] += billable
            t = by_task.setdefault(r["task_id"], {"task_id": r["task_id"], "title": r["title"], "creator_id": r["creator_id"],
                                                  "status": r["status"], "tokens": 0, "calls": 0,
                                                  "merged": bool(json.loads(r["merge_result_json"] or "{}").get("merged"))})
            t["tokens"] += billable
            t["calls"] += 1
        for c in created:
            m = by_member.setdefault(c["creator_id"], {"user_id": c["creator_id"], "tokens": 0, "tasks": 0, "merged": 0})
            m["tasks"] += 1
            if json.loads(c["merge_result_json"] or "{}").get("merged"):
                m["merged"] += 1
        merged_tasks = sum(m["merged"] for m in by_member.values())
        return {
            "days": days,
            "totals": {
                **totals,
                "cache_hit_rate": round(totals["cached"] / totals["input"], 3) if totals["input"] else 0.0,
                "tasks": len(created),
                "merged_tasks": merged_tasks,
                "tokens_per_merged_task": round(totals["billable"] / merged_tasks) if merged_tasks else None,
            },
            "by_day": [{"day": d, "tokens": by_day[d]} for d in sorted(by_day)],
            "by_member": sorted(by_member.values(), key=lambda x: -x["tokens"]),
            "top_tasks": sorted(by_task.values(), key=lambda x: -x["tokens"])[:10],
        }

    def list_project_audit(self, project_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.fetchall(
                "SELECT * FROM project_audit_logs WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
                (project_id, int(limit)),
            )
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json") or "{}")
            out.append(d)
        return out

    # ===== 站内提醒 =====

    def create_notifications(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = _now_iso()
        with self.session() as db:
            # 已经离开项目或停用的人不再收到项目里的内容；“你被移出项目”这类提醒除外
            active: dict[str, set[str]] = {}
            for pid in {str(it["project_id"]) for it in items}:
                active[pid] = {
                    r["user_id"] for r in db.fetchall(
                        "SELECT m.user_id FROM project_members m JOIN users u ON u.user_id = m.user_id "
                        "WHERE m.project_id = ? AND u.disabled_at IS NULL", (pid,),
                    )
                }
            items = [it for it in items if it["kind"] in {"membership", "platform"} or str(it["user_id"]) in active[str(it["project_id"])]]
            for it in items:
                nid = f"nt_{secrets.token_hex(6)}"
                db.execute(
                    """
                    INSERT INTO notifications(notification_id, user_id, project_id, kind, task_id, approval_id,
                                              actor_id, title, body, created_at, read_at, ref_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (
                        nid,
                        str(it["user_id"]),
                        str(it["project_id"]),
                        str(it["kind"]),
                        str(it.get("task_id") or ""),
                        str(it.get("approval_id") or ""),
                        str(it.get("actor_id") or ""),
                        str(it["title"]),
                        str(it.get("body") or ""),
                        now,
                        str(it.get("ref_id") or ""),
                    ),
                )
                if self.email_outbox_enabled:
                    self._queue_email(db, nid, it, now)
        return len(items)

    # ===== 邮件提醒 =====

    # 只有开了发信服务时才排队发邮件（由 HTTP 应用按配置打开）
    email_outbox_enabled = False

    def _queue_email(self, db: Any, notification_id: str, it: dict[str, Any], now: str) -> None:
        """和站内提醒在同一个事务里写进发件箱：提醒在，邮件就不会丢。"""
        prof = db.fetchone(
            "SELECT p.* FROM user_profiles p JOIN users u ON u.user_id = p.user_id "
            "WHERE p.user_id = ? AND u.disabled_at IS NULL",
            (str(it["user_id"]),),
        )
        if not prof or not prof["email"] or not int(prof["email_verified"]) or not int(prof["email_enabled"]):
            return
        kinds = json.loads(prof["email_kinds_json"]) if prof["email_kinds_json"] else list(DEFAULT_EMAIL_KINDS)
        if str(it["kind"]) not in kinds:
            return
        db.execute(
            """
            INSERT INTO email_outbox(outbox_id, notification_id, user_id, to_addr, kind, project_id, task_id,
                                     subject, body, status, attempts, next_attempt_at, created_at, ref_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
            """,
            (
                f"em_{secrets.token_hex(6)}", notification_id, str(it["user_id"]), str(prof["email"]),
                str(it["kind"]), str(it["project_id"]), str(it.get("task_id") or ""),
                str(it["title"]), str(it.get("body") or ""), now, now, str(it.get("ref_id") or ""),
            ),
        )

    def get_profile(self, user_id: str) -> dict[str, Any]:
        with self.session() as db:
            row = db.fetchone("SELECT * FROM user_profiles WHERE user_id = ?", (user_id,))
        if row:
            return row
        return {
            "user_id": user_id, "email": "", "email_verified": 0, "email_enabled": 1, "email_kinds_json": "",
            "pending_email": "", "pending_code_hash": "", "pending_expires_at": "", "pending_attempts": 0, "guide_json": "",
        }

    def get_guide(self, user_id: str) -> dict[str, Any]:
        """新手教程的进度：done 是看过的几段，off 表示不再自动弹出。"""
        try:
            data = json.loads(self.get_profile(user_id)["guide_json"] or "{}")
        except ValueError:
            data = {}
        return {"done": list(data.get("done") or []), "off": bool(data.get("off"))}

    def save_guide(self, user_id: str, done: list[str], off: bool | None) -> dict[str, Any]:
        """只增不减：两个标签页各看完一段，谁后保存都不会把对方的抹掉。"""
        with self.session() as db:
            db.lock(f"guide:{user_id}")
            db.execute(
                "INSERT INTO user_profiles(user_id, updated_at) VALUES (?, ?) ON CONFLICT (user_id) DO NOTHING",
                (user_id, _now_iso()),
            )
            row = db.fetchone("SELECT guide_json FROM user_profiles WHERE user_id = ?", (user_id,))
            try:
                old = json.loads(row["guide_json"] or "{}")
            except ValueError:
                old = {}
            seen = list(old.get("done") or [])
            merged = {
                "done": seen + [d for d in dict.fromkeys(done) if d not in seen],
                "off": bool(old.get("off")) if off is None else off,
            }
            db.execute("UPDATE user_profiles SET guide_json = ? WHERE user_id = ?", (json.dumps(merged), user_id))
        return merged

    def update_profile(self, user_id: str, **fields: Any) -> None:
        allowed = {
            "email", "email_verified", "email_enabled", "email_kinds_json",
            "pending_email", "pending_code_hash", "pending_expires_at", "pending_attempts", "guide_json",
        }
        if not set(fields) <= allowed:
            raise ValueError(f"unknown profile fields: {set(fields) - allowed}")
        now = _now_iso()
        with self.session() as db:
            db.execute(
                "INSERT INTO user_profiles(user_id, updated_at) VALUES (?, ?) ON CONFLICT (user_id) DO NOTHING",
                (user_id, now),
            )
            if fields:
                cols = ", ".join(f"{k} = ?" for k in fields)
                db.execute(
                    f"UPDATE user_profiles SET {cols}, updated_at = ? WHERE user_id = ?",
                    (*fields.values(), now, user_id),
                )

    def due_emails(self, now: str, limit: int = 20) -> list[dict[str, Any]]:
        """到期的待发邮件；也包括领取后超时没发完（进程中途退出）的邮件。"""
        with self.session() as db:
            return db.fetchall(
                "SELECT * FROM email_outbox WHERE status IN ('pending', 'sending') AND next_attempt_at <= ? "
                "ORDER BY created_at LIMIT ?",
                (now, limit),
            )

    def claim_email(self, outbox_id: str, *, now: str, lease_until: str) -> bool:
        """领取一封邮件：多个后端同时跑时，只有一个能领到，领到的在租期内独占。"""
        with self.session() as db:
            cur = db.execute(
                "UPDATE email_outbox SET status = 'sending', next_attempt_at = ? "
                "WHERE outbox_id = ? AND status IN ('pending', 'sending') AND next_attempt_at <= ?",
                (lease_until, outbox_id, now),
            )
            return (cur.rowcount or 0) == 1

    # ===== Agent 执行租约（多台后端） =====

    # QUEUED 只是“马上要跑”的一瞬间：停在这里说明起跑前进程没了，一样要接管
    ACTIVE_RUN_STATUSES = ("QUEUED", "PLANNING", "RUNNING", "RESUMING", "VERIFYING")

    def claim_task_lease(self, task_id: str, runner_id: str, *, stale_before: str = "") -> bool:
        """登记由谁来跑。别的后端正在跑（在跑的状态、心跳还新鲜）时抢不到，返回 False。"""
        marks = ", ".join("?" for _ in self.ACTIVE_RUN_STATUSES)
        with self.session() as db:
            cur = db.execute(
                "UPDATE agent_tasks SET runner_id = ?, heartbeat_at = ? WHERE task_id = ? AND "
                f"(runner_id = ? OR runner_id = '' OR heartbeat_at < ? OR status NOT IN ({marks}))",
                (runner_id, _now_iso(), task_id, runner_id, stale_before, *self.ACTIVE_RUN_STATUSES),
            )
            return (cur.rowcount or 0) == 1

    def task_runner(self, task_id: str) -> str:
        with self.session() as db:
            row = db.fetchone("SELECT runner_id FROM agent_tasks WHERE task_id = ?", (task_id,))
        return str(row["runner_id"]) if row else ""

    def release_task_leases(self, runner_id: str) -> int:
        """正常关机：把名下还在跑的任务标成“心跳很旧”，别的后端（或重启后的自己）马上就能接手，不用等超时。"""
        marks = ", ".join("?" for _ in self.ACTIVE_RUN_STATUSES)
        with self.session() as db:
            cur = db.execute(
                f"UPDATE agent_tasks SET heartbeat_at = '1970-01-01T00:00:00+00:00' WHERE runner_id = ? AND status IN ({marks})",
                (runner_id, *self.ACTIVE_RUN_STATUSES),
            )
            return cur.rowcount or 0

    def save_progress(self, task_id: str, runner_id: str, snapshot: dict[str, Any]) -> bool:
        """Agent 运行中途存进度；任务已经被别的后端接手时不写，免得盖掉那边的。"""
        with self.session() as db:
            cur = db.execute(
                "UPDATE agent_tasks SET context_snapshot_json = ? WHERE task_id = ? AND runner_id = ? AND status = 'RUNNING'",
                (json.dumps(snapshot, ensure_ascii=False), task_id, runner_id),
            )
            return (cur.rowcount or 0) == 1

    def claim_merge(self, task_id: str, observed_json: str) -> bool:
        """抢“合并权”：只有看到的合并结果还没变时才能抢到，两个人同时点合并只有一个生效。"""
        with self.session() as db:
            cur = db.execute(
                "UPDATE agent_tasks SET merge_result_json = ?, updated_at = ? WHERE task_id = ? AND merge_result_json = ?",
                (json.dumps({"merging": True, "at": _now_iso()}), _now_iso(), task_id, observed_json),
            )
            return (cur.rowcount or 0) == 1

    def raw_merge_result(self, task_id: str) -> str:
        with self.session() as db:
            row = db.fetchone("SELECT merge_result_json FROM agent_tasks WHERE task_id = ?", (task_id,))
        return str(row["merge_result_json"]) if row else "{}"

    def heartbeat_task(self, task_id: str, runner_id: str) -> bool:
        """续租；返回 False 表示任务已经不在这台机器名下（被接管）或已经停下。"""
        marks = ", ".join("?" for _ in self.ACTIVE_RUN_STATUSES)
        with self.session() as db:
            cur = db.execute(
                f"UPDATE agent_tasks SET heartbeat_at = ? WHERE task_id = ? AND runner_id = ? AND status IN ({marks})",
                (_now_iso(), task_id, runner_id, *self.ACTIVE_RUN_STATUSES),
            )
            return (cur.rowcount or 0) == 1

    def find_stale_tasks(self, before: str) -> list[dict[str, Any]]:
        """在跑的状态，但心跳早于 before（含从没有心跳、且很久没更新的旧任务）。"""
        marks = ", ".join("?" for _ in self.ACTIVE_RUN_STATUSES)
        with self.session() as db:
            return db.fetchall(
                f"SELECT task_id, project_id, creator_id, title, status, runner_id, heartbeat_at, updated_at "
                f"FROM agent_tasks WHERE status IN ({marks}) "
                "AND ((heartbeat_at <> '' AND heartbeat_at < ?) OR (heartbeat_at = '' AND updated_at < ?))",
                (*self.ACTIVE_RUN_STATUSES, before, before),
            )

    def take_over_task_lease(self, task_id: str, *, old_runner: str, old_heartbeat: str, runner_id: str) -> bool:
        """只有心跳还是刚才看到的旧值时才接管，避免两台机器同时处理同一个中断任务。"""
        with self.session() as db:
            cur = db.execute(
                "UPDATE agent_tasks SET runner_id = ?, heartbeat_at = ? "
                "WHERE task_id = ? AND runner_id = ? AND heartbeat_at = ?",
                (runner_id, _now_iso(), task_id, old_runner, old_heartbeat),
            )
            return (cur.rowcount or 0) == 1

    # ===== 群提醒（企业微信 / 飞书 / Webhook） =====

    def create_webhook(self, *, project_id: str, kind: str, name: str, url: str, secret: str, events: list[str],
                       created_by: str) -> dict[str, Any]:
        wid = f"wh_{secrets.token_hex(6)}"
        with self.session() as db:
            db.execute(
                "INSERT INTO project_webhooks(webhook_id, project_id, kind, name, url, secret, events_json, enabled, "
                "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (wid, project_id, kind, name, url, secret, json.dumps(events), created_by, _now_iso()),
            )
            return db.fetchone("SELECT * FROM project_webhooks WHERE webhook_id = ?", (wid,))  # type: ignore[return-value]

    def list_webhooks(self, project_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall("SELECT * FROM project_webhooks WHERE project_id = ? ORDER BY created_at", (project_id,))

    def get_webhook(self, webhook_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            return db.fetchone("SELECT * FROM project_webhooks WHERE webhook_id = ?", (webhook_id,))

    def delete_webhook(self, project_id: str, webhook_id: str) -> bool:
        with self.session() as db:
            cur = db.execute("DELETE FROM project_webhooks WHERE project_id = ? AND webhook_id = ?", (project_id, webhook_id))
            db.execute("UPDATE webhook_outbox SET status = 'skipped' WHERE webhook_id = ? AND status = 'pending'", (webhook_id,))
            return (cur.rowcount or 0) > 0

    def update_webhook(self, project_id: str, webhook_id: str, *, enabled: bool | None = None,
                       events: list[str] | None = None) -> bool:
        sets, params = [], []
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if events is not None:
            sets.append("events_json = ?")
            params.append(json.dumps(events))
        if not sets:
            return True
        with self.session() as db:
            cur = db.execute(
                f"UPDATE project_webhooks SET {', '.join(sets)} WHERE project_id = ? AND webhook_id = ?",
                (*params, project_id, webhook_id),
            )
            return (cur.rowcount or 0) > 0

    def set_webhook_result(self, webhook_id: str, *, ok: bool, error: str = "") -> None:
        with self.session() as db:
            db.execute(
                "UPDATE project_webhooks SET last_ok = ?, last_error = ?, last_sent_at = ? WHERE webhook_id = ?",
                (1 if ok else 0, "" if ok else error[:300], _now_iso(), webhook_id),
            )

    def queue_group_event(self, project_id: str, event: str, payload: dict[str, Any]) -> int:
        """给订阅了这个事件的群机器人各排一条待发消息。"""
        now = _now_iso()
        n = 0
        with self.session() as db:
            hooks = db.fetchall(
                "SELECT webhook_id, events_json FROM project_webhooks WHERE project_id = ? AND enabled = 1", (project_id,)
            )
            for h in hooks:
                if event not in json.loads(h["events_json"] or "[]"):
                    continue
                db.execute(
                    "INSERT INTO webhook_outbox(outbox_id, webhook_id, project_id, event, payload_json, status, attempts, "
                    "next_attempt_at, created_at) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
                    (f"wo_{secrets.token_hex(6)}", h["webhook_id"], project_id, event,
                     json.dumps({**payload, "event": event, "project_id": project_id}, ensure_ascii=False), now, now),
                )
                n += 1
        return n

    def due_webhook_events(self, now: str, limit: int = 20) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall(
                "SELECT * FROM webhook_outbox WHERE status IN ('pending', 'sending') AND next_attempt_at <= ? "
                "ORDER BY created_at LIMIT ?",
                (now, limit),
            )

    def claim_webhook_event(self, outbox_id: str, *, now: str, lease_until: str) -> bool:
        with self.session() as db:
            cur = db.execute(
                "UPDATE webhook_outbox SET status = 'sending', next_attempt_at = ? "
                "WHERE outbox_id = ? AND status IN ('pending', 'sending') AND next_attempt_at <= ?",
                (lease_until, outbox_id, now),
            )
            return (cur.rowcount or 0) == 1

    def mark_webhook_event(self, outbox_id: str, *, status: str, attempts: int, next_attempt_at: str = "",
                           error: str = "") -> None:
        now = _now_iso()
        with self.session() as db:
            db.execute(
                "UPDATE webhook_outbox SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?, sent_at = ? "
                "WHERE outbox_id = ?",
                (status, attempts, next_attempt_at or now, error[:300], now if status == "sent" else None, outbox_id),
            )

    # ===== 定期清理 =====

    def purge_expired(
        self, *, security_days: int = 180, notification_days: int = 90, mail_days: int = 30, session_days: int = 7
    ) -> dict[str, int]:
        """清掉过期数据，返回每张表删了多少行。成员和规则的操作记录不清（审计需要）。"""
        now = datetime.now(UTC)
        ago = lambda days: (now - timedelta(days=days)).isoformat()  # noqa: E731
        steps = [
            ("security_events", "DELETE FROM security_events WHERE created_at < ?", (ago(security_days),)),
            ("notifications", "DELETE FROM notifications WHERE read_at IS NOT NULL AND created_at < ?", (ago(notification_days),)),
            ("email_outbox", "DELETE FROM email_outbox WHERE status IN ('sent', 'failed') AND created_at < ?", (ago(mail_days),)),
            ("webhook_outbox", "DELETE FROM webhook_outbox WHERE status IN ('sent', 'failed', 'skipped') AND created_at < ?",
             (ago(mail_days),)),
            ("auth_sessions", "DELETE FROM auth_sessions WHERE expires_at < ? OR (revoked = 1 AND created_at < ?)",
             (ago(session_days), ago(session_days))),
            ("rate_limits", "DELETE FROM rate_limits WHERE until_at < ?", (now.isoformat(),)),
            ("sso_login_states", "DELETE FROM sso_login_states WHERE expires_at < ?", (now.isoformat(),)),
            ("auth_failures", "DELETE FROM auth_failures WHERE failed_at < ?", (ago(1),)),
            ("invites", "DELETE FROM project_invites WHERE expires_at < ?", (ago(mail_days),)),
            # 只碰到过一次、之后再没出现的经验，说明别人用不上
            ("lessons", "DELETE FROM team_memories WHERE status = 'OBSERVED' AND updated_at < ?", (ago(lessons.KEEP_DAYS),)),
        ]
        out: dict[str, int] = {}
        with self.session() as db:
            for name, sql, params in steps:
                cur = db.execute(sql, params)
                out[name] = int(cur.rowcount or 0)
            if out["lessons"]:
                db.execute("DELETE FROM team_memory_versions WHERE memory_id NOT IN (SELECT memory_id FROM team_memories)")
        return out

    # ===== 多实例共享的登录状态 =====

    def record_auth_failure(self, username: str) -> None:
        now = datetime.now(UTC)
        with self.session() as db:
            db.execute("INSERT INTO auth_failures(username, failed_at) VALUES (?, ?)", (username, now.isoformat()))
            # 顺手清掉一天前的记录
            db.execute("DELETE FROM auth_failures WHERE failed_at < ?", ((now - timedelta(days=1)).isoformat(),))

    def count_auth_failures(self, username: str, since: str) -> int:
        with self.session() as db:
            row = db.fetchone(
                "SELECT COUNT(*) AS n FROM auth_failures WHERE username = ? AND failed_at >= ?", (username, since)
            )
        return int(row["n"]) if row else 0

    def clear_auth_failures(self, username: str) -> None:
        with self.session() as db:
            db.execute("DELETE FROM auth_failures WHERE username = ?", (username,))

    def put_sso_state(self, state: str, *, nonce: str, verifier: str, next_path: str, expires_at: str) -> None:
        with self.session() as db:
            db.execute("DELETE FROM sso_login_states WHERE expires_at < ?", (_now_iso(),))
            db.execute(
                "INSERT INTO sso_login_states(state, nonce, verifier, next_path, expires_at) VALUES (?, ?, ?, ?, ?)",
                (state, nonce, verifier, next_path, expires_at),
            )

    def pop_sso_state(self, state: str) -> dict[str, Any] | None:
        """取出并删除：同一个登录请求只能用一次，哪台后端收到回调都行。"""
        with self.session() as db:
            return db.fetchone("DELETE FROM sso_login_states WHERE state = ? RETURNING *", (state,))

    def hit_rate_limit(self, key: str, seconds: int) -> int:
        """限流：允许时返回 0 并开始计时；否则返回还要等几秒。"""
        now = datetime.now(UTC)
        until = (now + timedelta(seconds=seconds)).isoformat()
        with self.session() as db:
            row = db.fetchone(
                "INSERT INTO rate_limits(key, until_at) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET until_at = excluded.until_at WHERE rate_limits.until_at <= ? "
                "RETURNING until_at",
                (key, until, now.isoformat()),
            )
            if row:
                return 0
            cur = db.fetchone("SELECT until_at FROM rate_limits WHERE key = ?", (key,))
        left = (datetime.fromisoformat(str(cur["until_at"])) - now).total_seconds() if cur else 0
        return max(1, int(left) + 1)

    # ===== 安全日志 =====

    def record_security_event(
        self,
        kind: str,
        *,
        outcome: str = "ok",
        user_id: str = "",
        username: str = "",
        ip: str = "",
        user_agent: str = "",
        project_id: str = "",
        target: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self.session() as db:
            db.execute(
                """
                INSERT INTO security_events(event_id, created_at, kind, outcome, user_id, username, ip, user_agent,
                                            project_id, target, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"se_{secrets.token_hex(8)}", _now_iso(), kind, outcome, user_id, username[:120], ip[:64],
                    user_agent[:200], project_id, target[:200], json.dumps(detail or {}, ensure_ascii=False)[:2000],
                ),
            )

    def list_security_events(
        self, *, kinds: list[str] | None = None, outcome: str = "", user: str = "", limit: int = 100
    ) -> list[dict[str, Any]]:
        where, params = [], []
        if kinds:
            where.append(f"kind IN ({', '.join('?' for _ in kinds)})")
            params.extend(kinds)
        if outcome:
            where.append("outcome = ?")
            params.append(outcome)
        if user:
            where.append("(user_id = ? OR username = ?)")
            params.extend([user, user])
        sql = "SELECT * FROM security_events"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self.session() as db:
            rows = db.fetchall(sql, tuple(params))
        for r in rows:
            r["detail"] = json.loads(r.pop("detail_json") or "{}")
        return rows

    def mark_email(self, outbox_id: str, *, status: str, attempts: int, next_attempt_at: str = "", error: str = "") -> None:
        now = _now_iso()
        with self.session() as db:
            db.execute(
                "UPDATE email_outbox SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?, sent_at = ? "
                "WHERE outbox_id = ?",
                (status, attempts, next_attempt_at or now, error[:500], now if status == "sent" else None, outbox_id),
            )

    def list_emails(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall(
                "SELECT * FROM email_outbox WHERE user_id = ? ORDER BY created_at DESC LIMIT ?", (user_id, limit)
            )

    def email_stats(self) -> dict[str, int]:
        with self.session() as db:
            rows = db.fetchall("SELECT status, COUNT(*) AS n FROM email_outbox GROUP BY status")
        return {str(r["status"]): int(r["n"]) for r in rows}

    def list_notifications(self, user_id: str, *, project_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        with self.session() as db:
            if project_id:
                return db.fetchall(
                    "SELECT * FROM notifications WHERE user_id = ? AND project_id = ? ORDER BY created_at DESC LIMIT ?",
                    (user_id, project_id, int(limit)),
                )
            return db.fetchall(
                "SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, int(limit)),
            )

    def count_unread_notifications(self, user_id: str, *, project_id: str | None = None) -> int:
        with self.session() as db:
            if project_id:
                row = db.fetchone(
                    "SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND project_id = ? AND read_at IS NULL",
                    (user_id, project_id),
                )
            else:
                row = db.fetchone(
                    "SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND read_at IS NULL",
                    (user_id,),
                )
        return int(row["n"]) if row else 0

    def mark_notifications_read(self, user_id: str, ids: list[str] | None = None) -> int:
        """只能标记自己的提醒；ids 为空表示全部已读。"""
        now = _now_iso()
        with self.session() as db:
            if ids:
                marks = ",".join("?" for _ in ids)
                cur = db.execute(
                    f"UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL AND notification_id IN ({marks})",
                    (now, user_id, *ids),
                )
            else:
                cur = db.execute(
                    "UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
                    (now, user_id),
                )
            return cur.rowcount

    def resolve_review_requests(self, approval_id: str, *, except_user: str | None = None) -> None:
        """补丁已经有结论（放行、驳回、作废）后，别人那里的“待你审批”提醒自动变成已读。"""
        with self.session() as db:
            db.execute(
                "UPDATE notifications SET read_at = ? WHERE approval_id = ? AND kind = 'review_requested' "
                "AND read_at IS NULL AND user_id <> ?",
                (_now_iso(), approval_id, except_user or ""),
            )

    def get_member_role(self, project_id: str, user_id: str) -> str | None:
        with self.session() as db:
            row = db.fetchone(
                # 停用的账号在所有项目里都不再有任何权限
                "SELECT pm.role FROM project_members pm LEFT JOIN users u ON u.user_id = pm.user_id "
                "WHERE pm.project_id = ? AND pm.user_id = ? AND u.disabled_at IS NULL",
                (project_id, user_id),
            )
        return str(row["role"]) if row else None

    def list_project_members(self, project_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall(
                """
                SELECT pm.project_id, pm.user_id, pm.role, pm.added_at,
                       COALESCE(u.username, pm.user_id) AS username,
                       COALESCE(u.display_name, pm.user_id) AS display_name,
                       CASE WHEN u.disabled_at IS NULL THEN 0 ELSE 1 END AS disabled
                FROM project_members pm
                LEFT JOIN users u ON u.user_id = pm.user_id
                WHERE pm.project_id = ?
                ORDER BY pm.added_at ASC
                """,
                (project_id,),
            )

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            return db.fetchone("SELECT * FROM projects WHERE project_id = ?", (project_id,))

    def list_projects_for_user(self, user_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall(
                """
                SELECT p.*, pm.role AS current_user_role
                FROM projects p
                JOIN project_members pm ON pm.project_id = p.project_id
                WHERE pm.user_id = ?
                ORDER BY p.created_at DESC
                """,
                (user_id,),
            )

    # ===== 异步任务状态机与单调游标事件流 =====

    def _deserialize_task(self, row: dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        for k in (
            "working_memory_json",
            "context_snapshot_json",
            "baseline_diff_json",
            "merge_result_json",
        ):
            if k in d:
                d[k[: -len("_json")]] = json.loads(d.pop(k) or "{}")
        return d

    def create_task(self, data: dict[str, Any]) -> dict[str, Any]:
        task_id = str(data.get("task_id") or f"task_{secrets.token_hex(5)}")
        trace_id = str(data.get("trace_id") or f"tr_{secrets.token_hex(8)}")
        now = _now_iso()
        proj = self.get_project(str(data["project_id"]))
        if not proj:
            raise ValueError(f"项目不存在：{data['project_id']}")

        # 派给别人的任务先放着等负责人开始，不花 Token；开始时再查预算
        waiting = data.get("status") == "ASSIGNED"
        assignee_id = str(data.get("assignee_id") or data["creator_id"])
        started_by = "" if waiting else str(data["creator_id"])
        if not waiting:
            self.check_daily_budget(proj)

        with self.session() as db:
            db.execute(
                """
                INSERT INTO agent_tasks(
                    task_id, project_id, creator_id, assignee_id, started_by, title, goal, status,
                    branch_name, base_commit, worktree_path, version,
                    max_steps, steps_used, token_budget, tokens_used, trace_id,
                    working_memory_json, context_snapshot_json, created_at, updated_at,
                    requirement_id, priority, due_on, plan_first, kind
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, 0, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    str(data["project_id"]),
                    str(data["creator_id"]),
                    assignee_id,
                    started_by,
                    str(data["title"]),
                    str(data["goal"]),
                    "ASSIGNED" if waiting else "QUEUED",
                    str(data.get("branch_name") or f"agent/{task_id}"),
                    str(data.get("base_commit") or ""),
                    str(data.get("worktree_path") or ""),
                    int(data.get("max_steps") or proj["max_steps_per_task"]),
                    int(data.get("token_budget") or 60_000),
                    trace_id,
                    json.dumps(data.get("working_memory") or {}, ensure_ascii=False),
                    json.dumps(data.get("context_snapshot") or {}, ensure_ascii=False),
                    now,
                    now,
                    str(data.get("requirement_id") or ""),
                    int(data["priority"]) if data.get("priority") is not None else 2,
                    str(data.get("due_on") or ""),
                    1 if data.get("plan_first") else 0,
                    str(data.get("kind") or "task"),
                ),
            )
        self.append_task_event(
            task_id,
            event_type="TASK_ASSIGNED" if waiting else "TASK_QUEUED",
            actor_id=str(data["creator_id"]),
            payload={
                "assignee_id": assignee_id,
                "title": data["title"],
                "branch_name": data.get("branch_name") or f"agent/{task_id}",
                "base_commit": data.get("base_commit") or "",
            },
        )
        return self.get_task(task_id)  # type: ignore[return-value]

    def check_daily_budget(self, proj: dict[str, Any]) -> None:
        used_today = (
            int(proj["tokens_used_today"])
            if str(proj.get("budget_day") or "") == _budget_day()
            else 0
        )
        if used_today >= int(proj["daily_token_budget"]):
            raise BudgetCircuitOpenError(
                f"项目 {proj['project_id']} 今日 Token 已达硬预算上限 ({used_today}/{proj['daily_token_budget']})"
            )

    def set_task_schedule(self, task_id: str, *, priority: int | None = None, due_on: str | None = None) -> None:
        sets, params = [], []
        if priority is not None:
            sets.append("priority = ?")
            params.append(int(priority))
        if due_on is not None:
            sets.append("due_on = ?")
            params.append(due_on)
        if sets:
            with self.session() as db:
                db.execute(f"UPDATE agent_tasks SET {', '.join(sets)} WHERE task_id = ?", (*params, task_id))

    def meter_project_tokens(self, project_id: str, tokens: int) -> None:
        """不属于某个任务的模型用量（比如拆需求）：只记进项目当天的账。"""
        today = _budget_day()
        with self.session() as db:
            db.execute(
                "UPDATE projects SET tokens_used_today = (CASE WHEN budget_day = CAST(? AS TEXT) "
                "THEN tokens_used_today + ? ELSE ? END), budget_day = CAST(? AS TEXT) WHERE project_id = ?",
                (today, int(tokens), int(tokens), today, project_id),
            )

    def take_assigned_task(self, task_id: str, user_id: str) -> bool:
        """负责人开始任务：ASSIGNED -> QUEUED 一条语句完成，连点两次或刚好被改派时只有一个成功。"""
        with self.session() as db:
            cur = db.execute(
                "UPDATE agent_tasks SET status = 'QUEUED', started_by = ?, version = version + 1, updated_at = ? "
                "WHERE task_id = ? AND status = 'ASSIGNED' AND assignee_id = ?",
                (user_id, _now_iso(), task_id, user_id),
            )
            return (cur.rowcount or 0) == 1

    def untake_assigned_task(self, task_id: str) -> None:
        """开始时没能建好分支工作区：退回“待开始”，可以再点一次。"""
        with self.session() as db:
            db.execute(
                "UPDATE agent_tasks SET status = 'ASSIGNED', started_by = '', version = version + 1, updated_at = ? "
                "WHERE task_id = ? AND status = 'QUEUED'",
                (_now_iso(), task_id),
            )

    def reassign_task(self, task_id: str, *, assignee_id: str, old_assignee: str, status: str, actor_id: str) -> bool:
        """改派：状态和负责人还是刚才看到的样子才生效（防止改派的同时原负责人点了开始）。"""
        with self.session() as db:
            cur = db.execute(
                "UPDATE agent_tasks SET assignee_id = ?, version = version + 1, updated_at = ?, "
                "past_doers = CASE WHEN status = 'ASSIGNED' THEN past_doers ELSE past_doers || ',' || CAST(? AS TEXT) END "
                "WHERE task_id = ? AND status = ? AND assignee_id = ?",
                (assignee_id, _now_iso(), old_assignee, task_id, status, old_assignee),
            )
            if (cur.rowcount or 0) != 1:
                return False
            self._append_event_in(
                db, task_id, event_type="TASK_ASSIGNED", actor_id=actor_id,
                payload={"assignee_id": assignee_id, "previous_assignee": old_assignee},
            )
        return True

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.fetchone("SELECT * FROM agent_tasks WHERE task_id = ?", (task_id,))
        return self._deserialize_task(row) if row else None

    # 列表页用不到、又可能很大的列：工作记忆、上下文快照
    _TASK_LIGHT_COLS = (
        "task_id, project_id, creator_id, assignee_id, started_by, past_doers, requirement_id, priority, due_on, plan_first, kind, title, goal, status, branch_name, base_commit, worktree_path, version, "
        "max_steps, steps_used, token_budget, tokens_used, trace_id, prompt_prefix_hash, cache_hit_turns, "
        "baseline_diff_json, merge_result_json, error_message, created_at, updated_at, runner_id, heartbeat_at"
    )

    def list_tasks(self, project_id: str | None = None, *, light: bool = False) -> list[dict[str, Any]]:
        cols = self._TASK_LIGHT_COLS if light else "*"
        with self.session() as db:
            if project_id:
                rows = db.fetchall(
                    f"SELECT {cols} FROM agent_tasks WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                )
            else:
                rows = db.fetchall(f"SELECT {cols} FROM agent_tasks ORDER BY created_at DESC")
        return [self._deserialize_task(r) for r in rows]

    # 已结束的任务：概览里只带最近这么多个（进行中、待审批的始终全部带上）
    OVERVIEW_DONE_LIMIT = 200
    _DONE_STATUSES = ("SUCCEEDED", "FAILED", "CANCELLED")

    def list_tasks_for_overview(
        self, project_id: str, *, done_limit: int | None = None, user_id: str = ""
    ) -> tuple[list[dict[str, Any]], int]:
        """概览用的任务列表：未结束的全部 + 最近结束的 done_limit 个；同时返回项目任务总数。

        给了 user_id 时，这个人发起或负责的已结束任务另外再带 done_limit 个，免得被别人的任务挤出“与我相关”。"""
        limit = self.OVERVIEW_DONE_LIMIT if done_limit is None else done_limit
        marks = ",".join("?" * len(self._DONE_STATUSES))
        with self.session() as db:
            open_rows = db.fetchall(
                f"SELECT {self._TASK_LIGHT_COLS} FROM agent_tasks WHERE project_id = ? AND status NOT IN ({marks})",
                (project_id, *self._DONE_STATUSES),
            )
            done_rows = db.fetchall(
                f"SELECT {self._TASK_LIGHT_COLS} FROM agent_tasks WHERE project_id = ? AND status IN ({marks}) "
                "ORDER BY updated_at DESC LIMIT ?",
                (project_id, *self._DONE_STATUSES, limit),
            )
            if user_id and len(done_rows) >= limit:
                seen = {r["task_id"] for r in done_rows}
                mine = db.fetchall(
                    f"SELECT {self._TASK_LIGHT_COLS} FROM agent_tasks WHERE project_id = ? AND status IN ({marks}) "
                    "AND (creator_id = ? OR assignee_id = ?) ORDER BY updated_at DESC LIMIT ?",
                    (project_id, *self._DONE_STATUSES, user_id, user_id, limit),
                )
                done_rows = [*done_rows, *(r for r in mine if r["task_id"] not in seen)]
            total = db.fetchone("SELECT COUNT(*) AS n FROM agent_tasks WHERE project_id = ?", (project_id,))
        rows = sorted([*open_rows, *done_rows], key=lambda r: str(r["created_at"]), reverse=True)
        return [self._deserialize_task(r) for r in rows], int(total["n"] if total else 0)

    def transition_task(
        self,
        task_id: str,
        new_status: str,
        *,
        actor_id: str = "orchestrator",
        updates: dict[str, Any] | None = None,
        event_payload: dict[str, Any] | None = None,
        from_status: str | None = None,
    ) -> dict[str, Any]:
        """from_status：只有任务还停在这个状态时才改，用来挡住“刚检查完就被别人抢先改了”。"""
        if new_status not in VALID_TASK_STATUSES:
            raise ValueError(f"未知状态：{new_status}")

        json_map = {
            "working_memory": "working_memory_json",
            "context_snapshot": "context_snapshot_json",
            "baseline_diff": "baseline_diff_json",
            "merge_result": "merge_result_json",
        }
        scalar_cols = {
            "branch_name",
            "base_commit",
            "worktree_path",
            "steps_used",
            "tokens_used",
            "prompt_prefix_hash",
            "cache_hit_turns",
            "error_message",
        }

        # 状态跃迁按 version 做 CAS：并发写入者之一会命中 0 行，重读最新状态后重新校验，
        # 不会出现两个协程都从同一旧状态“合法”跃迁、互相覆盖的情况。状态与事件同一事务提交。
        for _attempt in range(8):
            with self.session() as db:
                curr = db.fetchone("SELECT * FROM agent_tasks WHERE task_id = ?", (task_id,))
                if not curr:
                    raise ValueError(f"任务不存在：{task_id}")
                old_status = str(curr["status"])
                if from_status is not None and old_status != from_status:
                    raise InvalidTaskStateTransitionError("任务状态刚刚变了，请刷新页面")
                if old_status != new_status and new_status not in ALLOWED_STATE_TRANSITIONS.get(
                    old_status, set()
                ):
                    raise InvalidTaskStateTransitionError(
                        f"非法任务状态跃迁：{old_status} -> {new_status} (task={task_id})"
                    )

                sets = ["status = ?", "version = version + 1", "updated_at = ?"]
                params: list[Any] = [new_status, _now_iso()]
                for k, v in (updates or {}).items():
                    if k in json_map:
                        sets.append(f"{json_map[k]} = ?")
                        params.append(json.dumps(v, ensure_ascii=False))
                    elif k in scalar_cols:
                        sets.append(f"{k} = ?")
                        params.append(v)
                params.extend([task_id, int(curr["version"])])
                cur = db.execute(
                    f"UPDATE agent_tasks SET {', '.join(sets)} WHERE task_id = ? AND version = ?",
                    tuple(params),
                )
                if (cur.rowcount or 0) == 0:
                    continue
                self._append_event_in(
                    db,
                    task_id,
                    event_type=f"STATE_{new_status}",
                    actor_id=actor_id,
                    payload={"from": old_status, "to": new_status, **(event_payload or {})},
                )
            return self.get_task(task_id)  # type: ignore[return-value]
        raise OptimisticLockConflictError(f"任务 {task_id} 状态并发冲突，重试后仍未写入 {new_status}")

    def check_budget_before_call(
        self,
        task_id: str,
        *,
        estimated_tokens: int,
        step_increment: int = 1,
    ) -> dict[str, int]:
        """调用模型前的预算预检：剩余步数或 Token 不够这次调用的预估用量时直接熔断，不发请求。"""
        with self.session() as db:
            t = db.fetchone(
                "SELECT project_id, steps_used, tokens_used, max_steps, token_budget "
                "FROM agent_tasks WHERE task_id = ?",
                (task_id,),
            )
            if not t:
                raise ValueError(f"任务不存在：{task_id}")
            proj = db.fetchone(
                "SELECT tokens_used_today, budget_day, daily_token_budget FROM projects WHERE project_id = ?",
                (t["project_id"],),
            )
            if not proj:
                raise ValueError("所属项目不存在")
        used_today = (
            int(proj["tokens_used_today"]) if str(proj["budget_day"] or "") == _budget_day() else 0
        )
        if int(t["steps_used"]) + step_increment > int(t["max_steps"]):
            raise BudgetCircuitOpenError(
                f"单任务步数熔断：已用 {t['steps_used']} 步，上限 {t['max_steps']}"
            )
        if int(t["tokens_used"]) + estimated_tokens > int(t["token_budget"]):
            raise BudgetCircuitOpenError(
                f"单任务 Token 预算不足：已用 {t['tokens_used']} + 本次预估 {estimated_tokens} > 上限 {t['token_budget']}"
            )
        if used_today + estimated_tokens > int(proj["daily_token_budget"]):
            raise BudgetCircuitOpenError(
                f"项目每日 Token 预算不足：今日已用 {used_today} + 本次预估 {estimated_tokens} > 上限 {proj['daily_token_budget']}"
            )
        return {
            "task_tokens_remaining": int(t["token_budget"]) - int(t["tokens_used"]),
            "steps_remaining": int(t["max_steps"]) - int(t["steps_used"]),
            "project_tokens_remaining": int(proj["daily_token_budget"]) - used_today,
        }

    def meter_step_and_tokens(
        self,
        task_id: str,
        *,
        step_increment: int = 1,
        tokens_delta: int = 0,
        prefix_hash: str | None = None,
    ) -> dict[str, Any]:
        """原子计量步数、Token 与固定前缀缓存命中；先如实记账，超限再熔断。

        Token 一旦返回就已真实消耗，所以必须先写进账本再抛熔断异常。计量用
        `SET x = x + ?` 的单条原子更新，多个任务并发计量同一项目时不会丢失更新；
        每日预算按计量日（默认服务器本地日期）自动清零；命中缓存的输入由调用方按折扣折算后再传进来。
        """
        ph = prefix_hash or ""
        today = _budget_day()
        with self.session() as db:
            t = db.fetchone(
                """
                UPDATE agent_tasks
                SET steps_used = steps_used + ?,
                    tokens_used = tokens_used + ?,
                    cache_hit_turns = cache_hit_turns
                        + (CASE WHEN CAST(? AS TEXT) <> '' AND prompt_prefix_hash = CAST(? AS TEXT) THEN 1 ELSE 0 END),
                    prompt_prefix_hash = (CASE WHEN CAST(? AS TEXT) <> '' THEN CAST(? AS TEXT) ELSE prompt_prefix_hash END),
                    updated_at = ?
                WHERE task_id = ?
                RETURNING project_id, steps_used, tokens_used, max_steps, token_budget
                """,
                (step_increment, tokens_delta, ph, ph, ph, ph, _now_iso(), task_id),
            )
            if not t:
                raise ValueError(f"任务不存在：{task_id}")
            proj = db.fetchone(
                """
                UPDATE projects
                SET tokens_used_today = (CASE WHEN budget_day = CAST(? AS TEXT)
                                              THEN tokens_used_today + ? ELSE ? END),
                    budget_day = CAST(? AS TEXT)
                WHERE project_id = ?
                RETURNING tokens_used_today, daily_token_budget
                """,
                (today, tokens_delta, tokens_delta, today, t["project_id"]),
            )
            if not proj:
                raise ValueError("所属项目不存在")

        if int(t["steps_used"]) > int(t["max_steps"]):
            raise BudgetCircuitOpenError(
                f"单任务步数熔断：{t['steps_used']} 超过上限 {t['max_steps']}"
            )
        if int(t["tokens_used"]) > int(t["token_budget"]):
            raise BudgetCircuitOpenError(
                f"单任务 Token 预算熔断：{t['tokens_used']} > {t['token_budget']}"
            )
        if int(proj["tokens_used_today"]) > int(proj["daily_token_budget"]):
            raise BudgetCircuitOpenError(
                f"项目每日 Token 预算熔断：{proj['tokens_used_today']} > {proj['daily_token_budget']}"
            )
        return self.get_task(task_id)  # type: ignore[return-value]

    def _append_event_in(
        self,
        db: _DbSessionAdapter,
        task_id: str,
        *,
        event_type: str,
        actor_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """在调用方事务内追加事件：先锁任务行，再用单条 INSERT…SELECT MAX+1 生成序号。"""
        now = _now_iso()
        if db.is_pg:
            # 同一任务的事件写入串行化；SQLite 单条写语句本身持有库级写锁
            db.execute("SELECT task_id FROM agent_tasks WHERE task_id = ? FOR UPDATE", (task_id,))
        row = db.fetchone(
            """
            INSERT INTO task_events(task_id, seq, event_type, actor_id, payload_json, created_at)
            SELECT CAST(? AS TEXT), COALESCE(MAX(seq), 0) + 1, CAST(? AS TEXT), CAST(? AS TEXT),
                   CAST(? AS TEXT), CAST(? AS TEXT)
            FROM task_events WHERE task_id = ?
            RETURNING seq
            """,
            (
                task_id,
                event_type,
                actor_id,
                json.dumps(payload, ensure_ascii=False),
                now,
                task_id,
            ),
        )
        return {
            "task_id": task_id,
            "seq": int(row["seq"]) if row else 0,
            "event_type": event_type,
            "actor_id": actor_id,
            "payload": payload,
            "created_at": now,
        }

    def append_task_event(
        self,
        task_id: str,
        *,
        event_type: str,
        actor_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """追加 (task_id, seq) 严格单调递增游标事件，供任意成员 SSE 断点续传回放。"""
        last_exc: Exception | None = None
        for _attempt in range(5):
            try:
                with self.session() as db:
                    return self._append_event_in(
                        db, task_id, event_type=event_type, actor_id=actor_id, payload=payload
                    )
            except Exception as exc:  # 主键冲突属于极端竞争，重试即可；其余错误直接抛出
                if "unique" not in str(exc).lower() and "duplicate" not in str(exc).lower():
                    raise
                last_exc = exc
        raise RuntimeError(f"事件序号并发冲突重试失败：{last_exc}")

    def list_task_events(self, task_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.fetchall(
                "SELECT * FROM task_events WHERE task_id = ? AND seq > ? ORDER BY seq ASC",
                (task_id, after_seq),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
            out.append(item)
        return out

    # ===== 补丁审批与跨会话 CAS 乐观锁接力 =====

    def create_patch_approval(self, data: dict[str, Any]) -> dict[str, Any]:
        approval_id = str(data.get("approval_id") or f"appr_{secrets.token_hex(5)}")
        now = _now_iso()
        with self.session() as db:
            db.execute(
                """
                INSERT INTO patch_approvals(
                    approval_id, task_id, project_id, proposer_id, summary,
                    file_diffs_json, original_files_json, patched_files_json,
                    status, version, created_at, updated_at, test_check_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 1, ?, ?, ?)
                """,
                (
                    approval_id,
                    str(data["task_id"]),
                    str(data["project_id"]),
                    str(data["proposer_id"]),
                    str(data.get("summary") or ""),
                    json.dumps(data.get("file_diffs") or [], ensure_ascii=False),
                    json.dumps(data.get("original_files") or {}, ensure_ascii=False),
                    json.dumps(data.get("patched_files") or {}, ensure_ascii=False),
                    now,
                    now,
                    json.dumps(data["test_check"], ensure_ascii=False) if data.get("test_check") else "",
                ),
            )
        return self.get_patch_approval(approval_id)  # type: ignore[return-value]

    def _deserialize_approval(self, row: dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["file_diffs"] = json.loads(d.pop("file_diffs_json", None) or "[]")
        d["test_check"] = json.loads(d.pop("test_check_json", None) or "null")
        if "original_files_json" in d:
            d["original_files"] = json.loads(d.pop("original_files_json") or "{}")
        if "patched_files_json" in d:
            d["patched_files"] = json.loads(d.pop("patched_files_json") or "{}")
        return d

    def get_patch_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.fetchone(
                "SELECT * FROM patch_approvals WHERE approval_id = ?", (approval_id,)
            )
        return self._deserialize_approval(row) if row else None

    _APPROVAL_LIGHT_COLS = (
        "approval_id, task_id, project_id, proposer_id, summary, file_diffs_json, status, reviewer_id, "
        "review_comment, version, created_at, updated_at"
    )

    def list_patch_approvals(
        self, *, project_id: str | None = None, task_id: str | None = None, light: bool = False
    ) -> list[dict[str, Any]]:
        # light：列表页不要文件全文（原文件 / 改后文件）
        cols = self._APPROVAL_LIGHT_COLS if light else "*"
        with self.session() as db:
            if task_id:
                rows = db.fetchall(
                    f"SELECT {cols} FROM patch_approvals WHERE task_id = ? ORDER BY created_at DESC",
                    (task_id,),
                )
            elif project_id:
                rows = db.fetchall(
                    f"SELECT {cols} FROM patch_approvals WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                )
            else:
                rows = db.fetchall(f"SELECT {cols} FROM patch_approvals ORDER BY created_at DESC")
        return [self._deserialize_approval(r) for r in rows]

    def list_approvals_for_tasks(self, task_ids: list[str]) -> list[dict[str, Any]]:
        """这些任务的补丁（列表用，不带文件全文）。"""
        out: list[dict[str, Any]] = []
        for i in range(0, len(task_ids), 500):
            chunk = task_ids[i : i + 500]
            if not chunk:
                continue
            with self.session() as db:
                rows = db.fetchall(
                    f"SELECT {self._APPROVAL_LIGHT_COLS} FROM patch_approvals "
                    f"WHERE task_id IN ({','.join('?' * len(chunk))}) ORDER BY created_at DESC",
                    tuple(chunk),
                )
            out += [self._deserialize_approval(r) for r in rows]
        out.sort(key=lambda a: str(a["created_at"]), reverse=True)
        return out

    def supersede_pending_approvals(self, task_id: str, *, actor_id: str) -> int:
        """任务被要求返工时，作废其仍在等待审批的补丁（版本号 +1，防止旧页面再点批准）。"""
        now = _now_iso()
        with self.session() as db:
            rows = db.fetchall(
                "SELECT approval_id FROM patch_approvals WHERE task_id = ? AND status = 'PENDING'",
                (task_id,),
            )
            db.execute(
                """
                UPDATE patch_approvals
                SET status = 'SUPERSEDED', reviewer_id = ?, review_comment = ?, version = version + 1, updated_at = ?
                WHERE task_id = ? AND status = 'PENDING'
                """,
                (actor_id, "已按新指令返工", now, task_id),
            )
        for r in rows:
            self.resolve_review_requests(r["approval_id"])
            self.append_task_event(
                task_id,
                event_type="PATCH_SUPERSEDED",
                actor_id=actor_id,
                payload={"approval_id": r["approval_id"]},
            )
        return len(rows)

    # ===== 审批规则（按目录指定审批人）与多人审批投票 =====

    def list_approval_rules(self, project_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.fetchall(
                "SELECT * FROM approval_rules WHERE project_id = ? ORDER BY created_at",
                (project_id,),
            )
        out = []
        for r in rows:
            d = dict(r)
            d["approver_ids"] = json.loads(d.pop("approver_ids_json") or "[]")
            out.append(d)
        return out

    def create_approval_rule(
        self,
        project_id: str,
        *,
        pattern: str,
        approver_ids: list[str],
        required_approvals: int,
        created_by: str,
    ) -> dict[str, Any]:
        rule_id = f"rule_{secrets.token_hex(5)}"
        with self.session() as db:
            db.execute(
                """
                INSERT INTO approval_rules(rule_id, project_id, pattern, approver_ids_json, required_approvals, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rule_id,
                    project_id,
                    pattern.strip(),
                    json.dumps(sorted(set(approver_ids)), ensure_ascii=False),
                    int(required_approvals),
                    created_by,
                    _now_iso(),
                ),
            )
        return next(r for r in self.list_approval_rules(project_id) if r["rule_id"] == rule_id)

    def delete_approval_rule(self, project_id: str, rule_id: str) -> bool:
        with self.session() as db:
            cur = db.execute(
                "DELETE FROM approval_rules WHERE project_id = ? AND rule_id = ?",
                (project_id, rule_id),
            )
            return cur.rowcount > 0

    def list_approval_votes(self, approval_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.fetchall(
                "SELECT * FROM approval_votes WHERE approval_id = ? ORDER BY created_at",
                (approval_id,),
            )
        return [dict(r) for r in rows]

    def list_votes_for(self, approval_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """一次查出多版补丁的投票（列表页用，避免每版各查一次）。"""
        out: dict[str, list[dict[str, Any]]] = {aid: [] for aid in approval_ids}
        for i in range(0, len(approval_ids), 500):
            chunk = approval_ids[i : i + 500]
            if not chunk:
                continue
            with self.session() as db:
                rows = db.fetchall(
                    f"SELECT * FROM approval_votes WHERE approval_id IN ({','.join('?' * len(chunk))}) ORDER BY created_at",
                    tuple(chunk),
                )
            for r in rows:
                out[r["approval_id"]].append(dict(r))
        return out

    def record_approval_vote(
        self, approval_id: str, *, reviewer_id: str, decision: str, comment: str = ""
    ) -> bool:
        """记一票；同一人对同一版补丁只能投一次，重复投票返回 False。"""
        with self.session() as db:
            existing = db.fetchone(
                "SELECT decision FROM approval_votes WHERE approval_id = ? AND reviewer_id = ?",
                (approval_id, reviewer_id),
            )
            if existing:
                return False
            db.execute(
                "INSERT INTO approval_votes(approval_id, reviewer_id, decision, comment, created_at) VALUES (?, ?, ?, ?, ?)",
                (approval_id, reviewer_id, decision, comment, _now_iso()),
            )
        return True

    def set_task_limits(self, task_id: str, *, max_steps: int, token_budget: int) -> None:
        """返工时为新一轮放宽单任务步数与 Token 上限（项目每日总预算仍然生效）。"""
        with self.session() as db:
            db.execute(
                "UPDATE agent_tasks SET max_steps = ?, token_budget = ?, version = version + 1, updated_at = ? "
                "WHERE task_id = ?",
                (int(max_steps), int(token_budget), _now_iso(), task_id),
            )

    def decide_patch_approval_cas(
        self,
        approval_id: str,
        *,
        decision: str,  # "APPROVED" | "REJECTED"
        reviewer_id: str,
        expected_version: int,
        comment: str = "",
    ) -> dict[str, Any]:
        """乐观锁原子审批：确保多人同时点击批准时仅首个请求生效，后续并发请求抛出 OptimisticLockConflictError。"""
        if decision not in {"APPROVED", "REJECTED"}:
            raise ValueError(f"非法审批动作：{decision}")
        now = _now_iso()
        with self.session() as db:
            cur = db.execute(
                """
                UPDATE patch_approvals
                SET status = ?, reviewer_id = ?, review_comment = ?, version = version + 1, updated_at = ?
                WHERE approval_id = ? AND version = ? AND status = 'PENDING'
                """,
                (decision, reviewer_id, comment, now, approval_id, expected_version),
            )
            if cur.rowcount == 0:
                raise OptimisticLockConflictError(
                    f"补丁提案 {approval_id} 已被其他成员处理或版本不匹配 (expected_version={expected_version})"
                )
        updated = self.get_patch_approval(approval_id)
        assert updated is not None
        self.append_task_event(
            updated["task_id"],
            event_type=f"PATCH_{decision}",
            actor_id=reviewer_id,
            payload={
                "approval_id": approval_id,
                "reviewer_id": reviewer_id,
                "comment": comment,
                "new_version": updated["version"],
            },
        )
        return updated

    # ===== 三层团队记忆治理（personal -> task -> project_shared） =====

    def create_memory(self, data: dict[str, Any]) -> dict[str, Any]:
        memory_id = str(data.get("memory_id") or f"mem_{secrets.token_hex(5)}")
        tier = str(data.get("tier") or "task")
        if tier not in {"personal", "task", "project_shared"}:
            raise ValueError(f"不支持的记忆层级：{tier}")
        # 自动提炼或普通成员提交 project_shared 候选时，强制先落入 PENDING_REVIEW 草稿态
        status = (
            "ACTIVE"
            if tier in {"personal", "task"}
            else str(data.get("status") or "PENDING_REVIEW")
        )
        module_tag = str(data.get("module_tag") or "general")
        now = _now_iso()
        with self.session() as db:
            db.execute(
                """
                INSERT INTO team_memories(
                    memory_id, project_id, author_id, tier, module_tag, title, content,
                    status, version, created_at, updated_at, origin
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    memory_id,
                    str(data["project_id"]),
                    str(data["author_id"]),
                    tier,
                    module_tag,
                    str(data["title"]),
                    str(data["content"]),
                    status,
                    now,
                    now,
                    str(data.get("origin") or "human"),
                ),
            )
            db.execute(
                """
                INSERT INTO team_memory_versions(
                    memory_id, version, tier, module_tag, title, content,
                    status, operator_id, change_reason, created_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, '初始创建', ?)
                """,
                (
                    memory_id,
                    tier,
                    module_tag,
                    str(data["title"]),
                    str(data["content"]),
                    status,
                    str(data["author_id"]),
                    now,
                ),
            )
        return self.get_memory(memory_id)  # type: ignore[return-value]

    def record_lesson(
        self, *, project_id: str, author_id: str, task_id: str, title: str, content: str, from_feedback: bool = False
    ) -> dict[str, Any] | None:
        """记下 AI 从一个任务里总结的经验：同一件事归到一条，第二个任务碰到才请人审核（规则见 lessons.py）。"""
        title, content = title.strip()[:160], content.strip()[:3000]
        if len(title) < 2 or len(content) < 4:
            return None
        now = _now_iso()
        src = {"task_id": task_id, "title": title, "content": content, "at": now}
        with self.session() as db:
            db.lock(f"lessons:{project_id}")  # 两个任务同时合并时，不能各写一条
            rows = db.fetchall(
                "SELECT * FROM team_memories WHERE project_id = ? AND origin <> 'incident' AND status IN "
                "('OBSERVED', 'PENDING_REVIEW', 'PUBLISHED', 'REJECTED') ORDER BY created_at",
                (project_id,),
            )
            row = lessons.find_same({"title": title, "content": content}, rows)
            if row is None:
                memory_id = f"mem_{secrets.token_hex(5)}"
                status = "PENDING_REVIEW" if from_feedback else lessons.OBSERVED
                db.execute(
                    "INSERT INTO team_memories(memory_id, project_id, author_id, tier, module_tag, title, content, status, "
                    "version, created_at, updated_at, origin, sources_json) "
                    "VALUES (?, ?, ?, 'project_shared', 'general', ?, ?, ?, 1, ?, ?, 'agent', ?)",
                    (memory_id, project_id, author_id, title, content, status, now, now,
                     json.dumps([{**src, "feedback": from_feedback}], ensure_ascii=False)),
                )
                db.execute(
                    "INSERT INTO team_memory_versions(memory_id, version, tier, module_tag, title, content, status, "
                    "operator_id, change_reason, created_at) VALUES (?, 1, 'project_shared', 'general', ?, ?, ?, ?, 'AI 从任务里总结', ?)",
                    (memory_id, title, content, status, author_id, now),
                )
            else:
                memory_id = row["memory_id"]
                seen = lessons.sources_of(row)
                if any(s.get("task_id") == task_id for s in seen):
                    return self._memory_row(db, memory_id)  # 同一个任务返工后又合并一次，不算第二次
                seen = [*seen, {**src, "feedback": from_feedback}][-lessons.MAX_SOURCES:]
                status, new_title, new_content = row["status"], row["title"], row["content"]
                if row["status"] == lessons.OBSERVED:
                    status = "PENDING_REVIEW"
                if row["origin"] == "agent" and int(row["version"]) == 1 and status == "PENDING_REVIEW":
                    best = lessons.central(seen)  # 没人改过的话，用最有代表性的那句
                    new_title, new_content = best["title"], best["content"]
                db.execute(
                    "UPDATE team_memories SET sources_json = ?, status = ?, title = ?, content = ?, updated_at = ? WHERE memory_id = ?",
                    (json.dumps(seen, ensure_ascii=False), status, new_title, new_content,
                     # 已经定下来的不因为又碰到一次就改时间：顺序和“谁会交给 Agent”不该跟着变
                     now if status in ("PENDING_REVIEW", lessons.OBSERVED) else row["updated_at"], memory_id),
                )
            return self._memory_row(db, memory_id)

    @staticmethod
    def _memory_row(db: Any, memory_id: str) -> dict[str, Any] | None:
        return db.fetchone("SELECT * FROM team_memories WHERE memory_id = ?", (memory_id,))

    def get_memory(self, memory_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.fetchone("SELECT * FROM team_memories WHERE memory_id = ?", (memory_id,))
            if not row:
                return None
            versions = db.fetchall(
                "SELECT * FROM team_memory_versions WHERE memory_id = ? ORDER BY version DESC",
                (memory_id,),
            )
        return {**row, "version_history": versions}

    def list_memories(self, project_id: str, *, viewer_id: str | None = None) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.fetchall(
                "SELECT * FROM team_memories WHERE project_id = ? AND status <> ? ORDER BY updated_at DESC",
                (project_id, lessons.MERGED),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["tier"] == "personal" and viewer_id and r["author_id"] != viewer_id:
                continue
            out.append(r)
        return out

    def memories_view(self, project_id: str, *, viewer_id: str) -> list[dict[str, Any]]:
        """给页面用：带上哪些任务碰到过、已发布的里哪些真的会交给 Agent。"""
        rows = self.list_memories(project_id, viewer_id=viewer_id)
        in_use = {m["memory_id"] for m in lessons.applied(rows)}
        ids = sorted({str(s.get("task_id") or "") for r in rows for s in lessons.sources_of(r)} - {""})
        titles: dict[str, str] = {}
        with self.session() as db:
            for i in range(0, len(ids), 300):
                part = ids[i : i + 300]
                marks = ",".join("?" * len(part))
                titles.update(
                    (t["task_id"], t["title"])
                    for t in db.fetchall(f"SELECT task_id, title FROM agent_tasks WHERE task_id IN ({marks})", tuple(part))
                )
        out = []
        for r in rows:
            src = lessons.sources_of(r)
            out.append({
                **{k: v for k, v in r.items() if k != "sources_json"},
                "applied": r["memory_id"] in in_use,
                "seen": len(src),
                "from_feedback": any(s.get("feedback") for s in src),
                "seen_in": [
                    {"task_id": s["task_id"], "title": titles[s["task_id"]]} for s in src if s.get("task_id") in titles
                ],
            })
        return out

    def review_memory_cas(
        self,
        memory_id: str,
        *,
        action: str,  # "approve" | "reject"
        reviewer_id: str,
        expected_version: int,
        module_tag: str | None = None,
        title: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        """发布或不采纳；发布时可以顺手把措辞改好。"""
        if action not in {"approve", "reject"}:
            raise ValueError("action 仅支持 approve 或 reject")
        new_tier = "project_shared" if action == "approve" else "task"
        new_status = "PUBLISHED" if action == "approve" else "REJECTED"
        now = _now_iso()
        with self.session() as db:
            curr = db.fetchone("SELECT * FROM team_memories WHERE memory_id = ?", (memory_id,))
            if not curr:
                raise ValueError(f"记忆不存在：{memory_id}")
            final_tag = module_tag or curr["module_tag"]
            res = db.execute(
                """
                UPDATE team_memories
                SET tier = ?, status = ?, module_tag = ?, reviewer_id = ?, title = ?, content = ?,
                    version = version + 1, updated_at = ?
                WHERE memory_id = ? AND version = ?
                """,
                (new_tier, new_status, final_tag, reviewer_id, title or curr["title"], content or curr["content"], now, memory_id, expected_version),
            )
            if res.rowcount == 0:
                raise OptimisticLockConflictError(f"记忆 {memory_id} 版本冲突 (expected={expected_version})")
            updated = db.fetchone("SELECT * FROM team_memories WHERE memory_id = ?", (memory_id,))
            assert updated is not None
            db.execute(
                """
                INSERT INTO team_memory_versions(
                    memory_id, version, tier, module_tag, title, content,
                    status, operator_id, change_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    memory_id,
                    updated["version"],
                    updated["tier"],
                    updated["module_tag"],
                    updated["title"],
                    updated["content"],
                    updated["status"],
                    reviewer_id,
                    f"Maintainer 评审动作：{action}",
                    now,
                ),
            )
        return self.get_memory(memory_id)  # type: ignore[return-value]

    def rollback_memory(
        self,
        memory_id: str,
        *,
        to_version: int,
        operator_id: str,
    ) -> dict[str, Any]:
        now = _now_iso()
        with self.session() as db:
            hist = db.fetchone(
                "SELECT * FROM team_memory_versions WHERE memory_id = ? AND version = ?",
                (memory_id, to_version),
            )
            if not hist:
                raise ValueError(f"未找到记忆 {memory_id} 的历史版本 v{to_version}")
            curr = db.fetchone("SELECT * FROM team_memories WHERE memory_id = ?", (memory_id,))
            if not curr:
                raise ValueError("记忆不存在")
            next_ver = int(curr["version"]) + 1
            db.execute(
                """
                UPDATE team_memories
                SET tier = ?, module_tag = ?, title = ?, content = ?, status = ?,
                    version = ?, updated_at = ?
                WHERE memory_id = ?
                """,
                (
                    hist["tier"],
                    hist["module_tag"],
                    hist["title"],
                    hist["content"],
                    hist["status"],
                    next_ver,
                    now,
                    memory_id,
                ),
            )
            db.execute(
                """
                INSERT INTO team_memory_versions(
                    memory_id, version, tier, module_tag, title, content,
                    status, operator_id, change_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    memory_id,
                    next_ver,
                    hist["tier"],
                    hist["module_tag"],
                    hist["title"],
                    hist["content"],
                    hist["status"],
                    operator_id,
                    f"从历史版本 v{to_version} 一键回滚",
                    now,
                ),
            )
        return self.get_memory(memory_id)  # type: ignore[return-value]

    # ===== 全链路 Span 树与安全审计日志 =====

    def record_span(self, data: dict[str, Any]) -> dict[str, Any]:
        span_id = str(data.get("span_id") or f"sp_{secrets.token_hex(6)}")
        with self.session() as db:
            db.execute(
                """
                INSERT INTO trace_spans(
                    span_id, trace_id, task_id, parent_span_id, span_kind, name,
                    status, started_at, ended_at, duration_ms, tokens_used, attributes_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    span_id,
                    str(data["trace_id"]),
                    str(data["task_id"]),
                    data.get("parent_span_id"),
                    str(data["span_kind"]),
                    str(data["name"]),
                    str(data.get("status") or "OK"),
                    str(data.get("started_at") or _now_iso()),
                    str(data.get("ended_at") or _now_iso()),
                    round(float(data.get("duration_ms") or 0.0), 2),
                    int(data.get("tokens_used") or 0),
                    json.dumps(data.get("attributes") or {}, ensure_ascii=False),
                ),
            )
        return {"span_id": span_id, **data}

    def list_spans(self, task_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.fetchall(
                "SELECT * FROM trace_spans WHERE task_id = ? ORDER BY started_at ASC",
                (task_id,),
            )
        out = []
        for r in rows:
            item = dict(r)
            item["attributes"] = json.loads(item.pop("attributes_json") or "{}")
            out.append(item)
        return out

    def record_security_audit(self, data: dict[str, Any]) -> dict[str, Any]:
        audit_id = str(data.get("audit_id") or f"aud_{secrets.token_hex(5)}")
        now = _now_iso()
        with self.session() as db:
            db.execute(
                """
                INSERT INTO security_audit_logs(
                    audit_id, project_id, task_id, actor_id, tool_name,
                    risk_level, decision, reason, target_resource, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    str(data["project_id"]),
                    str(data.get("task_id") or ""),
                    str(data["actor_id"]),
                    str(data["tool_name"]),
                    str(data["risk_level"]),
                    str(data["decision"]),
                    str(data["reason"]),
                    str(data.get("target_resource") or ""),
                    now,
                ),
            )
        return {"audit_id": audit_id, "created_at": now, **data}

    def list_security_audits(self, project_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self.session() as db:
            if project_id:
                return db.fetchall(
                    "SELECT * FROM security_audit_logs WHERE project_id = ? ORDER BY created_at DESC LIMIT ?",
                    (project_id, limit),
                )
            return db.fetchall(
                "SELECT * FROM security_audit_logs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )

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
from datetime import UTC, datetime
import json
import os
import secrets
import sqlite3
import threading
from typing import Any, Iterator

from bit_agent.cloud.paths import load_cloud_env, resolve_cloud_path

load_cloud_env()

VALID_TASK_STATUSES = frozenset(
    {
        "QUEUED",
        "RUNNING",
        "WAITING_APPROVAL",
        "RESUMING",
        "VERIFYING",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    }
)

ALLOWED_STATE_TRANSITIONS: dict[str, set[str]] = {
    "QUEUED": {"RUNNING", "CANCELLED", "FAILED"},
    "RUNNING": {"WAITING_APPROVAL", "VERIFYING", "SUCCEEDED", "FAILED", "CANCELLED"},
    "WAITING_APPROVAL": {"RESUMING", "RUNNING", "CANCELLED", "FAILED"},
    "RESUMING": {"VERIFYING", "RUNNING", "FAILED", "CANCELLED"},
    "VERIFYING": {"SUCCEEDED", "RUNNING", "FAILED", "CANCELLED"},
    "SUCCEEDED": set(),
    "FAILED": {"QUEUED", "RUNNING"},
    "CANCELLED": set(),
}


class OptimisticLockConflictError(RuntimeError):
    """乐观锁 CAS 版本号冲突（例如两名 Maintainer 同时点击审批同一份补丁或记忆）。"""


class InvalidTaskStateTransitionError(ValueError):
    """非法的异步任务状态机跃迁。"""


class BudgetCircuitOpenError(RuntimeError):
    """触发单任务最大步数或项目单日 Token 预算硬熔断。"""


_POOL_CREATE_LOCK = threading.Lock()


def _budget_day() -> str:
    """每日 Token 预算的计量日（UTC 日期）。"""
    return datetime.now(UTC).date().isoformat()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


SCHEMA_DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        created_at TEXT NOT NULL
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
        return self.raw.execute(self._sql(query), params)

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
            or "postgresql://bitagent:local-compose-example@127.0.0.1:15432/bitagent_cloud"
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
        else:
            self.sqlite_path = None
        self.init_schema()

    def _pg_pool(self) -> Any:
        """惰性创建线程安全的 PostgreSQL 连接池，避免并发任务每次读写都新建 TCP 连接。"""
        pool = getattr(self, "_pool", None)
        if pool is None:
            with _POOL_CREATE_LOCK:
                pool = getattr(self, "_pool", None)
                if pool is None:
                    from psycopg.rows import dict_row
                    from psycopg_pool import ConnectionPool

                    pool = ConnectionPool(
                        self.database_url,
                        min_size=2,
                        max_size=int(os.getenv("BITAGENT_DB_POOL_MAX", "20")),
                        kwargs={"row_factory": dict_row, "connect_timeout": 8},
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
            conn.execute("PRAGMA journal_mode=WAL")
            try:
                with conn:
                    yield _DbSessionAdapter(conn, False)
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self.session() as db:
            for stmt in SCHEMA_DDL_STATEMENTS:
                db.execute(stmt)
        # 旧库补列：每日预算需要记录计量日期，跨天自动清零
        if self.is_postgres:
            with self.session() as db:
                db.execute(
                    "ALTER TABLE projects ADD COLUMN IF NOT EXISTS budget_day TEXT NOT NULL DEFAULT ''"
                )
        else:
            with self.session() as db:
                cols = {r["name"] for r in db.fetchall("PRAGMA table_info(projects)")}
                if "budget_day" not in cols:
                    db.execute("ALTER TABLE projects ADD COLUMN budget_day TEXT NOT NULL DEFAULT ''")

    def reset_all_tables_for_bench(self) -> None:
        tables = [
            "security_audit_logs",
            "trace_spans",
            "team_memory_versions",
            "team_memories",
            "patch_approvals",
            "task_events",
            "agent_tasks",
            "project_members",
            "projects",
            "users",
        ]
        with self.session() as db:
            for tbl in tables:
                db.execute(f"DELETE FROM {tbl}")

    # ===== 用户与项目 RBAC =====

    def upsert_user(self, user_id: str, username: str, display_name: str) -> dict[str, Any]:
        now = _now_iso()
        with self.session() as db:
            existing = db.fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))
            if existing:
                db.execute(
                    "UPDATE users SET username = ?, display_name = ? WHERE user_id = ?",
                    (username, display_name, user_id),
                )
            else:
                db.execute(
                    "INSERT INTO users(user_id, username, display_name, created_at) VALUES (?, ?, ?, ?)",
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
            existing = db.fetchone("SELECT * FROM projects WHERE project_id = ?", (project_id,))
            if existing:
                db.execute(
                    """
                    UPDATE projects
                    SET name = ?, repo_path = ?, default_branch = ?, daily_token_budget = ?, max_steps_per_task = ?
                    WHERE project_id = ?
                    """,
                    (name, repo_path, default_branch, daily_token_budget, max_steps_per_task, project_id),
                )
            else:
                db.execute(
                    """
                    INSERT INTO projects(
                        project_id, name, repo_path, default_branch, daily_token_budget,
                        tokens_used_today, max_steps_per_task, created_at
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (project_id, name, repo_path, default_branch, daily_token_budget, max_steps_per_task, now),
                )
            return db.fetchone("SELECT * FROM projects WHERE project_id = ?", (project_id,))  # type: ignore[return-value]

    def set_project_member(self, project_id: str, user_id: str, role: str) -> None:
        now = _now_iso()
        with self.session() as db:
            existing = db.fetchone(
                "SELECT * FROM project_members WHERE project_id = ? AND user_id = ?",
                (project_id, user_id),
            )
            if existing:
                db.execute(
                    "UPDATE project_members SET role = ? WHERE project_id = ? AND user_id = ?",
                    (role, project_id, user_id),
                )
            else:
                db.execute(
                    "INSERT INTO project_members(project_id, user_id, role, added_at) VALUES (?, ?, ?, ?)",
                    (project_id, user_id, role, now),
                )

    def get_member_role(self, project_id: str, user_id: str) -> str | None:
        with self.session() as db:
            row = db.fetchone(
                "SELECT role FROM project_members WHERE project_id = ? AND user_id = ?",
                (project_id, user_id),
            )
        return str(row["role"]) if row else None

    def list_project_members(self, project_id: str) -> list[dict[str, Any]]:
        with self.session() as db:
            return db.fetchall(
                """
                SELECT pm.project_id, pm.user_id, pm.role, pm.added_at,
                       COALESCE(u.username, pm.user_id) AS username,
                       COALESCE(u.display_name, pm.user_id) AS display_name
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
            short = k[: -len("_json")]
            d[short] = json.loads(d.pop(k) or "{}")
        return d

    def create_task(self, data: dict[str, Any]) -> dict[str, Any]:
        task_id = str(data.get("task_id") or f"task_{secrets.token_hex(5)}")
        trace_id = str(data.get("trace_id") or f"tr_{secrets.token_hex(8)}")
        now = _now_iso()
        proj = self.get_project(str(data["project_id"]))
        if not proj:
            raise ValueError(f"项目不存在：{data['project_id']}")

        used_today = (
            int(proj["tokens_used_today"])
            if str(proj.get("budget_day") or "") == _budget_day()
            else 0
        )
        if used_today >= int(proj["daily_token_budget"]):
            raise BudgetCircuitOpenError(
                f"项目 {proj['project_id']} 今日 Token 已达硬预算上限 ({used_today}/{proj['daily_token_budget']})"
            )

        with self.session() as db:
            db.execute(
                """
                INSERT INTO agent_tasks(
                    task_id, project_id, creator_id, title, goal, status,
                    branch_name, base_commit, worktree_path, version,
                    max_steps, steps_used, token_budget, tokens_used, trace_id,
                    working_memory_json, context_snapshot_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'QUEUED', ?, ?, ?, 1, ?, 0, ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    str(data["project_id"]),
                    str(data["creator_id"]),
                    str(data["title"]),
                    str(data["goal"]),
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
                ),
            )
        self.append_task_event(
            task_id,
            event_type="TASK_QUEUED",
            actor_id=str(data["creator_id"]),
            payload={
                "title": data["title"],
                "branch_name": data.get("branch_name") or f"agent/{task_id}",
                "base_commit": data.get("base_commit") or "",
            },
        )
        return self.get_task(task_id)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.fetchone("SELECT * FROM agent_tasks WHERE task_id = ?", (task_id,))
        return self._deserialize_task(row) if row else None

    def list_tasks(self, project_id: str | None = None) -> list[dict[str, Any]]:
        with self.session() as db:
            if project_id:
                rows = db.fetchall(
                    "SELECT * FROM agent_tasks WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                )
            else:
                rows = db.fetchall("SELECT * FROM agent_tasks ORDER BY created_at DESC")
        return [self._deserialize_task(r) for r in rows]

    def transition_task(
        self,
        task_id: str,
        new_status: str,
        *,
        actor_id: str = "orchestrator",
        updates: dict[str, Any] | None = None,
        event_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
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
        每日预算按 UTC 日期自动清零。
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
                    status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 1, ?, ?)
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
                ),
            )
        return self.get_patch_approval(approval_id)  # type: ignore[return-value]

    def _deserialize_approval(self, row: dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["file_diffs"] = json.loads(d.pop("file_diffs_json") or "[]")
        d["original_files"] = json.loads(d.pop("original_files_json") or "{}")
        d["patched_files"] = json.loads(d.pop("patched_files_json") or "{}")
        return d

    def get_patch_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.fetchone(
                "SELECT * FROM patch_approvals WHERE approval_id = ?", (approval_id,)
            )
        return self._deserialize_approval(row) if row else None

    def list_patch_approvals(
        self, *, project_id: str | None = None, task_id: str | None = None
    ) -> list[dict[str, Any]]:
        with self.session() as db:
            if task_id:
                rows = db.fetchall(
                    "SELECT * FROM patch_approvals WHERE task_id = ? ORDER BY created_at DESC",
                    (task_id,),
                )
            elif project_id:
                rows = db.fetchall(
                    "SELECT * FROM patch_approvals WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                )
            else:
                rows = db.fetchall("SELECT * FROM patch_approvals ORDER BY created_at DESC")
        return [self._deserialize_approval(r) for r in rows]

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
                    status, version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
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
                "SELECT * FROM team_memories WHERE project_id = ? ORDER BY updated_at DESC",
                (project_id,),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["tier"] == "personal" and viewer_id and r["author_id"] != viewer_id:
                continue
            out.append(r)
        return out

    def review_memory_cas(
        self,
        memory_id: str,
        *,
        action: str,  # "approve" | "reject"
        reviewer_id: str,
        expected_version: int,
        module_tag: str | None = None,
    ) -> dict[str, Any]:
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
                SET tier = ?, status = ?, module_tag = ?, reviewer_id = ?,
                    version = version + 1, updated_at = ?
                WHERE memory_id = ? AND version = ?
                """,
                (new_tier, new_status, final_tag, reviewer_id, now, memory_id, expected_version),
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

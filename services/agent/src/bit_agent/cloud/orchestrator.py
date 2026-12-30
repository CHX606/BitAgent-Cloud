"""BitAgent Cloud 多人异步任务编排引擎（CloudAgentOrchestrator）。

串联五大企业级核心闭环：
1. 四级 RBAC 鉴权 + `git worktree` 秒级同仓并发分支隔离；
2. OpenAI Agents SDK 主 Agent 工具调用循环（见 agent_loop.py）：读码 / 搜索 / 暂存修改 / 沙箱跑测试多轮修正，
   可派出最多 3 个真实调用模型的只读调查子 Agent（`asyncio.Semaphore(3)`）；每次模型调用前预检、调用后原子记账预算；
3. 复用 ContextManager（75%->60% 水位线压缩、SHA-256 大工具输出外置）+ 固定前缀系统指令以命中模型前缀缓存；
4. 产出多文件 Unified Diff 后持久化上下文快照并进入 `WAITING_APPROVAL` 立即释放执行槽位，支持跨成员 CAS 接力审批；
5. 恢复后调用 `SandboxPoolManager` 热池容器执行 `base_commit` 与补丁分支双跑对比，输出增量基线差分验收报告，通过后提交分支并支持三方合并预检。
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
import json
import logging
import os
import socket
import secrets
from pathlib import Path
import tempfile
from time import perf_counter
from typing import Any

from bit_agent.cloud.agent_loop import (
    PLAN_MAX_TURNS,
    AgentLoopConfig,
    AgentRunState,
    build_revision_input,
    run_main_agent,
)
from bit_agent.cloud.baseline_diff import diagnose_incremental_baseline
from bit_agent.cloud import acceptance, approval_policy, bugs, notifications, plans, task_links, test_commands
from bit_agent.cloud.db import (
    BudgetCircuitOpenError,
    CloudStore,
    InvalidTaskStateTransitionError,
    LeaseLostError,
    OptimisticLockConflictError,
)
from bit_agent.cloud.mcp_gateway import (
    PublicStatelessMCPGateway,
    RiskGateController,
    TaskStatefulMCPSession,
)
from bit_agent.cloud.disclosure import model_info
from bit_agent.cloud.paths import load_cloud_env, resolve_cloud_path
from bit_agent.llm.compat import readable_error
from bit_agent.cloud.rbac import (
    PermissionDeniedError,
    ProjectRole,
    has_permission,
    issue_scoped_identity_token,
    require_permission,
)
from bit_agent.cloud.project_env import EnvBuilder, ProjectSandbox
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.worktree import GitWorktreeManager, merge_three_way
from bit_agent.context.artifacts import FileContextArtifactStore
from bit_agent.context.manager import ContextManager
from bit_agent.context.models import ContextManagementPolicy
from bit_agent.memory.models import WorkingMemory

load_cloud_env()

ROUND_TOKEN_BUDGET = 60_000
# 验收失败的原因都以这两个前缀开头：据此判断“上一次失败出在验收”，可以不改代码直接重跑验收
VERIFY_FAILED_PREFIX = "验收未通过："
VERIFY_ERROR_PREFIX = "验收出错："



def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# 归档项目里仍然允许的操作（只读）
READ_ONLY_ACTIONS = {"project:read", "task:read", "project:audit_read"}


log = logging.getLogger(__name__)

def _goal_with_briefs(goal: str, events: list[dict[str, Any]]) -> str:
    """任务开始前派活和干活的人补充的说明，跟着任务目标一起交给 Agent。"""
    briefs = [
        f"- {ev['actor_id']}：{ev['payload'].get('content')}"
        for ev in events
        if ev["event_type"] == "USER_MESSAGE" and (ev.get("payload") or {}).get("mode") == "brief"
    ]
    return goal + ("\n\n【开始前的补充说明】\n" + "\n".join(briefs) if briefs else "")


_FIX_WORDS = ("修复", "缺陷", "报错", "错误", "故障", "bug", "fix", "QA-", "回归")


def commit_message(task: dict[str, Any], approval: dict[str, Any]) -> str:
    """任务分支的提交信息：按任务内容选类型（新功能 feat、修缺陷 fix、只动测试 test、只动文档 docs），
    标题用任务标题，正文是 Agent 的总结和任务号。以前一律写 fix(task_x)，新功能也成了 fix，翻历史看不出做了什么。"""
    from bit_agent.cloud.mcp_gateway import _is_test_file

    title = str(task.get("title") or task.get("task_id") or "").strip().splitlines()[0][:72]
    # 只看标题：目标描述里常带通用要求（“错误码必须和 PRD 一致”），按它判断会把新功能都判成 fix（第二轮模拟发现）
    text = str(task.get("title") or "").lower()
    files = list((approval.get("patched_files") or {}).keys())
    new_files = {d["path"] for d in approval.get("file_diffs") or [] if d.get("is_new")}
    if any(w.lower() in text for w in _FIX_WORDS):
        kind = "fix"
    elif files and all(_is_test_file(f) for f in files):
        kind = "test"
    elif files and all(f.lower().endswith((".md", ".rst", ".txt")) for f in files):
        kind = "docs"
    elif "重构" in text or "refactor" in text:
        kind = "refactor"
    elif new_files or not files:
        kind = "feat"
    else:
        kind = "feat" if any(w in text for w in ("新增", "实现", "支持", "增加", "添加")) else "fix"
    summary = str(approval.get("summary") or "").strip()
    body = "\n\n".join(x for x in (summary[:2000], f"BitAgent-Task: {task.get('task_id')}") if x)
    return f"{kind}: {title}\n\n{body}"


RESUME_NOTE = (
    "（系统说明）运行你的服务器中途停止了，不是任务本身的问题。之前改好的内容已经放回暂存区，"
    "先核对现在的状态，再接着把原来的任务做完，不要从头重来。"
)


class CloudAgentOrchestrator:
    """云端多人协同研发任务编排器。"""

    def __init__(
        self,
        *,
        store: CloudStore,
        worktree_manager: GitWorktreeManager,
        sandbox_pool: SandboxPoolManager,
        redis_url: str | None = None,
        artifacts_dir: str | Path | None = None,
    ) -> None:
        self.store = store
        self.worktrees = worktree_manager
        self.sandbox_pool = sandbox_pool
        self.redis_url = (redis_url or os.getenv("BITAGENT_REDIS_URL") or "").strip()
        self.risk_gate = RiskGateController(store)
        self.public_mcp = PublicStatelessMCPGateway(store, self.risk_gate)
        self.artifacts_root = resolve_cloud_path(artifacts_dir or "artifacts/context_externalized")
        # 本进程内正在跑 Agent 循环的任务，防止同一任务被重复拉起
        self.active_runs: set[str] = set()
        # 多台后端：本进程的编号；本进程名下在跑的任务定期续租，挂掉后别的后端能发现并接手处理
        self.runner_id = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"
        self.leased: set[str] = set()
        self._reserved: set[str] = set()  # 已经占好位、马上要由占位的人自己开跑的任务
        self._synced: set[str] = set()  # 这一轮是同步主干：没有新改动也算完成，直接重新验收
        self._msg_cursor: dict[str, int] = {}  # 同步主干要几秒，期间的插话从这个序号之后读，不能漏
        self._sync_conflicts: dict[str, set[str]] = {}  # 同步主干时各任务的冲突文件，下一轮 Agent 会话可以改它们
        self._bg_tasks: set[asyncio.Task[Any]] = set()  # 后台验收（保留引用，防止被回收）
        # 服务的事件循环（由 HTTP 应用在启动时设置）：接手中断的任务后，在这上面自动接着跑
        self.loop: asyncio.AbstractEventLoop | None = None

        self.envs = EnvBuilder(sandbox_pool) if isinstance(sandbox_pool, SandboxPoolManager) else None

    def sandbox_for(self, project_id: str) -> Any:
        """这个项目的沙箱：带好依赖，按项目设置联网或断网。"""
        pool = self.sandbox_pool
        if not isinstance(pool, SandboxPoolManager) or not pool.full or self.envs is None:
            return pool
        return ProjectSandbox(pool, self.envs, self.store.get_project(project_id) or {"project_id": project_id})

    # ===== 执行租约 =====

    LEASE_STALE_SECONDS = 90

    def claim(self, task_id: str) -> None:
        stale = (datetime.now(UTC) - timedelta(seconds=self.LEASE_STALE_SECONDS)).isoformat()
        if not self.store.claim_task_lease(task_id, self.runner_id, stale_before=stale):
            raise ValueError("这个任务正在另一台服务器上运行，请刷新页面")
        self.leased.add(task_id)

    def release_leases(self) -> None:
        """正常关机（发版重启）时调用：名下的任务不用等心跳超时就能被接手。"""
        self.loop = None
        self.store.release_task_leases(self.runner_id)

    def heartbeat(self) -> int:
        """给本进程名下还在跑的任务续租，返回续租的个数。"""
        n = 0
        for tid in list(self.leased):
            if self.store.heartbeat_task(tid, self.runner_id):
                n += 1
            else:
                self.leased.discard(tid)
        return n

    def reap_stale(self, *, stale_seconds: int | None = None) -> list[str]:
        """接手心跳超时（所在后端挂了、发版重启）的任务：先标成执行中断，再自动接着做。

        一小时内已经自动接过两次就不再试（可能正是这个任务把服务器拖垮的），提醒负责人来看。
        """
        before = (datetime.now(UTC) - timedelta(seconds=stale_seconds or self.LEASE_STALE_SECONDS)).isoformat()
        reaped: list[str] = []
        for t in self.store.find_stale_tasks(before):
            if t["task_id"] in self.leased:
                continue
            if not self.store.take_over_task_lease(
                t["task_id"], old_runner=t["runner_id"], old_heartbeat=t["heartbeat_at"], runner_id=self.runner_id
            ):
                continue
            verifying = t["status"] in {"RESUMING", "VERIFYING"}
            # 验收中断的，前缀和验收环境出错一样：页面上能直接“重跑验收”，不用让 Agent 返工
            msg = (
                f"{VERIFY_ERROR_PREFIX}运行验收的服务器停止了响应" if verifying
                else "执行中断：运行这个任务的服务器停止了响应。给任务发一条消息，Agent 会在同一分支上接着做。"
            )
            try:
                task = self.store.transition_task(
                    t["task_id"],
                    "FAILED",
                    actor_id="lease_reaper",
                    updates={"error_message": msg},
                    event_payload={"interrupted": True, "previous_runner": t["runner_id"], "status": t["status"]},
                )
            except (InvalidTaskStateTransitionError, ValueError):
                continue
            reaped.append(t["task_id"])
            try:
                if self._auto_resume(task, verifying=verifying):
                    continue
            except Exception:  # noqa: BLE001
                log.exception("自动接着做失败：%s", t["task_id"])
            try:
                notifications.interrupted(self.store, task)
            except Exception:  # noqa: BLE001
                pass
        return reaped

    def _auto_resume(self, task: dict[str, Any], *, verifying: bool) -> bool:
        loop, tid = self.loop, task["task_id"]
        doer = str(task.get("assignee_id") or task["creator_id"])
        if loop is None or loop.is_closed() or self.store.is_project_archived(task["project_id"]):
            return False
        if not has_permission(self.member_roles(task["project_id"]).get(doer), "task:create"):
            return False
        events = self.store.list_task_events(tid, after_seq=0)
        recent = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        if sum(1 for e in events if e["event_type"] == "AUTO_RESUMED" and str(e["created_at"]) > recent) >= 2:
            return False
        # 上一轮正在处理的意见不能丢：从上一次交补丁之后的留言都带上
        start = max((int(e["seq"]) for e in events if e["event_type"] == "STATE_WAITING_APPROVAL"), default=0)
        said = [
            str((e.get("payload") or {}).get("content") or "") for e in events
            if e["event_type"] == "USER_MESSAGE" and int(e["seq"]) > start and (e.get("payload") or {}).get("mode") != "brief"
        ]
        note = [RESUME_NOTE, *(["上一轮收到的意见，仍然有效：\n" + "\n".join(f"- {x}" for x in said if x)] if any(said) else [])]
        self.store.append_task_event(tid, event_type="AUTO_RESUMED", actor_id="orchestrator", payload={"verifying": verifying})
        if not verifying:
            self.active_runs.add(tid)

        async def go() -> None:
            try:
                if verifying:
                    await self.reverify(tid, user_id=doer, background=False)
                else:
                    await self.run_reserved(tid, self.revise_with_feedback, feedback=note)
            except Exception:  # noqa: BLE001 - 原因已经写进任务状态
                log.warning("自动接着做没有完成：%s", tid, exc_info=True)

        asyncio.run_coroutine_threadsafe(go(), loop)
        return True

    def _save_progress(self, task_id: str, session: TaskStatefulMCPSession) -> None:
        """Agent 每改一次文件就存一份草稿：服务器被强杀也只丢正在进行的这一步。"""
        updates, _ = self._draft_updates(task_id, session, "运行它的服务器中断了")
        if updates:
            self.store.save_progress(task_id, self.runner_id, updates["context_snapshot"])

    def running_elsewhere(self, task: dict[str, Any]) -> bool:
        """别的后端正在跑这个任务（有新鲜心跳）。"""
        runner = str(task.get("runner_id") or "")
        hb = str(task.get("heartbeat_at") or "")
        if not runner or runner == self.runner_id or not hb:
            return False
        age = (datetime.now(UTC) - datetime.fromisoformat(hb)).total_seconds()
        return age < self.LEASE_STALE_SECONDS

    def _check_user_permission(self, project_id: str, user_id: str, action: str) -> ProjectRole:
        role = self.store.get_member_role(project_id, user_id)
        require_permission(role, action, user_id=user_id, project_id=project_id)
        if action not in READ_ONLY_ACTIONS and self.store.is_project_archived(project_id):
            raise PermissionDeniedError("项目已归档，只能查看，不能再改动")
        return role  # type: ignore[return-value]

    async def _push_redis_resume_signal(self, payload: dict[str, Any]) -> None:
        if not self.redis_url:
            return
        try:
            import redis.asyncio as aioredis

            r = aioredis.from_url(self.redis_url, decode_responses=True)
            try:
                await r.lpush("bitagent:cloud:resume_events", json.dumps(payload, ensure_ascii=False))
                await r.ltrim("bitagent:cloud:resume_events", 0, 199)
            finally:
                await r.aclose()
        except Exception:
            pass

    def submit_task(
        self,
        *,
        project_id: str,
        creator_id: str,
        title: str,
        goal: str,
        task_id: str | None = None,
        max_steps: int | None = None,
        token_budget: int | None = None,
        assignee_id: str = "",
        requirement_id: str = "",
        priority: int = 2,
        due_on: str = "",
        plan_first: bool = False,
        kind: str = "task",
        depends_on: list[str] | None = None,
        skip_assign_check: bool = False,
        hold: bool = False,
    ) -> dict[str, Any]:
        """校验开发者权限，秒级派生 `git worktree` 独立分支工作区并入队任务。

        派给别人（assignee_id 不是自己）时只记下任务，状态是“待开始”：负责人点开始才建分支、跑 Agent，
        这样分支总是从开始那一刻的最新主干拉出来，也保证写代码和验收至少经过两个人。
        有前置任务还没合并时（depends_on）也停在“待开始”，自己负责的任务同样如此。
        skip_assign_check 只给平台自己的流程用（比如测试提缺陷，自动派回原负责人），不能由请求参数传进来。
        hold=True 时派给自己的也先停在“待开始”（一次派出一批任务时用）。
        """
        self._check_user_permission(project_id, creator_id, "task:create")
        assignee_id = assignee_id or creator_id
        if assignee_id != creator_id and not skip_assign_check:
            self._check_can_assign(project_id, creator_id, assignee_id)
        proj = self.store.get_project(project_id)
        if not proj:
            raise ValueError(f"项目不存在：{project_id}")
        if token_budget is None:
            token_budget = int(proj.get("task_token_budget") or ROUND_TOKEN_BUDGET)

        import secrets

        tid = task_id or f"task_{secrets.token_hex(4)}"
        deps = task_links.check_deps(self.store, project_id, tid, depends_on or [])
        blocked = any(not task_links.is_merged(self.store.get_task(d) or {}) for d in deps)
        waiting = assignee_id != creator_id or blocked or hold
        lease = None if waiting else self.worktrees.create_task_worktree(
            project_id,
            tid,
            base_ref=proj["default_branch"],
        )
        wm = WorkingMemory(
            thread_id=tid,
            objective=goal,
            constraints=["严禁篡改测试配置或访问宿主机敏感目录", "修改须经 Maintainer Diff 审批"],
            current_plan=["并发只读调查代码与测试", "生成最小修复补丁并挂起等待审批", "热池沙箱基线差分验收并合并"],
        )
        if deps:  # 先写前置再建任务：任务一出现就是被挡住的，不会有人抢在中间点“开始”
            task_links.set_deps(self.store, project_id, tid, deps)
        task = self.store.create_task(
            {
                "task_id": tid,
                "project_id": project_id,
                "creator_id": creator_id,
                "assignee_id": assignee_id,
                "status": "ASSIGNED" if waiting else "QUEUED",
                "title": title,
                "goal": goal,
                "branch_name": lease.branch_name if lease else "",
                "base_commit": lease.base_commit if lease else "",
                "worktree_path": lease.worktree_path if lease else "",
                "max_steps": max_steps or proj["max_steps_per_task"],
                "token_budget": token_budget,
                "working_memory": wm.model_dump(mode="json"),
                "requirement_id": requirement_id,
                "priority": priority,
                "due_on": due_on,
                "plan_first": plan_first,
                "kind": kind,
            }
        )
        acceptance.moved(self.store, task)  # 又加了活（比如修缺陷）：还没验收的先别验
        if lease is None:
            notifications.assigned(self.store, task, actor_id=creator_id)
            return task
        self._record_worktree(tid, creator_id, lease)
        return task

    def _record_worktree(self, task_id: str, actor_id: str, lease: Any) -> None:
        self.store.append_task_event(
            task_id,
            event_type="WORKTREE_CREATED",
            actor_id=actor_id,
            payload={
                "branch_name": lease.branch_name,
                "base_commit": lease.base_commit,
                "worktree_path": lease.worktree_path,
                "worktree_create_ms": lease.created_ms,
            },
        )

    # ===== 派活：负责人、开始、改派、撤回 =====

    REASSIGNABLE_STATUSES = ("ASSIGNED", "WAITING_INPUT", "PLAN_REVIEW", "WAITING_APPROVAL", "FAILED")

    def _check_can_assign(self, project_id: str, user_id: str, assignee_id: str) -> None:
        try:
            self._check_user_permission(project_id, user_id, "task:assign")
        except PermissionDeniedError as exc:
            if "归档" in str(exc):
                raise
            raise PermissionDeniedError("只有维护者和所有者可以把任务派给别人", code="TASK_ASSIGN_FORBIDDEN") from exc
        # member_roles 只含在用的账号：停用的、不在项目里的、只读的都不能派
        if not has_permission(self.member_roles(project_id).get(assignee_id), "task:create"):
            raise ValueError("只能派给项目里开发者及以上角色的在用成员")

    def start_assigned_task(self, task_id: str, *, user_id: str) -> dict[str, Any]:
        """负责人开始一个派给自己的任务：从最新主干建分支工作区，之后由调用方启动 Agent。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        self._check_user_permission(task["project_id"], user_id, "task:create")
        if task["status"] != "ASSIGNED":
            raise ValueError("任务已经开始或已撤回，请刷新页面")
        if user_id != task["assignee_id"]:
            raise PermissionDeniedError("只有负责人可以开始这个任务；要自己做，请先改派给自己", code="TASK_ASSIGNEE_ONLY")
        blockers = task_links.blocking(self.store, task)
        if blockers:
            raise ValueError("前置任务还没合并：" + "、".join(b["title"] for b in blockers))
        proj = self.store.get_project(task["project_id"]) or {}
        self.store.check_daily_budget(proj)
        if not self.store.take_assigned_task(task_id, user_id):
            raise ValueError("任务已经开始或刚被改派，请刷新页面")
        try:
            lease = self.worktrees.create_task_worktree(task["project_id"], task_id, base_ref=proj["default_branch"])
            task = self.store.transition_task(
                task_id, "QUEUED", actor_id=user_id,
                updates={"branch_name": lease.branch_name, "base_commit": lease.base_commit,
                         "worktree_path": lease.worktree_path},
                event_payload={"started_by": user_id},
            )
        except Exception:
            self.store.untake_assigned_task(task_id)
            raise
        self._record_worktree(task_id, user_id, lease)
        return task

    def update_schedule(
        self, task_id: str, *, user_id: str, priority: int | None = None, due_on: str | None = None,
        depends_on: list[str] | None = None,
    ) -> dict[str, Any]:
        """改优先级、截止日、前置任务。前置只能在开始之前改。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        role = self._check_user_permission(task["project_id"], user_id, "task:create")
        if user_id != task["creator_id"] and not has_permission(role, "task:assign"):
            raise PermissionDeniedError("只有派发人和维护者可以改排期", code="TASK_OWNER_ONLY")
        if depends_on is not None:
            if task["status"] != "ASSIGNED":
                raise ValueError("任务已经开始，不能再改前置任务")
            was_blocked = bool(task_links.blocking(self.store, task))
            task_links.set_deps(self.store, task["project_id"], task_id, depends_on)
            doer = str(task.get("assignee_id") or task["creator_id"])
            if was_blocked and doer != user_id and not task_links.blocking(self.store, task):
                self.store.create_notifications([{
                    "user_id": doer, "project_id": task["project_id"], "kind": "assigned", "task_id": task_id, "actor_id": user_id,
                    "title": f"可以开始了：{task['title']}", "body": "前置任务已经调整，不用再等"}])
        self.store.set_task_schedule(task_id, priority=priority, due_on=due_on)
        return self.store.get_task(task_id) or task

    def assign_task(self, task_id: str, *, assignee_id: str, user_id: str) -> dict[str, Any]:
        """改派。Agent 正在运行或验收时不能换人；已经有补丁的任务换人后，原来干活的人仍然不能审自己那一版。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        self._check_can_assign(task["project_id"], user_id, assignee_id)
        old = str(task.get("assignee_id") or task["creator_id"])
        if assignee_id == old:
            return task
        waiting_merge = task["status"] == "SUCCEEDED" and not (task.get("merge_result") or {}).get("merged")
        if (task["status"] not in self.REASSIGNABLE_STATUSES and not waiting_merge) or task_id in self.active_runs:
            raise ValueError("Agent 正在运行、验收中或已结束的任务不能改派")
        if not self.store.reassign_task(
            task_id, assignee_id=assignee_id, old_assignee=old, status=task["status"], actor_id=user_id
        ):
            raise ValueError("任务状态刚刚变了，请刷新页面后再改派")
        task = self.store.get_task(task_id) or task
        notifications.assigned(self.store, task, actor_id=user_id, previous=old)
        return task

    def cancel_assigned_task(self, task_id: str, *, user_id: str, reason: str = "") -> dict[str, Any]:
        """撤回还没开始的任务，或关闭失败、在等回答的任务。正在跑的不行，待审批的在审批面板里关闭。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        role = self._check_user_permission(task["project_id"], user_id, "task:cancel")
        if user_id != task["creator_id"] and not has_permission(role, "task:assign"):
            raise PermissionDeniedError("只有派发人和维护者可以撤回任务", code="TASK_OWNER_ONLY")
        # 验收过但决定不合了、或合并后撤回了不再重做：由维护者关闭；改动还在主干上的不能关
        dropped = task["status"] == "SUCCEEDED" and not task_links.is_merged(task) and has_permission(role, "task:assign")
        if (task["status"] not in {"ASSIGNED", "WAITING_INPUT", "FAILED"} and not dropped) or task_id in self.active_runs:
            raise ValueError("任务正在进行或已经合并，不能关闭；待审批的请在审批时关闭")
        task = self.store.transition_task(
            task_id, "CANCELLED", actor_id=user_id, from_status=task["status"],
            updates={"error_message": f"任务被 {user_id} {'撤回' if task['status'] == 'ASSIGNED' else '关闭'}" + (f"：{reason}" if reason else "")},
            event_payload={("withdrawn_by" if task["status"] == "ASSIGNED" else "closed_by"): user_id, "comment": reason},
        )
        notifications.withdrawn(self.store, task, actor_id=user_id, reason=reason)
        acceptance.moved(self.store, task)
        return task

    async def execute_until_approval(
        self,
        task_id: str,
        *,
        use_live_llm: bool = True,
        offline_patch_override: dict[str, str] | None = None,
        agent_config: AgentLoopConfig | None = None,
        revision_feedback: list[str] | None = None,
    ) -> dict[str, Any]:
        """运行第一阶段：Agent 工具循环调查与修改 -> 生成补丁提案 -> 挂起为 WAITING_APPROVAL 并释放执行槽位。

        - 默认走真实 Agent 循环（OpenAI Agents SDK，模型由 .env 或 agent_config.model_factory 提供）；
        - `use_live_llm=False` 且提供 `offline_patch_override` 时走离线确定性补丁（单测与演示用）；
        - `revision_feedback` 非空表示返工：上一版补丁预载进暂存区，连同修改意见一起交给 Agent；
        - 任务要求先出方案、方案还没人同意时，这一轮只写方案，挂起为 PLAN_REVIEW，返回值里 approval 为 None。
        """
        if task_id in self.active_runs and task_id not in self._reserved:
            raise ValueError("该任务的 Agent 正在运行，请稍后再试")
        self._reserved.discard(task_id)
        self.active_runs.add(task_id)
        try:
            self.claim(task_id)
        except ValueError:
            self.active_runs.discard(task_id)
            raise
        try:
            res = await self._execute_until_approval(
                task_id,
                use_live_llm=use_live_llm,
                offline_patch_override=offline_patch_override,
                agent_config=agent_config,
                revision_feedback=revision_feedback,
            )
            if (res.get("task") or {}).get("status") == "FAILED" and not res.get("approval"):
                self._tell_failed(task_id)
            return res
        except LeaseLostError:
            self.leased.discard(task_id)
            log.warning("任务已由另一台后端接手，这边停下：%s", task_id)
            raise
        except Exception as exc:
            # 方案有了结论时状态已经先转成运行中；还没真正开跑就出错（没配模型、负责人没权限了）也要标成失败，不能干等
            if (self.store.get_task(task_id) or {}).get("status") in {"QUEUED", "PLANNING", "RUNNING"}:
                self.store.transition_task(
                    task_id, "FAILED", updates={"error_message": readable_error(exc)}, event_payload={"error": str(exc)}
                )
            elif task_id in self._synced:  # 同步主干那一轮没跑起来：任务还是“验收通过”，但要留下原因
                self._synced.discard(task_id)
                self.store.append_task_event(
                    task_id, event_type="SYNC_FAILED", actor_id="orchestrator", payload={"error": readable_error(exc)[:300]}
                )
            self._tell_failed(task_id)
            raise
        finally:
            self.active_runs.discard(task_id)

    def _tell_failed(self, task_id: str) -> None:
        """Agent 没做完就停了（预算或步数用完、模型出错）：人多半已经离开页面，要提醒他回来看。"""
        try:
            task = self.store.get_task(task_id)
            if task and task["status"] == "FAILED":
                notifications.agent_failed(self.store, task)
        except Exception:  # noqa: BLE001
            log.exception("提醒任务失败时出错：%s", task_id)

    async def _execute_until_approval(
        self,
        task_id: str,
        *,
        use_live_llm: bool,
        offline_patch_override: dict[str, str] | None,
        agent_config: AgentLoopConfig | None,
        revision_feedback: list[str] | None,
    ) -> dict[str, Any]:
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        project_id = task["project_id"]
        doer_id = str(task.get("assignee_id") or task["creator_id"])  # Agent 以负责人的身份干活
        trace_id = task["trace_id"]
        role = self._check_user_permission(project_id, doer_id, "task:create")

        cfg = agent_config or AgentLoopConfig()
        if agent_config is None or agent_config.test_command == AgentLoopConfig().test_command:
            # 没有专门指定时，按项目设置（或自动判断）决定 Agent 怎么跑测试
            cfg = dataclasses.replace(cfg, test_command=test_commands.agent_command(self._project_test_command(project_id)))
        use_agent = cfg.model_factory is not None or (
            use_live_llm and bool(os.getenv("API_KEY")) and bool(os.getenv("BASE_URL"))
        )
        if not use_agent and offline_patch_override is None:
            raise ValueError("未配置模型（API_KEY / BASE_URL）且未提供离线补丁，无法执行任务")

        orch_start_iso = _now_iso()
        orch_t0 = perf_counter()
        # 返工是同一任务的又一次运行：根 Span 仍是 sp_orch_{task_id}，返工轮次各用独立 Span
        orch_span_id = f"sp_orch_{task_id}" + (f"_rev{secrets.token_hex(3)}" if revision_feedback else "")

        planning = plans.needs_plan(self.store, task)
        synced = task_id in self._synced
        self._synced.discard(task_id)
        # 转成运行中之前就记下读到哪条消息：之后的插话都要送到 Agent，准备阶段的几秒里也不能漏
        before = self.store.list_task_events(task_id, after_seq=0)
        msg_cursor = self._msg_cursor.pop(task_id, int(before[-1]["seq"]) if before else 0)
        if planning:
            # 写代码那一轮才用根 Span 编号，写方案的每一轮各用独立的
            orch_span_id = f"sp_orch_{task_id}_plan{secrets.token_hex(3)}"
        # 重新开跑：上一次的失败原因已经过时，不再挂在任务上（事件记录里还能看到）
        self.store.transition_task(
            task_id, "PLANNING" if planning else "RUNNING", actor_id="orchestrator", updates={"error_message": ""}
        )
        stateful_mcp: TaskStatefulMCPSession | None = None

        try:
            # 1. 签发短期项目作用域令牌调用无状态公共 MCP（Issue 与已审批团队规范）
            mcp_t0 = perf_counter()
            mcp_start_iso = _now_iso()
            scoped_token = issue_scoped_identity_token(
                user_id=doer_id, project_id=project_id, role=role, ttl_seconds=300
            )
            issues_res = self.public_mcp.call_tool(
                identity_token=scoped_token,
                target_project_id=project_id,
                tool_name="mcp_project_issues",
                arguments={},
                task_id=task_id,
            )
            docs_res = self.public_mcp.call_tool(
                identity_token=scoped_token,
                target_project_id=project_id,
                tool_name="mcp_engineering_docs",
                arguments={"topic": "bugfix"},
                task_id=task_id,
            )
            self.store.record_span(
                {
                    "trace_id": trace_id,
                    "task_id": task_id,
                    "parent_span_id": orch_span_id,
                    "span_kind": "MCP_PUBLIC",
                    "name": "PublicStatelessMCP(issues+guidelines)",
                    "started_at": mcp_start_iso,
                    "ended_at": _now_iso(),
                    "duration_ms": (perf_counter() - mcp_t0) * 1000.0,
                    "attributes": {"scoped_project": project_id, "issues_count": len(issues_res["issues"])},
                }
            )
            self.store.meter_step_and_tokens(task_id, step_increment=1, tokens_delta=0)

            # 2. 绑定本任务 worktree 的有状态 MCP 会话：写操作只进暂存区，审批前不落盘
            stateful_mcp = TaskStatefulMCPSession(
                task_id=task_id,
                project_id=project_id,
                actor_id=doer_id,
                worktree_path=task["worktree_path"],
                risk_gate=self.risk_gate,
                allow_test_edits=bool((self.store.get_project(project_id) or {}).get("allow_test_edits")),
                private_paths=str((self.store.get_project(project_id) or {}).get("private_paths") or ""),
                # 还没解决的冲突每次都从工作区里现查：上一轮没解决完、或服务重启过，都不会漏
                extra_editable=self._sync_conflicts.pop(task_id, set()) | set(self.worktrees.unresolved_files(task["worktree_path"])),
            )
            revision_note = ""
            if revision_feedback and not planning:
                # 上一轮中断时存下的草稿比上一版补丁新（有补丁提交时草稿会被清掉），优先接着草稿做
                draft = (task.get("context_snapshot") or {}).get("draft") or {}
                prev = next(iter(self.store.list_patch_approvals(task_id=task_id)), None)
                if draft.get("files"):
                    files = {str(k): v if v is None else str(v) for k, v in draft["files"].items()}
                    originals = dict(draft.get("original_files") or {})
                    previous_summary = f"上一轮没有提交就中断了（{draft.get('reason') or '未知原因'}），下面是中断前暂存的改动"
                elif prev:
                    files = {str(k): v if v is None else str(v) for k, v in (prev.get("patched_files") or {}).items()}
                    originals = dict(prev.get("original_files") or {})
                    previous_summary = str(prev.get("summary") or "")
                else:
                    files, originals, previous_summary = {}, {}, ""
                restore = await asyncio.to_thread(stateful_mcp.restage_previous, files, originals)
                # 同步主干产生冲突的文件，冲突说明已经在修改意见里了，不再重复
                restore["conflicts"] = [p for p in restore["conflicts"] if p not in stateful_mcp.extra_editable]
                if files:
                    self.store.append_task_event(
                        task_id, event_type="PREVIOUS_CHANGES_RESTAGED", actor_id="orchestrator",
                        payload={"source": "draft" if draft.get("files") else "patch", **restore},
                    )
                revision_note = build_revision_input(
                    previous_summary=previous_summary,
                    previous_files=sorted(files),
                    feedback=revision_feedback,
                    restore=restore,
                )
            wm = WorkingMemory.model_validate(
                task["working_memory"]
                if task.get("working_memory") and "thread_id" in task["working_memory"]
                else {"thread_id": task_id, "objective": task["goal"]}
            )
            repo_files = sorted(
                e["path"]
                for e in stateful_mcp.invoke_read_tool(
                    "list_files", {"directory": ".", "recursive": True}
                )["output"]["entries"]
            )

            artifact_store = FileContextArtifactStore(self.artifacts_root / task_id)
            ctx_mgr = ContextManager(
                policy=ContextManagementPolicy(
                    context_window_tokens=64_000,
                    reserved_output_tokens=8_000,
                    target_ratio=0.60,
                    soft_limit_ratio=0.75,
                    hard_limit_ratio=0.90,
                    tool_output_artifact_tokens=3_500,
                    inline_tool_output_tokens=1_200,
                ),
                artifact_store=artifact_store,
            )

            agent_metrics: dict[str, Any] = {}
            if use_agent:
                fresh = self.store.get_task(task_id) or task
                remaining_steps = int(fresh["max_steps"]) - int(fresh["steps_used"])
                if remaining_steps <= 0:
                    raise BudgetCircuitOpenError("单任务步数熔断：没有剩余步数可供 Agent 运行")
                state = AgentRunState(
                    task_id=task_id,
                    project_id=project_id,
                    trace_id=trace_id,
                    parent_span_id=orch_span_id,
                    store=self.store,
                    mcp=stateful_mcp,
                    sandbox_pool=self.sandbox_for(project_id),
                    config=cfg,
                    working_memory=wm,
                    ctx_mgr=ctx_mgr,
                    still_mine=lambda: self.store.task_runner(task_id) == self.runner_id,
                    project_test_command=self._project_test_command(project_id),
                    export_baseline=lambda d: self.worktrees.export_commit_snapshot(
                        project_id, str((self.store.get_task(task_id) or task)["base_commit"]), d
                    ),
                    save_progress=None if planning else lambda: self._save_progress(task_id, stateful_mcp),
                )
                # 开跑前已有的消息要么是原始需求、要么已作为返工意见写进输入，不再重复注入
                existing = self.store.list_task_events(task_id, after_seq=0)
                state.user_message_cursor = msg_cursor
                if cfg.model_factory is None:
                    self.store.append_task_event(task_id, event_type="MODEL_USED", actor_id="orchestrator", payload=model_info())
                goal = _goal_with_briefs(task["goal"], existing)
                if planning:
                    revision_note = plans.rewrite_note(self.store, task_id, existing, revision_feedback or [])
                else:
                    goal += plans.goal_section(plans.approved(self.store, task_id))
                try:
                    loop_res = await run_main_agent(
                        state,
                        goal=goal,
                        issues=issues_res.get("issues", []),
                        shared_guidelines=docs_res.get("shared_guidelines", []),
                        repo_files=repo_files,
                        max_turns=min(PLAN_MAX_TURNS, remaining_steps) if planning else remaining_steps,
                        revision_note=revision_note,
                        planning=planning,
                    )
                finally:
                    if state.terminal is not None:
                        await asyncio.to_thread(state.terminal.close)
                if self.store.task_runner(task_id) != self.runner_id:
                    raise LeaseLostError("任务已经由另一台后端接手")
                agent_metrics = loop_res.metrics()
                self.store.append_task_event(
                    task_id,
                    event_type="AGENT_LOOP_FINISHED",
                    actor_id="MainAgent",
                    payload=agent_metrics,
                )
                if planning:
                    if not loop_res.plan:
                        why = "Agent 反复查看同样的内容，没有进展" if loop_res.question else "步数用完了还没交出方案" if loop_res.stop_reason == "max_turns" else "Agent 结束时没有交出方案"
                        raise RuntimeError(why)
                    return self._suspend_for_plan_review(
                        task, doer_id, loop_res.plan, agent_metrics, span_id=orch_span_id,
                        started_at=orch_start_iso, duration_ms=(perf_counter() - orch_t0) * 1000.0,
                    )
                if loop_res.question and not loop_res.submitted:
                    return self._suspend_for_answer(task_id, loop_res.question, stateful_mcp, wm, agent_metrics)
                if synced and loop_res.submitted and not loop_res.staged_files:
                    # 同步主干后没有要改的：代码还是批过的那版加上主干，直接重新验收
                    latest = next(iter(self.store.list_patch_approvals(task_id=task_id)), None) or {}
                    empty = {**latest, "patched_files": {}, "original_files": {}, "file_diffs": []}
                    out = await self._verify_after_approval(
                        self.store.get_task(task_id) or task, task_id, project_id, str(latest.get("approval_id") or ""), empty, None
                    )
                    return {**out, "approval": None, "agent_metrics": agent_metrics}
                if not loop_res.submitted or not loop_res.staged_files:
                    reason = (
                        "Agent 达到步数上限仍未提交补丁"
                        if loop_res.stop_reason == "max_turns"
                        else "Agent 结束时没有提交任何代码修改"
                    )
                    draft_updates, draft_files = self._draft_updates(task_id, stateful_mcp, reason)
                    failed = self.store.transition_task(
                        task_id,
                        "FAILED",
                        actor_id="orchestrator",
                        updates={
                            "error_message": reason + self._draft_hint(draft_files),
                            "working_memory": wm.model_dump(mode="json"),
                            **draft_updates,
                        },
                        event_payload={"error": reason, "agent_metrics": agent_metrics, "draft_files": draft_files},
                    )
                    return {"task": failed, "approval": None, "agent_metrics": agent_metrics}
                updated_files = loop_res.staged_files
                submit_check = loop_res.submit_check
                summary = loop_res.summary or task["title"]
                memory_candidate = {
                    "title": loop_res.lesson_title,
                    "content": loop_res.lesson_content,
                    "from_feedback": loop_res.lesson_from_feedback,
                }
                prefix_hash = loop_res.prefix_hash
                tokens_used = loop_res.input_tokens + loop_res.output_tokens
            else:
                updated_files = {str(k): str(v) for k, v in (offline_patch_override or {}).items()}
                submit_check = None
                if not updated_files:
                    raise ValueError("Agent 未产出任何有效代码修改补丁")
                if planning:
                    return self._suspend_for_plan_review(
                        task, doer_id, "## 改动\n" + "\n".join(f"- 修改 {f}" for f in sorted(updated_files)), agent_metrics,
                        span_id=orch_span_id, started_at=orch_start_iso, duration_ms=(perf_counter() - orch_t0) * 1000.0,
                    )
                summary = "离线确定性补丁合成：已根据任务目标更新目标文件"
                memory_candidate = {}
                prefix_hash = ""
                tokens_used = 420
                self.store.meter_step_and_tokens(task_id, step_increment=1, tokens_delta=tokens_used)

            file_diffs, original_files, clean_patched = stateful_mcp.stage_patch_proposal_preview(
                updated_files
            )
            wm.changed_files = list(dict.fromkeys(clean_patched.keys()))
            wm.has_unverified_changes = True

            approval = self.store.create_patch_approval(
                {
                    "task_id": task_id,
                    "project_id": project_id,
                    "proposer_id": doer_id,
                    "summary": str(summary),
                    "file_diffs": file_diffs,
                    "original_files": original_files,
                    "patched_files": clean_patched,
                    "test_check": submit_check,
                }
            )

            context_snapshot = {
                "prompt_prefix_sha256": prefix_hash,
                "context_compactions": agent_metrics.get("compactions", 0),
                "artifacts": [a.model_dump() for a in ctx_mgr.artifacts],
                "extracted_memory_candidate": memory_candidate,
                "agent_metrics": agent_metrics,
                "suspended_at": _now_iso(),
                "worker_slot_released": True,
            }

            updated_task = self.store.transition_task(
                task_id,
                "WAITING_APPROVAL",
                actor_id="orchestrator",
                updates={
                    "working_memory": wm.model_dump(mode="json"),
                    "context_snapshot": context_snapshot,
                },
                event_payload={
                    "approval_id": approval["approval_id"],
                    "changed_files": list(clean_patched.keys()),
                    "worker_slot_released": True,
                },
            )

            self.store.record_span(
                {
                    "span_id": orch_span_id,
                    "trace_id": trace_id,
                    "task_id": task_id,
                    "parent_span_id": None,
                    "span_kind": "ORCHESTRATOR",
                    "name": "Phase1_AgentLoopAndSuspendForApproval",
                    "started_at": orch_start_iso,
                    "ended_at": _now_iso(),
                    "duration_ms": (perf_counter() - orch_t0) * 1000.0,
                    "tokens_used": tokens_used,
                    "attributes": {"suspended_approval_id": approval["approval_id"], **agent_metrics},
                }
            )
            # 提醒能审这版补丁的人（提醒失败不影响主流程）
            try:
                notifications.review_requested(self.store, approval, updated_task)
            except Exception:  # noqa: BLE001
                pass
            return {"task": updated_task, "approval": approval, "agent_metrics": agent_metrics}

        except LeaseLostError:
            raise
        except BudgetCircuitOpenError as exc:
            # 熔断前暂存的改动存成草稿，返工从断点接着做（暂存区只在内存里，不存就全丢）
            draft_updates, draft_files = self._draft_updates(task_id, stateful_mcp, "预算熔断")
            self.store.transition_task(
                task_id,
                "FAILED",
                actor_id="circuit_breaker",
                updates={
                    "error_message": self._plan_failed(exc) if planning else readable_error(exc) + self._draft_hint(draft_files),
                    **draft_updates,
                },
                event_payload={"circuit_breaker": str(exc), "draft_files": draft_files},
            )
            raise
        except Exception as exc:
            draft_updates, draft_files = self._draft_updates(task_id, stateful_mcp, "运行出错")
            self.store.transition_task(
                task_id,
                "FAILED",
                actor_id="orchestrator",
                updates={
                    "error_message": self._plan_failed(exc) if planning else readable_error(exc) + self._draft_hint(draft_files),
                    **draft_updates,
                },
                event_payload={"error": str(exc), "draft_files": draft_files},
            )
            raise

    # ===== 停下来问人 =====

    def _suspend_for_answer(
        self, task_id: str, question: str, session: TaskStatefulMCPSession, wm: WorkingMemory, metrics: dict[str, Any]
    ) -> dict[str, Any]:
        """Agent 有问题要问（或在原地打转）：存下已改的内容，任务挂起等回答，不占执行资源也不再花步数。"""
        draft_updates, draft_files = self._draft_updates(task_id, session, "停下来等人回答问题")
        task = self.store.transition_task(
            task_id, "WAITING_INPUT", actor_id="MainAgent",
            updates={"working_memory": wm.model_dump(mode="json"), "error_message": "", **draft_updates},
            event_payload={"question": question, "draft_files": draft_files, "agent_metrics": metrics},
        )
        self.leased.discard(task_id)
        notifications.question(self.store, task, question)
        return {"task": task, "approval": None, "question": question, "agent_metrics": metrics}

    def _last_question(self, task_id: str) -> str:
        for ev in reversed(self.store.list_task_events(task_id, after_seq=0)):
            if ev["event_type"] == "STATE_WAITING_INPUT":
                return str((ev.get("payload") or {}).get("question") or "")
        return ""

    # ===== 先出方案再写代码 =====

    @staticmethod
    def _plan_failed(exc: BaseException) -> str:
        return f"写方案没有成功：{readable_error(exc)}（给任务发条消息，Agent 会重新写方案）"

    def _suspend_for_plan_review(
        self, task: dict[str, Any], doer_id: str, content: str, metrics: dict[str, Any],
        *, span_id: str, started_at: str, duration_ms: float,
    ) -> dict[str, Any]:
        """方案写好了：存下来，任务挂起等人看，和等审批补丁一样不占执行资源。"""
        task_id = task["task_id"]
        plan = plans.create(self.store, task, author_id=doer_id, content=content)
        updated = self.store.transition_task(
            task_id, "PLAN_REVIEW", actor_id="orchestrator",
            event_payload={"plan_id": plan["plan_id"], "plan_version": plan["version"], "worker_slot_released": True},
        )
        self.leased.discard(task_id)
        self.store.record_span(
            {
                "span_id": span_id,
                "trace_id": task["trace_id"],
                "task_id": task_id,
                "parent_span_id": None,
                "span_kind": "ORCHESTRATOR",
                "name": "Phase0_WritePlanAndSuspendForReview",
                "started_at": started_at,
                "ended_at": _now_iso(),
                "duration_ms": duration_ms,
                "tokens_used": int(metrics.get("total_tokens") or 0),
                "attributes": {"plan_id": plan["plan_id"], **metrics},
            }
        )
        plans.notify_submitted(self.store, updated, plan, role_of=self.member_roles(task["project_id"]))
        return {"task": updated, "approval": None, "plan": plan, "agent_metrics": metrics}

    async def decide_plan(
        self,
        plan_id: str,
        *,
        reviewer_id: str,
        decision: str,  # "APPROVED" | "CHANGES"
        comment: str = "",
        agent_config: AgentLoopConfig | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """审方案：同意后 Agent 接着写代码；要求修改则带着意见重写一版。"""
        plan = plans.get(self.store, plan_id)
        task = self.store.get_task(plan["task_id"]) if plan else None
        if not plan or not task:
            raise ValueError("方案不存在")
        if decision not in {"APPROVED", "CHANGES"}:
            raise ValueError(f"非法审批动作：{decision}")
        if self.store.is_project_archived(task["project_id"]):
            raise PermissionDeniedError("项目已归档，只能查看，不能再审批")
        role = self.store.get_member_role(task["project_id"], reviewer_id)
        role_of = self.member_roles(task["project_id"])
        allowed, reason = plans.can_review(plan, task, user_id=reviewer_id, role=role, role_of=role_of)
        if not allowed:
            raise PermissionDeniedError(reason, code="NOT_AN_APPROVER")
        comment = comment.strip()
        ok = decision == "APPROVED"
        if not ok and not comment:
            raise ValueError("请写清楚要改什么")
        doer = str(task.get("assignee_id") or task["creator_id"])
        if not has_permission(role_of.get(doer), "task:create"):
            raise ValueError("负责人已不在项目里或没有开发权限，请先把任务改派给别人")
        if plans.settle(
            self.store, plan, status=decision, reviewer_id=reviewer_id, comment=comment,
            task_status="RUNNING" if ok else "PLANNING", runner_id=self.runner_id,
            events=[("PLAN_APPROVED" if ok else "PLAN_CHANGES",
                     {"plan_id": plan_id, "plan_version": plan["version"], "comment": comment})],
        ) is None:
            raise OptimisticLockConflictError("这版方案已经有人处理过了，请刷新页面")
        task_id = task["task_id"]
        task = self.store.get_task(task_id) or task
        plans.notify_settled(self.store, task, status=decision, actor_id=reviewer_id, comment=comment)

        async def _continue() -> dict[str, Any]:
            self.active_runs.discard(task_id)
            self._refill_round(task)  # 写方案用掉的步数和 Token 不能挤占写代码这一轮
            return await self.execute_until_approval(
                task_id, agent_config=agent_config, revision_feedback=None if ok else [comment]
            )

        if not background:
            return await _continue()

        async def _guarded() -> None:
            try:
                await _continue()
            except Exception:  # noqa: BLE001 - 失败原因已经写进任务状态
                log.warning("方案有结论后继续运行失败：%s", task_id, exc_info=True)

        self.active_runs.add(task_id)  # 占位：后台协程启动前发来的消息按插话处理，不会再拉起一轮
        t = asyncio.create_task(_guarded())
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)
        return {"task": task, "plan": plans.get(self.store, plan_id)}

    def close_plan(self, task_id: str, *, user_id: str, reason: str) -> dict[str, Any]:
        """方案待审时关闭任务（不做了）：维护者操作，必须写原因。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        self._check_user_permission(task["project_id"], user_id, "patch:reject")
        reason = reason.strip()
        if not reason:
            raise ValueError("请写关闭原因")
        plan = next(reversed(plans.list_for(self.store, task_id)), None)
        if task["status"] != "PLAN_REVIEW" or not plan:
            raise ValueError("任务不在方案待审阶段，请刷新页面")
        msg = f"任务被 {user_id} 关闭：{reason}"
        if plans.settle(
            self.store, plan, status="CLOSED", reviewer_id=user_id, comment=reason, task_status="CANCELLED", error_message=msg,
            events=[("STATE_CANCELLED", {"from": "PLAN_REVIEW", "to": "CANCELLED", "closed_by": user_id, "comment": reason, "error": msg})],
        ) is None:
            raise OptimisticLockConflictError("这版方案已经有人处理过了，请刷新页面")
        task = self.store.get_task(task_id) or task
        plans.notify_settled(self.store, task, status="CLOSED", actor_id=user_id, comment=reason)
        acceptance.moved(self.store, task)
        return task

    def _draft_updates(
        self, task_id: str, session: TaskStatefulMCPSession | None, reason: str
    ) -> tuple[dict[str, Any], list[str]]:
        """把会话暂存区存成任务草稿（连同改动前的磁盘内容，供返工时三方合并）。没有暂存改动就不动。"""
        if session is None or not session.staged_files:
            return {}, []
        try:
            originals: dict[str, str | None] = {}
            for rel in session.staged_files:
                fp = session.worktree_root / rel
                originals[rel] = fp.read_text(encoding="utf-8") if fp.is_file() else None
            snapshot = dict((self.store.get_task(task_id) or {}).get("context_snapshot") or {})
            snapshot["draft"] = {
                "files": dict(session.staged_files),
                "original_files": originals,
                "reason": reason,
                "saved_at": _now_iso(),
            }
        except Exception:  # noqa: BLE001 - 存草稿失败不能盖住原来的失败原因
            return {}, []
        return {"context_snapshot": snapshot}, sorted(session.staged_files)

    @staticmethod
    def _draft_hint(draft_files: list[str]) -> str:
        if not draft_files:
            return ""
        return f"（已保存 {len(draft_files)} 个文件的未提交改动，给任务发消息让 Agent 返工即可接着做）"

    def _round_budget(self, project_id: str) -> int:
        proj = self.store.get_project(project_id) or {}
        return int(proj.get("task_token_budget") or ROUND_TOKEN_BUDGET)

    def _refill_round(self, task: dict[str, Any]) -> None:
        """每一轮都有自己的额度，防止前几轮用掉的量把这一轮卡死；项目每日总预算照常熔断。"""
        proj = self.store.get_project(task["project_id"]) or {}
        self.store.set_task_limits(
            task["task_id"],
            max_steps=int(task["steps_used"]) + int(proj.get("max_steps_per_task") or 20),
            token_budget=int(task["tokens_used"]) + self._round_budget(task["project_id"]),
        )

    def _had_feedback(self, task_id: str) -> bool:
        """真有人提过意见才算“来自审批意见”，不只听 Agent 自己说。"""
        return any(
            e["event_type"] == "USER_MESSAGE" and (e.get("payload") or {}).get("mode") in {"revise", "steer"}
            for e in self.store.list_task_events(task_id, after_seq=0)
        )

    def post_user_message(self, task_id: str, *, author_id: str, content: str) -> dict[str, Any]:
        """团队成员给任务发消息，按任务当前状态决定怎么处理：

        - steer：Agent 正在运行，下一次调用模型前读到这条消息并调整方向；
        - revise：补丁待审批或任务失败，作废待审批补丁，由调用方拉起返工运行（见 revise_with_feedback）；
          方案待审时等于要求修改方案，拉起后重写的是方案；
        - note：验收中等无法打断的阶段，只作为留言记录。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        role = self._check_user_permission(task["project_id"], author_id, "task:create")
        # 只有发起人、负责人和维护者以上可以指挥这个任务的 Agent，其他开发者只能看
        doer = str(task.get("assignee_id") or task["creator_id"])
        if author_id not in {task["creator_id"], doer} and not has_permission(role, "patch:approve"):
            raise PermissionDeniedError(
                "只有任务的发起人、负责人和维护者可以给这个任务的 Agent 下指令",
                code="TASK_OWNER_ONLY",
            )
        text = content.strip()
        if not text:
            raise ValueError("消息内容不能为空")
        status = task["status"]
        if status == "ASSIGNED":
            # 还没开始：记成补充说明，开始时连同任务目标一起交给 Agent，并告诉派活 / 干活的另一方
            event = self.store.append_task_event(
                task_id, event_type="USER_MESSAGE", actor_id=author_id, payload={"content": text, "mode": "brief"}
            )
            notifications.task_note(self.store, task, author_id=author_id, text=text)
            return {"event": event, "mode": "brief"}
        if not has_permission(self.member_roles(task["project_id"]).get(doer), "task:create"):
            raise ValueError("负责人已不在项目里或没有开发权限，请先把任务改派给别人")
        merge_info = json.loads(self.store.raw_merge_result(task_id) or "{}")
        if status == "SUCCEEDED" and not merge_info.get("merged") and (merge_info.get("has_conflicts") or merge_info.get("breaks_main")):
            if task_id in self.active_runs:  # 已经有人点了同步：这句话当插话，不能同时合两次
                event = self.store.append_task_event(
                    task_id, event_type="USER_MESSAGE", actor_id=author_id, payload={"content": text, "mode": "steer"}
                )
                return {"event": event, "mode": "steer"}
            # 验收通过但合并时和主干冲突（或合起来会弄坏测试）：同步主干，让 Agent 在原分支上解决冲突
            event = self.store.append_task_event(
                task_id, event_type="USER_MESSAGE", actor_id=author_id, payload={"content": text, "mode": "sync"}
            )
            return {"event": event, "mode": "sync"}
        if status in {"SUCCEEDED", "CANCELLED"}:
            raise ValueError("任务已结束，不能再追加指令；请基于当前主干新建任务")

        if status == "PLAN_REVIEW":
            plan = next(reversed(plans.list_for(self.store, task_id)), None)
            events = plan and plans.settle(
                self.store, plan, status="CHANGES", reviewer_id=author_id, comment=text,
                task_status="PLANNING", runner_id=self.runner_id,
                events=[("USER_MESSAGE", {"content": text, "mode": "revise"}),
                        ("PLAN_CHANGES", {"plan_id": plan["plan_id"], "plan_version": plan["version"]})],
            )
            if not events:
                raise ValueError("方案刚刚有人处理过了，请刷新页面再发")
            plans.notify_settled(self.store, task, status="CHANGES", actor_id=author_id, comment=text)
            return {"event": events[0], "mode": "revise"}

        running_here = task_id in self.active_runs or self.running_elsewhere(task)
        # 别人刚发了返工、正要开跑，状态还没来得及变：也当插话，不能再起一个 Agent
        about_to_run = task_id in self.active_runs and status in {"WAITING_APPROVAL", "FAILED", "WAITING_INPUT"}
        if about_to_run or (status in {"QUEUED", "PLANNING", "RUNNING"} and running_here):
            mode = "steer"
        elif status in {"WAITING_APPROVAL", "FAILED", "WAITING_INPUT"} or (status in {"QUEUED", "PLANNING", "RUNNING"} and not running_here):
            mode = "revise"
        else:
            mode = "note"

        event = self.store.append_task_event(
            task_id,
            event_type="USER_MESSAGE",
            actor_id=author_id,
            payload={"content": text, "mode": mode},
        )
        if mode == "revise":
            self._msg_cursor[task_id] = int(event["seq"])  # 从这条之后的留言都按插话送到 Agent
            self.store.supersede_pending_approvals(task_id, actor_id=author_id)
        return {"event": event, "mode": mode}

    async def revise_with_feedback(
        self,
        task_id: str,
        *,
        feedback: list[str],
        agent_config: AgentLoopConfig | None = None,
    ) -> dict[str, Any]:
        """按修改意见返工：在同一分支工作区上继续，给本轮补足步数与 Token 后重新运行 Agent。

        方案还没人同意的任务，重写的是方案，不会跳过方案去写代码。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        if task["status"] == "WAITING_INPUT" and (q := self._last_question(task_id)):
            feedback = [f"你上一轮停下来问：{q}\n团队的回答：{x}" for x in feedback]
        self._refill_round(task)
        return await self.execute_until_approval(
            task_id,
            use_live_llm=True,
            agent_config=agent_config,
            revision_feedback=feedback,
        )

    async def sync_with_main(self, task_id: str, *, note: str = "") -> dict[str, Any]:
        """把最新主干合进任务分支；有冲突时让 Agent 解决冲突，之后照常审批、验收、合并。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        proj = self.store.get_project(task["project_id"]) or {}
        target = str(proj.get("default_branch") or "main")
        broken = (json.loads(self.store.raw_merge_result(task_id) or "{}").get("breaks_main") or {}).get("failed_tests") or []
        events = self.store.list_task_events(task_id, after_seq=0)
        self._msg_cursor[task_id] = int(events[-1]["seq"]) if events else 0
        try:
            base = await asyncio.to_thread(self.worktrees.get_branch_head, task["project_id"], target)
            conflicts = await asyncio.to_thread(self.worktrees.merge_target_into_worktree, task["worktree_path"], base)
        except Exception as exc:
            self._msg_cursor.pop(task_id, None)
            self.store.append_task_event(task_id, event_type="SYNC_FAILED", actor_id="orchestrator", payload={"error": str(exc)[:300]})
            raise
        with self.store.session() as db:
            # 验收要和刚合进来的主干比，不能还拿开工时的旧主干；上次合并检查的结论也作废
            db.execute("UPDATE agent_tasks SET base_commit = ?, merge_result_json = '{}' WHERE task_id = ?", (base, task_id))
        self._synced.add(task_id)
        self._sync_conflicts[task_id] = set(conflicts)
        self.store.append_task_event(
            task_id, event_type="SYNCED_WITH_MAIN", actor_id="orchestrator",
            payload={"target_branch": target, "conflicting_files": conflicts},
        )
        if conflicts:
            head = (
                f"主干 {target} 有新提交，平台已把它合进本任务分支，以下文件有 git 冲突标记（<<<<<<< ======= >>>>>>>）："
                + "、".join(conflicts)
                + "。请逐个解决：两边的改动都要保留（主干的是别人已合并的功能），删掉全部冲突标记，然后跑全部测试。"
            )
        else:
            head = (
                f"主干 {target} 有新提交，平台已把它合进本任务分支，没有文本冲突。请跑全部测试，修复因主干变化导致的失败；"
                "如果测试全部通过、没有要改的，直接调用 submit_patch 说明即可。"
            )
            if broken:
                head += "合在一起后失败的用例：" + "、".join(broken[:20])
        return await self.revise_with_feedback(task_id, feedback=[head + (f"\n成员留言：{note}" if note else "")])

    def review_state(
        self,
        approval: dict[str, Any],
        task: dict[str, Any] | None = None,
        *,
        rules: list[dict[str, Any]] | None = None,
        role_of: dict[str, str] | None = None,
        votes: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """这版补丁按项目审批规则算出的审批进度（哪些规则生效、谁批了、还差几人）。

        列表页一次算很多版补丁时，可以把规则、成员角色、投票预先查好传进来。
        """
        project_id = approval["project_id"]
        if task is None:
            task = self.store.get_task(approval["task_id"]) or {}
        if role_of is None:
            role_of = self.member_roles(project_id)
        return approval_policy.evaluate(
            approval,
            task=task,
            rules=rules if rules is not None else self.store.list_approval_rules(project_id),
            votes=votes if votes is not None else self.store.list_approval_votes(approval["approval_id"]),
            role_of=role_of,
        )

    def _project_test_command(self, project_id: str) -> list[str]:
        proj = self.store.get_project(project_id) or {}
        repo = Path(proj["repo_path"]) if proj.get("repo_path") else None
        try:
            return test_commands.resolve(str(proj.get("test_command") or ""), repo)
        except ValueError:
            return list(test_commands.PYTEST)

    def member_roles(self, project_id: str) -> dict[str, str]:
        return {
            m["user_id"]: m["role"]
            for m in self.store.list_project_members(project_id)
            if not int(m.get("disabled") or 0)
        }

    async def decide_approval_and_resume(
        self,
        approval_id: str,
        *,
        reviewer_id: str,
        expected_version: int,
        decision: str,  # "APPROVED" | "REJECTED"
        comment: str = "",
        verification_command: list[str] | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """跨成员 CAS 乐观锁接力审批：批准后自动拉起恢复流程，在 Docker 热池执行增量基线差分验收。"""
        approval = self.store.get_patch_approval(approval_id)
        if not approval:
            raise ValueError(f"审批单不存在：{approval_id}")

        project_id = approval["project_id"]
        task_id = approval["task_id"]
        if decision not in {"APPROVED", "REJECTED"}:
            raise ValueError(f"非法审批动作：{decision}")
        # 页面上看到的版本已过期（已被处理、或返工生成了新版本），直接拒绝
        if approval.get("status") != "PENDING" or int(approval.get("version") or 0) != int(expected_version):
            raise OptimisticLockConflictError(
                f"补丁提案 {approval_id} 已被其他成员处理或版本不匹配 (expected_version={expected_version})"
            )

        task_row = self.store.get_task(task_id) or {}
        if self.store.is_project_archived(project_id):
            raise PermissionDeniedError("项目已归档，只能查看，不能再审批")
        role = self.store.get_member_role(project_id, reviewer_id)
        rules = self.store.list_approval_rules(project_id)
        allowed, reason = approval_policy.can_review(
            reviewer_id, role, approval, task_row, rules, role_of=self.member_roles(project_id)
        )
        if decision == "APPROVED" and not allowed:
            # 职责分离：干活的人不能批准自己的补丁，必须由其他人（包括派活给他的人）把关
            if reason.startswith("不能审批自己"):
                raise PermissionDeniedError(
                    "不能批准自己负责的任务，请让其他维护者审批",
                    code="SELF_APPROVAL_FORBIDDEN",
                )
            raise PermissionDeniedError(reason, code="NOT_AN_APPROVER")
        if decision == "REJECTED" and not allowed and not has_permission(role, "patch:reject"):
            raise PermissionDeniedError(reason, code="NOT_AN_APPROVER")

        if not self.store.record_approval_vote(
            approval_id, reviewer_id=reviewer_id, decision=decision, comment=comment
        ):
            raise ValueError("你已经审过这一版补丁")

        if decision == "APPROVED":
            review = self.review_state(approval, task_row)
            if not review["satisfied"]:
                # 多人审批：票数还不够，记一票后继续等待其他审批人
                self.store.append_task_event(
                    task_id,
                    event_type="PATCH_VOTE",
                    actor_id=reviewer_id,
                    payload={
                        "approval_id": approval_id,
                        "comment": comment,
                        "approved_count": review["approved_count"],
                    },
                )
                notifications.vote_cast(self.store, approval, task_row, reviewer_id=reviewer_id, review=review)
                return {
                    "task": task_row,
                    "approval": {**approval, "review": review},
                    "baseline_diff": None,
                    "waiting_for_more_approvals": True,
                }

        # 规则全部满足（或被驳回）：原子乐观锁 CAS 更新，并发提交时只有第一个生效
        decided_approval = self.store.decide_patch_approval_cas(
            approval_id,
            decision=decision,
            reviewer_id=reviewer_id,
            expected_version=int(approval["version"]),
            comment=comment,
        )
        decided_approval["review"] = self.review_state(decided_approval, task_row)
        notifications.decided(
            self.store, decided_approval, task_row, reviewer_id=reviewer_id, decision=decision, comment=comment
        )

        if decision == "REJECTED":
            cancelled_task = self.store.transition_task(
                task_id,
                "CANCELLED",
                actor_id=reviewer_id,
                updates={"error_message": f"任务被 {reviewer_id} 关闭：{comment}"},
                event_payload={"approval_id": approval_id, "comment": comment},
            )
            acceptance.moved(self.store, cancelled_task)
            return {"task": cancelled_task, "approval": decided_approval, "baseline_diff": None}

        # APPROVED：投递 Redis 恢复信号 -> 进入 RESUMING -> 写入任务独立 Worktree -> 进入 VERIFYING
        await self._push_redis_resume_signal(
            {"task_id": task_id, "approval_id": approval_id, "reviewer_id": reviewer_id}
        )
        self.claim(task_id)
        task = self.store.transition_task(
            task_id,
            "RESUMING",
            actor_id=reviewer_id,
            event_payload={"resumed_by": reviewer_id, "approval_id": approval_id},
        )

        if background:
            # 网页上点“批准”不必干等验收：立即返回（任务显示验收中），验收在后台跑，跑完照常发提醒
            t = asyncio.create_task(
                self._verify_guarded(task, task_id, project_id, approval_id, decided_approval, verification_command)
            )
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
            return {"task": task, "approval": decided_approval, "baseline_diff": None, "verifying": True}
        try:
            return await self._verify_after_approval(
                task, task_id, project_id, approval_id, decided_approval, verification_command
            )
        except Exception as exc:
            # 脚本 / 接口同步等验收：出错同样要把任务标成失败，不能一直停在“验收中”（服务不重启就没人接管）
            self._mark_verify_failed(task_id, approval_id, exc)
            raise
        finally:
            self.leased.discard(task_id)

    async def reverify(self, task_id: str, *, user_id: str, background: bool = True) -> dict[str, Any]:
        """不改代码、重跑一遍验收：验收环境出错（Docker 停了、超时）或怀疑用例不稳定时用。

        只对“上一次失败出在验收”的任务开放：已批准的那版补丁原样再落盘、再跑一遍基线对比。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        role = self._check_user_permission(task["project_id"], user_id, "task:create")
        if user_id not in {task["creator_id"], task.get("assignee_id")} and not has_permission(role, "patch:approve"):
            raise PermissionDeniedError("只有任务的发起人、负责人和维护者可以重跑验收", code="TASK_OWNER_ONLY")
        err = str(task.get("error_message") or "")
        latest = next(iter(self.store.list_patch_approvals(task_id=task_id)), None)
        if (
            task["status"] != "FAILED"
            or not err.startswith((VERIFY_FAILED_PREFIX, VERIFY_ERROR_PREFIX))
            or not latest
            or latest["status"] != "APPROVED"
        ):
            raise ValueError("只有验收失败的任务可以重跑验收；其他失败请给任务发消息让 Agent 返工")
        if task_id in self.active_runs or task_id in self.leased:
            raise ValueError("这个任务正在运行或验收中")
        self.claim(task_id)
        task = self.store.transition_task(
            task_id, "RESUMING", actor_id=user_id,
            event_payload={"reverify_by": user_id, "approval_id": latest["approval_id"]},
        )
        args = (task, task_id, task["project_id"], latest["approval_id"], latest, None)
        if background:
            t = asyncio.create_task(self._verify_guarded(*args))
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
            return {"task": task, "verifying": True}
        try:
            return await self._verify_after_approval(*args)
        except Exception as exc:
            self._mark_verify_failed(task_id, latest["approval_id"], exc)
            raise
        finally:
            self.leased.discard(task_id)

    def _mark_verify_failed(self, task_id: str, approval_id: str, exc: BaseException) -> None:
        log.exception("验收出错：%s", task_id)
        try:
            failed = self.store.transition_task(
                task_id, "FAILED", actor_id="sandbox_verifier",
                updates={"error_message": f"{VERIFY_ERROR_PREFIX}{str(exc)[:300]}"},
                event_payload={"error": str(exc)[:300]},
            )
            notifications.verified(self.store, failed, passed=False, approval_id=approval_id)
        except Exception:  # noqa: BLE001
            log.exception("标记验收失败时出错：%s", task_id)

    async def _verify_guarded(self, *args: Any) -> None:
        """后台验收：出了意外也要把任务标成失败并提醒，不能一直停在“验收中”。"""
        task_id = args[1]
        try:
            await self._verify_after_approval(*args)
        except Exception as exc:  # noqa: BLE001
            self._mark_verify_failed(task_id, args[3], exc)
        finally:
            self.leased.discard(task_id)

    async def _verify_after_approval(
        self,
        task: dict[str, Any],
        task_id: str,
        project_id: str,
        approval_id: str,
        decided_approval: dict[str, Any],
        verification_command: list[str] | None,
    ) -> dict[str, Any]:
        wt_root = Path(task["worktree_path"])
        writes = self._plan_patch_writes(wt_root, decided_approval)
        for target_fp, new_text in writes:
            if new_text is None:
                target_fp.unlink(missing_ok=True)
                continue
            target_fp.parent.mkdir(parents=True, exist_ok=True)
            target_fp.write_text(new_text, encoding="utf-8", newline="")
        # 最后一道关：审批人的 diff 里看不到没改过的冲突文件，绝不能把冲突标记一起提交进主干
        if left := await asyncio.to_thread(self.worktrees.unresolved_files, wt_root):
            raise RuntimeError("这些文件还留着和主干的冲突没解决：" + "、".join(left) + "。给任务发条消息，让 Agent 解决后再提交")

        self.store.transition_task(
            task_id,
            "VERIFYING",
            actor_id="sandbox_verifier",
            event_payload={"sandbox_mode": "docker_warm_pool"},
        )

        # 按项目设置（或自动判断）的测试命令验收；pytest 默认用 python -m pytest，会把仓库根目录放进导入路径
        verify_cmd = verification_command or test_commands.verify_command(self._project_test_command(project_id))
        verify_timeout = float(os.getenv("BITAGENT_VERIFY_TIMEOUT_SECONDS", "600"))
        ver_start_iso = _now_iso()
        ver_t0 = perf_counter()

        with tempfile.TemporaryDirectory(prefix="ba_base_") as base_tmp:
            base_dir = await asyncio.to_thread(  # git 导出放后台线程，不卡住其他请求
                self.worktrees.export_commit_snapshot,
                project_id,
                task["base_commit"],
                Path(base_tmp) / "baseline",
            )
            # 改动前、改动后各用一个容器同时跑；依赖不一样时各用各的环境
            box = self.sandbox_for(project_id)
            baseline_run, patched_run = await asyncio.gather(
                box.execute_in_warm_pool(base_dir, verify_cmd, timeout_s=verify_timeout),
                box.execute_in_warm_pool(wt_root, verify_cmd, timeout_s=verify_timeout),
            )

        diff_report = diagnose_incremental_baseline(
            command=verify_cmd,
            baseline_run=baseline_run.to_dict(),
            patched_run=patched_run.to_dict(),
        )

        self.store.record_span(
            {
                "trace_id": task["trace_id"],
                "task_id": task_id,
                "parent_span_id": f"sp_orch_{task_id}",
                "span_kind": "SANDBOX_VERIFICATION",
                "name": "WarmPoolIncrementalBaselineVerify",
                "status": "OK" if diff_report.verdict in {"PASSED", "PASSED_WITH_PRE_EXISTING"} else "ERROR",
                "started_at": ver_start_iso,
                "ended_at": _now_iso(),
                "duration_ms": (perf_counter() - ver_t0) * 1000.0,
                "attributes": {
                    "verdict": diff_report.verdict,
                    "warm_lease_ms": patched_run.lease_acquire_ms,
                    "fixed_failures": diff_report.fixed_failures,
                    "pre_existing_failures": diff_report.pre_existing_failures,
                    "new_regressions": diff_report.new_regressions,
                },
            }
        )

        self.store.append_task_event(
            task_id,
            event_type="INCREMENTAL_VERIFICATION_REPORT",
            actor_id="sandbox_verifier",
            payload=diff_report.to_dict(),
        )

        if diff_report.verdict in {"PASSED", "PASSED_WITH_PRE_EXISTING"}:
            commit_sha = await asyncio.to_thread(
                self.worktrees.commit_all_in_worktree,
                wt_root,
                author_name=task.get("assignee_id") or task["creator_id"],
                message=commit_message(task, decided_approval),
            )
            # AI 总结的经验先观察，第二个任务又碰到才请维护者审核
            mem_cand = (task.get("context_snapshot") or {}).get("extracted_memory_candidate") or {}
            if mem_cand.get("title") and mem_cand.get("content"):
                self.store.record_lesson(
                    project_id=project_id,
                    author_id=task.get("assignee_id") or task["creator_id"],
                    task_id=task_id,
                    title=str(mem_cand["title"]),
                    content=str(mem_cand["content"]),
                    from_feedback=bool(mem_cand.get("from_feedback")) and self._had_feedback(task_id),
                )

            final_task = self.store.transition_task(
                task_id,
                "SUCCEEDED",
                actor_id="orchestrator",
                updates={"baseline_diff": diff_report.to_dict()},
                event_payload={"branch_commit": commit_sha, "verdict": diff_report.verdict},
            )
        else:
            # 检测到本轮引入新回归破损：自动回滚工作区改动并标记 FAILED
            self._restore_original_files(wt_root, decided_approval["original_files"])
            if diff_report.new_regressions:
                why = f"{VERIFY_FAILED_PREFIX}新增失败：{', '.join(diff_report.new_regressions)}"
            elif diff_report.verdict == "EXECUTION_ERROR":
                why = f"{VERIFY_FAILED_PREFIX}测试没能跑完（{diff_report.legacy_summary_note or '退出码非 0'}）"
            else:
                why = f"{VERIFY_FAILED_PREFIX}改动后测试退出码 {diff_report.patched_exit_code}，改动前是 {diff_report.baseline_exit_code}"
            final_task = self.store.transition_task(
                task_id,
                "FAILED",
                actor_id="sandbox_verifier",
                updates={
                    "baseline_diff": diff_report.to_dict(),
                    "error_message": why,
                },
                event_payload={"new_regressions": diff_report.new_regressions},
            )

        notifications.verified(
            self.store,
            final_task,
            passed=final_task["status"] == "SUCCEEDED",
            approval_id=approval_id,
        )
        return {
            "task": final_task,
            "approval": decided_approval,
            "baseline_diff": diff_report.to_dict(),
            "sandbox_metrics": {
                "baseline_warm_run": baseline_run.to_dict(),
                "patched_warm_run": patched_run.to_dict(),
            },
        }

    @staticmethod
    def _plan_patch_writes(wt_root: Path, approval: dict[str, Any]) -> list[tuple[Path, str | None]]:
        """算出补丁落盘要写的内容（先全部算完再写，中途发现冲突不会留下写了一半的工作区）。

        补丁存的是整个文件。磁盘若在出补丁之后变了，整文件写回会抹掉别人的改动，
        所以磁盘和出补丁时不一样就只叠加本补丁的改动；叠不上就拒绝落盘。
        """
        originals = approval.get("original_files") or {}
        writes: list[tuple[Path, str | None]] = []  # None 表示删除
        conflicts: list[str] = []
        for rel_path, new_text in approval["patched_files"].items():
            target_fp = (wt_root / rel_path).resolve()
            if not target_fp.is_relative_to(wt_root.resolve()):
                raise PermissionError(f"补丁路径越界：{rel_path}")
            cur = target_fp.read_text(encoding="utf-8") if target_fp.is_file() else None
            base = originals.get(rel_path)
            if cur == base or cur == new_text:
                writes.append((target_fp, new_text))
                continue
            if new_text is None:
                conflicts.append(rel_path)  # 要删的文件后来又被别人改过
                continue
            merged, clean = merge_three_way(base or "", cur or "", new_text)
            if not clean:
                conflicts.append(rel_path)
            else:
                writes.append((target_fp, merged))
        if conflicts:
            raise RuntimeError(
                "出补丁之后工作区里这些文件又被改过，和补丁冲突，没有落盘："
                + "、".join(conflicts)
                + "。请给任务发消息让 Agent 基于最新内容返工。"
            )
        return writes

    def _restore_original_files(
        self, wt_root: Path, original_files: dict[str, str | None]
    ) -> None:
        for rel_path, old_text in original_files.items():
            fp = (wt_root / rel_path).resolve()
            if not fp.is_relative_to(wt_root.resolve()):
                continue
            if old_text is None:
                if fp.exists():
                    fp.unlink()
            else:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(old_text, encoding="utf-8", newline="")

    def rollback_task_patch(
        self,
        task_id: str,
        *,
        operator_id: str,
    ) -> dict[str, Any]:
        """一键回滚某任务本轮已写入工作区的补丁改动。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError("任务不存在")
        self._check_user_permission(task["project_id"], operator_id, "patch:reject")
        approvals = self.store.list_patch_approvals(task_id=task_id)
        if approvals and task.get("worktree_path"):
            wt_root = Path(task["worktree_path"])
            if wt_root.exists():
                self._restore_original_files(wt_root, approvals[0]["original_files"])
        self.store.append_task_event(
            task_id,
            event_type="PATCH_ROLLED_BACK",
            actor_id=operator_id,
            payload={"operator_id": operator_id},
        )
        return self.store.get_task(task_id)  # type: ignore[return-value]

    def push_task_to_source(self, task_id: str, *, user_id: str) -> dict[str, Any]:
        """把已合并任务的提交推到原仓库的新分支 bitagent/<任务号>（项目是导入已有仓库建的才行）。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        project_id = task["project_id"]
        self._check_user_permission(project_id, user_id, "branch:merge")
        merged = json.loads(self.store.raw_merge_result(task_id) or "{}")
        commit = str(merged.get("merged_commit") or "")
        if not merged.get("merged") or not commit:
            raise ValueError("先合并到主干，才能推回原仓库")
        if merged.get("reverted"):
            raise ValueError("这次合并已经撤回，不能再推到原仓库")
        proj = self.store.get_project(project_id) or {}
        source = str(proj.get("source_repo") or "")
        if not source:
            raise ValueError("这个项目不是导入已有仓库建的，没有原仓库可推")
        branch = f"bitagent/{task_id}"
        self.worktrees.push_to_source(
            project_id, source=source, branch=branch, commit=commit,
            access_token=self.store.get_project_source_token(project_id),
        )
        self.store.record_project_audit(
            project_id, actor_id=user_id, action="push_to_source", target=branch, detail={"commit": commit}
        )
        return {"branch": branch, "commit": commit, "source": source}

    def check_mergeable(
        self, task_id: str, *, merger_id: str, target_branch: str | None = None
    ) -> tuple[dict[str, Any], str]:
        """现在能不能合并这个任务；能就返回 (任务, 目标分支)，不能就说明原因。"""
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在：{task_id}")
        role = self._check_user_permission(task["project_id"], merger_id, "branch:merge")
        if task["status"] != "SUCCEEDED":
            raise ValueError("只有验收通过的任务才能合并")
        proj = self.store.get_project(task["project_id"]) or {}
        freeze = str(proj.get("merge_freeze") or "")
        if freeze and role != "owner":
            raise ValueError(f"项目封版中，暂时不能合并：{freeze}。紧急修复请找项目所有者合并")
        prev = json.loads(self.store.raw_merge_result(task_id) or "{}")
        branch = str(target_branch or proj.get("default_branch") or "main")
        if prev.get("merging"):
            prev = self._recover_merge(task, branch, prev)
        if prev.get("merged"):
            raise ValueError("这个任务已经合并过了")
        return task, branch

    async def run_reserved(self, task_id: str, run: Any, **kw: Any) -> Any:
        """调用方已经把任务放进 active_runs 占位：占位一直保留到真正开跑，中间不留空档让别人再起一个 Agent。"""
        self._reserved.add(task_id)
        try:
            return await run(task_id, **kw)
        finally:
            self._reserved.discard(task_id)
            self.active_runs.discard(task_id)

    MERGING_STALE_SECONDS = 600

    def _recover_merge(self, task: dict[str, Any], target: str, prev: dict[str, Any]) -> dict[str, Any]:
        """合并到一半进程被杀，会一直显示“有人正在合并”。过了时限就看分支到底进没进主干：进了补记录，没进就放开。"""
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(str(prev.get("at") or task.get("updated_at")))).total_seconds()
        except ValueError:
            age = self.MERGING_STALE_SECONDS + 1
        if age < self.MERGING_STALE_SECONDS:
            raise ValueError("有人正在合并这个任务，请稍后刷新")
        tid, pid = task["task_id"], task["project_id"]
        landed = self.worktrees.branch_landed(pid, task_id=tid, target_branch=target)
        now = {"merged": True, "target_branch": target, "source_branch": f"agent/{tid}", "recovered": True,
               "merged_commit": self.worktrees.get_branch_head(pid, target), "message": "合并时服务中断，已核对并补上记录"} if landed else {}
        with self.store.session() as db:
            db.execute(
                "UPDATE agent_tasks SET merge_result_json = ?, updated_at = ? WHERE task_id = ? AND merge_result_json = ?",
                (json.dumps(now, ensure_ascii=False), _now_iso(), tid, json.dumps(prev)),
            )
        return now

    def merge_verified_task(
        self,
        task_id: str,
        *,
        merger_id: str,
        target_branch: str | None = None,
        expected_head: str | None = None,
    ) -> dict[str, Any]:
        """由 Maintainer / Owner 将验收通过的任务独立分支三方预检并合入目标分支。

        网页走 merge_guard.merge_checked：主干变过时先把两边合起来跑测试，再带着 expected_head 调这里。"""
        task, branch_target = self.check_mergeable(task_id, merger_id=merger_id, target_branch=target_branch)
        project_id = task["project_id"]
        observed = self.store.raw_merge_result(task_id)
        if not self.store.claim_merge(task_id, observed):
            raise ValueError("有人正在合并这个任务，请稍后刷新")
        try:
            report = self.worktrees.merge_task_branch_to_target(
                project_id,
                task_id=task_id,
                target_branch=branch_target,
                merger_id=merger_id,
                expected_head=expected_head,
            )
        except Exception:
            with self.store.session() as db:  # 合并失败：放开合并权，允许重试
                db.execute("UPDATE agent_tasks SET merge_result_json = ? WHERE task_id = ?", (observed, task_id))
            raise
        rep_dict = report.to_dict()
        with self.store.session() as db:
            db.execute(
                "UPDATE agent_tasks SET merge_result_json = ?, updated_at = ? WHERE task_id = ?",
                (json.dumps(rep_dict, ensure_ascii=False), _now_iso(), task_id),
            )

        self.store.append_task_event(
            task_id,
            event_type="BRANCH_MERGED" if report.merged else "MERGE_CONFLICT_DETECTED",
            actor_id=merger_id,
            payload=rep_dict,
        )
        if report.merged:
            merged_task = self.store.get_task(task_id) or task
            for after in (task_links.notify_unblocked, bugs.on_merged, acceptance.moved):
                try:
                    after(self.store, merged_task)
                except Exception:  # noqa: BLE001 - 合并已经完成，后续动作各自失败各自记日志
                    log.exception("合并后的后续处理失败：%s %s", after.__name__, task_id)
        return {"task": self.store.get_task(task_id), "merge_report": rep_dict}

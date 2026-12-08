"""BitAgent Cloud 多人协同研发平台 HTTP + SSE + Streamable MCP 服务。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from bit_agent.cloud.db import (
    BudgetCircuitOpenError,
    CloudStore,
    InvalidTaskStateTransitionError,
    OptimisticLockConflictError,
)
from bit_agent.cloud.mcp_gateway import RiskGateDeniedError
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator
from bit_agent.cloud.paths import PROJECT_ROOT, load_cloud_env
from bit_agent.cloud.rbac import (
    PermissionDeniedError,
    ProjectRole,
    issue_scoped_identity_token,
    require_permission,
)
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.worktree import GitWorktreeManager

load_cloud_env()


class CreateProjectBody(BaseModel):
    project_id: str = Field(min_length=2, max_length=64)
    name: str = Field(min_length=2, max_length=120)
    owner_id: str = "carol_owner"
    daily_token_budget: int = Field(default=250_000, ge=500)
    max_steps_per_task: int = Field(default=20, ge=2, le=100)
    seed_files: dict[str, str] | None = None


class AddMemberBody(BaseModel):
    actor_id: str
    user_id: str
    username: str
    display_name: str
    role: ProjectRole


class CreateTaskBody(BaseModel):
    project_id: str
    creator_id: str
    title: str = Field(min_length=2, max_length=160)
    goal: str = Field(min_length=4, max_length=4000)
    auto_run_phase1: bool = True
    use_live_llm: bool = True
    offline_patch_override: dict[str, str] | None = None


class DecideApprovalBody(BaseModel):
    reviewer_id: str
    expected_version: int = Field(ge=1)
    decision: str = Field(pattern="^(APPROVED|REJECTED)$")
    comment: str = ""


class MergeTaskBody(BaseModel):
    merger_id: str
    target_branch: str | None = None


class PublicMCPCallBody(BaseModel):
    target_project_id: str
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    task_id: str = ""


class IssueTokenBody(BaseModel):
    user_id: str
    project_id: str
    ttl_seconds: int = Field(default=300, ge=5, le=3600)


class CreateMemoryBody(BaseModel):
    project_id: str
    author_id: str
    tier: str = Field(default="task", pattern="^(personal|task|project_shared)$")
    module_tag: str = "general"
    title: str = Field(min_length=2, max_length=160)
    content: str = Field(min_length=4, max_length=3000)


class ReviewMemoryBody(BaseModel):
    reviewer_id: str
    expected_version: int = Field(ge=1)
    action: str = Field(pattern="^(approve|reject)$")
    module_tag: str | None = None


class RollbackMemoryBody(BaseModel):
    operator_id: str
    to_version: int = Field(ge=1)


def _read_bench_json(filename: str) -> dict[str, Any] | None:
    p = PROJECT_ROOT / "benchmarks" / "results" / filename
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def create_cloud_app(
    *,
    database_url: str | None = None,
    workspace_root: str | Path | None = None,
    warm_pool_size: int = 3,
    auto_start_sandbox_pool: bool = True,
) -> FastAPI:
    store = CloudStore(database_url=database_url)
    worktrees = GitWorktreeManager(workspace_root=workspace_root)
    sandbox_pool = SandboxPoolManager(pool_size=warm_pool_size, pool_namespace="api")
    orchestrator = CloudAgentOrchestrator(
        store=store,
        worktree_manager=worktrees,
        sandbox_pool=sandbox_pool,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if auto_start_sandbox_pool and warm_pool_size > 0:
            try:
                await sandbox_pool.start()
            except Exception:
                pass
        yield
        await sandbox_pool.close()

    app = FastAPI(
        title="BitAgent Cloud — Collaborative R&D Agent Platform",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "bitagent-cloud",
            "database_engine": "postgresql" if store.is_postgres else "sqlite",
            "sandbox_pool": sandbox_pool.status_snapshot(),
        }

    @app.get("/api/v1/overview")
    def platform_overview(
        project_id: str = Query(default="proj_commerce_core"),
        viewer_id: str = Query(default="bob_maintainer"),
    ) -> dict[str, Any]:
        proj = store.get_project(project_id)
        tasks = store.list_tasks(project_id=project_id if proj else None)
        approvals = store.list_patch_approvals(project_id=project_id if proj else None)
        memories = store.list_memories(project_id, viewer_id=viewer_id) if proj else []
        audits = store.list_security_audits(project_id=project_id if proj else None, limit=30)
        members = store.list_project_members(project_id) if proj else []
        return {
            "project": proj,
            "members": members,
            "tasks": tasks,
            "approvals": approvals,
            "memories": memories,
            "security_audits": audits,
            "sandbox_pool": sandbox_pool.status_snapshot(),
            "active_worktrees": worktrees.list_active_worktrees(project_id) if proj else [],
            "benchmarks": {
                "phase1_worktree_handoff": _read_bench_json("phase1_worktree_handoff_bench.json"),
                "phase2_sandbox_pool": _read_bench_json("phase2_sandbox_pool_bench.json"),
                "phase3_e2e_workflow": _read_bench_json("phase3_e2e_agent_workflow.json"),
            },
        }

    # ===== 项目与四级 RBAC 成员管理 =====

    @app.post("/api/v1/projects")
    def create_project(body: CreateProjectBody) -> dict[str, Any]:
        repo_path, head_sha = worktrees.init_or_register_project_repo(
            body.project_id, seed_files=body.seed_files
        )
        store.upsert_user(body.owner_id, body.owner_id, body.owner_id)
        proj = store.upsert_project(
            project_id=body.project_id,
            name=body.name,
            repo_path=str(repo_path),
            daily_token_budget=body.daily_token_budget,
            max_steps_per_task=body.max_steps_per_task,
        )
        store.set_project_member(body.project_id, body.owner_id, "owner")
        return {"project": proj, "head_commit": head_sha}

    @app.post("/api/v1/projects/{project_id}/members")
    def upsert_member(project_id: str, body: AddMemberBody) -> dict[str, Any]:
        try:
            actor_role = store.get_member_role(project_id, body.actor_id)
            require_permission(
                actor_role, "project:manage_members", user_id=body.actor_id, project_id=project_id
            )
            store.upsert_user(body.user_id, body.username, body.display_name)
            store.set_project_member(project_id, body.user_id, body.role)
            return {"members": store.list_project_members(project_id)}
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    # ===== 任务创建、SSE 单调游标回放、跨人接力审批与三方合并 =====

    @app.post("/api/v1/tasks")
    async def create_and_run_task(body: CreateTaskBody) -> dict[str, Any]:
        try:
            task = orchestrator.submit_task(
                project_id=body.project_id,
                creator_id=body.creator_id,
                title=body.title,
                goal=body.goal,
            )
            if body.auto_run_phase1:
                res = await orchestrator.execute_until_approval(
                    task["task_id"],
                    use_live_llm=body.use_live_llm,
                    offline_patch_override=body.offline_patch_override,
                )
                return res
            return {"task": task, "approval": None}
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except BudgetCircuitOpenError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/tasks/{task_id}")
    def get_task_detail(task_id: str, viewer_id: str = Query(default="bob_maintainer")) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        role = store.get_member_role(task["project_id"], viewer_id)
        try:
            require_permission(role, "task:read", user_id=viewer_id, project_id=task["project_id"])
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "task": task,
            "events": store.list_task_events(task_id, after_seq=0),
            "approvals": store.list_patch_approvals(task_id=task_id),
            "spans": store.list_spans(task_id),
        }

    @app.get("/api/v1/tasks/{task_id}/events")
    def list_task_events_cursor(
        task_id: str,
        after_seq: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        events = store.list_task_events(task_id, after_seq=after_seq)
        last_seq = events[-1]["seq"] if events else after_seq
        return {"task_id": task_id, "after_seq": after_seq, "last_seq": last_seq, "events": events}

    @app.get("/api/v1/tasks/{task_id}/stream")
    async def stream_task_events_sse(
        task_id: str,
        after_seq: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        """按 `(task_id, seq)` 游标推送 SSE 事件流，支持前端断线重连零丢失续传。"""

        async def _event_gen():
            cursor = after_seq
            for _ in range(20):
                batch = store.list_task_events(task_id, after_seq=cursor)
                for ev in batch:
                    cursor = int(ev["seq"])
                    yield f"id: {cursor}\nevent: {ev['event_type']}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                t = store.get_task(task_id)
                if not t or t["status"] in {"WAITING_APPROVAL", "SUCCEEDED", "FAILED", "CANCELLED"}:
                    break
                await asyncio.sleep(0.25)

        return StreamingResponse(_event_gen(), media_type="text/event-stream")

    @app.post("/api/v1/approvals/{approval_id}/decide")
    async def decide_approval(approval_id: str, body: DecideApprovalBody) -> dict[str, Any]:
        try:
            return await orchestrator.decide_approval_and_resume(
                approval_id,
                reviewer_id=body.reviewer_id,
                expected_version=body.expected_version,
                decision=body.decision,
                comment=body.comment,
            )
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (InvalidTaskStateTransitionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/{task_id}/rollback")
    def rollback_task(task_id: str, operator_id: str = Query(default="bob_maintainer")) -> dict[str, Any]:
        try:
            return {"task": orchestrator.rollback_task_patch(task_id, operator_id=operator_id)}
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/{task_id}/merge")
    def merge_task(task_id: str, body: MergeTaskBody) -> dict[str, Any]:
        try:
            return orchestrator.merge_verified_task(
                task_id,
                merger_id=body.merger_id,
                target_branch=body.target_branch,
            )
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ===== 公共无状态 Streamable HTTP MCP 网关 =====

    @app.post("/api/v1/auth/mcp-token")
    def issue_mcp_token(body: IssueTokenBody) -> dict[str, Any]:
        role = store.get_member_role(body.project_id, body.user_id)
        if not role:
            raise HTTPException(status_code=403, detail="非项目成员禁止签发作用域令牌")
        tok = issue_scoped_identity_token(
            user_id=body.user_id,
            project_id=body.project_id,
            role=role,  # type: ignore[arg-type]
            ttl_seconds=body.ttl_seconds,
        )
        return {"identity_token": tok, "project_id": body.project_id, "role": role}

    @app.post("/mcp/public")
    def call_public_mcp(
        body: PublicMCPCallBody,
        x_mcp_identity_token: str = Header(default="", alias="X-MCP-Identity-Token"),
    ) -> dict[str, Any]:
        try:
            return orchestrator.public_mcp.call_tool(
                identity_token=x_mcp_identity_token,
                target_project_id=body.target_project_id,
                tool_name=body.tool_name,
                arguments=body.arguments,
                task_id=body.task_id,
            )
        except (PermissionDeniedError, RiskGateDeniedError) as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    # ===== 三层团队记忆治理（CAS 审批与一键回滚） =====

    @app.post("/api/v1/memories")
    def create_memory_item(body: CreateMemoryBody) -> dict[str, Any]:
        try:
            role = store.get_member_role(body.project_id, body.author_id)
            require_permission(
                role, "memory:create_draft", user_id=body.author_id, project_id=body.project_id
            )
            return store.create_memory(body.model_dump())
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/v1/memories/{memory_id}/review")
    def review_memory_item(memory_id: str, body: ReviewMemoryBody) -> dict[str, Any]:
        mem = store.get_memory(memory_id)
        if not mem:
            raise HTTPException(status_code=404, detail="记忆不存在")
        try:
            role = store.get_member_role(mem["project_id"], body.reviewer_id)
            require_permission(
                role,
                "memory:approve_shared",
                user_id=body.reviewer_id,
                project_id=mem["project_id"],
            )
            return store.review_memory_cas(
                memory_id,
                action=body.action,
                reviewer_id=body.reviewer_id,
                expected_version=body.expected_version,
                module_tag=body.module_tag,
            )
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/memories/{memory_id}/rollback")
    def rollback_memory_item(memory_id: str, body: RollbackMemoryBody) -> dict[str, Any]:
        mem = store.get_memory(memory_id)
        if not mem:
            raise HTTPException(status_code=404, detail="记忆不存在")
        try:
            role = store.get_member_role(mem["project_id"], body.operator_id)
            require_permission(
                role,
                "memory:rollback_shared",
                user_id=body.operator_id,
                project_id=mem["project_id"],
            )
            return store.rollback_memory(
                memory_id, to_version=body.to_version, operator_id=body.operator_id
            )
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app

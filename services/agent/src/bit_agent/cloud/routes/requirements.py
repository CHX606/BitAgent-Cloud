"""需求：提交、评审讨论、AI 拆任务、确认后派发。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints

from bit_agent.cloud import acceptance, nudges, requirements as rq
from bit_agent.cloud.db import BudgetCircuitOpenError, OptimisticLockConflictError
from bit_agent.cloud.http_schemas import DueOn, RowNumber, _forbidden
from bit_agent.cloud.rbac import PermissionDeniedError, has_permission


def _str(lo: int, hi: int) -> Any:
    """先去掉首尾空白再量长度：只打空格不算写了内容。"""
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=lo, max_length=hi)]


Title = _str(2, 160)
Body = _str(4, 10_000)
Comment = _str(1, 4000)
Reason = _str(2, 500)


class RequirementBody(BaseModel):
    title: Title
    body: Body
    priority: int = Field(default=2, ge=0, le=3)
    due_on: DueOn = ""


class VersionBody(BaseModel):
    # 页面上看到的版本：期间被别人改过就拒绝，不会盖掉别人的修改，也不会派出没看过的内容
    expected_version: RowNumber


class EditRequirementBody(RequirementBody, VersionBody):
    pass


class RejectRequirementBody(VersionBody):
    reason: Reason


class AcceptBody(VersionBody):
    note: str = Field(default="", max_length=500)


class SendBackBody(VersionBody):
    reason: _str(4, 2000)
    assignee_id: str = Field(default="", max_length=100)


class CommentBody(BaseModel):
    body: Comment


class PlanItemBody(BaseModel):
    key: str = Field(max_length=40)
    # 具体字数由 rq.clean_items 检查，这样能说清是第几个任务
    title: str = Field(max_length=20_000)
    goal: str = Field(max_length=20_000)
    assignee_id: str = Field(default="", max_length=100)
    priority: int = Field(default=2, ge=0, le=3)
    due_on: DueOn = ""
    depends_on: list[str] = Field(default_factory=list, max_length=20)
    plan_first: bool = False
    reason: str = Field(default="", max_length=500)


class PlanBody(VersionBody):
    items: list[PlanItemBody] = Field(max_length=100)


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    require_project = c.require_project
    store = c.store

    background: set[asyncio.Task[Any]] = set()

    def member(project_id: str, user: dict[str, Any], *, write: bool = False) -> str:
        """项目成员都能提需求和评论，只读成员也行，所以按“能看”检查；归档要另外挡。"""
        role = require_project(project_id, user, "project:read")
        if write and store.is_project_archived(project_id):
            raise HTTPException(status_code=403, detail="项目已归档，只能查看，不能再改动")
        return role

    def find(requirement_id: str) -> dict[str, Any]:
        req = rq.get_requirement(store, requirement_id)
        if not req:
            raise HTTPException(status_code=404, detail="需求不存在")
        return req

    def lead(requirement_id: str, user: dict[str, Any]) -> dict[str, Any]:
        """拆解、派发、不做：维护者及以上。"""
        req = find(requirement_id)
        require_project(req["project_id"], user, "task:assign")
        return req

    def run(fn: Callable[..., Any], *args: Any, **kw: Any) -> dict[str, Any]:
        try:
            return {"requirement": fn(store, *args, **kw)}
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/projects/{project_id}/requirements")
    def list_requirements(project_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        member(project_id, user)
        return {"requirements": rq.list_requirements(store, project_id)}

    @app.post("/api/v1/projects/{project_id}/requirements")
    def create_requirement(
        project_id: str, body: RequirementBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        member(project_id, user, write=True)
        return run(rq.create_requirement, project_id=project_id, author_id=user["user_id"], **body.model_dump())

    @app.get("/api/v1/requirements/{requirement_id}")
    def get_requirement(requirement_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        req = find(requirement_id)
        member(req["project_id"], user)
        return {"requirement": req}

    @app.patch("/api/v1/requirements/{requirement_id}")
    def edit_requirement(
        requirement_id: str, body: EditRequirementBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        req = find(requirement_id)
        role = member(req["project_id"], user, write=True)
        is_author = req["author_id"] == user["user_id"]
        if not is_author and not has_permission(role, "task:assign"):
            raise HTTPException(status_code=403, detail="只有提出的人和维护者可以改需求")
        if req["status"] == "REJECTED" and not is_author:
            raise HTTPException(status_code=403, detail="已标为不做的需求，要由提出的人修改后重新提交")
        if req["status"] == "DISPATCHED":
            raise HTTPException(status_code=409, detail="需求已经派发，不能再改；有新想法请另提一个需求")
        data = body.model_dump()
        return run(rq.update_requirement, req, version=data.pop("expected_version"), **data)

    @app.post("/api/v1/requirements/{requirement_id}/comments")
    def comment_requirement(
        requirement_id: str, body: CommentBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        req = find(requirement_id)
        member(req["project_id"], user, write=True)
        return run(rq.add_comment, req, author_id=user["user_id"], body=body.body)

    @app.post("/api/v1/requirements/{requirement_id}/reject")
    def reject_requirement(
        requirement_id: str, body: RejectRequirementBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        req = lead(requirement_id, user)
        return run(rq.reject, req, actor_id=user["user_id"], version=body.expected_version, reason=body.reason)

    def acceptor(requirement_id: str, user: dict[str, Any]) -> dict[str, Any]:
        """验收：提需求的人（产品经理可能只有只读权限），或维护者。"""
        req = find(requirement_id)
        role = member(req["project_id"], user, write=True)
        if not acceptance.can_accept(req, user_id=user["user_id"], role=role):
            raise HTTPException(status_code=403, detail="只有提需求的人和维护者可以验收")
        return req

    @app.post("/api/v1/requirements/{requirement_id}/accept")
    def accept_requirement(
        requirement_id: str, body: AcceptBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        def go(st: Any) -> dict[str, Any]:
            acceptance.accept(st, req, actor_id=user["user_id"], version=body.expected_version, note=body.note.strip())
            return find(requirement_id)

        req = acceptor(requirement_id, user)
        return run(go)

    @app.post("/api/v1/requirements/{requirement_id}/send-back")
    def send_back_requirement(
        requirement_id: str, body: SendBackBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        def go(st: Any) -> dict[str, Any]:
            acceptance.send_back(st, c.orchestrator, req, actor_id=user["user_id"], version=body.expected_version,
                                 reason=body.reason, assignee_id=body.assignee_id)
            return find(requirement_id)

        req = acceptor(requirement_id, user)
        return run(go)

    @app.post("/api/v1/requirements/{requirement_id}/nudge")
    def nudge_requirement(requirement_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        req = find(requirement_id)
        member(req["project_id"], user, write=True)
        try:
            return {"nudged": nudges.requirement(store, req, user_id=user["user_id"])}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/requirements/{requirement_id}/plan")
    async def plan_requirement(requirement_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """让 AI 拆任务：立即返回，后台跑，结果和失败原因都写回需求。"""

        def begin() -> int:
            return rq.begin_breakdown(store, lead(requirement_id, user), actor_id=user["user_id"])

        try:
            token = await asyncio.to_thread(begin)
        except BudgetCircuitOpenError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        task = asyncio.create_task(
            rq.run_breakdown(store, c.worktrees, requirement_id, token=token, actor_id=user["user_id"])
        )
        background.add(task)  # 留一份引用，免得还没跑完就被回收
        task.add_done_callback(background.discard)
        return {"requirement": await asyncio.to_thread(find, requirement_id)}

    @app.put("/api/v1/requirements/{requirement_id}/plan")
    def save_plan(
        requirement_id: str, body: PlanBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        req = lead(requirement_id, user)
        return run(rq.save_items, req, actor_id=user["user_id"], version=body.expected_version,
                   items=[i.model_dump() for i in body.items])

    @app.post("/api/v1/requirements/{requirement_id}/dispatch")
    def dispatch_requirement(
        requirement_id: str, body: VersionBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        req = lead(requirement_id, user)
        try:
            return run(rq.dispatch, c.orchestrator, req, actor_id=user["user_id"], version=body.expected_version)
        except HTTPException:
            raise
        except Exception as exc:
            # 具体原因和有没有撤不回来的任务，都已经写进需求的 error
            detail = rq.get_requirement(store, requirement_id) or {}
            raise HTTPException(status_code=500, detail=detail.get("error") or "派发没成功，请重试") from exc

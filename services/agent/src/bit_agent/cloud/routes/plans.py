"""技术方案：查看、同意、要求修改、关闭任务。"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from bit_agent.cloud import plans
from bit_agent.cloud.db import OptimisticLockConflictError
from bit_agent.cloud.http_schemas import _forbidden
from bit_agent.cloud.rbac import PermissionDeniedError


class DecidePlanBody(BaseModel):
    decision: str = Field(pattern="^(APPROVED|CHANGES)$")
    comment: str = Field(default="", max_length=4000)


class ClosePlanBody(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    orchestrator = c.orchestrator
    sec = c.sec
    store = c.store

    @app.get("/api/v1/tasks/{task_id}/plans")
    def list_plans(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """全部版本（从旧到新），以及当前登录的人能不能审最新一版。"""
        task = c.task_for(task_id, user)
        items = plans.list_for(store, task_id)
        viewer = plans.viewer_state(
            store, task, items[-1] if items else None, user_id=user["user_id"],
            role_of=orchestrator.member_roles(task["project_id"]),
        )
        return {"plans": items, "viewer": viewer}

    @app.post("/api/v1/plans/{plan_id}/decide")
    async def decide_plan(
        plan_id: str, body: DecidePlanBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        """审方案：同意后 Agent 在后台开始写代码，要求修改则重写一版。"""
        plan = plans.get(store, plan_id)
        if not plan:
            raise HTTPException(status_code=404, detail="方案不存在")
        pid = plan["project_id"]
        c.require_project(pid, user, "task:read")
        try:
            out = await orchestrator.decide_plan(
                plan_id, reviewer_id=user["user_id"], decision=body.decision, comment=body.comment, background=True
            )
        except PermissionDeniedError as exc:
            sec(request, "plan_decide", outcome="denied", user=user, project_id=pid, target=plan["task_id"],
                detail={"decision": body.decision, "reason": str(exc)[:200]})
            raise _forbidden(exc) from exc
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "plan_decide", user=user, project_id=pid, target=plan["task_id"], detail={"decision": body.decision})
        return out

    @app.post("/api/v1/tasks/{task_id}/plan/close")
    def close_task_at_plan(
        task_id: str, body: ClosePlanBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        """方案待审时关闭任务。"""
        pid = c.task_for(task_id, user)["project_id"]
        try:
            task = orchestrator.close_plan(task_id, user_id=user["user_id"], reason=body.reason)
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "plan_decide", user=user, project_id=pid, target=task_id, detail={"decision": "CLOSED"})
        return {"task": task}

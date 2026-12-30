"""逐行评审意见，以及合并后撤回。"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from bit_agent.cloud import review
from bit_agent.cloud.http_schemas import RowNumber
from bit_agent.cloud.revert import RevertBlocked, revert_merged_task


class LineCommentBody(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    line: RowNumber
    side: Literal["new", "old"] = "new"
    body: str = Field(min_length=1, max_length=1000)


class ResolveCommentBody(BaseModel):
    resolved: bool


class RevertBody(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    force: bool = False


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    require_project = c.require_project
    sec = c.sec
    store = c.store
    task_for = c.task_for

    # ===== 逐行评审意见 =====

    def _writable(task_id: str, user: dict[str, Any]) -> dict[str, Any]:
        """能在这个任务上写意见、标记已解决的人；归档项目、只读成员都不行。"""
        task = store.get_task(task_id) or {}
        role = require_project(str(task.get("project_id") or ""), user, "task:create")
        if not review.can_comment(task, user["user_id"], role):
            raise HTTPException(status_code=403, detail="只有维护者、任务的发起人和负责人可以写评审意见")
        return task

    def _comment(comment_id: str, user: dict[str, Any]) -> dict[str, Any]:
        item = review.get_comment(store, comment_id)
        if not item:
            raise HTTPException(status_code=404, detail="这条意见不存在，可能已被删除")
        require_project(item["project_id"], user, "project:read")
        return item

    @app.get("/api/v1/tasks/{task_id}/review-comments")
    def list_review_comments(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        task = task_for(task_id, user)
        role = store.get_member_role(task["project_id"], user["user_id"])
        can_write = review.can_comment(task, user["user_id"], role) and not store.is_project_archived(task["project_id"])
        return {"items": review.list_comments(store, task_id), "can_write": can_write}

    @app.post("/api/v1/approvals/{approval_id}/comments")
    def add_review_comment(
        approval_id: str, body: LineCommentBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        approval = store.get_patch_approval(approval_id)
        if not approval:
            raise HTTPException(status_code=404, detail="补丁不存在")
        _writable(approval["task_id"], user)
        try:
            return review.add_comment(
                store, approval, author_id=user["user_id"], path=body.path, line=body.line, side=body.side, body=body.body
            )
        except review.StaleApprovalError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/review-comments/{comment_id}/resolve")
    def resolve_review_comment(
        comment_id: str, body: ResolveCommentBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        _writable(_comment(comment_id, user)["task_id"], user)
        item = review.set_resolved(store, comment_id, user_id=user["user_id"], resolved=body.resolved)
        if not item:
            raise HTTPException(status_code=404, detail="这条意见不存在，可能已被删除")
        return item

    @app.delete("/api/v1/review-comments/{comment_id}")
    def delete_review_comment(comment_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        item = _comment(comment_id, user)
        require_project(item["project_id"], user, "task:create")
        if item["author_id"] != user["user_id"]:
            raise HTTPException(status_code=403, detail="只能删除自己写的意见")
        if not review.delete_comment(store, comment_id, user_id=user["user_id"]):
            raise HTTPException(status_code=400, detail="已解决的意见不能删除，先取消“已解决”")
        return {"deleted": comment_id}

    # ===== 合并后撤回 =====

    @app.post("/api/v1/tasks/{task_id}/revert")
    async def revert_task(
        task_id: str, body: RevertBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        """在主干上加一个反向提交，去掉这个任务的改动。

        没撤成时 409 的 detail 是 {code, message, ...}：conflict（files）、tests_failed（failed_tests、output）、
        tests_unavailable、already_reverted、busy；其中两种测试问题可以带 force=true 再来一次。"""
        task = task_for(task_id, user, "branch:merge")

        def _failed(why: str) -> None:
            sec(request, "task_revert", outcome="failed", user=user, project_id=task["project_id"], target=task_id,
                detail={"reason": why[:200]})

        try:
            out = await revert_merged_task(
                c.orchestrator, task, user_id=user["user_id"], reason=body.reason, force=body.force
            )
        except RevertBlocked as exc:
            _failed(str(exc))
            raise HTTPException(status_code=409, detail=exc.detail) from exc
        except (ValueError, RuntimeError) as exc:
            _failed(str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "task_revert", user=user, project_id=task["project_id"], target=task_id,
            detail={"force": body.force, "commit": out["reverted"]["commit"]})
        return out

"""团队规范（共享记忆）的提交、审核与回滚。"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException

from bit_agent.cloud.db import OptimisticLockConflictError
from bit_agent.cloud.http_schemas import CreateMemoryBody, ReviewMemoryBody, RollbackMemoryBody


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    require_project = c.require_project
    store = c.store

    # ===== 三层团队记忆治理（CAS 审批与一键回滚） =====

    @app.post("/api/v1/memories")
    def create_memory_item(body: CreateMemoryBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(body.project_id, user, "memory:create_draft")
        return store.create_memory({**body.model_dump(), "author_id": user["user_id"]})

    @app.post("/api/v1/memories/{memory_id}/review")
    def review_memory_item(
        memory_id: str, body: ReviewMemoryBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        mem = store.get_memory(memory_id)
        if not mem:
            raise HTTPException(status_code=404, detail="记忆不存在")
        require_project(mem["project_id"], user, "memory:approve_shared")
        # AI 总结的和事故底稿不是谁“自己写的”，谁都能审；项目里没有别的审核人时，自己写的也只能自己发布
        if body.action == "approve" and mem.get("origin") == "human" and mem.get("author_id") == user["user_id"] and any(
            m["user_id"] != user["user_id"] and m["role"] in {"owner", "maintainer"} and not m.get("disabled")
            for m in store.list_project_members(mem["project_id"])
        ):
            raise HTTPException(status_code=403, detail="不能发布自己提交的规范，请让其他维护者审核")
        try:
            return store.review_memory_cas(
                memory_id,
                action=body.action,
                reviewer_id=user["user_id"],
                expected_version=body.expected_version,
                module_tag=body.module_tag,
                title=body.title,
                content=body.content,
            )
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/v1/memories/{memory_id}/rollback")
    def rollback_memory_item(
        memory_id: str, body: RollbackMemoryBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        mem = store.get_memory(memory_id)
        if not mem:
            raise HTTPException(status_code=404, detail="记忆不存在")
        require_project(mem["project_id"], user, "memory:rollback_shared")
        try:
            return store.rollback_memory(memory_id, to_version=body.to_version, operator_id=user["user_id"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

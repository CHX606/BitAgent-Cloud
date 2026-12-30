"""进度总览：每个需求做到哪、卡在哪、谁手上有多少活。"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException

from bit_agent.cloud import nudges, progress


def register(app: Any, c: Any) -> None:
    @app.get("/api/v1/projects/{project_id}/progress")
    def project_progress(project_id: str, user: dict[str, Any] = Depends(c.current_user)) -> dict[str, Any]:
        c.require_project(project_id, user, "project:read")
        return progress.build(c.store, project_id)

    @app.post("/api/v1/tasks/{task_id}/nudge")
    def nudge(task_id: str, user: dict[str, Any] = Depends(c.current_user)) -> dict[str, Any]:
        """催一下这个任务现在卡住的人。"""
        task = c.task_for(task_id, user)
        if c.store.is_project_archived(task["project_id"]):
            raise HTTPException(status_code=403, detail="项目已归档，只能查看")
        try:
            return {"nudged": nudges.manual(c.store, task, user_id=user["user_id"])}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

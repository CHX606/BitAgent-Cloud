"""缺陷单：提缺陷、自动派回原负责人、验证关闭或重新打开。"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from bit_agent.cloud import bugs
from bit_agent.cloud.http_schemas import _forbidden
from bit_agent.cloud.rbac import PermissionDeniedError, has_permission


class _Body(BaseModel):
    # 前后空格先去掉再量长度，全是空格不算填了
    model_config = ConfigDict(str_strip_whitespace=True)


class OpenBugBody(_Body):
    title: str = Field(min_length=2, max_length=120)
    # 现象、复现步骤和期望结果
    detail: str = Field(min_length=4, max_length=2000)
    severity: str = Field(default="normal", pattern="^(blocker|major|normal|minor)$")


class VerifyBugBody(_Body):
    passed: bool
    note: str = Field(default="", max_length=800)


class BugNoteBody(_Body):
    note: str = Field(default="", max_length=800)


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    orchestrator = c.orchestrator
    require_project = c.require_project
    store = c.store

    def out(bug: dict[str, Any], user: dict[str, Any], role: str | None) -> dict[str, Any]:
        manage = has_permission(role, "patch:approve") or (
            bug["reporter_id"] == user["user_id"] and has_permission(role, "task:create")
        )
        return {**bug, "can_manage": manage}

    def change(bug_id: str, user: dict[str, Any], run: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """验证、重新派修、关闭共用：先按缺陷所属的项目查权限，再执行。"""
        bug = bugs.get_bug(store, bug_id)
        if not bug or not store.get_member_role(bug["project_id"], user["user_id"]):
            raise HTTPException(status_code=404, detail="缺陷不存在")
        role = require_project(bug["project_id"], user, "task:create")
        try:
            bugs.check_can_manage(bug, user_id=user["user_id"], role=role)
            return {"bug": out(run(), user, role)}
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except bugs.BugConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/projects/{project_id}/bugs")
    def list_project_bugs(
        project_id: str,
        status: str = Query(default="", pattern="^(OPEN|TO_VERIFY|CLOSED|UNCLOSED)?$"),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        role = require_project(project_id, user, "project:read")
        return {"bugs": [out(b, user, role) for b in bugs.list_bugs(store, project_id, status=status)]}

    @app.get("/api/v1/tasks/{task_id}/bugs")
    def list_task_bugs(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """这个任务上的缺陷；它本身是修复任务时，fix_for 是它要修的那个缺陷。"""
        task = c.task_for(task_id, user)
        role = store.get_member_role(task["project_id"], user["user_id"])
        fix_for = bugs.bug_fixed_by(store, task)
        return {
            "bugs": [out(b, user, role) for b in bugs.bugs_on_task(store, task)],
            "fix_for": out(fix_for, user, role) if fix_for else None,
        }

    @app.post("/api/v1/tasks/{task_id}/bugs")
    def open_task_bug(task_id: str, body: OpenBugBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        task = c.task_for(task_id, user, "task:create")
        role = store.get_member_role(task["project_id"], user["user_id"])
        try:
            bug = bugs.open_bug(orchestrator, task, reporter_id=user["user_id"], title=body.title, detail=body.detail,
                                severity=body.severity)
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except bugs.BugConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"bug": out(bug, user, role)}

    @app.post("/api/v1/bugs/{bug_id}/verify")
    def verify_bug(bug_id: str, body: VerifyBugBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return change(bug_id, user, lambda: bugs.verify(
            orchestrator, bug_id, user_id=user["user_id"], passed=body.passed, note=body.note))

    @app.post("/api/v1/bugs/{bug_id}/refix")
    def refix_bug(bug_id: str, body: BugNoteBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return change(bug_id, user, lambda: bugs.refix(orchestrator, bug_id, user_id=user["user_id"], note=body.note))

    @app.post("/api/v1/bugs/{bug_id}/close")
    def close_bug(bug_id: str, body: BugNoteBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return change(bug_id, user, lambda: bugs.close(orchestrator, bug_id, user_id=user["user_id"], note=body.note))

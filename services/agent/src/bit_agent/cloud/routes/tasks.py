"""任务：创建与运行、对话、事件流、审批、回滚、合并。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from bit_agent.cloud import merge_guard, notifications, task_links
from bit_agent.cloud import disclosure
from bit_agent.cloud.db import (
    BudgetCircuitOpenError,
    InvalidTaskStateTransitionError,
    OptimisticLockConflictError,
)
from bit_agent.cloud.http_schemas import (
    MAX_DB_INT,
    _forbidden,
    AssignTaskBody,
    CancelTaskBody,
    CreateTaskBody,
    DecideApprovalBody,
    MergeTaskBody,
    TaskMessageBody,
    TaskScheduleBody,
)
from bit_agent.cloud.rbac import PermissionDeniedError


def register(app: Any, c: Any) -> None:
    current_user = c.current_user
    orchestrator = c.orchestrator
    sec = c.sec
    store = c.store
    task_for = c.task_for
    with_review = c.with_review

    # ===== 任务创建、SSE 单调游标回放、跨人接力审批与三方合并 =====

    background_runs: set[asyncio.Task[Any]] = set()

    def _spawn(coro: Any) -> None:
        """后台运行 Agent；失败已由编排器写入任务状态与事件，这里只吞掉异常防止告警刷屏。"""

        async def _guard() -> None:
            try:
                await coro
            except Exception:
                pass

        t = asyncio.create_task(_guard())
        background_runs.add(t)
        t.add_done_callback(background_runs.discard)

    @app.post("/api/v1/tasks")
    async def create_and_run_task(
        body: CreateTaskBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        try:
            task = await asyncio.to_thread(  # 建分支工作区要跑 git，放后台线程
                orchestrator.submit_task,
                project_id=body.project_id,
                creator_id=user["user_id"],
                title=body.title,
                goal=body.goal,
                assignee_id=body.assignee_id.strip(),
                priority=body.priority,
                due_on=body.due_on,
                plan_first=body.plan_first,
                depends_on=body.depends_on,
            )
            if task["status"] == "ASSIGNED":  # 派给了别人，或前置任务没完成：等负责人点开始
                return {"task": task, "approval": None}
            if body.auto_run_phase1 and body.run_in_background:
                orchestrator.active_runs.add(task["task_id"])  # 占位，避免后台协程启动前流被判定为已停止

                async def _run() -> None:
                    await orchestrator.run_reserved(
                        task["task_id"], orchestrator.execute_until_approval,
                        use_live_llm=body.use_live_llm,
                        offline_patch_override=body.offline_patch_override,
                    )

                _spawn(_run())
                return {"task": task, "approval": None}
            if body.auto_run_phase1:
                return await orchestrator.execute_until_approval(
                    task["task_id"],
                    use_live_llm=body.use_live_llm,
                    offline_patch_override=body.offline_patch_override,
                )
            return {"task": task, "approval": None}
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except BudgetCircuitOpenError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/{task_id}/start")
    async def start_assigned(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """负责人开始派给自己的任务：建分支并在后台启动 Agent。"""
        try:
            task = await asyncio.to_thread(orchestrator.start_assigned_task, task_id, user_id=user["user_id"])
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except BudgetCircuitOpenError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        orchestrator.active_runs.add(task_id)

        async def _run() -> None:
            await orchestrator.run_reserved(task_id, orchestrator.execute_until_approval)

        _spawn(_run())
        return {"task": task}

    @app.post("/api/v1/tasks/{task_id}/assign")
    def assign_task(
        task_id: str, body: AssignTaskBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        try:
            task = orchestrator.assign_task(task_id, assignee_id=body.assignee_id.strip(), user_id=user["user_id"])
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "task_assign", user=user, project_id=task["project_id"], target=task_id,
            detail={"assignee_id": body.assignee_id})
        return {"task": task}

    @app.patch("/api/v1/tasks/{task_id}")
    def update_task_schedule(
        task_id: str, body: TaskScheduleBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        try:
            return {"task": orchestrator.update_schedule(
                task_id, user_id=user["user_id"], priority=body.priority, due_on=body.due_on, depends_on=body.depends_on
            )}
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/{task_id}/cancel")
    def cancel_assigned(
        task_id: str, body: CancelTaskBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        """撤回还没开始的任务，或关闭失败、在等回答的任务。"""
        try:
            return {"task": orchestrator.cancel_assigned_task(task_id, user_id=user["user_id"], reason=body.reason.strip())}
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except (InvalidTaskStateTransitionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/tasks/{task_id}")
    def get_task_detail(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        task = task_for(task_id, user)
        return {
            "task": {**task, "deps": task_links.deps_for(store, task["project_id"]).get(task_id, [])},
            "events": store.list_task_events(task_id, after_seq=0),
            "approvals": with_review(store.list_patch_approvals(task_id=task_id), user),
            "spans": store.list_spans(task_id),
        }

    @app.get("/api/v1/tasks/{task_id}/events")
    def list_task_events_cursor(
        task_id: str,
        after_seq: int = Query(default=0, ge=0, le=MAX_DB_INT),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        task_for(task_id, user)
        events = store.list_task_events(task_id, after_seq=after_seq)
        last_seq = events[-1]["seq"] if events else after_seq
        return {"task_id": task_id, "after_seq": after_seq, "last_seq": last_seq, "events": events}

    @app.post("/api/v1/tasks/{task_id}/messages")
    async def post_task_message(
        task_id: str, body: TaskMessageBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        """给任务发消息：运行中即时插话；待审批或失败时作废旧补丁并按意见返工。"""
        try:
            res = orchestrator.post_user_message(task_id, author_id=user["user_id"], content=body.content)
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if res["mode"] in {"revise", "sync"}:
            orchestrator.active_runs.add(task_id)
            sync = res["mode"] == "sync"

            async def _run() -> None:
                if sync:
                    await orchestrator.run_reserved(task_id, orchestrator.sync_with_main, note=body.content.strip())
                else:
                    await orchestrator.run_reserved(task_id, orchestrator.revise_with_feedback, feedback=[body.content.strip()])

            _spawn(_run())
        return {**res, "task": store.get_task(task_id)}

    resting_statuses = {"WAITING_INPUT", "ASSIGNED", "PLAN_REVIEW", "WAITING_APPROVAL", "SUCCEEDED", "FAILED", "CANCELLED"}

    @app.get("/api/v1/tasks/{task_id}/disclosure")
    def task_disclosure(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """这个任务把哪些文件的内容、多少终端输出发给了哪个模型。"""
        task = c.task_for(task_id, user)
        proj = store.get_project(task["project_id"]) or {}
        return {**disclosure.summary(store.list_task_events(task_id, after_seq=0)),
                "private_paths": disclosure.parse_patterns(str(proj.get("private_paths") or ""))}

    @app.get("/api/v1/tasks/{task_id}/stream")
    async def stream_task_events_sse(
        task_id: str,
        after_seq: int = Query(default=0, ge=0, le=MAX_DB_INT),
        last_event_id: str = Header(default="", alias="Last-Event-ID"),
        user: dict[str, Any] = Depends(current_user),
    ) -> StreamingResponse:
        """按 `(task_id, seq)` 游标推送 SSE 事件流，支持断线重连续传（Last-Event-ID）。

        Agent 停下（待审批 / 结束）且本进程没有它的后台运行时发送 `end` 事件并关闭连接。
        """
        task_for(task_id, user)
        cursor0 = min(int(last_event_id), MAX_DB_INT) if last_event_id.isdecimal() and len(last_event_id) < 20 else after_seq

        async def _event_gen():
            cursor = cursor0
            idle_ticks = 0
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30 * 60
            while loop.time() < deadline:
                batch = await asyncio.to_thread(store.list_task_events, task_id, after_seq=cursor)
                for ev in batch:
                    cursor = int(ev["seq"])
                    yield f"id: {cursor}\nevent: task_event\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                t = await asyncio.to_thread(store.get_task, task_id)
                if not t:
                    break
                if t["status"] in resting_statuses and task_id not in orchestrator.active_runs:
                    yield f"event: end\ndata: {json.dumps({'status': t['status']})}\n\n"
                    return
                idle_ticks = 0 if batch else idle_ticks + 1
                if idle_ticks and idle_ticks % 40 == 0:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.25)
            yield "event: end\ndata: {}\n\n"

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/v1/approvals/{approval_id}/decide")
    async def decide_approval(
        approval_id: str, body: DecideApprovalBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        appr = store.get_patch_approval(approval_id)
        pid = str((appr or {}).get("project_id", ""))
        try:
            out = await orchestrator.decide_approval_and_resume(
                approval_id,
                reviewer_id=user["user_id"],
                expected_version=body.expected_version,
                decision=body.decision,
                comment=body.comment,
                background=body.background,
            )
        except PermissionDeniedError as exc:
            sec(request, "approval_decide", outcome="denied", user=user, project_id=pid, target=approval_id,
                detail={"decision": body.decision, "reason": str(exc)[:200]})
            raise _forbidden(exc) from exc
        except OptimisticLockConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (InvalidTaskStateTransitionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "approval_decide", user=user, project_id=pid, target=approval_id,
            detail={"decision": body.decision, "task_id": str((out.get("task") or {}).get("task_id", ""))})
        return out

    @app.post("/api/v1/tasks/{task_id}/reverify")
    async def reverify_task(task_id: str, request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """验收失败后不改代码重跑验收（验收环境出错、用例不稳定时用）。"""
        pid = str((store.get_task(task_id) or {}).get("project_id", ""))
        try:
            out = await orchestrator.reverify(task_id, user_id=user["user_id"])
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except (InvalidTaskStateTransitionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "task_reverify", user=user, project_id=pid, target=task_id, detail={})
        return out

    @app.post("/api/v1/tasks/{task_id}/rollback")
    def rollback_task(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        try:
            return {"task": orchestrator.rollback_task_patch(task_id, operator_id=user["user_id"])}
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/v1/tasks/{task_id}/push-to-source")
    def push_task_to_source(task_id: str, request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        pid = str((store.get_task(task_id) or {}).get("project_id", ""))
        try:
            out = orchestrator.push_task_to_source(task_id, user_id=user["user_id"])
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        except ValueError as exc:
            sec(request, "task_push", outcome="failed", user=user, project_id=pid, target=task_id,
                detail={"reason": str(exc)[:200]})
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "task_push", user=user, project_id=pid, target=task_id, detail={"branch": out["branch"]})
        return out

    @app.post("/api/v1/tasks/{task_id}/merge")
    async def merge_task(
        task_id: str, body: MergeTaskBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        pid = str((store.get_task(task_id) or {}).get("project_id", ""))
        try:
            out = await merge_guard.merge_checked(
                orchestrator,
                task_id,
                merger_id=user["user_id"],
                target_branch=body.target_branch,
                force=body.force,
            )
        except PermissionDeniedError as exc:
            sec(request, "task_merge", outcome="denied", user=user, project_id=pid, target=task_id,
                detail={"reason": str(exc)[:200]})
            raise _forbidden(exc) from exc
        except ValueError as exc:
            sec(request, "task_merge", outcome="failed", user=user, project_id=pid, target=task_id,
                detail={"reason": str(exc)[:200]})
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        sec(request, "task_merge", user=user, project_id=pid, target=task_id,
            outcome="ok" if out["merge_report"].get("merged") else "failed",
            detail={"branch": body.target_branch, "force": body.force, "reason": str(out["merge_report"].get("message") or "")[:200]})
        if not out["merge_report"].get("merged"):
            return out  # 没合进去：不发“已合并”的提醒
        t = store.get_task(task_id) or {}
        # 页面合并时不指定分支，就是项目的主干
        branch = body.target_branch or str((store.get_project(pid) or {}).get("default_branch") or "main")
        if t:
            try:
                notifications.merged(store, t, merger_id=user["user_id"], target_branch=branch)
            except Exception:  # noqa: BLE001 - 提醒失败不影响合并结果
                pass
        notifications.group(
            store, pid, "merged", title=f"已合并进 {branch}：{t.get('title') or task_id}",
            body=f"由 {user.get('display_name') or user['user_id']} 合并", task_id=task_id,
        )
        return out

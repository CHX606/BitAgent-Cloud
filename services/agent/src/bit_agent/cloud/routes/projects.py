"""项目：概览、新建、设置、成员、审批规则、群提醒、操作记录。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Query, Request

from bit_agent.cloud import acceptance, approval_policy, bugs, example_project, notifications, task_links, webhooks as wh
from bit_agent.cloud.http_schemas import (
    _read_bench_json,
    AddMemberBody,
    ApprovalRuleBody,
    ChangeRoleBody,
    CreateProjectBody,
    ProjectSettingsBody,
    WebhookBody,
    WebhookPatchBody,
)
from bit_agent.cloud.rbac import PermissionDeniedError, has_permission
from bit_agent.cloud.sso import SSO_ONLY_MARK
from bit_agent.cloud.disclosure import model_info
from bit_agent.cloud.project_env import detect_setup
from bit_agent.cloud.test_commands import detect_test_command, parse_command


# 列表里用不到、又可能很大的任务字段：概览不带（任务详情接口仍然完整返回）
_HEAVY_TASK_FIELDS = ("working_memory", "context_snapshot")


def _light_task(t: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in t.items() if k not in _HEAVY_TASK_FIELDS}


def _mine(task: dict[str, Any], approvals: list[dict[str, Any]], user_id: str, role: str) -> bool:
    """任务页只列和我有关的：我发起、我负责、正等我审（或我审过、还没了结）的。

    所有者也一样，不然他的任务页就是全组的流水账；要看全组，去“进度”页按人看。"""
    if user_id in {task.get("creator_id"), task.get("assignee_id"), task.get("started_by")}:
        return True
    if task.get("status") == "PLAN_REVIEW" and has_permission(role, "patch:approve"):
        return True  # 方案等人审
    if task.get("status") in {"SUCCEEDED", "CANCELLED"}:
        return False  # 别人的任务，审完就不留在我这里了
    for a in approvals:
        viewer = (a.get("review") or {}).get("viewer") or {}
        if viewer.get("vote") or a.get("reviewer_id") == user_id or (a["status"] == "PENDING" and viewer.get("can_review")):
            return True
    return False


def register(app: Any, c: Any) -> None:
    auth = c.auth
    current_user = c.current_user
    dispatcher = c.dispatcher
    project_or_404 = c.project_or_404
    require_project = c.require_project
    sandbox_pool = c.sandbox_pool
    sec = c.sec
    sso = c.sso
    store = c.store
    with_review = c.with_review
    worktrees = c.worktrees

    # ===== 项目设置（所有者） =====

    @app.patch("/api/v1/projects/{project_id}/settings")
    def update_project_settings(
        project_id: str, body: ProjectSettingsBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_budget")
        before = project_or_404(project_id)
        if body.test_command is not None:
            try:
                parse_command(body.test_command)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            body.test_command = body.test_command.strip()
        if body.private_paths is not None:
            body.private_paths = "\n".join(x.strip() for x in body.private_paths.splitlines() if x.strip())
        if body.setup_command is not None:
            body.setup_command = body.setup_command.replace("\r\n", "\n").strip()
            c.orchestrator.envs and c.orchestrator.envs.forget_failures()
        fields = {k: v for k, v in body.model_dump().items() if v is not None and v != (before.get(k) or "" if k == "test_command" else before.get(k))}
        if fields:
            store.update_project_settings(project_id, **fields)
            store.record_project_audit(
                project_id, actor_id=user["user_id"], action="project_settings", target=project_id,
                detail={k: {"from": before.get(k), "to": v} for k, v in fields.items()},
            )
        return {"project": store.get_project(project_id)}

    @app.get("/api/v1/projects/{project_id}/test-command")
    def project_test_command(project_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """现在实际会用的测试命令，以及没填时自动判断出来的是什么。"""
        member_or_404(project_id, user["user_id"])
        proj = project_or_404(project_id)
        detected = detect_test_command(Path(proj["repo_path"]))
        configured = str(proj.get("test_command") or "")
        return {"configured": configured, "detected": " ".join(detected),
                "effective": configured or " ".join(detected), "setup_detected": detect_setup(Path(proj["repo_path"]))}

    # ===== 群提醒（项目所有者） =====

    def hook_events(events: list[str]) -> list[str]:
        bad = [e for e in events if e not in wh.EVENT_LABELS]
        if bad:
            raise HTTPException(status_code=400, detail=f"不认识的事件：{'、'.join(bad)}")
        return sorted(set(events or wh.DEFAULT_EVENTS))

    def hooks_out(project_id: str) -> dict[str, Any]:
        return {
            "items": [wh.hook_out(h) for h in store.list_webhooks(project_id)],
            "kinds": [{"kind": k, "label": v} for k, v in wh.KINDS.items()],
            "events": [{"event": k, "label": v} for k, v in wh.EVENT_LABELS.items()],
            "default_events": wh.DEFAULT_EVENTS,
        }

    @app.get("/api/v1/projects/{project_id}/webhooks")
    def list_project_webhooks(project_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(project_id, user, "project:audit_read")
        return hooks_out(project_id)

    @app.post("/api/v1/projects/{project_id}/webhooks")
    def add_project_webhook(
        project_id: str, body: WebhookBody, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        if len(store.list_webhooks(project_id)) >= 10:
            raise HTTPException(status_code=400, detail="一个项目最多配 10 个群机器人")
        try:
            url = wh.validate_url(body.kind, body.url)
        except wh.WebhookError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        h = store.create_webhook(
            project_id=project_id, kind=body.kind, name=body.name.strip(), url=url, secret=body.secret.strip(),
            events=hook_events(body.events), created_by=user["user_id"],
        )
        store.record_project_audit(
            project_id, actor_id=user["user_id"], action="webhook_add", target=body.name.strip(),
            detail={"kind": body.kind, "url": wh.mask_url(url)},
        )
        sec(request, "webhook_add", user=user, project_id=project_id, target=h["webhook_id"],
            detail={"kind": body.kind, "url": wh.mask_url(url)})
        return hooks_out(project_id)

    def hook_or_404(project_id: str, webhook_id: str) -> dict[str, Any]:
        h = store.get_webhook(webhook_id)
        if not h or h["project_id"] != project_id:
            raise HTTPException(status_code=404, detail="群机器人不存在")
        return h

    @app.patch("/api/v1/projects/{project_id}/webhooks/{webhook_id}")
    def update_project_webhook(
        project_id: str, webhook_id: str, body: WebhookPatchBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        hook_or_404(project_id, webhook_id)
        store.update_webhook(
            project_id, webhook_id, enabled=body.enabled,
            events=hook_events(body.events) if body.events is not None else None,
        )
        return hooks_out(project_id)

    @app.delete("/api/v1/projects/{project_id}/webhooks/{webhook_id}")
    def delete_project_webhook(
        project_id: str, webhook_id: str, request: Request, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        h = hook_or_404(project_id, webhook_id)
        store.delete_webhook(project_id, webhook_id)
        store.record_project_audit(project_id, actor_id=user["user_id"], action="webhook_remove", target=h["name"])
        sec(request, "webhook_remove", user=user, project_id=project_id, target=webhook_id)
        return hooks_out(project_id)

    @app.post("/api/v1/projects/{project_id}/webhooks/{webhook_id}/test")
    def test_project_webhook(
        project_id: str, webhook_id: str, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        h = hook_or_404(project_id, webhook_id)
        left = store.hit_rate_limit(f"webhook-test:{webhook_id}", 10)
        if left:
            raise HTTPException(status_code=429, detail=f"请 {left} 秒后再试")
        try:
            dispatcher.send(h, {"event": "test", "project_id": project_id,
                                "title": f"BitAgent 测试消息：{project_name(project_id)}",
                                "body": "能看到这条，说明这个群可以收到项目提醒。"})
        except wh.WebhookError as exc:
            store.set_webhook_result(webhook_id, ok=False, error=str(exc))
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        store.set_webhook_result(webhook_id, ok=True)
        return hooks_out(project_id)

    # ===== 概览 =====

    @app.get("/api/v1/overview")
    def platform_overview(
        project_id: str = Query(default="proj_commerce_core"),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        proj = store.get_project(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail="项目不存在")
        role = require_project(project_id, user, "project:read")
        tasks, tasks_total = store.list_tasks_for_overview(project_id, user_id=user["user_id"])
        approvals = with_review(
            store.list_approvals_for_tasks([t["task_id"] for t in tasks]), user,
            tasks={t["task_id"]: t for t in tasks}, light=True,
        )
        deps = task_links.deps_for(store, project_id)
        by_task: dict[str, list[dict[str, Any]]] = {}
        for a in approvals:
            by_task.setdefault(a["task_id"], []).append(a)
        return {
            "project": proj,
            "me": {**user, "role": role},
            "members": store.list_project_members(project_id),
            "tasks": [
                {**_light_task(t), "mine": _mine(t, by_task.get(t["task_id"], []), user["user_id"], role),
                 "deps": deps.get(t["task_id"], [])}
                for t in tasks
            ],
            # 已结束的任务只带最近一部分；更早的从提醒、链接或任务编号打开（详情接口不受限）
            "tasks_total": tasks_total,
            "approvals": approvals,
            # 我提的缺陷修好了、等我验证：对应的修复任务
            "to_verify": [
                b["fix_task_id"] for b in bugs.list_bugs(store, project_id, status="TO_VERIFY") if b["reporter_id"] == user["user_id"]
            ],
            # 等我验收的需求
            "to_accept": [
                r["requirement_id"] for r in acceptance.waiting(store, project_id) if user["user_id"] in acceptance.acceptors(store, r)
            ],
            "approval_rules": store.list_approval_rules(project_id),
            "memories": store.memories_view(project_id, viewer_id=user["user_id"]),
            "security_audits": store.list_security_audits(project_id=project_id, limit=30),
            "sandbox_pool": sandbox_pool.status_snapshot(),
            "model": model_info(),
            "active_worktrees": worktrees.list_active_worktrees(project_id),
            "benchmarks": {
                "phase1_worktree_handoff": _read_bench_json("phase1_worktree_handoff_bench.json"),
                "phase2_sandbox_pool": _read_bench_json("phase2_sandbox_pool_bench.json"),
                "phase3_e2e_workflow": _read_bench_json("phase3_e2e_agent_workflow.json"),
            },
        }

    # ===== 项目与四级 RBAC 成员管理 =====

    @app.post("/api/v1/projects")
    def create_project(body: CreateProjectBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if not int(user.get("is_admin") or 0):
            raise HTTPException(status_code=403, detail="只有平台管理员可以新建项目")
        if store.get_project(body.project_id):
            raise HTTPException(status_code=409, detail="项目已存在")
        try:
            repo_path, head_sha = worktrees.init_or_register_project_repo(
                body.project_id,
                seed_files=body.seed_files,
                source_repo_to_clone=body.source_repo.strip() or None,
                access_token=body.repo_token.strip(),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        proj = store.upsert_project(
            project_id=body.project_id,
            name=body.name,
            repo_path=str(repo_path),
            daily_token_budget=body.daily_token_budget,
            max_steps_per_task=body.max_steps_per_task,
        )
        store.set_project_member(body.project_id, user["user_id"], "owner")
        if body.source_repo.strip():
            # 记下原仓库，合并后可以把改动推回去（令牌另外存，不进 projects 表）
            store.update_project_settings(body.project_id, source_repo=body.source_repo.strip())
            store.set_project_source_token(body.project_id, body.repo_token.strip())
            proj = store.get_project(body.project_id) or proj
        return {"project": proj, "head_commit": head_sha}

    @app.post("/api/v1/projects/example")
    def create_example_project(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """练手项目：手上没有仓库地址的人，点一下就能看 AI 干活。"""
        if not int(user.get("is_admin") or 0):
            raise HTTPException(status_code=403, detail="只有平台管理员可以新建项目")
        project_id = next(p for n in range(1, 1000) if not store.get_project(p := "example" if n == 1 else f"example-{n}"))
        repo_path, _ = worktrees.init_or_register_project_repo(project_id, seed_files=example_project.FILES)
        proj = store.upsert_project(project_id=project_id, name=example_project.NAME, repo_path=str(repo_path))
        store.set_project_member(project_id, user["user_id"], "owner")
        return {"project": proj, "first_task": example_project.FIRST_TASK}

    ROLE_CN = {"owner": "所有者", "maintainer": "维护者", "developer": "开发者", "viewer": "只读成员"}

    def member_or_404(project_id: str, user_id: str) -> str:
        role = store.get_member_role(project_id, user_id)
        if not role:
            raise HTTPException(status_code=404, detail="不是项目成员")
        return role

    def rules_naming(project_id: str, user_id: str) -> list[str]:
        return [r["pattern"] for r in store.list_approval_rules(project_id) if user_id in r["approver_ids"]]

    def project_name(project_id: str) -> str:
        return str((store.get_project(project_id) or {}).get("name") or project_id)

    @app.post("/api/v1/projects/{project_id}/members")
    def add_member(
        project_id: str, body: AddMemberBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        user_id = body.user_id or body.username
        if store.get_member_role(project_id, user_id):
            raise HTTPException(status_code=409, detail="已经是项目成员，要改角色请在成员列表里修改")
        existing = store.get_user(user_id) or store.get_user_by_username(body.username)
        if existing:
            # 账号是全平台共用的：不能借加成员改别人的名字或密码
            if body.initial_password:
                raise HTTPException(status_code=400, detail="这个账号已经存在，不能在这里设置密码")
            user_id = existing["user_id"]
        else:
            if not body.initial_password and not sso:
                raise HTTPException(status_code=400, detail="新账号需要设置初始密码")
            store.upsert_user(user_id, body.username, body.display_name or body.username)
            if body.initial_password:
                auth.set_password(user_id, body.initial_password)
            else:
                # 公司账号：不设本地密码，第一次统一登录时按账号名自动绑定
                store.set_password_hash(user_id, SSO_ONLY_MARK)
        store.set_project_member(project_id, user_id, body.role)
        store.record_project_audit(
            project_id, actor_id=user["user_id"], action="member_add", target=user_id,
            detail={"role": body.role, "new_account": not existing},
        )
        notifications.membership_changed(
            store, project_id, user_id, actor_id=user["user_id"],
            title=f"你被加入项目 {project_name(project_id)}，角色是{ROLE_CN[body.role]}",
        )
        return {"members": store.list_project_members(project_id)}

    @app.patch("/api/v1/projects/{project_id}/members/{member_id}")
    def change_member_role(
        project_id: str, member_id: str, body: ChangeRoleBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        if member_id == user["user_id"]:
            raise HTTPException(status_code=400, detail="不能修改自己的角色，请让其他所有者操作")
        old = member_or_404(project_id, member_id)
        if old == body.role:
            return {"members": store.list_project_members(project_id)}
        if body.role == "viewer" and (named := rules_naming(project_id, member_id)):
            raise HTTPException(
                status_code=400,
                detail=f"该成员是审批规则 {'、'.join(named)} 的审批人，只读成员不能审批，请先调整规则",
            )
        if not store.take_down_owner(project_id, member_id, role=body.role, actor_id=user["user_id"]):
            raise HTTPException(status_code=403, detail="你的角色刚刚被改了，请刷新页面")
        store.record_project_audit(
            project_id, actor_id=user["user_id"], action="member_role", target=member_id,
            detail={"from": old, "to": body.role},
        )
        notifications.membership_changed(
            store, project_id, member_id, actor_id=user["user_id"],
            title=f"你在项目 {project_name(project_id)} 的角色改为{ROLE_CN[body.role]}",
        )
        return {"members": store.list_project_members(project_id)}

    @app.delete("/api/v1/projects/{project_id}/members/{member_id}")
    def remove_member(
        project_id: str, member_id: str, handover_to: str = Query(default="", max_length=100),
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        """移出成员。手上还有没做完的任务时，要指定 handover_to 把活交接出去，免得没人管。"""
        require_project(project_id, user, "project:manage_members")
        if member_id == user["user_id"]:
            raise HTTPException(status_code=400, detail="不能把自己移出项目，请让其他所有者操作")
        old = member_or_404(project_id, member_id)
        if named := rules_naming(project_id, member_id):
            raise HTTPException(
                status_code=400,
                detail=f"该成员是审批规则 {'、'.join(named)} 的审批人，请先调整规则再移除",
            )
        left = [
            t for t in store.list_tasks(project_id, light=True)
            if (t.get("assignee_id") or t["creator_id"]) == member_id and t["status"] != "CANCELLED"
            and not (t.get("merge_result") or {}).get("merged")
        ]
        if left and not handover_to:
            raise HTTPException(status_code=409, detail={
                "code": "open_tasks", "count": len(left), "titles": [t["title"] for t in left[:5]],
                "message": f"该成员手上还有 {len(left)} 个没做完的任务，请选一个人接手",
            })
        if left:
            busy = [t["title"] for t in left if t["status"] in {"QUEUED", "PLANNING", "RUNNING", "RESUMING", "VERIFYING"}]
            if busy:
                raise HTTPException(status_code=409, detail=f"这些任务正在运行，等停下来再交接：{'、'.join(busy[:3])}")
            for t in left:
                try:
                    c.orchestrator.assign_task(t["task_id"], assignee_id=handover_to, user_id=user["user_id"])
                except (PermissionDeniedError, ValueError) as exc:
                    raise HTTPException(status_code=400, detail=f"「{t['title']}」没交接成功：{exc}") from exc
        if not store.take_down_owner(project_id, member_id, actor_id=user["user_id"]):
            raise HTTPException(status_code=403, detail="你的角色刚刚被改了，请刷新页面")
        store.record_project_audit(
            project_id, actor_id=user["user_id"], action="member_remove", target=member_id,
            detail={"role": old, **({"handover_to": handover_to, "tasks": len(left)} if left else {})},
        )
        notifications.membership_changed(
            store, project_id, member_id, actor_id=user["user_id"],
            title=f"你已被移出项目 {project_name(project_id)}",
        )
        return {"members": store.list_project_members(project_id)}

    @app.get("/api/v1/projects/{project_id}/usage")
    def project_usage(project_id: str, days: int = 30, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        """最近一段时间的模型用量报表：按天、按人、按任务，缓存命中率，每个合并任务平均花了多少。"""
        require_project(project_id, user, "project:read")
        return store.usage_report(project_id, days=days)

    @app.get("/api/v1/projects/{project_id}/audit")
    def project_audit(project_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(project_id, user, "project:audit_read")
        return {"items": store.list_project_audit(project_id)}

    # ===== 审批规则：按目录指定审批人与所需人数 =====

    @app.get("/api/v1/projects/{project_id}/approval-rules")
    def list_rules(project_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(project_id, user, "project:read")
        return {"rules": store.list_approval_rules(project_id)}

    @app.post("/api/v1/projects/{project_id}/approval-rules")
    def create_rule(
        project_id: str, body: ApprovalRuleBody, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        members = {m["user_id"]: m["role"] for m in store.list_project_members(project_id)}
        try:
            approval_policy.validate_rule(body.pattern, body.approver_ids, body.required_approvals, members)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        rule = store.create_approval_rule(
            project_id,
            pattern=body.pattern,
            approver_ids=body.approver_ids,
            required_approvals=body.required_approvals,
            created_by=user["user_id"],
        )
        store.record_project_audit(
            project_id, actor_id=user["user_id"], action="rule_add", target=rule["pattern"],
            detail={"approver_ids": rule["approver_ids"], "required": rule["required_approvals"]},
        )
        return {"rule": rule, "rules": store.list_approval_rules(project_id)}

    @app.delete("/api/v1/projects/{project_id}/approval-rules/{rule_id}")
    def delete_rule(project_id: str, rule_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        rule = next((r for r in store.list_approval_rules(project_id) if r["rule_id"] == rule_id), None)
        if not rule or not store.delete_approval_rule(project_id, rule_id):
            raise HTTPException(status_code=404, detail="规则不存在")
        store.record_project_audit(
            project_id, actor_id=user["user_id"], action="rule_remove", target=rule["pattern"],
            detail={"approver_ids": rule["approver_ids"], "required": rule["required_approvals"]},
        )
        return {"rules": store.list_approval_rules(project_id)}

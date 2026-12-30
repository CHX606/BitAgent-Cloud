"""平台管理员：账号、项目、安全日志、操作记录。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import threading
from typing import Any

from fastapi import Depends, HTTPException, Query

from bit_agent.cloud import backup
from bit_agent.cloud.http_schemas import AdminFlagBody, AdminPasswordBody
from bit_agent.cloud.sso import SSO_ONLY_MARK


def register(app: Any, c: Any) -> None:
    auth = c.auth
    project_or_404 = c.project_or_404
    require_admin = c.require_admin
    sec = c.sec
    store = c.store

    # ===== 平台账号管理（管理员） =====

    PLATFORM = "*"  # 平台级操作记录和项目操作记录放在同一张表，用这个编号区分

    def target_user(user_id: str) -> dict[str, Any]:
        u = store.get_user(user_id)
        if not u:
            raise HTTPException(status_code=404, detail="账号不存在")
        return u

    def admin_users_out() -> dict[str, Any]:
        return {
            "items": [
                {
                    "user_id": r["user_id"],
                    "username": r["username"],
                    "display_name": r["display_name"],
                    "is_admin": bool(int(r["is_admin"] or 0)),
                    "disabled": r["disabled_at"] is not None,
                    "disabled_at": r["disabled_at"],
                    "auth_source": "sso" if r["sso_only"] else "password",
                    "project_count": int(r["project_count"] or 0),
                    "last_login_at": r["last_login_at"],
                    "created_at": r["created_at"],
                }
                for r in store.list_all_users()
            ]
        }

    def admin_audit(actor: dict[str, Any], action: str, target: str, detail: dict[str, Any] | None = None) -> None:
        store.record_project_audit(PLATFORM, actor_id=actor["user_id"], action=action, target=target, detail=detail or {})
        sec(None, f"admin.{action}", user=actor, target=target, detail=detail)

    @app.get("/api/v1/admin/users")
    def admin_list_users(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return admin_users_out()

    @app.post("/api/v1/admin/users/{user_id}/disable")
    def admin_disable(user_id: str, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        if user_id == admin["user_id"]:
            raise HTTPException(status_code=400, detail="不能停用自己的账号")
        u = target_user(user_id)
        if u.get("disabled_at"):
            return admin_users_out()
        if not store.take_down_admin(user_id, disable=True, actor_id=admin["user_id"]):
            raise HTTPException(status_code=403, detail="你的管理员身份刚刚被取消了，请刷新页面")
        store.revoke_user_sessions(user_id)  # 已登录的页面立即失效
        admin_audit(admin, "user_disable", user_id)
        # 停用账号常常是有人离职：告诉各项目所有者，他手上还有哪些活要改派
        left: dict[str, int] = {}
        for t in store.list_tasks(None, light=True):
            if (t.get("assignee_id") or t["creator_id"]) == user_id and t["status"] != "CANCELLED" and not (t.get("merge_result") or {}).get("merged"):
                left[t["project_id"]] = left.get(t["project_id"], 0) + 1
        store.create_notifications([
            {"user_id": m["user_id"], "project_id": pid, "kind": "membership", "actor_id": admin["user_id"],
             "title": f"{u.get('display_name') or user_id} 的账号已停用，手上还有 {n} 个没做完的任务",
             "body": "请到任务列表把它们改派给别人"}
            for pid, n in left.items() for m in store.list_project_members(pid)
            if m["role"] == "owner" and not int(m.get("disabled") or 0) and m["user_id"] != admin["user_id"]
        ])
        return admin_users_out()

    @app.post("/api/v1/admin/users/{user_id}/enable")
    def admin_enable(user_id: str, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        u = target_user(user_id)
        if u.get("disabled_at"):
            store.set_user_disabled(user_id, False)
            admin_audit(admin, "user_enable", user_id)
        return admin_users_out()

    @app.post("/api/v1/admin/users/{user_id}/admin")
    def admin_set_admin(user_id: str, body: AdminFlagBody, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        if user_id == admin["user_id"] and not body.is_admin:
            raise HTTPException(status_code=400, detail="不能取消自己的管理员身份，请让其他管理员操作")
        u = target_user(user_id)
        if u.get("disabled_at") and body.is_admin:
            raise HTTPException(status_code=400, detail="账号已停用，先启用再设为管理员")
        if bool(int(u.get("is_admin") or 0)) != body.is_admin:
            if body.is_admin:
                store.set_user_admin(user_id, True)
            elif not store.take_down_admin(user_id, disable=False, actor_id=admin["user_id"]):
                raise HTTPException(status_code=403, detail="你的管理员身份刚刚被取消了，请刷新页面")
            admin_audit(admin, "admin_grant" if body.is_admin else "admin_revoke", user_id)
        return admin_users_out()

    @app.post("/api/v1/admin/users/{user_id}/password")
    def admin_reset_password(user_id: str, body: AdminPasswordBody, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        target_user(user_id)
        if store.get_password_hash(user_id) == SSO_ONLY_MARK:
            raise HTTPException(status_code=400, detail="公司账号的密码请在公司统一登录处重置")
        auth.set_password(user_id, body.new_password)
        store.revoke_user_sessions(user_id)  # 旧登录全部失效
        admin_audit(admin, "password_reset", user_id)
        return admin_users_out()

    SECURITY_GROUPS = {
        "login": ["login", "sso_login", "logout", "password_change"],
        "admin": [
            "admin.user_disable", "admin.user_enable", "admin.admin_grant", "admin.admin_revoke",
            "admin.password_reset", "admin.backup_now", "backup.created", "backup.failed", "admin.project_archive", "admin.project_unarchive", "admin.project_join",
        ],
        "code": ["approval_decide", "plan_decide", "task_merge", "task_revert", "task_assign", "mcp_token", "webhook_add", "webhook_remove"],
        "denied": ["csrf_rejected"],
    }

    @app.get("/api/v1/admin/security-events")
    def admin_security_events(
        group: str = Query(default=""),
        outcome: str = Query(default=""),
        user: str = Query(default=""),
        limit: int = Query(default=100, ge=1, le=500),
        _: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        kinds = SECURITY_GROUPS.get(group) if group else None
        if group and kinds is None:
            raise HTTPException(status_code=400, detail="不认识的分类")
        return {"items": store.list_security_events(kinds=kinds, outcome=outcome, user=user, limit=limit)}

    # ----- 备份（管理员） -----

    def backups_out() -> dict[str, Any]:
        m = c.maintenance
        cfg, root = m.backup_cfg, m.orchestrator.worktrees.root
        items = backup.list_backups(cfg.dir) if cfg.dir else []
        last = next(iter(store.list_security_events(kinds=["backup.created", "backup.failed"], limit=1)), None)
        return {
            "enabled": cfg.dir is not None,
            "dir": str(cfg.dir or ""),
            "keep": cfg.keep,
            "hour": cfg.hour,
            "same_disk": bool(items) and cfg.dir is not None and backup.same_disk(cfg.dir, root),
            "running": backup.running(),
            "overdue": cfg.dir is not None and bool(items)
            and datetime.now(UTC) - datetime.fromisoformat(items[0]["created_at"]) > timedelta(hours=48),
            # 只有最近一次就是失败的才显示，后来成功了就不再提
            "error": str(last["detail"].get("error") or "") if last and last["kind"] == "backup.failed" else "",
            "items": items[:30],
        }

    @app.get("/api/v1/admin/backups")
    def admin_list_backups(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return backups_out()

    @app.post("/api/v1/admin/backups")
    def admin_backup_now(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        """立即备份：后台跑，页面轮询结果。"""
        if c.maintenance.backup_cfg.dir is None:
            raise HTTPException(status_code=409, detail="备份已在服务器配置里关闭（BITAGENT_BACKUP_DIR=off）")
        if backup.running():
            raise HTTPException(status_code=409, detail="正在备份，请等这一次完成")
        admin_audit(admin, "backup_now", "")
        threading.Thread(target=c.maintenance.backup, kwargs={"by": admin["user_id"]}, name="bitagent-backup-now", daemon=True).start()
        return {**backups_out(), "running": True}

    # ----- 项目（管理员） -----

    @app.get("/api/v1/admin/projects")
    def admin_list_projects(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        mine = {p["project_id"] for p in store.list_user_projects(admin["user_id"])}
        return {"items": [{**p, "archived": bool(p["archived_at"]), "joined": p["project_id"] in mine} for p in store.list_all_projects()]}

    @app.post("/api/v1/admin/projects/{project_id}/archive")
    def admin_archive_project(project_id: str, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        project_or_404(project_id)
        if not store.is_project_archived(project_id):
            store.set_project_archived(project_id, True)
            admin_audit(admin, "project_archive", project_id)
        return admin_list_projects(admin)

    @app.post("/api/v1/admin/projects/{project_id}/unarchive")
    def admin_unarchive_project(project_id: str, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        project_or_404(project_id)
        if store.is_project_archived(project_id):
            store.set_project_archived(project_id, False)
            admin_audit(admin, "project_unarchive", project_id)
        return admin_list_projects(admin)

    @app.post("/api/v1/admin/projects/{project_id}/join")
    def admin_join_project(project_id: str, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        """管理员以所有者身份加入项目（比如原所有者离职、项目没人管了）。会留下记录并通知项目成员。"""
        project_or_404(project_id)
        if store.get_member_role(project_id, admin["user_id"]) != "owner":
            store.set_project_member(project_id, admin["user_id"], "owner")
            store.record_project_audit(
                project_id, actor_id=admin["user_id"], action="member_add", target=admin["user_id"],
                detail={"role": "owner", "by_admin": True},
            )
            admin_audit(admin, "project_join", project_id)
        return admin_list_projects(admin)

    @app.get("/api/v1/admin/audit")
    def admin_audit_log(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return {"items": store.list_project_audit(PLATFORM)}

"""项目邀请链接：生成、作废、查看、加入。规则见 cloud/invites.py。"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request, Response

from bit_agent.cloud import invites
from bit_agent.cloud.auth import hash_password
from bit_agent.cloud.http_schemas import InviteBody, InviteRegisterBody, InviteTokenBody
from bit_agent.cloud.invites import InviteError


def register(app: Any, c: Any) -> None:
    store = c.store
    current_user = c.current_user
    require_project = c.require_project

    def http(exc: InviteError) -> HTTPException:
        return HTTPException(status_code=exc.status, detail=str(exc))

    @app.get("/api/v1/projects/{project_id}/invites")
    def list_invites(project_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        return {"items": invites.active(store, project_id)}

    @app.post("/api/v1/projects/{project_id}/invites")
    def create_invite(project_id: str, body: InviteBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        try:
            return invites.create(
                store, project_id, role=body.role, days=body.days, max_uses=body.max_uses, actor_id=user["user_id"]
            )
        except InviteError as exc:
            raise http(exc) from exc

    @app.delete("/api/v1/projects/{project_id}/invites/{invite_id}")
    def revoke_invite(project_id: str, invite_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        require_project(project_id, user, "project:manage_members")
        try:
            invites.revoke(store, project_id, invite_id, actor_id=user["user_id"])
        except InviteError as exc:
            raise http(exc) from exc
        return {"items": invites.active(store, project_id)}

    # 令牌放在请求体里，不进网址：访问日志里不会留下能用的链接

    @app.post("/api/v1/invites/look")
    def look_invite(body: InviteTokenBody) -> dict[str, Any]:
        try:
            return invites.look(store, body.token)
        except InviteError as exc:
            raise http(exc) from exc

    @app.post("/api/v1/invites/join")
    def join_invite(body: InviteTokenBody, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        try:
            return invites.join(store, body.token, user["user_id"])
        except InviteError as exc:
            raise http(exc) from exc

    @app.post("/api/v1/invites/register")
    def register_by_invite(body: InviteRegisterBody, request: Request, response: Response) -> dict[str, Any]:
        if not c.password_login:
            raise HTTPException(status_code=403, detail=f"请使用{c.sso_cfg.name}登录后加入")
        try:
            invites.look(store, body.token)  # 链接无效就不用算密码摘要了
            out = invites.register(
                store, body.token, username=body.username, display_name=body.display_name,
                password_hash=hash_password(body.password),
            )
        except InviteError as exc:
            raise http(exc) from exc
        user = store.get_user(out["user_id"]) or {}
        c.set_session(response, c.auth.issue_session(user["user_id"]))
        c.sec(request, "register_by_invite", user=user, project_id=out["project_id"])
        return {"user": c.user_out(user), "projects": store.list_user_projects(user["user_id"]), "project_id": out["project_id"]}

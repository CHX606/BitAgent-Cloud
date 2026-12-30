"""登录、退出、改密码、公司统一登录、健康检查。"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import Cookie, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse

from bit_agent.cloud.auth import AuthError
from bit_agent.cloud.http_schemas import ChangePasswordBody, LoginBody, SetupBody
from bit_agent.cloud.mailer import adopt_sso_email
from bit_agent.cloud.sso import resolve_account, SSO_ONLY_MARK, SSOError


def register(app: Any, c: Any) -> None:
    auth = c.auth
    clear_session = c.clear_session
    current_user = c.current_user
    mail_cfg = c.mail_cfg
    mailer = c.mailer
    password_login = c.password_login
    sandbox_pool = c.sandbox_pool
    sec = c.sec
    session_token = c.session_token
    set_session = c.set_session
    sso = c.sso
    sso_cfg = c.sso_cfg
    state_cookie = c.state_cookie
    store = c.store
    user_out = c.user_out

    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "bitagent-cloud",
            "database_engine": "postgresql" if store.is_postgres else "sqlite",
            "mail": mail_cfg.backend if mailer.enabled else "off",
            "sandbox_pool": sandbox_pool.status_snapshot(),
        }

    @app.get("/api/v1/auth/methods")
    def auth_methods() -> dict[str, Any]:
        return {
            "password": password_login,
            "sso": {"name": sso_cfg.name} if sso else None,
            # 全新安装、一个账号都没有：登录页改成“创建第一个管理员”，否则谁都进不去
            "needs_setup": password_login and not store.has_any_user(),
        }

    @app.post("/api/v1/auth/setup")
    def setup_first_admin(body: SetupBody, request: Request, response: Response) -> dict[str, Any]:
        if not password_login:
            raise HTTPException(status_code=403, detail=f"请使用{sso_cfg.name}登录")
        try:
            user = auth.create_first_admin(body.username, body.display_name, body.password)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        set_session(response, auth.issue_session(user["user_id"]))
        sec(request, "setup_first_admin", user=user)
        return {"user": user_out(user), "projects": []}

    @app.get("/api/v1/auth/sso/start")
    def sso_start(next: str = Query(default="/")) -> RedirectResponse:  # noqa: A002
        if not sso:
            raise HTTPException(status_code=404, detail="没有开启公司统一登录")
        web = sso_cfg.web_base
        try:
            url, state = sso.start(next)
        except SSOError as exc:
            return RedirectResponse(f"{web}/#sso_error={quote(str(exc))}", status_code=302)
        resp = RedirectResponse(url, status_code=302)
        resp.set_cookie(
            state_cookie, state, max_age=600, httponly=True, samesite="lax",
            secure=sso_cfg.redirect_uri.startswith("https://"), path="/api/v1/auth/sso",
        )
        return resp

    @app.get("/api/v1/auth/sso/callback")
    def sso_callback(
        request: Request,
        code: str = Query(default=""),
        state: str = Query(default=""),
        error: str = Query(default=""),
        sso_state: str = Cookie(default="", alias=state_cookie),
    ) -> RedirectResponse:
        if not sso:
            raise HTTPException(status_code=404, detail="没有开启公司统一登录")
        web = sso_cfg.web_base
        try:
            if error:
                raise SSOError("公司登录没有完成" if error == "access_denied" else f"公司登录失败（{error[:40]}）")
            claims, next_path = sso.finish(code=code, state=state, cookie_state=sso_state)
            user = resolve_account(store, sso_cfg, claims)
            if user.get("disabled_at"):
                raise SSOError("账号已停用，请联系管理员", status=403)
            adopt_sso_email(store, user["user_id"], claims, mail_cfg.allowed_domains)
        except SSOError as exc:
            sec(request, "sso_login", outcome="failed", detail={"reason": str(exc)})
            resp = RedirectResponse(f"{web}/#sso_error={quote(str(exc))}", status_code=302)
            resp.delete_cookie(state_cookie, path="/api/v1/auth/sso")
            return resp
        resp = RedirectResponse(f"{web}{next_path}", status_code=302)
        resp.delete_cookie(state_cookie, path="/api/v1/auth/sso")
        set_session(resp, auth.issue_session(user["user_id"]))
        sec(request, "sso_login", user=user, detail={"subject": str(claims.get("sub", ""))[:80]})
        return resp

    LOGIN_FAIL_REASON = {401: "bad_credentials", 403: "disabled", 429: "locked"}

    @app.post("/api/v1/auth/login")
    def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        if not password_login:
            raise HTTPException(status_code=403, detail=f"请使用{sso_cfg.name}登录")
        try:
            token, user = auth.login(body.username, body.password)
        except AuthError as exc:
            sec(request, "login", outcome="failed", username=body.username.strip(),
                detail={"reason": LOGIN_FAIL_REASON.get(exc.status, "error")})
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        set_session(response, token)
        sec(request, "login", user=user)
        out = {"user": user_out(user), "projects": store.list_user_projects(user["user_id"])}
        if body.token_in_body:
            out["token"] = token
        return out

    @app.post("/api/v1/auth/logout")
    def logout(request: Request, response: Response, authorization: str = Header(default="")) -> dict[str, Any]:
        token, _ = session_token(request, authorization)
        if token:
            try:
                user = auth.resolve(token)
                sec(request, "logout", user=user)
            except AuthError:
                pass
            auth.logout(token)
        clear_session(response)
        return {"ok": True}

    @app.get("/api/v1/auth/me")
    def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        return {"user": user_out(user), "projects": store.list_user_projects(user["user_id"])}

    @app.post("/api/v1/auth/password")
    def change_password(
        body: ChangePasswordBody, request: Request, response: Response, user: dict[str, Any] = Depends(current_user)
    ) -> dict[str, Any]:
        if store.get_password_hash(user["user_id"]) == SSO_ONLY_MARK:
            raise HTTPException(status_code=400, detail=f"{sso_cfg.name}的密码请在公司统一登录处修改")
        if not auth.check_password(user["user_id"], body.old_password):
            sec(request, "password_change", outcome="failed", user=user, detail={"reason": "bad_old_password"})
            raise HTTPException(status_code=400, detail="原密码不正确")
        auth.set_password(user["user_id"], body.new_password)
        # 改密码后其他地方的登录全部失效，当前页面换一个新会话
        store.revoke_user_sessions(user["user_id"])
        set_session(response, auth.issue_session(user["user_id"]))
        sec(request, "password_change", user=user)
        return {"ok": True}

"""BitAgent Cloud 多人协同研发平台 HTTP + SSE + Streamable MCP 服务（应用装配）。

这里只放公共部分：建库与各组件、生命周期（发信、后台维护）、登录会话 Cookie 与防伪造校验、
“当前是谁”、项目权限检查、安全日志。具体接口按功能放在 routes/ 下，每个模块提供 register(app, c)。

登录：浏览器用 HttpOnly Cookie；脚本用 Authorization: Bearer。请求体里历史遗留的
creator_id / reviewer_id 等身份字段保留兼容，但一律忽略，“当前是谁”只从会话解析。"""

from __future__ import annotations

import asyncio
import logging

from contextlib import asynccontextmanager
import hashlib
import os
from pathlib import Path
import secrets
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
import httpx

from bit_agent.cloud import approval_policy, webhooks as wh
from bit_agent.cloud.auth import AuthError, AuthService, SESSION_TTL
from bit_agent.cloud.db import CloudStore
from bit_agent.cloud.http_schemas import _env_flag, _forbidden
from bit_agent.cloud.mailer import MailConfig, Mailer, Sender
from bit_agent.cloud.maintenance import Maintenance
from bit_agent.cloud.orchestrator import CloudAgentOrchestrator, READ_ONLY_ACTIONS
from bit_agent.cloud.paths import load_cloud_env
from bit_agent.cloud.rbac import PermissionDeniedError, require_permission
from bit_agent.cloud.routes import (
    admin,
    auth as auth_routes,
    bugs,
    invites,
    mcp,
    me,
    memories,
    plans,
    progress,
    projects,
    requirements,
    review,
    tasks,
)
from bit_agent.cloud.sandbox_pool import SandboxPoolManager
from bit_agent.cloud.sso import OIDCClient, SSO_ONLY_MARK, SSOConfig
from bit_agent.cloud.worktree import GitWorktreeManager

load_cloud_env()


log = logging.getLogger(__name__)


def create_cloud_app(
    *,
    database_url: str | None = None,
    workspace_root: str | Path | None = None,
    warm_pool_size: int | None = None,  # 不填用 BITAGENT_WARM_POOL_SIZE，默认 3
    auto_start_sandbox_pool: bool = True,
    demo_password: str | None = None,
    sso_config: SSOConfig | None = None,
    sso_http: httpx.Client | None = None,
    mail_config: MailConfig | None = None,
    mail_sender: Sender | None = None,
    start_mail_worker: bool = True,
    start_maintenance: bool | None = None,
    webhook_post: Any = None,
    admin_users: list[str] | None = None,
) -> FastAPI:
    store = CloudStore(database_url=database_url)
    worktrees = GitWorktreeManager(workspace_root=workspace_root)
    sandbox_pool = SandboxPoolManager(
        pool_size=warm_pool_size, pool_namespace="api", full=True,
        network="none" if os.getenv("BITAGENT_SANDBOX_NETWORK", "").strip().lower() in {"off", "none", "false"} else "bridge",
    )
    orchestrator = CloudAgentOrchestrator(
        store=store,
        worktree_manager=worktrees,
        sandbox_pool=sandbox_pool,
    )
    auth = AuthService(store)
    # 演示环境：给还没有密码的已有成员设置初始密码（来自 .env 的 BITAGENT_DEMO_PASSWORD）
    seed_pw = demo_password if demo_password is not None else os.getenv("BITAGENT_DEMO_PASSWORD", "").strip()
    if seed_pw:
        auth.seed_missing_passwords(seed_pw)
    # 平台管理员：启动时把 BITAGENT_ADMIN_USERS 里列出的已有账号设为管理员（之后可在页面上增减）
    boot_admins = admin_users if admin_users is not None else [
        u.strip() for u in os.getenv("BITAGENT_ADMIN_USERS", "").split(",") if u.strip()
    ]
    for name in boot_admins:
        u = store.get_user_by_username(name) or store.get_user(name)
        if u and not int(u.get("is_admin") or 0):
            store.set_user_admin(u["user_id"], True)
    sso_cfg = sso_config if sso_config is not None else SSOConfig.from_env()
    sso = OIDCClient(sso_cfg, http=sso_http, states=store) if sso_cfg.enabled else None
    password_login = sso is None or sso_cfg.password_login
    state_cookie = "bitagent_sso_state"
    mail_cfg = mail_config if mail_config is not None else MailConfig.from_env()
    mailer = Mailer(store, mail_cfg, mail_sender)
    store.email_outbox_enabled = mailer.enabled
    dispatcher = wh.WebhookDispatcher(store, web_base=mail_cfg.web_base, post=webhook_post)
    maintenance = Maintenance(store, orchestrator, webhooks=dispatcher)
    run_maintenance = start_mail_worker if start_maintenance is None else start_maintenance

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        warmup: asyncio.Task[None] | None = None
        orchestrator.loop = asyncio.get_running_loop()
        if auto_start_sandbox_pool and sandbox_pool.pool_size > 0:
            # 预热沙箱放到后台：Docker 慢的时候（刚重启、多个进程同时起）也能立即开始服务；
            # 预热好之前来的验收会临时新建容器，只是慢一点
            async def _warm() -> None:
                try:
                    await sandbox_pool.start()
                except Exception:  # noqa: BLE001
                    log.warning("预热沙箱失败，验收时会临时新建容器", exc_info=True)

            warmup = asyncio.create_task(_warm())
        if start_mail_worker:
            mailer.start()
        if run_maintenance:
            maintenance.start()
        yield
        maintenance.stop()
        try:
            orchestrator.release_leases()
        except Exception:  # noqa: BLE001
            log.warning("关机时没能交出正在跑的任务，要等心跳超时才会被接手", exc_info=True)
        mailer.stop()
        if warmup is not None and not warmup.done():
            warmup.cancel()
            await asyncio.gather(warmup, return_exceptions=True)
        await sandbox_pool.close()

    app = FastAPI(
        title="BitAgent Cloud — Collaborative R&D Agent Platform",
        version="1.1.0",
        lifespan=lifespan,
    )
    app.state.store = store
    app.state.auth = auth
    app.state.mailer = mailer
    app.state.maintenance = maintenance
    app.state.maintenance = maintenance
    app.state.webhooks = dispatcher
    app.state.orchestrator = orchestrator
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ===== 会话 Cookie、防伪造校验、安全日志 =====
    #
    # 浏览器：会话令牌放在 HttpOnly Cookie（页面脚本读不到），同时下发一个页面可读的校验值；
    # 修改类请求必须在 X-CSRF-Token 头里带上它，别的网站借你的 Cookie 发请求时拿不到这个值。
    # 校验值由会话令牌算出，换了会话就变。脚本、测试等用 Authorization: Bearer 的请求不受影响。
    SESSION_COOKIE = "ba_session"
    CSRF_COOKIE = "ba_csrf"
    cookie_secure = _env_flag(
        "BITAGENT_COOKIE_SECURE",
        sso_cfg.web_base.startswith("https://") or sso_cfg.redirect_uri.startswith("https://"),
    )
    trust_proxy = _env_flag("BITAGENT_TRUST_PROXY", False)

    def csrf_for(token: str) -> str:
        return hashlib.sha256(f"csrf:{token}".encode()).hexdigest()[:40]

    def set_session(resp: Response, token: str) -> None:
        age = int(SESSION_TTL.total_seconds())
        resp.set_cookie(SESSION_COOKIE, token, max_age=age, httponly=True, samesite="lax", secure=cookie_secure, path="/")
        resp.set_cookie(CSRF_COOKIE, csrf_for(token), max_age=age, httponly=False, samesite="lax", secure=cookie_secure, path="/")

    def clear_session(resp: Response) -> None:
        resp.delete_cookie(SESSION_COOKIE, path="/")
        resp.delete_cookie(CSRF_COOKIE, path="/")

    def client_ip(request: Request) -> str:
        if trust_proxy and (fwd := request.headers.get("x-forwarded-for")):
            return fwd.split(",")[0].strip()
        return request.client.host if request.client else ""

    def sec(
        request: Request | None,
        kind: str,
        *,
        outcome: str = "ok",
        user: dict[str, Any] | None = None,
        username: str = "",
        project_id: str = "",
        target: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        """记一条安全日志；写日志失败不影响业务本身。"""
        try:
            store.record_security_event(
                kind,
                outcome=outcome,
                user_id=(user or {}).get("user_id", ""),
                username=username or (user or {}).get("username", ""),
                ip=client_ip(request) if request else "",
                user_agent=request.headers.get("user-agent", "") if request else "",
                project_id=project_id,
                target=target,
                detail=detail,
            )
        except Exception:  # noqa: BLE001
            pass

    def session_token(request: Request, authorization: str) -> tuple[str, bool]:
        """返回 (令牌, 是否来自 Cookie)。Authorization 头优先。"""
        if authorization.lower().startswith("bearer "):
            return authorization[7:].strip(), False
        return request.cookies.get(SESSION_COOKIE, ""), True

    def current_user(request: Request, authorization: str = Header(default="")) -> dict[str, Any]:
        token, from_cookie = session_token(request, authorization)
        if token and from_cookie and request.method not in ("GET", "HEAD", "OPTIONS"):
            sent = request.headers.get("x-csrf-token", "")
            if not sent or not secrets.compare_digest(sent, csrf_for(token)):
                sec(request, "csrf_rejected", outcome="denied", target=request.url.path)
                raise HTTPException(status_code=403, detail="请求校验失败，请刷新页面后重试")
        try:
            user = auth.resolve(token)
        except AuthError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        # 同一个浏览器的标签页共用登录：另一页换了账号，这一页还显示着原来的人，不能拿新账号的身份替他批准、合并
        shown = unquote(request.headers.get("x-ba-user", ""))
        if shown and shown != user["user_id"]:
            raise HTTPException(status_code=409, detail={
                "code": "account_switched", "message": "这个浏览器已经换成另一个账号登录，刚才的操作没有执行",
            })
        return user

    def require_project(project_id: str, user: dict[str, Any], action: str) -> str:
        role = store.get_member_role(project_id, user["user_id"])
        try:
            require_permission(role, action, user_id=user["user_id"], project_id=project_id)
        except PermissionDeniedError as exc:
            raise _forbidden(exc) from exc
        if action not in READ_ONLY_ACTIONS and store.is_project_archived(project_id):
            raise HTTPException(status_code=403, detail="项目已归档，只能查看，不能再改动")
        return role  # type: ignore[return-value]

    def task_for(task_id: str, user: dict[str, Any], action: str = "task:read") -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        require_project(task["project_id"], user, action)
        return task

    def open_task_files(project_id: str) -> dict[str, dict[str, Any]]:
        """项目里还没合并（也没关闭）的任务各自最新一版补丁改了哪些文件：用来提示“别人也在改同一个文件”。"""
        tasks = [
            t for t in store.list_tasks(project_id, light=True)
            if t["status"] in approval_policy.OPEN_TASK_STATUSES and not (t.get("merge_result") or {}).get("merged")
        ]
        latest: dict[str, dict[str, Any]] = {}
        for ap in store.list_approvals_for_tasks([t["task_id"] for t in tasks]):
            latest.setdefault(ap["task_id"], ap)  # 按创建时间倒序，第一条就是最新一版
        return {
            t["task_id"]: {
                "title": t.get("title") or "",
                "status": t["status"],
                "files": approval_policy.approval_files(latest[t["task_id"]]),
            }
            for t in tasks
            if t["task_id"] in latest
        }

    def with_review(
        approvals: list[dict[str, Any]],
        user: dict[str, Any],
        *,
        tasks: dict[str, dict[str, Any]] | None = None,
        light: bool = False,
    ) -> list[dict[str, Any]]:
        """给补丁附上审批进度，以及当前登录的人能不能审、已经投过什么票。

        同一批里的角色、审批规则只查一次；传入 tasks 时不再逐个查任务。
        light=True（列表用）时不带文件全文和完整 diff，只留每个文件的增删行数。
        """
        tasks = dict(tasks or {})
        roles: dict[str, Any] = {}
        rules: dict[str, Any] = {}
        member_roles: dict[str, dict[str, str]] = {}
        votes = store.list_votes_for([a["approval_id"] for a in approvals])
        open_files: dict[str, dict[str, dict[str, Any]]] = {}
        out = []
        for a in approvals:
            pid = a["project_id"]
            if a["task_id"] not in tasks:
                tasks[a["task_id"]] = store.get_task(a["task_id"]) or {}
            task = tasks[a["task_id"]]
            if pid not in roles:
                roles[pid] = store.get_member_role(pid, user["user_id"])
                rules[pid] = store.list_approval_rules(pid)
                member_roles[pid] = orchestrator.member_roles(pid)
            review = orchestrator.review_state(
                a, task, rules=rules[pid], role_of=member_roles[pid], votes=votes.get(a["approval_id"], [])
            )
            if not light:  # 核对事实要逐行扫补丁，列表每 10 秒刷一次、又用不到，只在打开任务时算
                if pid not in open_files:
                    open_files[pid] = open_task_files(pid)
                review["facts"] = approval_policy.facts(a, open_task_files=open_files[pid])
            ok, reason = approval_policy.can_review(
                user["user_id"], roles[pid], a, task, rules[pid], role_of=member_roles[pid]
            )
            mine = next((v for v in review["votes"] if v["reviewer_id"] == user["user_id"]), None)
            review["viewer"] = {
                "can_review": ok and mine is None,
                "reason": reason if not ok else ("你已经审过这一版" if mine else ""),
                "vote": mine["decision"] if mine else None,
            }
            item = {**a, "review": review}
            if light:
                item.pop("original_files", None)
                item.pop("patched_files", None)
                item["file_diffs"] = [
                    {k: f.get(k) for k in ("path", "is_new", "added_lines", "removed_lines")} | {"unified_diff": ""}
                    for f in a.get("file_diffs") or []
                ]
            out.append(item)
        return out

    # ===== 登录与账号 =====

    def user_out(user: dict[str, Any]) -> dict[str, Any]:
        return {
            "user_id": user["user_id"],
            "username": user["username"],
            "display_name": user["display_name"],
            "is_admin": bool(int(user.get("is_admin") or 0)),
            "auth_source": "sso" if store.get_password_hash(user["user_id"]) == SSO_ONLY_MARK else "password",
            "guide": store.get_guide(user["user_id"]),
        }

    def require_admin(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
        if not int(user.get("is_admin") or 0):
            raise HTTPException(status_code=403, detail="只有平台管理员可以操作")
        return user

    def project_or_404(project_id: str) -> dict[str, Any]:
        proj = store.get_project(project_id)
        if not proj:
            raise HTTPException(status_code=404, detail="项目不存在")
        return proj

    # ===== 各功能的路由（routes/*.py） =====
    c = SimpleNamespace(
        auth=auth,
        clear_session=clear_session,
        current_user=current_user,
        dispatcher=dispatcher,
        mail_cfg=mail_cfg,
        mailer=mailer,
        maintenance=maintenance,
        orchestrator=orchestrator,
        password_login=password_login,
        project_or_404=project_or_404,
        require_admin=require_admin,
        require_project=require_project,
        sandbox_pool=sandbox_pool,
        sec=sec,
        session_token=session_token,
        set_session=set_session,
        sso=sso,
        sso_cfg=sso_cfg,
        state_cookie=state_cookie,
        store=store,
        task_for=task_for,
        user_out=user_out,
        with_review=with_review,
        worktrees=worktrees,
    )
    for module in (auth_routes, admin, invites, projects, me, tasks, mcp, memories, requirements, plans, bugs, progress, review):
        module.register(app, c)

    return app

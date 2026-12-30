"""多用户项目四级 RBAC 权限控制与短期项目作用域身份签名令牌。

四级项目角色（权限严格递增）：
- viewer     : 只读浏览项目、实时回放任务 SSE 事件、查看 Diff 与 Span 瀑布流；
- developer  : viewer 全部权限 + 创建并发 Agent 任务（派生 git worktree）、提交个人/任务记忆草稿；
- maintainer : developer 全部权限 + 跨会话 CAS 审批/驳回补丁、执行三方合并入主干、审批/回滚项目共享记忆；
- owner      : maintainer 全部权限 + 成员角色管理、项目每日 Token 预算与分支保护配置。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Literal
import base64

from bit_agent.cloud.paths import load_cloud_env

load_cloud_env()

# 没配置密钥时只在本进程内有效，避免用代码里写死的值签名
_LOCAL_SIGNING_SECRET = secrets.token_bytes(32)

ProjectRole = Literal["owner", "maintainer", "developer", "viewer"]

ROLE_RANK: dict[str, int] = {
    "viewer": 10,
    "developer": 20,
    "maintainer": 30,
    "owner": 40,
}

ACTION_MIN_ROLE: dict[str, ProjectRole] = {
    "project:read": "viewer",
    "task:read": "viewer",
    "task:create": "developer",
    "task:cancel": "developer",
    # 把活派给别人、改派：带队的人才行；开发者只能给自己建任务
    "task:assign": "maintainer",
    "memory:create_draft": "developer",
    "patch:approve": "maintainer",
    "patch:reject": "maintainer",
    "branch:merge": "maintainer",
    "memory:approve_shared": "maintainer",
    "memory:rollback_shared": "maintainer",
    "project:audit_read": "maintainer",
    "project:manage_members": "owner",
    "project:manage_budget": "owner",
}


class PermissionDeniedError(PermissionError):
    """当前项目成员角色不足或越权访问其他项目资源。"""

    def __init__(self, message: str, *, code: str = "RBAC_FORBIDDEN") -> None:
        super().__init__(message)
        self.code = code


def has_permission(role: str | None, action: str) -> bool:
    if not role or role not in ROLE_RANK:
        return False
    required = ACTION_MIN_ROLE.get(action, "owner")
    return ROLE_RANK[role] >= ROLE_RANK[required]


def require_permission(role: str | None, action: str, *, user_id: str = "", project_id: str = "") -> None:
    if not has_permission(role, action):
        required = ACTION_MIN_ROLE.get(action, "owner")
        raise PermissionDeniedError(
            f"用户 '{user_id}' 在项目 '{project_id}' 的角色为 '{role or 'none'}'，"
            f"无权执行 '{action}'（至少需要 '{required}' 权限）",
            code="RBAC_FORBIDDEN",
        )


@dataclass(frozen=True)
class ScopedIdentityClaims:
    user_id: str
    project_id: str
    role: ProjectRole
    issued_at: int
    expires_at: int


def _signing_secret() -> bytes:
    raw = os.getenv("BITAGENT_JWT_SECRET", "").strip()
    return raw.encode("utf-8") if raw else _LOCAL_SIGNING_SECRET


def issue_scoped_identity_token(
    *,
    user_id: str,
    project_id: str,
    role: ProjectRole,
    ttl_seconds: int = 300,
) -> str:
    """签发短期绑死 (user_id, project_id, role) 的 HMAC-SHA256 身份透传令牌，供公共 MCP 验签防越权。"""
    if role not in ROLE_RANK:
        raise ValueError(f"非法角色：{role}")
    now = int(time.time())
    payload = {
        "uid": user_id,
        "pid": project_id,
        "role": role,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode("ascii")
    sig = hmac.new(_signing_secret(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64_payload}.{sig}"


def verify_scoped_identity_token(
    token: str,
    *,
    expected_project_id: str | None = None,
) -> ScopedIdentityClaims:
    """校验短期身份令牌签名、有效期与项目作用域，杜绝共用超管 Token 跨项目越权。"""
    if not token or "." not in token:
        raise PermissionDeniedError("缺少合法的作用域身份令牌", code="MCP_TOKEN_INVALID")
    b64_payload, provided_sig = token.rsplit(".", 1)
    expected_sig = hmac.new(_signing_secret(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise PermissionDeniedError("身份令牌签名校验失败，疑似伪造或篡改", code="MCP_TOKEN_BAD_SIGNATURE")

    pad = "=" * (-len(b64_payload) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(b64_payload + pad).decode("utf-8"))
    except Exception as exc:
        raise PermissionDeniedError("身份令牌载荷损坏", code="MCP_TOKEN_CORRUPTED") from exc

    now = int(time.time())
    if int(data.get("exp", 0)) < now:
        raise PermissionDeniedError("短期身份令牌已过期", code="MCP_TOKEN_EXPIRED")

    claims = ScopedIdentityClaims(
        user_id=str(data["uid"]),
        project_id=str(data["pid"]),
        role=data["role"],
        issued_at=int(data["iat"]),
        expires_at=int(data["exp"]),
    )
    if expected_project_id and claims.project_id != expected_project_id:
        raise PermissionDeniedError(
            f"跨项目越权拦截：令牌作用域为 '{claims.project_id}'，禁止访问项目 '{expected_project_id}'",
            code="MCP_PROJECT_SCOPE_VIOLATION",
        )
    return claims

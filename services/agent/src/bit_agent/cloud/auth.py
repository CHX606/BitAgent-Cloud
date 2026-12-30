"""账号登录与会话。

- 密码用 PBKDF2-SHA256（20 万轮、随机盐）存储，不保存明文；
- 登录成功签发随机会话令牌，库里只存令牌的 SHA-256，过期或退出后失效；
- 同一账号连续输错 5 次锁定 5 分钟，防止暴力猜密码；
- HTTP 接口一律从令牌解析“当前是谁”，不再相信请求体里自报的身份字段。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import secrets
from typing import Any

from bit_agent.cloud.db import CloudStore

PBKDF2_ROUNDS = 200_000
SESSION_TTL = timedelta(hours=12)
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300


class AuthError(Exception):
    """登录失败或会话无效。"""

    def __init__(self, message: str, *, status: int = 401) -> None:
        super().__init__(message)
        self.status = status


def hash_password(password: str, *, rounds: int = PBKDF2_ROUNDS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds_s, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds_s)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthService:
    def __init__(self, store: CloudStore) -> None:
        self.store = store

    # ----- 账号 -----

    def set_password(self, user_id: str, password: str) -> None:
        if len(password) < 8:
            raise ValueError("密码至少 8 位")
        if not self.store.get_user(user_id):
            raise ValueError(f"用户不存在：{user_id}")
        self.store.set_password_hash(user_id, hash_password(password))

    def create_first_admin(self, username: str, display_name: str, password: str) -> dict[str, Any]:
        """全新安装时的第一个账号：平台管理员，之后由他建项目、加成员。已有账号时拒绝。"""
        if len(password) < 8:
            raise ValueError("密码至少 8 位")
        username = username.strip()
        if not self.store.create_first_admin(username, username, display_name.strip() or username):
            raise AuthError("已经有账号了，请直接登录", status=409)
        self.store.set_password_hash(username, hash_password(password))
        return self.store.get_user(username) or {}

    def seed_missing_passwords(self, password: str) -> list[str]:
        """给还没有密码的已有用户设置同一个初始密码（演示环境用）。"""
        seeded = []
        for uid in self.store.list_users_without_password():
            self.store.set_password_hash(uid, hash_password(password))
            seeded.append(uid)
        return seeded

    # ----- 登录 -----

    # 输错次数记在数据库里：多台后端共用，重启也不会清零
    def _locked(self, username: str) -> bool:
        since = (datetime.now(UTC) - timedelta(seconds=LOCKOUT_SECONDS)).isoformat()
        return self.store.count_auth_failures(username, since) >= MAX_FAILURES

    def _record_failure(self, username: str) -> None:
        self.store.record_auth_failure(username)

    def check_password(self, user_id: str, password: str) -> bool:
        stored = self.store.get_password_hash(user_id)
        return bool(stored) and verify_password(password, stored or "")

    def login(self, username: str, password: str) -> tuple[str, dict[str, Any]]:
        username = username.strip()
        if self._locked(username):
            raise AuthError("密码错误次数过多，请 5 分钟后再试", status=429)
        user = self.store.get_user_by_username(username) or self.store.get_user(username)
        stored = self.store.get_password_hash(user["user_id"]) if user else None
        if not user or not stored or not verify_password(password, stored):
            self._record_failure(username)
            raise AuthError("用户名或密码不正确")
        if user.get("disabled_at"):
            raise AuthError("账号已停用，请联系管理员", status=403)
        self.store.clear_auth_failures(username)
        return self.issue_session(user["user_id"]), user

    def issue_session(self, user_id: str) -> str:
        """签发本系统的会话令牌（密码登录和公司统一登录共用）。"""
        token = secrets.token_urlsafe(32)
        expires = datetime.now(UTC) + SESSION_TTL
        self.store.create_auth_session(_token_hash(token), user_id, expires.isoformat())
        return token

    def logout(self, token: str) -> None:
        self.store.revoke_auth_session(_token_hash(token))

    def resolve(self, token: str) -> dict[str, Any]:
        """令牌 -> 用户；无效、过期或已退出时抛 AuthError。"""
        if not token:
            raise AuthError("请先登录")
        sess = self.store.get_auth_session(_token_hash(token))
        if not sess or int(sess["revoked"]):
            raise AuthError("登录已失效，请重新登录")
        if datetime.fromisoformat(str(sess["expires_at"])) <= datetime.now(UTC):
            raise AuthError("登录已过期，请重新登录")
        user = self.store.get_user(str(sess["user_id"]))
        if not user:
            raise AuthError("账号不存在")
        if user.get("disabled_at"):
            raise AuthError("账号已停用，请联系管理员")
        return user

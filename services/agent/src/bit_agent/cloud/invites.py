"""项目邀请链接：所有者选好角色生成链接，同事点开自己填名字、设密码，就进了项目。

以前要由所有者替别人编账号和密码，再用聊天软件发过去。

- 链接里的令牌只在生成时给一次，库里只存摘要：数据库或备份泄露了也拼不出链接；
- 会过期、能限次数、能随时作废；发链接的人不再是所有者、项目归档后，链接也跟着失效；
- 最高只能邀请成维护者，所有者要到成员列表里手动改；
- 建账号、加成员、扣次数在同一个事务里：只能用一次的链接，两个人同时点也只有一个能进。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import re
import secrets
from typing import Any

ROLES = ("developer", "maintainer", "viewer")
USERNAME = re.compile(r"^[A-Za-z0-9_.\-]{2,64}$")


class InviteError(Exception):
    def __init__(self, message: str, status: int = 410) -> None:
        super().__init__(message)
        self.status = status


GONE = "这个邀请链接已经失效（过期、用完或被作废），请找发给你的人重新要一个"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def create(store: Any, project_id: str, *, role: str, days: int, max_uses: int, actor_id: str) -> dict[str, Any]:
    """返回里的 token 只有这一次机会拿到。"""
    if role not in ROLES:
        raise InviteError("邀请链接只能给开发者、维护者或只读成员", 400)
    token = secrets.token_urlsafe(24)
    invite_id = f"inv_{secrets.token_hex(5)}"
    now = datetime.now(UTC)
    with store.session() as db:
        db.execute(
            "INSERT INTO project_invites(invite_id, project_id, token_hash, role, max_uses, uses, created_by, created_at, expires_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, '')",
            (invite_id, project_id, _hash(token), role, max_uses, actor_id, now.isoformat(), (now + timedelta(days=days)).isoformat()),
        )
    store.record_project_audit(project_id, actor_id=actor_id, action="invite_create", target=invite_id,
                               detail={"role": role, "days": days, "max_uses": max_uses})
    return {**next(i for i in active(store, project_id) if i["invite_id"] == invite_id), "token": token}


_USABLE = (
    "i.revoked_at = '' AND i.expires_at > ? AND (i.max_uses = 0 OR i.uses < i.max_uses) AND p.archived_at IS NULL "
    "AND EXISTS (SELECT 1 FROM project_members m JOIN users u ON u.user_id = m.user_id "
    "WHERE m.project_id = i.project_id AND m.user_id = i.created_by AND m.role = 'owner' AND u.disabled_at IS NULL)"
)


def active(store: Any, project_id: str) -> list[dict[str, Any]]:
    """还能用的链接。"""
    with store.session() as db:
        return db.fetchall(
            "SELECT i.invite_id, i.role, i.max_uses, i.uses, i.created_by, i.created_at, i.expires_at "
            f"FROM project_invites i JOIN projects p ON p.project_id = i.project_id WHERE i.project_id = ? AND {_USABLE} "
            "ORDER BY i.created_at DESC",
            (project_id, _now()),
        )


def revoke(store: Any, project_id: str, invite_id: str, *, actor_id: str) -> None:
    with store.session() as db:
        cur = db.execute(
            "UPDATE project_invites SET revoked_at = ? WHERE project_id = ? AND invite_id = ? AND revoked_at = ''",
            (_now(), project_id, invite_id),
        )
    if not cur.rowcount:
        raise InviteError("这个链接已经作废了", 404)
    store.record_project_audit(project_id, actor_id=actor_id, action="invite_revoke", target=invite_id, detail={})


def _find(db: Any, token: str) -> dict[str, Any]:
    row = db.fetchone(
        "SELECT i.*, p.name AS project_name, COALESCE(NULLIF(u.display_name, ''), i.created_by) AS inviter "
        "FROM project_invites i JOIN projects p ON p.project_id = i.project_id LEFT JOIN users u ON u.user_id = i.created_by "
        f"WHERE i.token_hash = ? AND {_USABLE}",
        (_hash(token), _now()),
    )
    if not row:
        raise InviteError(GONE)
    return row


def look(store: Any, token: str) -> dict[str, Any]:
    """没登录的人打开链接时看到的：谁邀请、哪个项目、什么角色。"""
    with store.session() as db:
        row = _find(db, token)
    return {k: row[k] for k in ("project_id", "project_name", "role", "inviter", "expires_at")}


def _join(db: Any, row: dict[str, Any], user_id: str) -> bool:
    """已经在项目里就什么都不变（不降级，也不占次数）。"""
    cur = db.execute(
        "INSERT INTO project_members(project_id, user_id, role, added_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (project_id, user_id) DO NOTHING",
        (row["project_id"], user_id, row["role"], _now()),
    )
    if not cur.rowcount:
        return False
    db.execute("UPDATE project_invites SET uses = uses + 1 WHERE invite_id = ?", (row["invite_id"],))
    return True


def join(store: Any, token: str, user_id: str) -> dict[str, Any]:
    """已经有账号的人点开链接加入。"""
    with store.session() as db:
        db.lock(f"invite:{_hash(token)}")
        row = _find(db, token)
        joined = _join(db, row, user_id)
    if joined:
        _announce(store, row, user_id, new_account=False)
    return {"project_id": row["project_id"], "joined": joined}


def register(store: Any, token: str, *, username: str, display_name: str, password_hash: str) -> dict[str, Any]:
    """新同事：建账号并加入，要么都成，要么都不成。"""
    username = username.strip()
    if not USERNAME.match(username):
        raise InviteError("账号只能用字母、数字、下划线、点和短横线，至少 2 位", 400)
    with store.session() as db:
        db.lock(f"invite:{_hash(token)}")
        row = _find(db, token)
        db.lock("users")
        # 只差大小写也算重名：Wang 和 wang 同时存在，派活时分不清
        if db.fetchone("SELECT 1 AS x FROM users WHERE LOWER(username) = LOWER(?) OR LOWER(user_id) = LOWER(?)", (username, username)):
            raise InviteError("这个账号名已经有人用了。如果就是你，请选“我已经有账号”登录后加入；不是的话换一个名字", 409)
        now = _now()
        db.execute(
            "INSERT INTO users(user_id, username, display_name, created_at) VALUES (?, ?, ?, ?)",
            (username, username, display_name.strip() or username, now),
        )
        db.execute(
            "INSERT INTO user_credentials(user_id, password_hash, updated_at) VALUES (?, ?, ?)", (username, password_hash, now)
        )
        _join(db, row, username)
    _announce(store, row, username, new_account=True)
    return {"project_id": row["project_id"], "user_id": username}


def _announce(store: Any, row: dict[str, Any], user_id: str, *, new_account: bool) -> None:
    """告诉发链接的人谁来了，并记进操作记录。"""
    name = str((store.get_user(user_id) or {}).get("display_name") or user_id)
    store.record_project_audit(
        row["project_id"], actor_id=user_id, action="invite_join", target=user_id,
        detail={"role": row["role"], "new_account": new_account, "invited_by": row["created_by"]},
    )
    store.create_notifications([{
        "user_id": row["created_by"], "project_id": row["project_id"], "kind": "membership", "actor_id": user_id,
        "title": f"{name} 通过邀请链接加入了 {row['project_name']}",
    }])

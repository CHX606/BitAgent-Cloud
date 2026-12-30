"""逐行评审意见：在补丁的某一行上写意见、标记已解决、删除。

- 项目成员都能看；能写的是维护者以上，以及这个任务的发起人和负责人（只读成员不行）；
- 只能给“待审批的最新一版”加意见，旧版本上的意见保留，翻看旧版本时能看到；
- 代码原文由后端从补丁里取，不信前端传的，避免意见挂在一行并不存在的代码上。
"""

from __future__ import annotations

from datetime import UTC, datetime
import re
import secrets
from typing import Any

from bit_agent.cloud.rbac import has_permission

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_COLS = (
    "comment_id, approval_id, task_id, project_id, path, line, side, line_text, body, author_id, "
    "resolved_at, resolved_by, created_at"
)


class StaleApprovalError(ValueError):
    """这一版已经不在待审批，或者有了更新的一版。"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def diff_lines(diff: str) -> dict[tuple[str, int], str]:
    """补丁里每一行的 {(side, 行号): 代码}，和前端 parseUnifiedDiff 显示的行号一致：
    新增、没改的行是新文件行号（new），删掉的行是旧文件行号（old）。"""
    out: dict[tuple[str, int], str] = {}
    old = new = 0
    in_hunk = False
    lines = (diff or "").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for ln in lines:
        if m := _HUNK.match(ln):
            old, new, in_hunk = int(m[1]), int(m[2]), True
        elif not in_hunk or ln.startswith("\\"):
            continue  # 文件头 ---/+++，或“文件末尾没有换行”的说明
        elif ln.startswith("+"):
            out["new", new] = ln[1:]
            new += 1
        elif ln.startswith("-"):
            out["old", old] = ln[1:]
            old += 1
        else:
            out["new", new] = ln[1:]
            old, new = old + 1, new + 1
    return out


def can_comment(task: dict[str, Any], user_id: str, role: str | None) -> bool:
    if has_permission(role, "patch:approve"):
        return True
    return has_permission(role, "task:create") and user_id in {task.get("creator_id"), task.get("assignee_id")}


def list_comments(store: Any, task_id: str) -> list[dict[str, Any]]:
    with store.session() as db:
        return db.fetchall(
            f"SELECT {_COLS} FROM review_comments WHERE task_id = ? ORDER BY created_at, comment_id", (task_id,)
        )


def get_comment(store: Any, comment_id: str) -> dict[str, Any] | None:
    with store.session() as db:
        return db.fetchone(f"SELECT {_COLS} FROM review_comments WHERE comment_id = ?", (comment_id,))


def add_comment(
    store: Any, approval: dict[str, Any], *, author_id: str, path: str, line: int, side: str, body: str
) -> dict[str, Any]:
    text = body.strip()
    if not text:
        raise ValueError("意见不能为空")
    file = next((d for d in approval.get("file_diffs") or [] if d.get("path") == path), None)
    if file is None:
        raise ValueError(f"这一版补丁没有改 {path}")
    code = diff_lines(str(file.get("unified_diff") or "")).get((side, line))
    if code is None:
        raise ValueError(f"{path} 的改动里没有第 {line} 行，请刷新后重试")
    comment_id = f"rc_{secrets.token_hex(5)}"
    with store.session() as db:
        # 条件写在同一条语句里：写意见的同时别人要求修改、补丁作废了，就不会落到旧版本上
        cur = db.execute(
            "INSERT INTO review_comments(comment_id, approval_id, task_id, project_id, path, line, side, line_text, "
            "body, author_id, created_at) "
            "SELECT ?, a.approval_id, a.task_id, a.project_id, ?, ?, ?, ?, ?, ?, ? FROM patch_approvals a "
            "WHERE a.approval_id = ? AND a.status = 'PENDING' AND NOT EXISTS "
            "(SELECT 1 FROM patch_approvals n WHERE n.task_id = a.task_id AND n.created_at > a.created_at)",
            (comment_id, path, line, side, code.rstrip("\r")[:2000], text, author_id, _now(), approval["approval_id"]),
        )
        if (cur.rowcount or 0) != 1:
            raise StaleApprovalError("这一版已经不在待审批了，不能再加意见，请刷新后看最新一版")
    return get_comment(store, comment_id)  # type: ignore[return-value]


def set_resolved(store: Any, comment_id: str, *, user_id: str, resolved: bool) -> dict[str, Any] | None:
    """标记已解决 / 取消；重复点不会改掉第一次是谁、什么时候标的。"""
    with store.session() as db:
        if resolved:
            db.execute(
                "UPDATE review_comments SET resolved_at = ?, resolved_by = ? WHERE comment_id = ? AND resolved_at = ''",
                (_now(), user_id, comment_id),
            )
        else:
            db.execute(
                "UPDATE review_comments SET resolved_at = '', resolved_by = '' WHERE comment_id = ?", (comment_id,)
            )
    return get_comment(store, comment_id)


def delete_comment(store: Any, comment_id: str, *, user_id: str) -> bool:
    """作者删自己还没解决的意见；条件不满足时什么也不删，返回 False。"""
    with store.session() as db:
        cur = db.execute(
            "DELETE FROM review_comments WHERE comment_id = ? AND author_id = ? AND resolved_at = ''",
            (comment_id, user_id),
        )
        return (cur.rowcount or 0) == 1

"""技术方案：任务勾了“先出方案”时，Agent 先只读代码写一页方案，审批人同意后才动手写代码。

方案状态：PENDING 待审 / APPROVED 同意 / CHANGES 要求修改（会重写一版）/ CLOSED 任务关闭。
任务处在 PLAN_REVIEW 时，最新一版方案一定是 PENDING；两边总在同一个事务里一起改，不会只改一半。
"""

from __future__ import annotations

from datetime import UTC, datetime
import logging
import secrets
from typing import Any

from bit_agent.cloud import approval_policy, notifications
from bit_agent.cloud.rbac import has_permission

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# ===== 查询 =====


def list_for(store: Any, task_id: str) -> list[dict[str, Any]]:
    """这个任务的全部方案，按版本从旧到新。"""
    with store.session() as db:
        return [dict(r) for r in db.fetchall("SELECT * FROM task_plans WHERE task_id = ? ORDER BY version", (task_id,))]


def get(store: Any, plan_id: str) -> dict[str, Any] | None:
    with store.session() as db:
        row = db.fetchone("SELECT * FROM task_plans WHERE plan_id = ?", (plan_id,))
    return dict(row) if row else None


def approved(store: Any, task_id: str) -> dict[str, Any] | None:
    return next((p for p in reversed(list_for(store, task_id)) if p["status"] == "APPROVED"), None)


def needs_plan(store: Any, task: dict[str, Any]) -> bool:
    """要求先出方案、而方案还没人同意：Agent 只能写方案，不能写代码。"""
    return bool(int(task.get("plan_first") or 0)) and approved(store, task["task_id"]) is None


# ===== 写入 =====


def create(store: Any, task: dict[str, Any], *, author_id: str, content: str) -> dict[str, Any]:
    plan_id, now = f"plan_{secrets.token_hex(5)}", _now_iso()
    with store.session() as db:
        # 正常不会有遗留的待审方案；真有的话作废，保证同时只有最新一版能审
        db.execute("UPDATE task_plans SET status = 'CHANGES', decided_at = ? WHERE task_id = ? AND status = 'PENDING'",
                   (now, task["task_id"]))
        db.execute(
            "INSERT INTO task_plans(plan_id, task_id, project_id, version, content, status, author_id, created_at) "
            "SELECT CAST(? AS TEXT), CAST(? AS TEXT), CAST(? AS TEXT), COALESCE(MAX(version), 0) + 1, CAST(? AS TEXT), "
            "'PENDING', CAST(? AS TEXT), CAST(? AS TEXT) FROM task_plans WHERE task_id = ?",
            (plan_id, task["task_id"], task["project_id"], content, author_id, now, task["task_id"]),
        )
    return get(store, plan_id) or {}


class _Stale(Exception):
    """任务状态已经变了：让事务回滚。"""


def settle(
    store: Any,
    plan: dict[str, Any],
    *,
    status: str,
    reviewer_id: str,
    comment: str,
    task_status: str,
    events: list[tuple[str, dict[str, Any]]],
    runner_id: str = "",
    error_message: str | None = None,
) -> list[dict[str, Any]] | None:
    """给待审的方案一个结论，任务状态跟着走，两边在同一个事务里：两个人同时点，只有一个生效（另一个返回 None）。

    继续运行时（runner_id 非空）当场登记租约：万一这之后服务器挂了，心跳超时会有人接管，不会一直卡在“运行中”。
    """
    now = _now_iso()
    try:
        with store.session() as db:
            cur = db.execute(
                "UPDATE task_plans SET status = ?, reviewer_id = ?, comment = ?, decided_at = ? "
                "WHERE plan_id = ? AND status = 'PENDING'",
                (status, reviewer_id, comment, now, plan["plan_id"]),
            )
            if (cur.rowcount or 0) != 1:
                return None
            sets, params = "status = ?, version = version + 1, updated_at = ?", [task_status, now]
            if runner_id:
                sets += ", runner_id = ?, heartbeat_at = ?"
                params += [runner_id, now]
            if error_message is not None:
                sets += ", error_message = ?"
                params.append(error_message)
            cur = db.execute(
                f"UPDATE agent_tasks SET {sets} WHERE task_id = ? AND status = 'PLAN_REVIEW'",
                (*params, plan["task_id"]),
            )
            if (cur.rowcount or 0) != 1:
                raise _Stale
            return [
                store._append_event_in(db, plan["task_id"], event_type=kind, actor_id=reviewer_id, payload=payload)
                for kind, payload in events
            ]
    except _Stale:
        return None


# ===== 谁能审 =====


def can_review(
    plan: dict[str, Any], task: dict[str, Any], *, user_id: str, role: str | None, role_of: dict[str, str]
) -> tuple[bool, str]:
    """和审补丁同一套规则：维护者以上、不是干活的人；除了干活的人没人能审时允许自己审。

    按目录指定审批人的规则不适用：方案阶段还没有改动的文件。"""
    return approval_policy.can_review(user_id, role, {"proposer_id": plan["author_id"]}, task, [], role_of=role_of)


def viewer_state(store: Any, task: dict[str, Any], plan: dict[str, Any] | None, *, user_id: str, role_of: dict[str, str]) -> dict[str, Any]:
    """当前登录的人现在能对最新一版方案做什么，以及不能审的原因。"""
    if not plan or plan["status"] != "PENDING" or task["status"] != "PLAN_REVIEW":
        return {"can_review": False, "can_close": False, "reason": ""}
    if store.is_project_archived(task["project_id"]):
        return {"can_review": False, "can_close": False, "reason": "项目已归档，只能查看"}
    role = store.get_member_role(task["project_id"], user_id)
    ok, reason = can_review(plan, task, user_id=user_id, role=role, role_of=role_of)
    return {"can_review": ok, "can_close": has_permission(role, "patch:reject"), "reason": reason}


# ===== 交给 Agent 的文字 =====


def goal_section(plan: dict[str, Any] | None) -> str:
    """已同意的方案跟着任务目标走，返工时也带着。"""
    if not plan:
        return ""
    extra = f"\n\n【审批人同意方案时的补充意见，优先于方案】\n{plan['comment']}" if plan["comment"] else ""
    return (
        f"\n\n【已同意的技术方案，按它来写；实际情况和方案对不上时以代码为准，并在提交总结里说明】\n{plan['content']}{extra}"
    )


def rewrite_note(store: Any, task_id: str, events: list[dict[str, Any]], feedback: list[str]) -> str:
    """重写方案时带上：上一版方案、审批人的意见、上一版之后团队发的消息（包括写到一半失败的那几轮里发的）。"""
    prev = next(reversed(list_for(store, task_id)), None)
    since = max((int(e["seq"]) for e in events if e["event_type"] == "STATE_PLAN_REVIEW"), default=0)
    asks = [prev["comment"] if prev else ""]
    asks += [
        str(e["payload"].get("content") or "")
        for e in events
        if e["event_type"] == "USER_MESSAGE" and int(e["seq"]) > since and e["payload"].get("mode") in {"revise", "steer"}
    ]
    asks = [a for a in dict.fromkeys(x.strip() for x in [*asks, *feedback]) if a]
    out = ""
    if prev:
        out += f"\n\n【上一版方案（第 {prev['version']} 版，没有通过）】\n{prev['content']}"
    if asks:
        out += "\n\n【团队的意见，必须逐条落实到新方案里】\n" + "\n".join(f"- {a}" for a in asks)
    return out


# ===== 提醒 =====


def _clear_pending(store: Any, task_id: str) -> None:
    """有了新结论，之前关于这个任务方案的提醒都过期了。"""
    with store.session() as db:
        db.execute(
            "UPDATE notifications SET read_at = ? WHERE task_id = ? AND kind = 'plan_review' AND read_at IS NULL",
            (_now_iso(), task_id),
        )


def notify_submitted(store: Any, task: dict[str, Any], plan: dict[str, Any], *, role_of: dict[str, str]) -> None:
    """提醒失败不影响主流程，下面几个同理。"""
    try:
        _clear_pending(store, task["task_id"])
        doer = notifications._doer(task)
        store.create_notifications([
            {
                "user_id": u, "project_id": task["project_id"], "kind": "plan_review", "task_id": task["task_id"],
                "actor_id": doer, "title": f"待你看方案：{task.get('title')}",
                "body": f"{notifications._name(store, doer)} 负责，第 {plan['version']} 版方案，你同意后 Agent 才开始写代码",
            }
            for u, role in role_of.items()
            if can_review(plan, task, user_id=u, role=role, role_of=role_of)[0]
        ])
        notifications.group(
            store, task["project_id"], "plan_review", title=f"方案待审：{task.get('title')}",
            body=f"{notifications._name(store, doer)} 负责，第 {plan['version']} 版", task_id=task["task_id"],
        )
    except Exception:  # noqa: BLE001
        log.exception("提醒审方案的人失败：%s", task["task_id"])


def notify_settled(store: Any, task: dict[str, Any], *, status: str, actor_id: str, comment: str) -> None:
    try:
        _clear_pending(store, task["task_id"])
        verb = {"APPROVED": "同意了方案", "CHANGES": "要求修改方案", "CLOSED": "关闭了任务"}[status]
        notifications._to_people(
            store, task, kind="rejected" if status == "CLOSED" else "plan_review",
            title=f"{notifications._name(store, actor_id)} {verb}：{task.get('title')}", body=comment[:200], actor_id=actor_id,
        )
    except Exception:  # noqa: BLE001
        log.exception("提醒方案结果失败：%s", task["task_id"])

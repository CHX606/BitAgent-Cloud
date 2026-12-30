"""缺陷单：合并后的任务出了问题，提一张单子，平台自动建修复任务派回原负责人。

- OPEN 待修 → 修复任务合并 → TO_VERIFY 待验证 → 提单人或维护者验证：通过就 CLOSED，不通过回到 OPEN 并再建一个修复任务；
- 修复任务被撤回、被关闭，或合并后又从主干撤回：缺陷停在 OPEN，可以重新派修，也可以写明原因直接关闭（不修）；
- 每次变化都是“带条件的 UPDATE”：先占住缺陷单（把新修复任务的编号写进去），再建任务，建失败就还原，
  所以连点两次、两个人同时点都只会建出一个修复任务。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import logging
import secrets
from typing import Any

from bit_agent.cloud import notifications, task_links
from bit_agent.cloud.rbac import PermissionDeniedError, has_permission

log = logging.getLogger(__name__)

SEVERITIES = {"blocker": "阻塞", "major": "严重", "normal": "一般", "minor": "轻微"}
SEVERITY_PRIORITY = {"blocker": 0, "major": 1, "normal": 2, "minor": 3}
GOAL_MAX = 4000
# 占住缺陷单到修复任务建好之间通常不到一秒；超过这么久任务还不存在，说明当时的进程挂了，允许重新派修
CREATING_SECONDS = 60


class BugConflictError(RuntimeError):
    """缺陷的状态刚刚被别人改了（或重复点击）。"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


# ===== 查询 =====

_SELECT = (
    "SELECT b.*, o.title AS task_title, f.title AS fix_title, f.status AS fix_status, f.assignee_id AS fix_assignee, "
    "f.creator_id AS fix_creator, f.merge_result_json AS fix_merge FROM bugs b "
    "LEFT JOIN agent_tasks o ON o.task_id = b.task_id LEFT JOIN agent_tasks f ON f.task_id = b.fix_task_id "
)


def _shape(row: dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    title, status, assignee, creator, merge = (
        d.pop(k) for k in ("fix_title", "fix_status", "fix_assignee", "fix_creator", "fix_merge")
    )
    d["task_title"] = d.get("task_title") or d["task_id"]
    d["fix_task"] = None
    if status:
        mr = json.loads(merge or "{}")
        d["fix_task"] = {
            "task_id": d["fix_task_id"],
            "title": title,
            "status": status,
            "assignee_id": assignee or creator,
            "merged": task_links.is_merged({"merge_result": mr}),
            "reverted": bool(mr.get("reverted")),
        }
        # 修复已经在主干上、但合并时没来得及改缺陷状态：按待验证显示，不让它卡住
        if d["status"] == "OPEN" and d["fix_task"]["merged"]:
            d["status"] = "TO_VERIFY"
    d["can_refix"] = d["status"] == "OPEN" and _fix_gone(d)
    d["can_close"] = d["status"] == "OPEN" and (_fix_gone(d) or (d["fix_task"] or {}).get("status") == "FAILED")
    return d


def _fix_gone(bug: dict[str, Any]) -> bool:
    """手上没有进行中的修复任务了：被撤回、被关闭、合并后又从主干撤回，或者压根没建成。"""
    fix = bug["fix_task"]
    if fix:
        return fix["status"] == "CANCELLED" or fix["reverted"]
    if not bug["fix_task_id"]:
        return True
    return datetime.fromisoformat(bug["updated_at"]) < datetime.now(UTC) - timedelta(seconds=CREATING_SECONDS)


def get_bug(store: Any, bug_id: str) -> dict[str, Any] | None:
    with store.session() as db:
        row = db.fetchone(_SELECT + "WHERE b.bug_id = ?", (bug_id,))
    return _shape(row) if row else None


def list_bugs(store: Any, project_id: str, *, status: str = "") -> list[dict[str, Any]]:
    """status 为空取全部，OPEN / TO_VERIFY / CLOSED 按状态取，UNCLOSED 取所有没关闭的。"""
    sql, params = "WHERE b.project_id = ? ", [project_id]
    if status == "CLOSED":
        sql += "AND b.status = 'CLOSED' "
    elif status:
        sql += "AND b.status <> 'CLOSED' "
    with store.session() as db:
        rows = db.fetchall(_SELECT + sql + "ORDER BY b.created_at DESC", tuple(params))
    bugs = [_shape(r) for r in rows]
    return [b for b in bugs if b["status"] == status] if status in {"OPEN", "TO_VERIFY"} else bugs


def bugs_on_task(store: Any, task: dict[str, Any]) -> list[dict[str, Any]]:
    with store.session() as db:
        rows = db.fetchall(_SELECT + "WHERE b.task_id = ? ORDER BY b.created_at DESC", (task["task_id"],))
    return [_shape(r) for r in rows]


def bug_fixed_by(store: Any, task: dict[str, Any]) -> dict[str, Any] | None:
    """这个修复任务修的是哪个缺陷。缺陷重新打开后会换新的修复任务，旧的那些靠建任务时记下的事件找回来。"""
    if task.get("kind") != "bug":
        return None
    with store.session() as db:
        row = db.fetchone(_SELECT + "WHERE b.fix_task_id = ?", (task["task_id"],))
        if row:
            return _shape(row)
        ev = db.fetchone(
            "SELECT payload_json FROM task_events WHERE task_id = ? AND event_type = 'BUG_LINKED' ORDER BY seq LIMIT 1",
            (task["task_id"],),
        )
    bug_id = str(json.loads(ev["payload_json"]).get("bug_id") or "") if ev else ""
    return get_bug(store, bug_id) if bug_id else None


# ===== 派修 =====


def _pick_assignee(orchestrator: Any, project_id: str, *candidates: str) -> str:
    """按顺序找第一个还在项目里、有开发权限的人；都不行就派给项目所有者。"""
    roles = orchestrator.member_roles(project_id)
    owners = [u for u, r in roles.items() if r == "owner"]
    for u in [*candidates, *owners]:
        if u and has_permission(roles.get(u), "task:create"):
            return u
    raise ValueError("项目里没有可以派修的人，请先加一位开发者")


def _doer(task: dict[str, Any]) -> str:
    return str(task.get("assignee_id") or task.get("creator_id") or "")


def _history(store: Any, bug: dict[str, Any]) -> list[str]:
    """之前几次是怎么修的、为什么没算修好，最近的在前面。"""
    lines: list[str] = []
    with store.session() as db:
        linked = db.fetchall(
            "SELECT e.task_id, e.payload_json, t.title, t.status, t.merge_result_json FROM task_events e "
            "JOIN agent_tasks t ON t.task_id = e.task_id "
            "WHERE t.project_id = ? AND t.kind = 'bug' AND e.event_type = 'BUG_LINKED' ORDER BY e.created_at DESC",
            (bug["project_id"],),
        )
        mine = [r for r in linked if json.loads(r["payload_json"] or "{}").get("bug_id") == bug["bug_id"]]
        for r in mine:
            ap = db.fetchone(
                "SELECT summary FROM patch_approvals WHERE task_id = ? ORDER BY created_at DESC LIMIT 1", (r["task_id"],)
            )
            mr = json.loads(r["merge_result_json"] or "{}")
            end = (
                "合并后又从主干撤回：" + str(mr["reverted"].get("reason") or "没写原因") if mr.get("reverted")
                else "已合并，但验证没通过" if mr.get("merged")
                else "没有合并就关闭了" if r["status"] == "CANCELLED"
                else "没有修完"
            )
            lines.append(f"- {r['task_id']}：{(ap or {}).get('summary') or '没有提交过改动'}（{end}）")
        notes = db.fetchall(
            "SELECT payload_json FROM task_events WHERE task_id = ? AND event_type = 'BUG_REOPENED' ORDER BY seq DESC",
            (bug["task_id"],),
        )
    for n in notes:
        p = json.loads(n["payload_json"] or "{}")
        if p.get("bug_id") == bug["bug_id"] and p.get("note"):
            lines.append(f"- 之前验证时的反馈：{p['note']}")
    return lines


def _goal(bug: dict[str, Any], source: dict[str, Any], *, note: str = "", history: list[str] | None = None) -> str:
    head = (
        f"任务「{source.get('title')}」（{bug['task_id']}）合并后发现问题，请修复。\n"
        f"缺陷：{bug['title']}（{SEVERITIES[bug['severity']]}）\n\n现象和期望结果：\n{bug['detail']}\n\n"
    )
    if note:
        head += f"这次要解决的：\n{note}\n\n"
    tail = "要求：先写一个能复现这个问题的测试，确认它失败；再修代码让它通过。已有测试也要全部通过，不要改和这个问题无关的代码。"
    past = ""
    if history:
        title = "之前的修复经过（没有修好，换个思路前先看看差在哪）：\n"
        room = GOAL_MAX - len(head) - len(tail) - len(title) - 2
        if room > 20:
            past = title + _clip("\n".join(history), room) + "\n\n"
    return _clip(head + past, GOAL_MAX - len(tail)) + tail


def _create_fix(
    orchestrator: Any, bug: dict[str, Any], source: dict[str, Any], *, fix_id: str, actor_id: str, assignee_id: str,
    note: str = "", history: list[str] | None = None,
) -> dict[str, Any]:
    store = orchestrator.store
    # 提单人是修复任务的发起人，由他验收；他已经离开项目时换成当前操作的人
    roles = orchestrator.member_roles(bug["project_id"])
    creator = bug["reporter_id"] if has_permission(roles.get(bug["reporter_id"]), "task:create") else actor_id
    try:
        task = orchestrator.submit_task(
            task_id=fix_id,
            project_id=bug["project_id"],
            creator_id=creator,
            title=_clip(f"修复缺陷：{bug['title']}", 160),
            goal=_goal(bug, source, note=note, history=history),
            assignee_id=assignee_id,
            requirement_id=str(source.get("requirement_id") or ""),
            priority=SEVERITY_PRIORITY[bug["severity"]],
            kind="bug",
            skip_assign_check=True,
            hold=True,
        )
    except Exception:
        task = store.get_task(fix_id)
        if not task:
            raise
        # 任务已经建好，只是后面的提醒没发出去：不能当成失败，否则会多出一个没人认领的修复任务
        log.exception("修复任务已建好，但提醒失败：%s", fix_id)
    try:
        store.append_task_event(fix_id, event_type="BUG_LINKED", actor_id=actor_id,
                                payload={"bug_id": bug["bug_id"], "title": bug["title"], "source_task_id": bug["task_id"]})
    except Exception:  # noqa: BLE001 - 只影响以后查历史，不能让已经派出去的任务算失败
        log.exception("记录修复任务对应的缺陷失败：%s", fix_id)
    return task


def open_bug(
    orchestrator: Any, task: dict[str, Any], *, reporter_id: str, title: str, detail: str, severity: str
) -> dict[str, Any]:
    store = orchestrator.store
    if not task_links.is_merged(task):
        raise ValueError("只能给已合并的任务提缺陷；还没合并的问题，直接在任务里留言让它改")
    assignee = _pick_assignee(orchestrator, task["project_id"], _doer(task), task["creator_id"])
    now, bug_id, fix_id = _now(), f"bug_{secrets.token_hex(5)}", f"task_{secrets.token_hex(4)}"
    bug = {"bug_id": bug_id, "project_id": task["project_id"], "task_id": task["task_id"], "reporter_id": reporter_id,
           "title": title, "detail": detail, "severity": severity}
    try:
        with store.session() as db:
            # 同一个任务上同名的缺陷还没关闭就不再建：防止连点两次、两个人提同一个问题
            cur = db.execute(
                "INSERT INTO bugs(bug_id, project_id, task_id, fix_task_id, reporter_id, title, detail, severity, "
                f"created_at, updated_at, status) SELECT {', '.join(['CAST(? AS TEXT)'] * 10)}, 'OPEN' "
                "WHERE NOT EXISTS (SELECT 1 FROM bugs WHERE task_id = ? AND title = ? AND status <> 'CLOSED')",
                (bug_id, task["project_id"], task["task_id"], fix_id, reporter_id, title, detail, severity, now, now,
                 task["task_id"], title),
            )
            if (cur.rowcount or 0) != 1:
                raise BugConflictError("这个任务上已经有同名的缺陷，还没关闭")
    except BugConflictError:
        raise
    except Exception as exc:  # 两个人同时提：唯一索引只放进一张
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise BugConflictError("这个任务上已经有同名的缺陷，还没关闭") from exc
        raise
    try:
        _create_fix(orchestrator, bug, task, fix_id=fix_id, actor_id=reporter_id, assignee_id=assignee)
    except Exception:
        with store.session() as db:  # 修复任务没建成：这张单子当没提过，重新提交就行
            db.execute("DELETE FROM bugs WHERE bug_id = ? AND fix_task_id = ?", (bug_id, fix_id))
        raise
    store.append_task_event(task["task_id"], event_type="BUG_OPENED", actor_id=reporter_id,
                            payload={"title": title, "bug_id": bug_id, "severity": severity, "fix_task_id": fix_id})
    notifications.group(
        store, task["project_id"], "bug", title=f"缺陷（{SEVERITIES.get(severity, severity)}）：{title}",
        body=f"{notifications._name(store, reporter_id)} 提单，已派给 {notifications._name(store, assignee)} 修；"
             f"出自任务「{task.get('title')}」", task_id=fix_id,
    )
    return get_bug(store, bug_id) or bug


def _new_fix(
    orchestrator: Any, bug: dict[str, Any], *, actor_id: str, note: str, from_status: str, reopen: bool
) -> dict[str, Any]:
    """换一个新的修复任务：先占住缺陷单再建任务，建不成就还原成原来的样子。"""
    store = orchestrator.store
    source = store.get_task(bug["task_id"]) or {"title": bug["task_title"]}
    old_fix = bug["fix_task_id"]
    assignee = _pick_assignee(
        orchestrator, bug["project_id"], str((bug["fix_task"] or {}).get("assignee_id") or ""),
        _doer(source), str(source.get("creator_id") or ""),
    )
    history = _history(store, bug)
    fix_id = f"task_{secrets.token_hex(4)}"
    with store.session() as db:
        cur = db.execute(
            "UPDATE bugs SET status = 'OPEN', fix_task_id = ?, reopen_count = reopen_count + ?, updated_at = ? "
            "WHERE bug_id = ? AND status = ? AND fix_task_id = ?",
            (fix_id, 1 if reopen else 0, _now(), bug["bug_id"], from_status, old_fix),
        )
        if (cur.rowcount or 0) != 1:
            raise BugConflictError("缺陷状态刚刚变了，请刷新后再看")
    try:
        _create_fix(orchestrator, bug, source, fix_id=fix_id, actor_id=actor_id, assignee_id=assignee, note=note,
                    history=history)
    except Exception:
        with store.session() as db:
            db.execute(
                "UPDATE bugs SET status = ?, fix_task_id = ?, reopen_count = reopen_count - ?, updated_at = ? "
                "WHERE bug_id = ? AND fix_task_id = ?",
                (from_status, old_fix, 1 if reopen else 0, bug["updated_at"], bug["bug_id"], fix_id),
            )
        raise
    return store.get_task(fix_id) or {}


# ===== 验证、重新派修、关闭 =====


def check_can_manage(bug: dict[str, Any], *, user_id: str, role: str | None) -> None:
    if user_id != bug["reporter_id"] and not has_permission(role, "patch:approve"):
        raise PermissionDeniedError("只有提单人和维护者可以处理这个缺陷", code="BUG_REPORTER_ONLY")


def _event(store: Any, bug: dict[str, Any], kind: str, actor_id: str, **extra: Any) -> None:
    store.append_task_event(bug["task_id"], event_type=kind, actor_id=actor_id,
                            payload={"title": bug["title"], "bug_id": bug["bug_id"], **extra})


def _tell(store: Any, bug: dict[str, Any], people: list[str], *, title: str, body: str = "", actor_id: str = "") -> None:
    """提醒失败不影响缺陷本身的变化。"""
    try:
        store.create_notifications(
            [
                {"user_id": u, "project_id": bug["project_id"], "kind": "bug", "task_id": bug["fix_task_id"] or bug["task_id"],
                 "actor_id": actor_id, "title": title, "body": _clip(body, 200)}
                for u in dict.fromkeys(people) if u and u != actor_id
            ]
        )
    except Exception:  # noqa: BLE001
        log.exception("缺陷提醒失败：%s", bug["bug_id"])


def verify(orchestrator: Any, bug_id: str, *, user_id: str, passed: bool, note: str) -> dict[str, Any]:
    store = orchestrator.store
    bug = get_bug(store, bug_id)
    if not bug:
        raise ValueError("缺陷不存在")
    if bug["status"] != "TO_VERIFY":
        raise BugConflictError("缺陷已经关闭" if bug["status"] == "CLOSED" else "修复还没合并，现在不能验证")
    fix_task = store.get_task(bug["fix_task_id"])
    if fix_task and task_links.is_merged(fix_task):
        on_merged(store, fix_task)  # 合并时没来得及改状态的，在这里补上；平时什么也不做
    if not passed:
        if not note:
            raise ValueError("请写明还有什么问题")
        fix = _new_fix(orchestrator, bug, actor_id=user_id, note=note, from_status="TO_VERIFY", reopen=True)
        _event(store, bug, "BUG_REOPENED", user_id, note=note, fix_task_id=fix.get("task_id", ""))
        now = get_bug(store, bug_id) or bug
        _tell(store, now, [bug["reporter_id"]], title=f"缺陷验证没通过，已重新派修：{bug['title']}", body=note, actor_id=user_id)
        return now
    stamp = _now()
    with store.session() as db:
        cur = db.execute(
            "UPDATE bugs SET status = 'CLOSED', close_note = ?, closed_at = ?, updated_at = ? "
            "WHERE bug_id = ? AND status = 'TO_VERIFY' AND fix_task_id = ?",
            (note, stamp, stamp, bug_id, bug["fix_task_id"]),
        )
        if (cur.rowcount or 0) != 1:
            raise BugConflictError("缺陷状态刚刚变了，请刷新后再看")
    _event(store, bug, "BUG_CLOSED", user_id, note=note, fixed=True)
    _tell(store, bug, [bug["reporter_id"], str((bug["fix_task"] or {}).get("assignee_id") or "")],
          title=f"缺陷验证通过，已关闭：{bug['title']}", body=note, actor_id=user_id)
    return get_bug(store, bug_id) or bug


def _check_no_fix(bug: dict[str, Any], *, closing: bool) -> None:
    if bug["status"] == "CLOSED":
        raise BugConflictError("缺陷已经关闭")
    if bug["status"] == "TO_VERIFY":
        raise BugConflictError("修复已经合并，请直接验证")
    if bug["can_close"] if closing else bug["can_refix"]:
        return
    if not bug["fix_task"]:
        raise BugConflictError("正在建修复任务，请稍等再刷新")
    if bug["fix_task"]["status"] == "FAILED":
        raise BugConflictError("修复任务失败了：在任务里发消息可以让 Agent 接着改，也可以改派给别人")
    raise BugConflictError("修复任务还在进行，要关闭缺陷请先撤回或关闭修复任务" if closing else "已经有修复任务在进行")


def refix(orchestrator: Any, bug_id: str, *, user_id: str, note: str) -> dict[str, Any]:
    """修复任务没了（被撤回、关闭，或修复被从主干撤回）：重新派一个。"""
    store = orchestrator.store
    bug = get_bug(store, bug_id)
    if not bug:
        raise ValueError("缺陷不存在")
    _check_no_fix(bug, closing=False)
    _new_fix(orchestrator, bug, actor_id=user_id, note=note, from_status="OPEN", reopen=False)
    now = get_bug(store, bug_id) or bug
    _tell(store, now, [bug["reporter_id"]], title=f"缺陷已重新派修：{bug['title']}", body=note, actor_id=user_id)
    return now


def close(orchestrator: Any, bug_id: str, *, user_id: str, note: str) -> dict[str, Any]:
    """决定不修：写明原因直接关闭。"""
    store = orchestrator.store
    bug = get_bug(store, bug_id)
    if not bug:
        raise ValueError("缺陷不存在")
    if not note:
        raise ValueError("请写明为什么不修")
    _check_no_fix(bug, closing=True)
    stamp = _now()
    with store.session() as db:
        cur = db.execute(
            "UPDATE bugs SET status = 'CLOSED', close_note = ?, closed_at = ?, updated_at = ? "
            "WHERE bug_id = ? AND status = 'OPEN' AND fix_task_id = ?",
            (note, stamp, stamp, bug_id, bug["fix_task_id"]),
        )
        if (cur.rowcount or 0) != 1:
            raise BugConflictError("缺陷状态刚刚变了，请刷新后再看")
    _event(store, bug, "BUG_CLOSED", user_id, note=note, fixed=False)
    _tell(store, bug, [bug["reporter_id"], str((bug["fix_task"] or {}).get("assignee_id") or "")],
          title=f"缺陷已关闭，不修：{bug['title']}", body=note, actor_id=user_id)
    return get_bug(store, bug_id) or bug


# ===== 编排器和撤回流程的回调 =====


def _verifiers(store: Any, bug: dict[str, Any]) -> list[str]:
    """谁来验证：提单人；他已经不在项目里时换成维护者。"""
    roles = {m["user_id"]: m["role"] for m in store.list_project_members(bug["project_id"]) if not int(m.get("disabled") or 0)}
    if has_permission(roles.get(bug["reporter_id"]), "task:create"):
        return [bug["reporter_id"]]
    return [u for u, r in roles.items() if has_permission(r, "patch:approve")]


def on_merged(store: Any, task: dict[str, Any]) -> None:
    """任务合进主干后由编排器调用：如果它是某张缺陷单的修复任务，缺陷单转为“待验证”并提醒提单人。"""
    with store.session() as db:
        rows = db.fetchall(
            "UPDATE bugs SET status = 'TO_VERIFY', updated_at = ? WHERE fix_task_id = ? AND status = 'OPEN' RETURNING *",
            (_now(), task["task_id"]),
        )
    for bug in rows:
        _tell(store, bug, _verifiers(store, bug), title=f"缺陷已修复，等你验证：{bug['title']}",
              body=f"修复任务「{task.get('title')}」已合并")


def on_reverted(store: Any, task: dict[str, Any]) -> None:
    """修复任务的改动从主干撤回后调用：缺陷单要重新变回“待修”。已经验证关闭的也要重新打开，因为修复不在主干上了。"""
    info = (task.get("merge_result") or {}).get("reverted") or {}
    actor, reason = str(info.get("by") or ""), str(info.get("reason") or "")
    with store.session() as db:
        rows = db.fetchall(
            "UPDATE bugs SET status = 'OPEN', close_note = '', closed_at = '', updated_at = ? "
            "WHERE fix_task_id = ? AND status IN ('TO_VERIFY', 'CLOSED') RETURNING *",
            (_now(), task["task_id"]),
        )
    for bug in rows:
        _event(store, bug, "BUG_REOPENED", actor or "orchestrator", reason="reverted", fix_task_id=task["task_id"])
        _tell(store, bug, [*_verifiers(store, bug), _doer(task)],
              title=f"修复被撤回，缺陷要重新派修：{bug['title']}", body=reason, actor_id=actor)
